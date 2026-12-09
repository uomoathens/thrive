import json
import tempfile
import tomllib
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_heat import band_dates, pick_year_file
from thrive.data.crops_probe import crawl
from thrive.data.download import Fetcher, fetch, fetch_to_file, sha256
from thrive.data.fires import municipalities, pieces
from thrive.data.phase_b import grid_cells, grid_source


def load_config(path: Path) -> dict:
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


def summer_days(dates: list[date], year: int, start: str, end: str) -> np.ndarray:
    a = date.fromisoformat(f"{year}-{start}")
    b = date.fromisoformat(f"{year}-{end}")
    return np.array([a <= d <= b for d in dates])


def read_summer(path: Path, year: int, start: str, end: str, bounds_3035, margin_m: float = 30000.0):
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import from_bounds

    target = str(path)
    with rasterio.open(target) as ds:
        if ds.subdatasets:
            target = ds.subdatasets[0]
    with rasterio.open(target) as ds:
        dates = band_dates(ds.tags(), ds.count)
        keep = summer_days(dates, year, start, end)
        need = (date.fromisoformat(f"{year}-{end}") - date.fromisoformat(f"{year}-{start}")).days + 1
        if int(keep.sum()) != need:
            raise ValueError(f"{year}: the file holds {int(keep.sum())} of the {need} days of the Summer")
        crs = ds.crs or "EPSG:4326"
        b = transform_bounds("EPSG:3035", crs, bounds_3035[0] - margin_m, bounds_3035[1] - margin_m, bounds_3035[2] + margin_m, bounds_3035[3] + margin_m)
        win = from_bounds(*b, transform=ds.transform).round_offsets().round_lengths()
        win = win.intersection(rasterio.windows.Window(0, 0, ds.width, ds.height))
        idx = [i + 1 for i, k in enumerate(keep) if k]
        arr = ds.read(idx, window=win, out_dtype="float32")
        nod = ds.nodata
        if nod is not None and np.isfinite(nod):
            arr[arr == nod] = np.nan
        arr[np.abs(arr) > 1e6] = np.nan
        tr = ds.window_transform(win)
    return arr, tr, crs


def cell_pixels(xs: np.ndarray, ys: np.ndarray, tr, crs, valid: np.ndarray, max_km: float):
    from pyproj import Transformer
    from rasterio.transform import rowcol, xy
    from scipy.spatial import cKDTree

    to_r = Transformer.from_crs("EPSG:3035", crs, always_xy=True)
    to_m = Transformer.from_crs(crs, "EPSG:3035", always_xy=True)
    rx, ry = to_r.transform(xs, ys)
    rr, cc = rowcol(tr, rx, ry)
    rr, cc = np.asarray(rr), np.asarray(cc)
    h, w = valid.shape
    inside = (rr >= 0) & (rr < h) & (cc >= 0) & (cc < w)
    ok = inside.copy()
    ok[inside] = valid[rr[inside], cc[inside]]
    vr, vc = np.nonzero(valid)
    if len(vr) == 0:
        raise ValueError("no valid temperature pixel near Greece")
    px, py = xy(tr, vr, vc)
    mx, my = to_m.transform(np.asarray(px), np.asarray(py))
    tree = cKDTree(np.column_stack([mx, my]))
    moved = np.nonzero(~ok)[0]
    dist = np.zeros(len(xs))
    if len(moved):
        dd, ii = tree.query(np.column_stack([xs[moved], ys[moved]]))
        rr[moved], cc[moved], dist[moved] = vr[ii], vc[ii], dd
    if len(moved) and dist.max() > max_km * 1000:
        raise ValueError(f"{int((dist > max_km * 1000).sum())} squares lie more than {max_km:g} km from a valid temperature pixel")
    return rr, cc, moved, dist


def hot_days(arr: np.ndarray, rr: np.ndarray, cc: np.ndarray, thresholds) -> tuple[dict, np.ndarray]:
    series = arr[:, rr, cc]
    with np.errstate(invalid="ignore"):
        return {t: (series >= t).sum(axis=0).astype(float) for t in thresholds}, np.nanmean(series, axis=0)


def municipal(land, cell_vals: pd.DataFrame, rule_t: int, rule_days: float) -> pd.DataFrame:
    w = land["population"] * land["land_m2"] / land["cell_land_m2"]
    o = land["older"] * land["land_m2"] / land["cell_land_m2"]
    v = cell_vals.loc[land["cell_id"].to_numpy()].reset_index(drop=True)
    df = pd.DataFrame({"code": land["code"].to_numpy(), "w": w.to_numpy(), "o": o.to_numpy()})
    cols = [c for c in v.columns]
    for c in cols:
        df[c] = v[c].to_numpy()
    hot = v[f"d{rule_t}"].to_numpy() >= rule_days
    df["hot_res"] = df["w"] * hot
    df["hot_old"] = df["o"] * hot
    agg = {"residents": ("w", "sum"), "older": ("o", "sum"), "hot_res": ("hot_res", "sum"), "hot_old": ("hot_old", "sum")}
    out = df.groupby("code").agg(**agg)
    for c in cols:
        out[c] = (df[c] * df["w"]).groupby(df["code"]).sum() / out["residents"].where(out["residents"] > 0)
    return out


def run(config_path: Path, out_dir: Path, fetcher: Fetcher = fetch, year_paths: dict | None = None, grid_path: Path | None = None, munis_path: Path | None = None) -> dict:
    cfg = load_config(config_path)
    e, g, mc, an, val = cfg["edo"], cfg["grid"], cfg["municipalities"], cfg["analysis"], cfg.get("validation", {})
    crs = int(an["crs"])
    thresholds = [int(t) for t in an["thresholds"]]
    rule_t, rule_days = int(an["rule_threshold"]), float(an["rule_days"])
    if rule_t not in thresholds:
        raise ValueError(f"the rule threshold {rule_t} is not among {thresholds}")
    start, end = an["season"]
    first = int(an["first_year"])
    last = int(an.get("last_year") or datetime.now(timezone.utc).year)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-heat-"))
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    for key, label, url, given in (("grid", g["name"], g["url"], grid_path), ("munis", mc["name"], mc["url"], munis_path)):
        if given is not None:
            paths[key] = Path(given)
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given), "ok": True, "error": None})
        else:
            p = work / Path(url.split("?")[0]).name
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
    files = None
    if year_paths is None:
        files = check("European Drought Observatory, daily maximum temperature", e["base"] + e["tmax_dir"] + "/", lambda: crawl(e["base"] + e["tmax_dir"] + "/", fetcher, int(e["max_depth"])))
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    if mc.get("sha256") and digests["munis"] != mc["sha256"]:
        raise ValueError(f"the municipalities file has SHA-256 {digests['munis']}, expected {mc['sha256']}")
    munis = municipalities(paths["munis"], mc, crs)
    if len(munis) != int(mc["expected"]):
        raise ValueError(f"{len(munis)} municipalities found, expected {mc['expected']}")
    src_path, layer, grid_info = grid_source(paths["grid"], g, work)
    cells, pop_col, older_col, _ = grid_cells(src_path, layer, munis, g, crs)
    cells = cells[cells["population"] > 0].reset_index(drop=True)
    cells["cell_id"] = range(len(cells))
    land = pieces(cells, munis)
    grid_total = float((land["population"] * land["land_m2"] / land["cell_land_m2"]).sum())
    ref_pop = float(val.get("population", 0) or 0)
    if ref_pop:
        rel = abs(grid_total - ref_pop) / ref_pop
        if rel > float(val.get("population_tolerance", 0.02)):
            raise ValueError(f"the grid inside the municipalities holds {grid_total:,.0f} residents, the census {ref_pop:,.0f} ({rel:.1%} apart)")
    used = sorted(land["cell_id"].unique())
    cen = cells.set_index("cell_id").loc[used].geometry.centroid
    xs, ys = cen.x.to_numpy(), cen.y.to_numpy()
    bounds = munis.total_bounds
    per_year, sources_years, skipped = {}, [], []
    for y in range(first, last + 1):
        if year_paths is not None:
            if y not in year_paths:
                skipped.append({"year": y, "reason": "not given"})
                continue
            local, url = Path(year_paths[y]), str(year_paths[y])
            digest = sha256(local.read_bytes())
        else:
            f = pick_year_file(files, y)
            if f is None:
                skipped.append({"year": y, "reason": "no file in the European Drought Observatory"})
                continue
            local, url = work / f["name"], f["url"]
            digest = fetch_to_file(url, local)
        try:
            arr, tr, rcrs = read_summer(local, y, start, end, bounds)
        except ValueError as exc:
            skipped.append({"year": y, "reason": str(exc)})
            if year_paths is None:
                local.unlink(missing_ok=True)
            continue
        if year_paths is None:
            local.unlink(missing_ok=True)
        valid = np.isfinite(arr).mean(axis=0) >= float(an.get("min_valid_days_share", 0.95))
        rr, cc, moved, dist = cell_pixels(xs, ys, tr, rcrs, valid, float(an.get("max_nearest_km", 15)))
        days, tmean = hot_days(arr, rr, cc, thresholds)
        per_year[y] = pd.DataFrame({**{f"d{t}": days[t] for t in thresholds}, "tmax_mean": tmean}, index=used)
        sources_years.append({"year": y, "url": url, "sha256": digest, "summer_days": int(arr.shape[0]), "squares_moved_to_nearest_pixel": int(len(moved)), "max_distance_km": float(dist.max() / 1000) if len(dist) else 0.0, "pixel": [abs(tr.a), abs(tr.e)], "crs": str(rcrs)})
    if len(per_year) < int(an.get("min_years", 5)):
        raise ValueError(f"only {len(per_year)} complete Summers found: " + "; ".join(f"{s['year']}: {s['reason']}" for s in skipped))
    years = sorted(per_year)
    mean = sum(per_year[y] for y in years) / len(years)
    dm = municipal(land, mean, rule_t, rule_days)
    names = munis.set_index("code")["name"]
    dm.insert(0, "name", names.reindex(dm.index))
    dm = dm.sort_values("hot_res", ascending=False)
    w = land.assign(w=land["population"] * land["land_m2"] / land["cell_land_m2"]).groupby("cell_id")["w"].sum().reindex(used).fillna(0.0)
    by_year = []
    for y in years:
        row = {"year": y}
        for t in thresholds:
            row[f"d{t}"] = float((per_year[y][f"d{t}"] * w).sum() / w.sum())
        hot = per_year[y][f"d{rule_t}"] >= rule_days
        row["hot_res"] = float(w[hot].sum())
        row["tmax_mean"] = float((per_year[y]["tmax_mean"] * w).sum() / w.sum())
        lo, hi = val.get("summer_tmax_range", [20.0, 40.0])
        if not lo <= row["tmax_mean"] <= hi:
            raise ValueError(f"{y}: the Summer mean of the daily maximum is {row['tmax_mean']:.1f}, outside {lo} to {hi}; check the units of the file")
        by_year.append(row)
    yr = pd.DataFrame(by_year)
    nat = {c: float((mean[c] * w).sum() / w.sum()) for c in [f"d{t}" for t in thresholds] + ["tmax_mean"]}
    tot = {"residents": float(dm["residents"].sum()), "older": float(dm["older"].sum()), "hot_res": float(dm["hot_res"].sum()), "hot_old": float(dm["hot_old"].sum())}
    hit = int((dm["hot_res"] >= 1).sum())
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "years": years,
        "skipped": skipped,
        "season": [start, end],
        "thresholds": thresholds,
        "rule": {"threshold": rule_t, "days": rule_days},
        "national_days_per_summer": nat,
        "totals": tot,
        "residents_grid": grid_total,
        "municipalities": int(len(munis)),
        "municipalities_hot": hit,
        "by_year": by_year,
        "grid": {"population": pop_col, "older": older_col, **grid_info},
        "method": f"Each inhabited 1 km square of the census grid takes the daily maximum temperature of the European Drought Observatory pixel it lies in, or of the nearest valid pixel. Hot days are counted from {start} to {end} of each year and averaged over the years. A square counts as hot when it averages at least {rule_days:g} days at or above {rule_t} °C. Figures for municipalities weigh each square by its residents.",
    }
    teaser = {
        "years": [years[0], years[-1]],
        "n_years": len(years),
        "t": thresholds,
        "rule": [rule_t, rule_days],
        "d": [round(nat[f"d{t}"], 1) for t in thresholds],
        "tmax": round(nat["tmax_mean"], 1),
        "hot_res": round(tot["hot_res"]),
        "hot_old": round(tot["hot_old"]),
        "hit": hit,
        "by_year": [[int(r["year"])] + [round(r[f"d{t}"], 1) for t in thresholds] + [round(r["hot_res"])] for r in by_year],
        "m": {c: [round(float(r[f"d{t}"]), 1) if pd.notna(r[f"d{t}"]) else None for t in thresholds] + [round(r["hot_res"]), round(r["hot_old"]), round(r["residents"])] for c, r in dm.iterrows()},
    }
    sources = {
        "edo": {"name": "Copernicus European Drought Observatory, JRC MARS daily maximum temperature", "url": e["base"] + e["tmax_dir"] + "/", "years": sources_years},
        "grid": {"name": g["name"], "url": g["url"], "sha256": digests["grid"]},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    heads = {"code": "Κωδικός Δήμου (ΕΛΣΤΑΤ)", "name": "Δήμος", "residents": "Κάτοικοι (πλέγμα απογραφής)", "older": "65 ετών και άνω", "hot_res": f"Κάτοικοι με τουλάχιστον {rule_days:g} ημέρες στους {rule_t} °C", "hot_old": f"65 ετών και άνω με τουλάχιστον {rule_days:g} ημέρες στους {rule_t} °C"}
    heads["tmax_mean"] = "Μέση μέγιστη θερμοκρασία Καλοκαιριού (°C), μέσος όρος κατοίκων"
    heads.update({f"d{t}": f"Ημέρες στους {t} °C και άνω ανά Καλοκαίρι, μέσος όρος κατοίκων" for t in thresholds})
    with pd.ExcelWriter(out_dir / "heat.xlsx") as xw:
        dm.reset_index().rename(columns=heads).to_excel(xw, sheet_name="Δήμοι", index=False)
        yr.rename(columns={"year": "Έτος", "hot_res": heads["hot_res"], "tmax_mean": "Μέση μέγιστη θερμοκρασία Καλοκαιριού (°C)", **{f"d{t}": f"Ημέρες στους {t} °C και άνω" for t in thresholds}}).to_excel(xw, sheet_name="Ανά έτος", index=False)
        pd.DataFrame(sources_years).to_excel(xw, sheet_name="Έλεγχος", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
