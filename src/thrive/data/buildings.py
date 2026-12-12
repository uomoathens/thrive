import json
import math
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_national import admin_table, load_config, polygons
from thrive.data.download import fetch_to_file, sha256
from thrive.data.fires import fire_area, municipalities
from thrive.data.floods import flood_masks, read_on, window_grid
from thrive.data.phase_c import fire_polygons

KINDS = ["res", "nres"]
ALL_KINDS = ["res", "nres", "tot"]
MEASURES = ["all", "wet", "rare", "deep", "burnt"]


def census_table(path: Path, cfg: dict) -> pd.DataFrame:
    d = pd.read_excel(path, header=None, dtype=str).iloc[int(cfg["first_row"]):]
    level = pd.to_numeric(d.iloc[:, 0], errors="coerce")
    m = d[level == 5]
    if m.empty:
        raise ValueError("no municipalities (level 5) in the ELSTAT buildings table")
    code = m.iloc[:, 1].fillna("").str.strip().str[-4:]
    total = pd.to_numeric(m.iloc[:, int(cfg["total_column"])], errors="raise")
    resid = sum(pd.to_numeric(m.iloc[:, int(c)], errors="raise") for c in cfg["residential_columns"])
    out = pd.DataFrame({"code": code.to_numpy(), "census_name": m.iloc[:, 2].str.strip().to_numpy(), "buildings": total.to_numpy(), "buildings_res": resid.to_numpy()})
    out["buildings_nres"] = out["buildings"] - out["buildings_res"]
    country = pd.to_numeric(d[level == 0].iloc[:, int(cfg["total_column"])], errors="raise")
    if len(country) != 1 or int(country.iloc[0]) != int(out["buildings"].sum()):
        raise ValueError("the municipalities of the ELSTAT buildings table do not add up to the country total")
    if out["code"].duplicated().any():
        raise ValueError("a municipality appears twice in the ELSTAT buildings table")
    return out.set_index("code")


def census_check(per: pd.DataFrame, census: pd.DataFrame, min_rho: float) -> tuple[pd.DataFrame, dict]:
    from scipy.stats import spearmanr

    j = per.set_index("code")[["name", "res_all", "nres_all"]].join(census, how="inner")
    j["tot_all"] = j["res_all"] + j["nres_all"]
    rho = {}
    for kind, col in (("tot", "buildings"), ("res", "buildings_res"), ("nres", "buildings_nres")):
        r = spearmanr(j[f"{kind}_all"], j[col]).statistic
        rho[kind] = {"rho": float(r), "passed": bool(np.isfinite(r) and r >= min_rho)}
    return j, rho


def flood_bits(paths: dict, main: int, rare: int, munis, deep_m: float):
    bounds = munis.to_crs(4326).total_bounds
    rcrs, rtr, h, w = window_grid(paths[f"rp{main}"], bounds)
    shape = (h, w)
    permanent = read_on(paths["permanent"], rcrs, rtr, shape)
    spurious = read_on(paths["spurious"], rcrs, rtr, shape)
    wet, deep = flood_masks(read_on(paths[f"rp{main}"], rcrs, rtr, shape), permanent, spurious, deep_m)
    wet_rare, _ = flood_masks(read_on(paths[f"rp{rare}"], rcrs, rtr, shape), permanent, spurious, deep_m)
    code = wet.astype(np.uint8) | (deep.astype(np.uint8) << 1) | (wet_rare.astype(np.uint8) << 2)
    return code, rtr, rcrs


def tif_in(path: Path, work: Path) -> Path:
    path = Path(path)
    if not zipfile.is_zipfile(path):
        return path
    with zipfile.ZipFile(path) as z:
        members = [m for m in z.namelist() if m.lower().endswith((".tif", ".tiff"))]
        if len(members) != 1:
            raise ValueError(f"{path.name} holds {len(members)} GeoTIFF files, expected 1: {members[:5]}")
        target = work / Path(members[0]).name
        with z.open(members[0]) as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(1 << 22)
                if not chunk:
                    break
                dst.write(chunk)
    return target


def read_ghs(total_path: Path, nres_path: Path, munis, cell_m: float, max_m2: float):
    import rasterio
    from rasterio.windows import Window, from_bounds

    with rasterio.open(total_path) as t, rasterio.open(nres_path) as n:
        if t.crs != n.crs or tuple(t.transform)[:6] != tuple(n.transform)[:6] or t.shape != n.shape:
            raise ValueError("the total and non-residential built-up grids are not on the same grid")
        if any(abs(abs(r) - cell_m) > 1e-6 for r in t.res):
            raise ValueError(f"the built-up grid has cells of {t.res}, expected {cell_m} m")
        crs = t.crs
        mg = munis.to_crs(crs)
        b = mg.total_bounds
        win = from_bounds(b[0] - cell_m, b[1] - cell_m, b[2] + cell_m, b[3] + cell_m, transform=t.transform).round_offsets(op="floor").round_lengths(op="ceil")
        win = win.intersection(Window(0, 0, t.width, t.height))
        tr = t.window_transform(win)
        out = []
        for ds in (t, n):
            a = ds.read(1, window=win, masked=True).astype("float32")
            out.append(np.asarray(a.filled(0.0), dtype="float32"))
    total, nres = out
    if (total < 0).any() or (nres < 0).any():
        raise ValueError("the built-up grid holds negative surfaces")
    if total.max() > max_m2 + 0.5 or nres.max() > max_m2 + 0.5:
        raise ValueError(f"a cell holds more than {max_m2:g} m2 of built-up surface: total {total.max():g}, non-residential {nres.max():g}")
    return total, nres, tr, crs, mg


def process(total: np.ndarray, nres: np.ndarray, tr, crs, mg, fires, flood, sub: int, strip_cells: int) -> dict:
    from affine import Affine
    from rasterio.enums import Resampling
    from rasterio.features import rasterize
    from rasterio.warp import reproject
    from shapely.geometry import box

    nm = len(mg)
    st = {f"{k}_{m}": np.zeros(nm) for k in KINDS for m in MEASURES}
    for k in ("land_px", "wet_px", "rare_px", "burnt_px"):
        st[k] = np.zeros(nm)
    st["assigned_m2"], st["outside_m2"] = 0.0, 0.0
    fcode, ftr, fcrs = flood
    res = abs(tr.a)
    h, w = total.shape
    left, top = tr.c, tr.f
    s2 = float(sub * sub)
    nres_eff = np.minimum(nres, total)
    resid = total - nres_eff
    for r in range(0, h, strip_cells):
        n = min(strip_cells, h - r)
        sy1 = top - r * res
        sy0 = sy1 - n * res
        strip = box(left, sy0, left + w * res, sy1)
        idx = mg.sindex.query(strip, predicate="intersects")
        if len(idx) == 0:
            continue
        g = mg.iloc[idx][["mid", "geometry"]].copy()
        g["geometry"] = g.geometry.intersection(strip)
        g = polygons(g)
        if g.empty:
            continue
        gx0, _, gx1, _ = g.total_bounds
        c0 = max(0, int(math.floor((gx0 - left) / res)))
        c1 = min(w, int(math.ceil((gx1 - left) / res)))
        if c1 <= c0:
            continue
        m = c1 - c0
        stt = Affine(res / sub, 0.0, left + c0 * res, 0.0, -res / sub, sy1)
        shape = (n * sub, m * sub)
        lab = rasterize(zip(g.geometry, g["mid"].astype(int).tolist()), out_shape=shape, transform=stt, fill=-1, dtype="int32")
        inside = lab >= 0
        if not inside.any():
            continue
        fl = np.zeros(shape, dtype=np.uint8)
        reproject(source=fcode, destination=fl, src_transform=ftr, src_crs=fcrs, dst_transform=stt, dst_crs=crs, resampling=Resampling.nearest)
        bu = np.zeros(shape, dtype=np.uint8)
        if fires is not None and len(fires):
            fidx = fires.sindex.query(strip, predicate="intersects")
            if len(fidx):
                fg = fires.iloc[fidx].copy()
                fg["geometry"] = fg.geometry.intersection(strip)
                fg = polygons(fg)
                if len(fg):
                    bu = rasterize(((x, 1) for x in fg.geometry), out_shape=shape, transform=stt, fill=0, dtype="uint8")
        tw = total[r : r + n, c0:c1]
        cnt = inside.reshape(n, sub, m, sub).sum(axis=(1, 3))
        touched = cnt > 0
        st["assigned_m2"] += float((tw * cnt / s2)[touched].sum())
        st["outside_m2"] += float((tw * (s2 - cnt) / s2)[touched].sum())
        li = lab[inside]
        masks = {"all": None, "wet": (fl & 1)[inside] > 0, "rare": (fl & 4)[inside] > 0, "deep": (fl & 2)[inside] > 0, "burnt": bu[inside] == 1}
        st["land_px"] += np.bincount(li, minlength=nm)
        st["wet_px"] += np.bincount(li, weights=masks["wet"], minlength=nm)
        st["rare_px"] += np.bincount(li, weights=masks["rare"], minlength=nm)
        st["burnt_px"] += np.bincount(li, weights=masks["burnt"], minlength=nm)
        for kind, grid in (("res", resid), ("nres", nres_eff)):
            cw = grid[r : r + n, c0:c1] / s2
            if not cw.any():
                continue
            wsub = np.repeat(np.repeat(cw, sub, axis=0), sub, axis=1)[inside]
            for meas, mk in masks.items():
                st[f"{kind}_{meas}"] += np.bincount(li, weights=wsub if mk is None else wsub * mk, minlength=nm)
    return st


def table(df: pd.DataFrame, by: str) -> pd.DataFrame:
    cols = [f"{k}_{m}" for k in KINDS for m in MEASURES]
    out = df.groupby(by)[cols].sum()
    for m in MEASURES:
        out[f"tot_{m}"] = out[f"res_{m}"] + out[f"nres_{m}"]
    for m in MEASURES[1:]:
        out[f"share_{m}"] = np.where(out["tot_all"] > 0, 100.0 * out[f"tot_{m}"] / out["tot_all"].where(out["tot_all"] > 0, 1.0), 0.0)
    return out


def heads(main: int, rare: int, deep_m: float, first_fire: int) -> dict:
    label = {"res": "Κατοικίες", "nres": "Άλλες χρήσεις", "tot": "Σύνολο"}
    where = {"all": "δομημένη επιφάνεια (m²)", "wet": f"σε ζώνη πλημμύρας 1:{main} (m²)", "rare": f"σε ζώνη πλημμύρας 1:{rare} (m²)", "deep": f"σε βάθος {deep_m:g} m και άνω, 1:{main} (m²)", "burnt": f"σε καμένες εκτάσεις από το {first_fire} (m²)"}
    h = {f"{k}_{m}": f"{label[k]}, {where[m]}" for k in ALL_KINDS for m in MEASURES}
    h["share_wet"] = f"Ποσοστό σε ζώνη πλημμύρας 1:{main} (%)"
    h["share_rare"] = f"Ποσοστό σε ζώνη πλημμύρας 1:{rare} (%)"
    h["share_deep"] = f"Ποσοστό σε βάθος {deep_m:g} m και άνω (%)"
    h["share_burnt"] = f"Ποσοστό σε καμένες εκτάσεις από το {first_fire} (%)"
    return h


def ordered(kinds: list[str]) -> list[str]:
    return [f"{k}_{m}" for k in kinds for m in MEASURES] + ["share_wet", "share_rare", "share_deep", "share_burnt"]


def report(s: dict, regions: pd.DataFrame) -> str:
    def fmt(v):
        if isinstance(v, (bool, np.bool_)):
            return "yes" if v else "no"
        if isinstance(v, (int, np.integer)) or (isinstance(v, float) and abs(v) >= 100):
            return f"{v:,.0f}"
        if isinstance(v, float):
            return f"{v:.3f}"
        return str(v)

    cols = list(regions.columns)
    lines = [
        "# Built-up surface in the flood and fire zones of Greece",
        "",
        "Generated automatically by `thrive buildings`. `sources.json` records every file that was read, with its SHA-256.",
        "",
        f"This is a count of exposure, not of damage. The built-up surface of {s['epoch']} (JRC GHS-BUILT-S R2023A, 100 m cells, square metres of built-up surface, not floor area) is spread evenly over each cell and split into {s['sub']}x{s['sub']} parts of {s['cell_m'] / s['sub']:g} m. Each part is placed in one of the {s['municipalities']} ELSTAT municipalities and checked against the JRC {s['main_rp']}-year and {s['rare_rp']}-year river flood zones, depth of at least {s['deep_m']:g} m in the {s['main_rp']}-year zone, and the EFFIS burnt areas since {s['first_fire_year']}.",
        "",
        "Non-residential means the built-up surface of cells whose use is mainly non-residential, as JRC classifies them; residential is the rest of the built-up surface.",
        "",
        "## By region",
        "",
        "| " + " | ".join(cols) + " |",
        "|" + "---|" * len(cols),
    ]
    for _, r in regions.iterrows():
        lines.append("| " + " | ".join(fmt(r[c]) for c in cols) + " |")
    lines += ["", "## Checks", ""]
    for c in s["checks"]:
        if "Spearman" in c["check"]:
            lines.append(f"- {c['check']}: {c['thrive']:.3f}, at least {c['reference']:.2f} needed: {'passed' if c['passed'] else 'not passed'}")
        else:
            lines.append(f"- {c['check']}: {fmt(c['thrive'])} against {fmt(c['reference'])} ({c['difference_rel']:.3%} apart, limit {c['tolerance']:.1%}): {'passed' if c['passed'] else 'FAILED'}")
    lines += ["", "The split between residential and other uses is stated only when both ranks agree with the census; otherwise only the total is stated." + (" Both agree, so the split is stated." if s["split_stated"] else " They do not both agree, so only the total is stated.")]
    lines += [
        "",
        "## Limits",
        "",
        "- Exposure is not damage. How much a flood or a fire costs depends on the building, its height and its use.",
        "- Built-up surface is the footprint seen from above, not floor area.",
        "- The split between residential and other uses is made for whole 100 m cells.",
        "- The built-up surface of a cell is spread evenly over the cell.",
    ]
    return "\n".join(lines) + "\n"


def run(config_path: Path, out_dir: Path, ghs_paths: dict | None = None, flood_paths: dict | None = None, effis_path: Path | None = None, munis_path: Path | None = None, admin_path: Path | None = None, census_path: Path | None = None) -> dict:
    import geopandas as gpd

    cfg = load_config(config_path)
    gh, ad, mc, fc, ef, an, val, cs = cfg["ghs"], cfg["admin"], cfg["municipalities"], cfg["flood"], cfg["effis"], cfg["analysis"], cfg.get("validation", {}), cfg["census"]
    crs = int(an["crs"])
    main, rare = int(fc["main_return_period"]), int(fc["rare_return_period"])
    if rare <= main:
        raise ValueError("the rare flood must have a longer return period than the main one")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-buildings-"))
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    items = [("total", "JRC GHS-BUILT-S, total built-up surface", gh["total_url"]), ("nres", "JRC GHS-BUILT-S, non-residential built-up surface", gh["nres_url"])]
    items += [(f"rp{rp}", f"JRC river flood hazard, {rp}-year return period", fc["base_url"] + fc["depth_file"].format(rp=rp)) for rp in (main, rare)]
    items += [("permanent", "JRC permanent water bodies", fc["base_url"] + fc["permanent_file"]), ("spurious", "JRC spurious depth areas", fc["base_url"] + fc["spurious_file"])]
    items += [("effis", ef["name"], ef["url"]), ("munis", mc["name"], mc["url"]), ("admin", ad["name"], ad["url"]), ("census", cs["name"], cs["url"])]
    given = {**(ghs_paths or {}), **(flood_paths or {}), "effis": effis_path, "munis": munis_path, "admin": admin_path, "census": census_path}
    for key, label, url in items:
        if given.get(key) is not None:
            paths[key] = Path(given[key])
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given[key]), "ok": True, "error": None})
        else:
            p = work / f"{key}-{Path(url.split('?')[0]).name}"
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    if mc.get("sha256") and digests["munis"] != mc["sha256"]:
        raise ValueError(f"the municipalities file has SHA-256 {digests['munis']}, expected {mc['sha256']}")
    if ad.get("sha256") and digests["admin"] != ad["sha256"]:
        raise ValueError(f"the ELSTAT population file has SHA-256 {digests['admin']}, expected {ad['sha256']}")
    if cs.get("sha256") and digests["census"] != cs["sha256"]:
        raise ValueError(f"the ELSTAT buildings table has SHA-256 {digests['census']}, expected {cs['sha256']}")

    munis = municipalities(paths["munis"], mc, crs).reset_index(drop=True)
    if len(munis) != int(mc["expected"]):
        raise ValueError(f"{len(munis)} municipalities found, expected {mc['expected']}")
    munis["mid"] = np.arange(len(munis))
    admin = admin_table(paths["admin"]).set_index("code")
    if set(admin.index) != set(munis["code"]):
        raise ValueError(f"the ELSTAT population file and the boundaries list different municipalities: {sorted(set(admin.index) ^ set(munis['code']))[:5]}")
    munis = munis.join(admin, on="code")
    census = census_table(paths["census"], cs)
    if set(census.index) != set(munis["code"]):
        raise ValueError(f"the ELSTAT buildings table and the boundaries list different municipalities: {sorted(set(census.index) ^ set(munis['code']))[:5]}")

    total_tif, nres_tif = tif_in(paths["total"], work), tif_in(paths["nres"], work)
    cell_m, sub = float(gh["cell_m"]), int(gh["sub"])
    total, nres, gtr, gcrs, mg = read_ghs(total_tif, nres_tif, munis, cell_m, float(gh["max_m2_per_cell"]))
    built = total > 0
    over = float(((nres > total + 0.5) & built).sum() / max(int(built.sum()), 1))
    flood = flood_bits(paths, main, rare, munis, float(fc["deep_m"]))

    zp = paths["effis"]
    if zipfile.is_zipfile(zp):
        unpacked = work / "effis"
        with zipfile.ZipFile(zp) as zf:
            zf.extractall(unpacked)
        layers = sorted(p for p in unpacked.rglob("*") if p.suffix.lower() in (".shp", ".gpkg"))
        if not layers:
            raise ValueError("the EFFIS archive holds no vector layer")
        layer_path = layers[0]
    else:
        layer_path = zp
    fires, fire_info = fire_polygons(layer_path, ef, munis, crs)
    first_fire = int(ef["first_year"])
    fires = fires[fires["fire_year"].notna() & (fires["fire_year"] >= first_fire)].copy()
    unparsed = fire_info["unparsed_dates"] / max(fire_info["features_in_box"], 1)
    if unparsed > float(ef["max_unparsed_share"]):
        raise ValueError(f"{fire_info['unparsed_dates']} of {fire_info['features_in_box']} fire dates could not be read")
    _, union_ha = fire_area(munis, fires)
    burnt_vector_ha = float(union_ha.sum()) if len(union_ha) else 0.0
    fu = polygons(gpd.GeoDataFrame({"v": [1]}, geometry=[fires.geometry.union_all()], crs=crs)).to_crs(gcrs) if len(fires) else None

    st = process(total, nres, gtr, gcrs, mg, fu, flood, sub, int(gh["strip_cells"]))
    px_ha = (cell_m / sub) ** 2 / 1e4
    result_checks = []

    def gate(name, value, ref, tol, rel=True):
        diff = abs(value - ref) / ref if rel and ref else abs(value - ref)
        result_checks.append({"check": name, "thrive": value, "reference": ref, "difference_rel": diff, "tolerance": tol, "passed": bool(diff <= tol)})

    gate("Land of the municipalities on the built-up grid against the ELSTAT boundaries (ha)", float(st["land_px"].sum() * px_ha), float(munis["area_ha"].sum()), float(val.get("area_tolerance", 0.005)))
    if val.get("flood_ha_main"):
        gate(f"Land in the JRC {main}-year flood zone against the THRIVE flood study (ha)", float(st["wet_px"].sum() * px_ha), float(val["flood_ha_main"]), float(val.get("flood_tolerance", 0.01)))
    if val.get("flood_ha_rare"):
        gate(f"Land in the JRC {rare}-year flood zone against the THRIVE flood study (ha)", float(st["rare_px"].sum() * px_ha), float(val["flood_ha_rare"]), float(val.get("flood_tolerance", 0.01)))
    if burnt_vector_ha > 0:
        gate(f"Land burnt since {first_fire} against the EFFIS polygons (ha)", float(st["burnt_px"].sum() * px_ha), burnt_vector_ha, float(val.get("burnt_tolerance", 0.01)))
    touched = st["assigned_m2"] + st["outside_m2"]
    share_out = st["outside_m2"] / touched if touched else 0.0
    cap = float(val.get("outside_share_max", 0.03))
    result_checks.append({"check": "Built-up surface of border and coastal cells that falls outside the ELSTAT boundaries (share)", "thrive": share_out, "reference": cap, "difference_rel": share_out, "tolerance": cap, "passed": bool(share_out <= cap)})
    cap2 = float(gh.get("max_nres_over_total_share", 0.001))
    result_checks.append({"check": "Built cells where the non-residential surface exceeds the total (share)", "thrive": over, "reference": cap2, "difference_rel": over, "tolerance": cap2, "passed": bool(over <= cap2)})
    nested = all((st[f"{k}_wet"] <= st[f"{k}_rare"] + 1e-6).all() and (st[f"{k}_deep"] <= st[f"{k}_wet"] + 1e-6).all() for k in KINDS)
    result_checks.append({"check": f"In every municipality the {main}-year zone lies inside the {rare}-year zone and deep water inside the {main}-year zone", "thrive": float(nested), "reference": 1.0, "difference_rel": 0.0 if nested else 1.0, "tolerance": 0.0, "passed": bool(nested)})
    per = munis[["mid", "code", "name", "unit_code", "unit", "region_code", "region"]].copy()
    for k in KINDS:
        for m in MEASURES:
            per[f"{k}_{m}"] = st[f"{k}_{m}"][per["mid"].to_numpy()]
    min_rho = float(cs["min_spearman"])
    cj, rho = census_check(per, census, min_rho)
    names_k = {"tot": "all built-up surface against all buildings", "res": "residential built-up surface against residential buildings", "nres": "built-up surface of other uses against buildings of other uses"}
    for k in ALL_KINDS:
        result_checks.append({"check": f"Rank agreement over the municipalities with the ELSTAT Buildings Census 2021, {names_k[k]} (Spearman)", "thrive": rho[k]["rho"], "reference": min_rho, "difference_rel": max(0.0, min_rho - rho[k]["rho"]), "tolerance": 0.0, "passed": rho[k]["passed"], "gate": k == "tot"})
    split = rho["res"]["passed"] and rho["nres"]["passed"]
    (out_dir / "checks.json").write_text(json.dumps(result_checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    failed = [c for c in result_checks if not c["passed"] and c.get("gate", True)]
    if failed:
        raise ValueError("checks failed: " + "; ".join(f"{c['check']}: {c['thrive']:,.4f} against {c['reference']:,.4f}" for c in failed))

    kinds = ALL_KINDS if split else ["tot"]
    cols = ordered(kinds)
    dm = per.set_index("code")[["name", "unit", "region"]].join(table(per, "code")).sort_values("tot_all", ascending=False).reset_index()
    du = per.drop_duplicates("unit_code").set_index("unit_code")[["unit", "region"]].join(table(per, "unit_code")).sort_values("tot_all", ascending=False).reset_index()
    dr = per.drop_duplicates("region_code").set_index("region_code")[["region"]].join(table(per, "region_code")).sort_values("tot_all", ascending=False).reset_index()
    nat = table(per.assign(country="EL"), "country").iloc[0]
    deep_m = float(fc["deep_m"])
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "epoch": int(gh["epoch"]),
        "cell_m": cell_m,
        "sub": sub,
        "municipalities": int(len(munis)),
        "main_rp": main,
        "rare_rp": rare,
        "deep_m": deep_m,
        "first_fire_year": first_fire,
        "totals": {f"{k}_{m}": float(nat[f"{k}_{m}"]) for k in ALL_KINDS for m in MEASURES},
        "split_stated": split,
        "census_spearman": {k: rho[k]["rho"] for k in ALL_KINDS},
        "census_min_spearman": min_rho,
        "built_crs": str(gcrs),
        "checks": result_checks,
        "fire_layer": fire_info,
        "method": "The built-up surface of each 100 m cell of GHS-BUILT-S is spread evenly over the cell and split into parts of 10 m. A part counts in a municipality, a flood zone, deep water or a burnt area when its centre lies in it. Flood zones are the JRC river flood maps without permanent water; deep water excludes the JRC spurious-depth areas. A place burnt twice counts once.",
    }
    teaser = {
        "rp": [main, rare],
        "deep": deep_m,
        "fire": first_fire,
        "epoch": int(gh["epoch"]),
        "kinds": kinds,
        "total": [round(float(nat[f"{k}_{m}"])) for k in kinds for m in MEASURES],
        "m": {r["code"]: [round(float(r[f"{k}_{m}"])) for k in kinds for m in MEASURES] for r in dm.to_dict("records")},
    }
    sources = {
        "ghs": {"name": gh["name"], "url": gh["total_url"], "nres_url": gh["nres_url"], "doi": gh.get("doi"), "licence": gh.get("licence"), "sha256": {"total": digests["total"], "nres": digests["nres"]}},
        "flood": {"name": fc["name"], "url": fc["base_url"], "doi": fc.get("doi"), "licence": fc.get("licence"), "sha256": {k: digests[k] for k in (f"rp{main}", f"rp{rare}", "permanent", "spurious")}},
        "effis": {"name": ef["name"], "url": ef["url"], "licence": ef.get("licence"), "sha256": digests["effis"]},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "admin": {"name": ad["name"], "url": ad["url"], "sha256": digests["admin"]},
        "census": {"name": cs["name"], "url": cs["url"], "origin": cs.get("origin"), "sha256": digests["census"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    reg_md = dr[["region"] + [f"{k}_all" for k in kinds] + ["share_wet", "share_rare", "share_deep", "share_burnt"]].rename(columns={"region": "Region", "res_all": "Residential (m2)", "nres_all": "Other uses (m2)", "tot_all": "All built-up surface (m2)", "share_wet": f"{main}-year zone (%)", "share_rare": f"{rare}-year zone (%)", "share_deep": "Deep water (%)", "share_burnt": "Burnt (%)"})
    (out_dir / "report.md").write_text(report(summary, reg_md), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    hd = heads(main, rare, deep_m, first_fire)
    base = {"code": "Κωδικός Δήμου (ΕΛΣΤΑΤ)", "name": "Δήμος", "unit": "Περιφερειακή Ενότητα", "region": "Περιφέρεια", "unit_code": "Κωδικός Περιφερειακής Ενότητας (ΕΛΣΤΑΤ)", "region_code": "Κωδικός Περιφέρειας (ΕΛΣΤΑΤ)"}
    notes = pd.DataFrame({"Σημείωση": [
        "Μέτρηση έκθεσης, όχι εκτίμηση ζημιάς.",
        f"Δομημένη επιφάνεια: JRC GHS-BUILT-S R2023A, έτος {int(gh['epoch'])}, κελιά 100 m. Είναι η επιφάνεια των κτιρίων όπως φαίνεται από ψηλά, όχι η επιφάνεια ορόφων.",
        "Άλλες χρήσεις: η δομημένη επιφάνεια των κελιών με κυρίως μη οικιστική χρήση, όπως τα κατατάσσει το JRC· κατοικίες: η υπόλοιπη δομημένη επιφάνεια.",
        f"Η επιφάνεια κάθε κελιού μοιράζεται ομοιόμορφα σε {sub * sub} τμήματα των {cell_m / sub:g} m.",
        f"Πλημμύρα: ζώνες {main} και {rare} ετών του JRC (EFAS, έκδοση 3), χωρίς τα μόνιμα νερά· η ζώνη {main} ετών περιέχεται στη ζώνη {rare} ετών. Βάθος {deep_m:g} m και άνω στη ζώνη {main} ετών, εκτός των περιοχών που το JRC σημειώνει ως αναξιόπιστες.",
        f"Πυρκαγιές: καμένες εκτάσεις EFFIS από το {first_fire}· έκταση που κάηκε δύο φορές μετρά μία φορά.",
        "Όρια Δήμων: ΕΛΣΤΑΤ, Απογραφή 2021· Περιφερειακές Ενότητες και Περιφέρειες: ΕΛΣΤΑΤ, Μόνιμος πληθυσμός 2021.",
    ]})
    with pd.ExcelWriter(out_dir / "buildings.xlsx") as xw:
        dm.rename(columns={**base, **hd})[[base[c] for c in ("code", "name", "unit", "region")] + [hd[c] for c in cols]].to_excel(xw, sheet_name="Δήμοι", index=False)
        du.rename(columns={**base, **hd})[[base[c] for c in ("unit_code", "unit", "region")] + [hd[c] for c in cols]].to_excel(xw, sheet_name="Περιφερειακές Ενότητες", index=False)
        dr.rename(columns={**base, **hd})[[base[c] for c in ("region_code", "region")] + [hd[c] for c in cols]].to_excel(xw, sheet_name="Περιφέρειες", index=False)
        cen = cj.reset_index().rename(columns={"code": base["code"], "name": base["name"], "census_name": "Δήμος (Απογραφή Κτιρίων)", "buildings": "Κτίρια (ΕΛΣΤΑΤ 2021)", "buildings_res": "Κτίρια κατοικίας (ΕΛΣΤΑΤ 2021)", "buildings_nres": "Κτίρια άλλων χρήσεων (ΕΛΣΤΑΤ 2021)", "res_all": hd["res_all"], "nres_all": hd["nres_all"], "tot_all": hd["tot_all"]})
        cen.to_excel(xw, sheet_name="Απογραφή Κτιρίων", index=False)
        if not split:
            un = dm[["code", "name"] + [f"{k}_{m}" for k in KINDS for m in MEASURES]].rename(columns={**base, **hd})
            un.to_excel(xw, sheet_name="Χωρίς επαλήθευση", index=False)
        pd.DataFrame(result_checks).drop(columns=["gate"], errors="ignore").rename(columns={"check": "Έλεγχος", "thrive": "THRIVE", "reference": "Αναφορά", "difference_rel": "Σχετική διαφορά", "tolerance": "Όριο", "passed": "Πέρασε"}).to_excel(xw, sheet_name="Έλεγχοι", index=False)
        notes.to_excel(xw, sheet_name="Σημειώσεις", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
