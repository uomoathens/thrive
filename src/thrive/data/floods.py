import json
import math
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.download import Fetcher, fetch, fetch_to_file, sha256
from thrive.data.fires import municipalities, pieces
from thrive.data.phase_b import grid_cells, grid_source

EARTH_R = 6371007.181


def load_config(path: Path) -> dict:
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


def pixel_areas(transform, rows: int, crs) -> np.ndarray:
    if crs is not None and crs.is_geographic:
        dx = math.radians(abs(transform.a))
        top = transform.f + np.arange(rows + 1) * transform.e
        lat = np.radians(np.clip(top, -90.0, 90.0))
        return (EARTH_R ** 2) * dx * np.abs(np.sin(lat[:-1]) - np.sin(lat[1:]))
    return np.full(rows, abs(transform.a * transform.e))


def window_grid(path: Path, bounds_4326, margin_deg: float = 0.05):
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import from_bounds

    with rasterio.open(path) as src:
        b = transform_bounds("EPSG:4326", src.crs, bounds_4326[0] - margin_deg, bounds_4326[1] - margin_deg, bounds_4326[2] + margin_deg, bounds_4326[3] + margin_deg)
        win = from_bounds(*b, transform=src.transform).round_offsets().round_lengths()
        win = win.intersection(rasterio.windows.Window(0, 0, src.width, src.height))
        return src.crs, src.window_transform(win), int(win.height), int(win.width)


def read_on(path: Path, crs, transform, shape, resampling: str = "nearest") -> np.ndarray:
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    out = np.full(shape, np.nan, dtype="float32")
    with rasterio.open(path) as src:
        same = src.crs == crs and all(abs(a - b) < 1e-12 for a, b in zip(src.transform[:6], transform[:6]))
        if same or (src.crs == crs and abs(src.transform.a - transform.a) < 1e-12 and abs(src.transform.e - transform.e) < 1e-12):
            col = (transform.c - src.transform.c) / src.transform.a
            row = (transform.f - src.transform.f) / src.transform.e
            if abs(col - round(col)) < 1e-6 and abs(row - round(row)) < 1e-6:
                win = rasterio.windows.Window(int(round(col)), int(round(row)), shape[1], shape[0])
                data = src.read(1, window=win, boundless=True, masked=True)
                return data.astype("float32").filled(np.nan)
        reproject(source=rasterio.band(src, 1), destination=out, dst_transform=transform, dst_crs=crs, dst_nodata=np.nan, resampling=getattr(Resampling, resampling))
    return out


def label_raster(gdf, values, crs, transform, shape) -> np.ndarray:
    from rasterio.features import rasterize

    g = gdf.to_crs(crs)
    shapes = ((geom, int(v)) for geom, v in zip(g.geometry, values) if geom is not None and not geom.is_empty)
    return rasterize(shapes, out_shape=shape, transform=transform, fill=-1, dtype="int32")


def flood_masks(depth: np.ndarray, permanent: np.ndarray | None, spurious: np.ndarray | None, deep_m: float):
    wet = np.isfinite(depth) & (depth > 0)
    if permanent is not None:
        wet &= ~(np.isfinite(permanent) & (permanent > 0))
    deep = wet & (depth >= deep_m)
    if spurious is not None:
        deep &= ~(np.isfinite(spurious) & (spurious > 0))
    return wet, deep


def _sum_by(labels: np.ndarray, mask: np.ndarray, area_row: np.ndarray, n: int) -> np.ndarray:
    rows, cols = np.nonzero(mask)
    return np.bincount(labels[rows, cols], weights=area_row[rows], minlength=n)


def exposure(land, piece_lab: np.ndarray, muni_lab: np.ndarray, area_row: np.ndarray, wet: np.ndarray, deep: np.ndarray, codes) -> tuple[pd.DataFrame, pd.DataFrame]:
    n = len(land)
    ok = piece_lab >= 0
    land_px = _sum_by(piece_lab, ok, area_row, n)
    wet_px = _sum_by(piece_lab, ok & wet, area_row, n)
    deep_px = _sum_by(piece_lab, ok & deep, area_row, n)
    p = pd.DataFrame({"piece_id": np.arange(n), "cell_id": land["cell_id"].to_numpy(), "code": land["code"].to_numpy(), "population": land["population"].to_numpy(), "older": land["older"].to_numpy(), "land_px": land_px, "wet_px": wet_px, "deep_px": deep_px})
    cell_px = p.groupby("cell_id")["land_px"].transform("sum").to_numpy()
    safe = np.where(cell_px > 0, cell_px, 1.0)
    share = np.where(cell_px > 0, p["wet_px"].to_numpy() / safe, 0.0).clip(0.0, 1.0)
    dshare = np.where(cell_px > 0, p["deep_px"].to_numpy() / safe, 0.0).clip(0.0, 1.0)
    p["residents"] = p["population"] * share
    p["older_in"] = p["older"] * share
    p["residents_deep"] = p["population"] * dshare
    k = len(codes)
    mo = muni_lab >= 0
    a = pd.DataFrame({"code": list(codes), "flooded_ha": _sum_by(muni_lab, mo & wet, area_row, k) / 1e4, "deep_ha": _sum_by(muni_lab, mo & deep, area_row, k) / 1e4, "raster_land_ha": _sum_by(muni_lab, mo, area_row, k) / 1e4})
    return p, a


def scenario_table(p: pd.DataFrame, a: pd.DataFrame) -> pd.DataFrame:
    r = p.groupby("code").agg(residents=("residents", "sum"), older=("older_in", "sum"), residents_deep=("residents_deep", "sum"))
    out = a.set_index("code").join(r, how="left").fillna(0.0)
    out["flooded_share_pct"] = np.where(out["raster_land_ha"] > 0, 100.0 * out["flooded_ha"] / out["raster_land_ha"].where(out["raster_land_ha"] > 0, 1.0), 0.0)
    return out


def monotonic_check(tables: dict, tolerance: float) -> pd.DataFrame:
    rps = sorted(tables)
    rows = []
    for lo, hi in zip(rps, rps[1:]):
        for col in ("flooded_ha", "residents"):
            a, b = tables[lo][col], tables[hi][col].reindex(tables[lo].index).fillna(0.0)
            worse = a - b > tolerance * np.maximum(b, 1.0)
            rows.append({"from_rp": lo, "to_rp": hi, "measure": col, "municipalities_lower": int(worse.sum()), "total_from": float(a.sum()), "total_to": float(b.sum()), "ok": bool(a.sum() <= b.sum() * (1 + tolerance))})
    return pd.DataFrame(rows)


def run(config_path: Path, out_dir: Path, fetcher: Fetcher = fetch, raster_paths: dict | None = None, grid_path: Path | None = None, munis_path: Path | None = None) -> dict:
    cfg = load_config(config_path)
    hz, g, mc, an, val = cfg["hazard"], cfg["grid"], cfg["municipalities"], cfg["analysis"], cfg.get("validation", {})
    crs = int(an["crs"])
    rps = [int(x) for x in hz["return_periods"]]
    main_rp = int(hz["main_return_period"])
    if main_rp not in rps:
        raise ValueError(f"the main return period {main_rp} is not among {rps}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-floods-"))
    raster_paths = dict(raster_paths or {})
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    items = [(f"rp{rp}", f"JRC river flood hazard, {rp}-year return period", hz["base_url"] + hz["depth_file"].format(rp=rp)) for rp in rps]
    items += [("permanent", "JRC permanent water bodies", hz["base_url"] + hz["permanent_file"]), ("spurious", "JRC spurious depth areas", hz["base_url"] + hz["spurious_file"])]
    items += [("grid", g["name"], g["url"]), ("munis", mc["name"], mc["url"])]
    given = {**raster_paths, "grid": grid_path, "munis": munis_path}
    for key, label, url in items:
        if given.get(key) is not None:
            paths[key] = Path(given[key])
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given[key]), "ok": True, "error": None})
        else:
            p = work / Path(url.split("?")[0]).name
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
    changelog = None
    if hz.get("changelog") and not raster_paths:
        raw = check("JRC flood hazard changelog", hz["changelog"], lambda: fetcher(hz["changelog"]))
        changelog = raw.decode("utf-8", "replace")[:2000] if raw else None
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
    bounds = munis.to_crs(4326).total_bounds
    rcrs, rtr, h, w = window_grid(paths[f"rp{main_rp}"], bounds)
    shape = (h, w)
    area_row = pixel_areas(rtr, h, rcrs)
    piece_lab = label_raster(land, land["piece_id"].to_numpy(), rcrs, rtr, shape)
    codes = munis["code"].tolist()
    muni_lab = label_raster(munis, np.arange(len(munis)), rcrs, rtr, shape)
    raster_land_ha = float(_sum_by(muni_lab, muni_lab >= 0, area_row, len(munis)).sum() / 1e4)
    muni_ha = float(munis["area_ha"].sum())
    if abs(raster_land_ha - muni_ha) / muni_ha > float(val.get("area_tolerance", 0.02)):
        raise ValueError(f"the raster covers {raster_land_ha:,.0f} ha of the municipalities, the boundaries {muni_ha:,.0f} ha")
    permanent = read_on(paths["permanent"], rcrs, rtr, shape)
    spurious = read_on(paths["spurious"], rcrs, rtr, shape)
    deep_m = float(an.get("deep_m", 1.0))
    tables, pieces_by_rp = {}, {}
    for rp in rps:
        depth = read_on(paths[f"rp{rp}"], rcrs, rtr, shape)
        wet, deep = flood_masks(depth, permanent, spurious, deep_m)
        del depth
        p, a = exposure(land, piece_lab, muni_lab, area_row, wet, deep, codes)
        tables[rp] = scenario_table(p, a)
        pieces_by_rp[rp] = p
    mono = monotonic_check(tables, float(val.get("monotonic_tolerance", 0.01)))
    if not bool(mono["ok"].all()):
        bad = mono[~mono["ok"]]
        raise ValueError("a rarer flood covers less than a more frequent one: " + "; ".join(f"{r.measure} RP{r.from_rp} {r.total_from:,.0f} against RP{r.to_rp} {r.total_to:,.0f}" for r in bad.itertuples()))
    w = land.assign(p=land["population"] * land["land_m2"] / land["cell_land_m2"], o=land["older"] * land["land_m2"] / land["cell_land_m2"])
    grid = w.groupby("code").agg(residents_grid=("p", "sum"), older_grid=("o", "sum"))
    dm = munis[["code", "name", "area_ha"]].set_index("code").join(grid, how="left").fillna({"residents_grid": 0.0, "older_grid": 0.0})
    for rp in rps:
        t = tables[rp]
        dm[f"ha_{rp}"] = t["flooded_ha"]
        dm[f"share_{rp}"] = t["flooded_share_pct"]
        dm[f"res_{rp}"] = t["residents"]
        dm[f"older_{rp}"] = t["older"]
        dm[f"deep_res_{rp}"] = t["residents_deep"]
    dm = dm.fillna(0.0).sort_values([f"res_{main_rp}", f"ha_{main_rp}"], ascending=False).reset_index()
    tot = {rp: {"flooded_ha": float(tables[rp]["flooded_ha"].sum()), "residents": float(tables[rp]["residents"].sum()), "older": float(tables[rp]["older"].sum()), "residents_deep": float(tables[rp]["residents_deep"].sum())} for rp in rps}
    hit = int((dm[f"res_{main_rp}"] >= 1).sum())
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "return_periods": rps,
        "main_return_period": main_rp,
        "deep_m": deep_m,
        "totals": tot,
        "residents_grid": grid_total,
        "municipalities": int(len(munis)),
        "municipalities_hit": hit,
        "raster": {"crs": str(rcrs), "pixel_deg_or_m": [abs(rtr.a), abs(rtr.e)], "shape": list(shape), "land_ha_raster": raster_land_ha, "land_ha_boundaries": muni_ha},
        "grid": {"population": pop_col, "older": older_col, **grid_info},
        "check": mono.to_dict("records"),
        "method": "Residents are spread evenly over the land of each 1 km square of the census grid. A square counts with the share of its land that the JRC river flood map covers for the given return period, without permanent water. Deep water means a modelled depth of at least the stated metres, outside the areas JRC flags for spurious depths.",
    }
    teaser = {
        "rp": rps,
        "main": main_rp,
        "ha": [round(tot[rp]["flooded_ha"]) for rp in rps],
        "res": [round(tot[rp]["residents"]) for rp in rps],
        "older": [round(tot[rp]["older"]) for rp in rps],
        "deep": round(tot[main_rp]["residents_deep"]),
        "hit": hit,
        "m": {r["code"]: [round(r[f"ha_{rp}"]) for rp in rps] + [round(r[f"res_{rp}"]) for rp in rps] + [round(r[f"older_{main_rp}"]), round(r[f"deep_res_{main_rp}"]), round(r[f"share_{main_rp}"], 2)] for r in dm.to_dict("records")},
    }
    sources = {
        "hazard": {"name": "JRC, Copernicus EMS (EFAS), River flood hazard maps for Europe and the Mediterranean Basin region", "url": hz["base_url"], "doi": hz.get("doi"), "licence": hz.get("licence"), "sha256": {k: digests[k] for k in digests if k.startswith("rp") or k in ("permanent", "spurious")}, "changelog": changelog},
        "grid": {"name": g["name"], "url": g["url"], "sha256": digests["grid"]},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    heads = {"code": "Κωδικός Δήμου (ΕΛΣΤΑΤ)", "name": "Δήμος", "area_ha": "Έκταση (ha)", "residents_grid": "Κάτοικοι (πλέγμα απογραφής)", "older_grid": "65 ετών και άνω (πλέγμα)"}
    for rp in rps:
        heads.update({f"ha_{rp}": f"Πλημμυρίσιμη έκταση, περίοδος {rp} ετών (ha)", f"share_{rp}": f"Ποσοστό του Δήμου, {rp} ετών (%)", f"res_{rp}": f"Κάτοικοι, {rp} ετών", f"older_{rp}": f"65 ετών και άνω, {rp} ετών", f"deep_res_{rp}": f"Κάτοικοι σε βάθος {deep_m:g} m και άνω, {rp} ετών"})
    with pd.ExcelWriter(out_dir / "floods.xlsx") as xw:
        dm.rename(columns=heads).to_excel(xw, sheet_name="Δήμοι", index=False)
        pd.DataFrame([{"Περίοδος επαναφοράς (έτη)": rp, "Πλημμυρίσιμη έκταση (ha)": tot[rp]["flooded_ha"], "Κάτοικοι": tot[rp]["residents"], "65 ετών και άνω": tot[rp]["older"], f"Κάτοικοι σε βάθος {deep_m:g} m και άνω": tot[rp]["residents_deep"]} for rp in rps]).to_excel(xw, sheet_name="Ελλάδα", index=False)
        mono.to_excel(xw, sheet_name="Έλεγχος", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
