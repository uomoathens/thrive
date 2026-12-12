import json
import math
import tempfile
import tomllib
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_heat import pick_year_file
from thrive.data.crops_probe import GDAL_ENV, crawl
from thrive.data.download import Fetcher, fetch, fetch_to_file, sha256
from thrive.data.fires import fire_area, municipalities
from thrive.data.floods import flood_masks, read_on, window_grid
from thrive.data.heat import cell_pixels, hot_days, read_summer
from thrive.data.phase_c import fire_polygons, region_polygons

MEASURES = ["ha", "wet", "deep", "burnt", "hot"]


def gr_num(v: float, digits: int = 0) -> str:
    return f"{v:,.{digits}f}".replace(",", "#").replace(".", ",").replace("#", ".")


def load_config(path: Path) -> dict:
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


def admin_table(path: Path) -> pd.DataFrame:
    x = pd.read_excel(path, dtype=str, header=0)
    x = x.iloc[:, :7]
    x.columns = ["row", "level", "nuts1", "nuts2", "code", "name", "population"]
    x["level"] = pd.to_numeric(x["level"], errors="coerce")
    for c in ("code", "nuts2", "name"):
        x[c] = x[c].fillna("").str.strip()
    regions = x[x["level"] == 3].set_index("nuts2")["name"].to_dict()
    units = x[x["level"] == 4].set_index("code")["name"].to_dict()
    d = x[x["level"] == 5]
    if d.empty:
        raise ValueError("no municipalities (level 5) in the ELSTAT file")
    out = pd.DataFrame({
        "code": d["code"].to_numpy(),
        "unit_code": d["code"].str[:2].to_numpy(),
        "unit": d["code"].str[:2].map(units).to_numpy(),
        "region_code": d["nuts2"].to_numpy(),
        "region": d["nuts2"].map(regions).to_numpy(),
    })
    if out[["unit", "region"]].isna().any().any():
        raise ValueError("some municipalities of the ELSTAT file have no regional unit or region")
    return out


def group_lookup(groups: list[dict]) -> np.ndarray:
    lut = np.full(65536, -1, dtype=np.int8)
    for i, g in enumerate(groups):
        for c in g["classes"]:
            if lut[int(c)] != -1:
                raise ValueError(f"crop class {c} is in more than one group")
            lut[int(c)] = i
    return lut


def nuts2_of(munis, nuts2) -> pd.Series:
    import geopandas as gpd

    pairs = gpd.overlay(munis[["code", "geometry"]], nuts2[["region_id", "geometry"]], how="intersection", keep_geom_type=True)
    pairs["m2"] = pairs.geometry.area
    best = pairs.sort_values("m2", ascending=False).drop_duplicates("code").set_index("code")["region_id"]
    missing = sorted(set(munis["code"]) - set(best.index))
    if missing:
        raise ValueError(f"{len(missing)} municipalities lie in no NUTS 2 region: {missing[:5]}")
    return best.reindex(munis["code"])


def eurostat_url(cfg: dict, geos: list[str], codes: list[str]) -> str:
    params = [("format", "JSON"), ("lang", "EN"), ("strucpro", cfg["strucpro"]), ("time", str(cfg["year"]))]
    params += [("geo", g) for g in geos] + [("crops", c) for c in codes]
    return cfg["api"] + "?" + urllib.parse.urlencode(params)


def eurostat_rows(payload: dict) -> pd.DataFrame:
    ids, sizes = payload["id"], payload["size"]
    cats = []
    for dim in ids:
        index = payload["dimension"][dim]["category"]["index"]
        cats.append(sorted(index, key=index.get) if isinstance(index, dict) else list(index))
    strides = np.cumprod([1] + sizes[::-1][:-1])[::-1]
    values = payload.get("value", {})
    items = values.items() if isinstance(values, dict) else ((i, v) for i, v in enumerate(values) if v is not None)
    rows = []
    for key, value in items:
        if value is None:
            continue
        pos = int(key)
        row = {dim: cs[(pos // int(s)) % n] for dim, s, n, cs in zip(ids, strides, sizes, cats)}
        rows.append({"geo": row.get("geo"), "crops": row.get("crops"), "time": str(row.get("time")), "thousand_ha": float(value)})
    return pd.DataFrame(rows, columns=["geo", "crops", "time", "thousand_ha"])


def eurostat_check(map_ha: pd.DataFrame, stat: pd.DataFrame, groups: list[dict], geos: list[str], year: int, tol: float) -> pd.DataFrame:
    s = stat[stat["time"] == str(year)].set_index(["geo", "crops"])["thousand_ha"]
    rows = []
    for g in groups:
        for geo in geos:
            plus = [s.get((geo, c)) for c in g["eurostat_plus"]]
            minus = [s.get((geo, c)) for c in g.get("eurostat_minus", [])]
            if any(v is None or not np.isfinite(v) for v in plus + minus):
                ref = None
            else:
                ref = (sum(plus) - sum(minus)) * 1000.0
            m = float(map_ha.get((geo, g["key"]), 0.0))
            ratio = m / ref if ref else None
            rows.append({"geo": geo, "group": g["key"], "name": g["name"], "map_ha": m, "eurostat_ha": ref, "ratio": ratio, "within": bool(ratio is not None and abs(ratio - 1) <= tol)})
    return pd.DataFrame(rows)


def tile_header(path: str) -> dict:
    import rasterio

    src = "/vsicurl/" + path if str(path).startswith("http") else str(path)
    with rasterio.Env(**GDAL_ENV), rasterio.open(src) as ds:
        return {"path": str(path), "epsg": ds.crs.to_epsg() if ds.crs else None, "bounds": tuple(ds.bounds), "res": tuple(abs(r) for r in ds.res), "width": ds.width, "height": ds.height}


def select_tiles(heads: list[dict], munis, pixel_m: float, min_coverage: float) -> tuple[list[dict], float]:
    from shapely.geometry import box
    from shapely.ops import unary_union

    for h in heads:
        if h["epsg"] != 3035:
            raise ValueError(f"{h['path']} is not in EPSG:3035")
        if any(abs(r - pixel_m) > 1e-9 for r in h["res"]):
            raise ValueError(f"{h['path']} has pixels of {h['res']} m, expected {pixel_m}")
        left, _, _, top = h["bounds"]
        if abs(left / pixel_m - round(left / pixel_m)) > 1e-6 or abs(top / pixel_m - round(top / pixel_m)) > 1e-6:
            raise ValueError(f"{h['path']} is not aligned with the {pixel_m} m grid")
    land = unary_union(list(munis.geometry))
    hits = [h for h in heads if box(*h["bounds"]).intersects(land)]
    for i, a in enumerate(hits):
        for b in hits[i + 1:]:
            if box(*a["bounds"]).intersection(box(*b["bounds"])).area > 0:
                raise ValueError(f"tiles overlap: {a['path']} and {b['path']}")
    covered = land.intersection(unary_union([box(*h["bounds"]) for h in hits])).area / land.area if hits else 0.0
    if covered < min_coverage:
        raise ValueError(f"the crop map tiles cover {covered:.4%} of the municipalities, expected at least {min_coverage:.2%}")
    return hits, covered


def flood_codes(paths: dict, rp: int, munis, deep_m: float):
    bounds = munis.to_crs(4326).total_bounds
    rcrs, rtr, h, w = window_grid(paths[f"rp{rp}"], bounds)
    shape = (h, w)
    depth = read_on(paths[f"rp{rp}"], rcrs, rtr, shape)
    permanent = read_on(paths["permanent"], rcrs, rtr, shape)
    spurious = read_on(paths["spurious"], rcrs, rtr, shape)
    wet, deep = flood_masks(depth, permanent, spurious, deep_m)
    return (wet.astype(np.uint8) + deep.astype(np.uint8)), rtr, rcrs


def polygons(gdf):
    parts = gdf.explode(index_parts=False)
    parts = parts[parts.geometry.geom_type == "Polygon"]
    return parts[~parts.geometry.is_empty]


class Grid:
    def __init__(self, bounds, cell_m: float):
        self.cell = float(cell_m)
        self.x0 = math.floor(bounds[0] / cell_m) * cell_m
        self.y1 = math.ceil(bounds[3] / cell_m) * cell_m
        self.cols = int(math.ceil(bounds[2] / cell_m) * cell_m - self.x0) // int(cell_m)
        self.rows = int(self.y1 - math.floor(bounds[1] / cell_m) * cell_m) // int(cell_m)

    def index(self, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        c = np.floor((x - self.x0) / self.cell).astype(np.int64)
        r = np.floor((self.y1 - y) / self.cell).astype(np.int64)
        if (c < 0).any() or (c >= self.cols).any() or (r < 0).any() or (r >= self.rows).any():
            raise ValueError("a crop pixel lies outside the 1 km grid of the municipalities")
        return r * self.cols + c

    def centres(self, idx: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        r, c = np.divmod(idx, self.cols)
        return self.x0 + (c + 0.5) * self.cell, self.y1 - (r + 0.5) * self.cell


def process_tile(path, munis, fires, flood, lut: np.ndarray, n_groups: int, grid: Grid, strip_rows: int) -> tuple[list[pd.DataFrame], dict]:
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.features import rasterize
    from rasterio.warp import reproject
    from rasterio.windows import Window
    from shapely.geometry import box

    nm = len(munis)
    stats = {k: np.zeros(nm) for k in ("land_px", "wet_px", "deep_px", "burnt_px")}
    stats["outside_px"] = np.zeros(n_groups)
    stats["inside_px"] = np.zeros(n_groups)
    parts = []
    fcode, ftr, fcrs = flood
    src = "/vsicurl/" + path if str(path).startswith("http") else str(path)
    with rasterio.Env(**GDAL_ENV), rasterio.open(src) as ds:
        left, bottom, right, top = ds.bounds
        res = abs(ds.res[0])
        tile = box(left, bottom, right, top)
        cand = munis.iloc[munis.sindex.query(tile, predicate="intersects")]
        if cand.empty:
            return parts, stats
        b = cand.total_bounds
        r0 = max(0, int(math.floor((top - min(top, b[3])) / res)))
        r1 = min(ds.height, int(math.ceil((top - max(bottom, b[1])) / res)))
        for r in range(r0, r1, strip_rows):
            n = min(strip_rows, r1 - r)
            sy1 = top - r * res
            sy0 = sy1 - n * res
            strip = box(left, sy0, right, sy1)
            idx = cand.sindex.query(strip, predicate="intersects")
            if len(idx) == 0:
                continue
            sub = cand.iloc[idx][["mid", "geometry"]].copy()
            sub["geometry"] = sub.geometry.intersection(strip)
            sub = polygons(sub)
            if sub.empty:
                continue
            gx0, _, gx1, _ = sub.total_bounds
            c0 = max(0, int(math.floor((gx0 - left) / res)))
            c1 = min(ds.width, int(math.ceil((gx1 - left) / res)))
            if c1 <= c0:
                continue
            win = Window(c0, r, c1 - c0, n)
            tr = ds.window_transform(win)
            shape = (n, c1 - c0)
            lab = rasterize(zip(sub.geometry, sub["mid"].astype(int).tolist()), out_shape=shape, transform=tr, fill=-1, dtype="int32")
            inside = lab >= 0
            if not inside.any():
                continue
            arr = ds.read(1, window=win)
            fl = np.zeros(shape, dtype=np.uint8)
            reproject(source=fcode, destination=fl, src_transform=ftr, src_crs=fcrs, dst_transform=tr, dst_crs="EPSG:3035", resampling=Resampling.nearest)
            bu = np.zeros(shape, dtype=np.uint8)
            if fires is not None and len(fires):
                fidx = fires.sindex.query(strip, predicate="intersects")
                if len(fidx):
                    fg = fires.iloc[fidx].copy()
                    fg["geometry"] = fg.geometry.intersection(strip)
                    fg = polygons(fg)
                    if len(fg):
                        bu = rasterize(((g, 1) for g in fg.geometry), out_shape=shape, transform=tr, fill=0, dtype="uint8")
            li = lab[inside]
            stats["land_px"] += np.bincount(li, minlength=nm)
            stats["wet_px"] += np.bincount(li, weights=(fl[inside] >= 1), minlength=nm)
            stats["deep_px"] += np.bincount(li, weights=(fl[inside] == 2), minlength=nm)
            stats["burnt_px"] += np.bincount(li, weights=(bu[inside] == 1), minlength=nm)
            g = lut[arr.astype(np.int64)]
            sel = g >= 0
            if not sel.any():
                continue
            stats["outside_px"] += np.bincount(g[sel & ~inside], minlength=n_groups)
            s2 = sel & inside
            stats["inside_px"] += np.bincount(g[s2], minlength=n_groups)
            rr, cc = np.nonzero(s2)
            if len(rr) == 0:
                continue
            x = tr.c + (cc + 0.5) * tr.a
            y = tr.f + (rr + 0.5) * tr.e
            cell = grid.index(x, y)
            key = (cell * nm + lab[rr, cc]) * n_groups + g[rr, cc]
            uniq, inv = np.unique(key, return_inverse=True)
            parts.append(pd.DataFrame({
                "key": uniq,
                "px": np.bincount(inv),
                "wet_px": np.bincount(inv, weights=(fl[rr, cc] >= 1)),
                "deep_px": np.bincount(inv, weights=(fl[rr, cc] == 2)),
                "burnt_px": np.bincount(inv, weights=(bu[rr, cc] == 1)),
            }))
    return parts, stats


def heat_by_cell(cells: np.ndarray, grid: Grid, bounds, cfg: dict, files, year_paths, work: Path, last: int) -> tuple[pd.DataFrame, list, list]:
    start, end = cfg["season"]
    rule_t = int(cfg["rule_threshold"])
    xs, ys = grid.centres(cells)
    per_year, used, skipped = {}, [], []
    for y in range(int(cfg["first_year"]), last + 1):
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
        valid = np.isfinite(arr).mean(axis=0) >= float(cfg["min_valid_days_share"])
        rr, cc, moved, dist = cell_pixels(xs, ys, tr, rcrs, valid, float("inf"))
        far = dist > float(cfg["max_nearest_km"]) * 1000
        days, _ = hot_days(arr, rr, cc, [rule_t])
        d = days[rule_t].astype(float)
        d[far] = np.nan
        per_year[y] = d
        near = dist[~far]
        used.append({"year": y, "url": url, "sha256": digest, "summer_days": int(arr.shape[0]), "squares_moved_to_nearest_pixel": int(len(moved)), "squares_without_heat": int(far.sum()), "max_distance_km": float(near.max() / 1000) if len(near) else 0.0})
    if len(per_year) < int(cfg["min_years"]):
        raise ValueError(f"only {len(per_year)} complete Summers found: " + "; ".join(f"{s['year']}: {s['reason']}" for s in skipped))
    return pd.DataFrame(per_year, index=cells), used, skipped


def collect(parts: list[pd.DataFrame], nm: int, ng: int) -> pd.DataFrame:
    if not parts:
        return pd.DataFrame(columns=["cell", "mid", "gid", "px", "wet_px", "deep_px", "burnt_px"])
    a = pd.concat(parts, ignore_index=True).groupby("key", sort=True).sum().reset_index()
    rest, a["gid"] = np.divmod(a["key"].to_numpy(), ng)
    a["cell"], a["mid"] = np.divmod(rest, nm)
    return a.drop(columns="key")


def summarise(rows: pd.DataFrame, by: list[str], groups: list[dict], keys: list[str]) -> pd.DataFrame:
    out = rows.groupby(by + ["group"])[MEASURES].sum().unstack("group").fillna(0.0)
    out.columns = [f"{m}_{g}" for m, g in out.columns]
    for k in keys:
        for m in MEASURES:
            if f"{m}_{k}" not in out.columns:
                out[f"{m}_{k}"] = 0.0
    for m in MEASURES:
        out[f"{m}_all"] = sum(out[f"{m}_{k}"] for k in keys) if keys else 0.0
    for m in ("wet", "deep", "burnt", "hot"):
        out[f"share_{m}"] = np.where(out["ha_all"] > 0, 100.0 * out[f"{m}_all"] / out["ha_all"].where(out["ha_all"] > 0, 1.0), 0.0)
    return out


def heads(groups: list[dict], keys: list[str], rule: str, deep_m: float, first_fire: int) -> dict:
    names = {g["key"]: g["name"] for g in groups}
    h = {}
    for k in keys + ["all"]:
        n = names.get(k, "Όλες οι επαληθευμένες καλλιέργειες")
        h[f"ha_{k}"] = f"{n}, εκτάρια"
        h[f"wet_{k}"] = f"{n}, σε ζώνη πλημμύρας 1:100 (ha)"
        h[f"deep_{k}"] = f"{n}, σε βάθος {deep_m:g} m και άνω (ha)"
        h[f"burnt_{k}"] = f"{n}, σε καμένες εκτάσεις από το {first_fire} (ha)"
        h[f"hot_{k}"] = f"{n}, σε περιοχές με καύσωνα (ha)"
    h["share_wet"] = "Ποσοστό σε ζώνη πλημμύρας 1:100 (%)"
    h["share_deep"] = f"Ποσοστό σε βάθος {deep_m:g} m και άνω (%)"
    h["share_burnt"] = f"Ποσοστό σε καμένες εκτάσεις από το {first_fire} (%)"
    h["share_hot"] = f"Ποσοστό σε περιοχές με καύσωνα ({rule}) (%)"
    return h


def ordered(keys: list[str]) -> list[str]:
    cols = []
    for k in keys + ["all"]:
        cols += [f"{m}_{k}" for m in MEASURES]
    return cols + ["share_wet", "share_deep", "share_burnt", "share_hot"]


def report(s: dict, check: pd.DataFrame, regions: pd.DataFrame) -> str:
    def fmt(v):
        if v is None or (isinstance(v, float) and not np.isfinite(v)):
            return ""
        if isinstance(v, (bool, np.bool_)):
            return "yes" if v else "no"
        if isinstance(v, (int, np.integer)) or (isinstance(v, float) and abs(v) >= 100):
            return f"{v:,.0f}"
        if isinstance(v, float):
            return f"{v:.2f}"
        return str(v)

    def md(df):
        cols = list(df.columns)
        lines = ["| " + " | ".join(str(c) for c in cols) + " |", "|" + "---|" * len(cols)]
        for _, r in df.iterrows():
            lines.append("| " + " | ".join(fmt(r[c]) for c in cols) + " |")
        return "\n".join(lines) + "\n"

    nat = check[check["geo"] == s["country"]][["name", "map_ha", "eurostat_ha", "ratio", "within"]]
    stated = [g for g in s["groups"] if g["stated"]]
    lines = [
        "# Crops in the flood, fire and heat zones of Greece",
        "",
        "Generated automatically by `thrive crops-national`. `sources.json` records every file that was read, with its SHA-256.",
        "",
        f"This is a count of exposure, not of damage. Every 10 m pixel of the EU crop map 2022 (JRC EUCROPMAP) that lies in one of the {s['municipalities']} municipalities of ELSTAT is checked against the JRC {s['flood_rp']}-year river flood zone (and depth of at least {s['deep_m']:g} m), the EFFIS burnt areas since {s['first_fire_year']}, and the heat rule of the THRIVE heat study: at least {s['rule_days']:g} days at or above {s['rule_threshold']} °C per Summer ({s['season'][0]} to {s['season'][1]}) on average over {s['heat_years'][0]} to {s['heat_years'][-1]}, on the 1 km square of the pixel.",
        "",
        f"A crop group is stated only when its area in the map for all of Greece is within ±{int(s['eurostat_tolerance'] * 100)}% of the Eurostat area of {s['eurostat_year']}. Stated: {', '.join(g['name'] for g in stated) or 'none'}.",
        "",
        f"A stated group is given in a region, and in its municipalities and regional units, only where the map is also within ±{int(s['eurostat_tolerance'] * 100)}% of Eurostat in that region; elsewhere the cells are left empty. Share of the map area of Greece in verified regions: " + "; ".join(f"{g['name']} {100 * s['verified_share'][g['key']]:.0f}%" for g in stated) + ".",
        "",
        "## Crop map against Eurostat, Greece",
        "",
        md(nat),
        "## Stated crops by region",
        "",
        md(regions),
        "## Checks",
        "",
    ]
    for c in s["checks"]:
        lines.append(f"- {c['check']}: {fmt(c['thrive'])} against {fmt(c['reference'])} ({c['difference_rel']:.3%} apart, limit {c['tolerance']:.1%}): {'passed' if c['passed'] else 'FAILED'}")
    lines += [
        "",
        "## Limits",
        "",
        "- Exposure is not damage. Irrigation, the stage of the crop and the variety decide how much a flood, a fire or a hot day costs; the yield effect of heat is not stated.",
        "- The crop map is of 2022; crops rotate, so the same hectares are used for every year.",
        "- The cotton group is the map class of other non-permanent industrial crops; in Greece it is mostly cotton, and its area is checked against the Eurostat cotton area.",
        "- Temperature is a 10 km grid of air temperature; it does not see the microclimate of a single field.",
    ]
    return "\n".join(lines) + "\n"


def run(config_path: Path, out_dir: Path, fetcher: Fetcher = fetch, tile_paths: list | None = None, flood_paths: dict | None = None, effis_path: Path | None = None, munis_path: Path | None = None, admin_path: Path | None = None, year_paths: dict | None = None) -> dict:
    import geopandas as gpd

    cfg = load_config(config_path)
    cm, ec, n2, ad, mc = cfg["cropmap"], cfg["eurostat"], cfg["nuts2"], cfg["admin"], cfg["municipalities"]
    fc, ef, ht, an, val = cfg["flood"], cfg["effis"], cfg["heat"], cfg["analysis"], cfg.get("validation", {})
    groups = cfg["group"]
    crs = int(an["crs"])
    if crs != 3035:
        raise ValueError("the crop map is in EPSG:3035, so the analysis must be too")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-crops-national-"))
    started = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    rp = int(fc["return_period"])
    items = [(f"rp{rp}", f"JRC river flood hazard, {rp}-year return period", fc["base_url"] + fc["depth_file"].format(rp=rp)), ("permanent", "JRC permanent water bodies", fc["base_url"] + fc["permanent_file"]), ("spurious", "JRC spurious depth areas", fc["base_url"] + fc["spurious_file"])]
    items += [("effis", ef["name"], ef["url"]), ("munis", mc["name"], mc["url"]), ("admin", ad["name"], ad["url"])]
    given = {**(flood_paths or {}), "effis": effis_path, "munis": munis_path, "admin": admin_path}
    for key, label, url in items:
        if given.get(key) is not None:
            paths[key] = Path(given[key])
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given[key]), "ok": True, "error": None})
        else:
            p = work / Path(url.split("?")[0]).name
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
    nuts_bytes = check(n2["name"], n2["url"], lambda: fetcher(n2["url"]))
    tile_list = None
    if tile_paths is None:
        tile_list = check(cm["name"], cm["base"], lambda: [f for f in crawl(cm["base"], fetcher, 0) if f["name"].startswith(cm["prefix"]) and f["name"].lower().endswith(".tif")])
    files = None
    if year_paths is None:
        files = check(ht["name"], ht["base"] + ht["tmax_dir"] + "/", lambda: crawl(ht["base"] + ht["tmax_dir"] + "/", fetcher, int(ht["max_depth"])))
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    if mc.get("sha256") and digests["munis"] != mc["sha256"]:
        raise ValueError(f"the municipalities file has SHA-256 {digests['munis']}, expected {mc['sha256']}")
    if ad.get("sha256") and digests["admin"] != ad["sha256"]:
        raise ValueError(f"the ELSTAT population file has SHA-256 {digests['admin']}, expected {ad['sha256']}")

    munis = municipalities(paths["munis"], mc, crs)
    if len(munis) != int(mc["expected"]):
        raise ValueError(f"{len(munis)} municipalities found, expected {mc['expected']}")
    munis = munis.reset_index(drop=True)
    munis["mid"] = np.arange(len(munis))
    admin = admin_table(paths["admin"]).set_index("code")
    if set(admin.index) != set(munis["code"]):
        raise ValueError(f"the ELSTAT population file and the boundaries list different municipalities: {sorted(set(admin.index) ^ set(munis['code']))[:5]}")
    nuts2 = region_polygons(nuts_bytes, n2["country"], crs)
    munis["nuts2"] = nuts2_of(munis, nuts2).to_numpy()
    munis = munis.join(admin, on="code")
    per_region = munis.groupby("region_code")["nuts2"].nunique()
    per_nuts = munis.groupby("nuts2")["region_code"].nunique()
    if (per_region != 1).any() or (per_nuts != 1).any():
        raise ValueError("the ELSTAT regions and the NUTS 2 regions do not match one to one")
    geos = sorted(munis["nuts2"].unique())
    country = n2["country"]

    codes = sorted({c for g in groups for c in list(g["eurostat_plus"]) + list(g.get("eurostat_minus", []))})
    url_es = eurostat_url(ec, [country] + geos, codes)
    raw = fetcher(url_es)
    payload = json.loads(raw)
    stat = eurostat_rows(payload)
    if stat.empty:
        raise ValueError("Eurostat returned no crop areas")

    pixel_m = float(cm["pixel_m"])
    if tile_paths is None:
        with ThreadPoolExecutor(max_workers=int(cm["header_workers"])) as pool:
            heads_all = list(pool.map(lambda f: {**tile_header(f["url"]), "url": f["url"]}, tile_list))
    else:
        heads_all = [{**tile_header(str(p)), "url": str(p)} for p in tile_paths]
    tiles, coverage = select_tiles(heads_all, munis, pixel_m, float(cm["min_coverage"]))

    flood = flood_codes(paths, rp, munis, float(fc["deep_m"]))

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
    fu = polygons(gpd.GeoDataFrame({"v": [1]}, geometry=[fires.geometry.union_all()], crs=crs)) if len(fires) else None

    lut = group_lookup(groups)
    ng = len(groups)
    grid = Grid(munis.total_bounds, float(an["cell_m"]))
    parts, totals, tiles_used = [], None, []
    for t in tiles:
        if tile_paths is None:
            local = work / Path(t["url"]).name
            digest = fetch_to_file(t["url"], local)
        else:
            local, digest = Path(t["url"]), sha256(Path(t["url"]).read_bytes())
        p, st = process_tile(str(local), munis, fu, flood, lut, ng, grid, int(cm["strip_rows"]))
        parts += p
        totals = st if totals is None else {k: totals[k] + st[k] for k in totals}
        tiles_used.append({"url": t["url"], "sha256": digest, "bounds": list(t["bounds"])})
        if tile_paths is None:
            local.unlink(missing_ok=True)
    rows = collect(parts, len(munis), ng)
    px_ha = pixel_m * pixel_m / 1e4

    land_ha = float(totals["land_px"].sum() * px_ha)
    muni_ha = float(munis["area_ha"].sum())
    flood_ha = float(totals["wet_px"].sum() * px_ha)
    burnt_ha = float(totals["burnt_px"].sum() * px_ha)
    inside = float(totals["inside_px"].sum())
    outside = float(totals["outside_px"].sum())
    outside_share = outside / (inside + outside) if inside + outside else 0.0
    result_checks = []

    def gate(name, value, ref, tol):
        rel = abs(value - ref) / ref if ref else 0.0
        result_checks.append({"check": name, "thrive": value, "reference": ref, "difference_rel": rel, "tolerance": tol, "passed": bool(rel <= tol)})

    gate("Land of the municipalities in the 10 m raster against the ELSTAT boundaries (ha)", land_ha, muni_ha, float(val.get("area_tolerance", 0.005)))
    if val.get("flood_ha"):
        gate(f"Land in the JRC {rp}-year flood zone, 10 m raster against the THRIVE flood study (ha)", flood_ha, float(val["flood_ha"]), float(val.get("flood_tolerance", 0.02)))
    if burnt_vector_ha > 0:
        gate(f"Land burnt since {first_fire}, 10 m raster against the EFFIS polygons (ha)", burnt_ha, burnt_vector_ha, float(val.get("burnt_tolerance", 0.01)))

    if rows.empty:
        raise ValueError("no crop pixel of the chosen groups lies in the municipalities")
    rows["ha"] = rows["px"] * px_ha
    rows["wet"] = rows["wet_px"] * px_ha
    rows["deep"] = rows["deep_px"] * px_ha
    rows["burnt"] = rows["burnt_px"] * px_ha
    keymap = {i: g["key"] for i, g in enumerate(groups)}
    rows["group"] = rows["gid"].map(keymap)
    mi = munis.set_index("mid")
    for c in ("code", "name", "unit_code", "unit", "region_code", "region", "nuts2"):
        rows[c] = mi[c].reindex(rows["mid"]).to_numpy()

    map_ha = rows.groupby(["nuts2", "group"])["ha"].sum().to_dict()
    map_ha.update({(country, k): v for k, v in rows.groupby("group")["ha"].sum().items()})
    es = eurostat_check(map_ha, stat, groups, [country] + geos, int(ec["year"]), float(ec["tolerance"]))
    nat = es[es["geo"] == country].set_index("group")
    stated = [g["key"] for g in groups if bool(nat.loc[g["key"], "within"])]
    reg_es = es[(es["geo"] != country) & es["group"].isin(stated)]
    verified = {(r.geo, r.group) for r in reg_es.itertuples() if bool(r.within)}
    rows["verified"] = [(n, g) in verified for n, g in zip(rows["nuts2"], rows["group"])]

    for ref in val.get("reference", []):
        cls = set(int(c) for c in ref["classes"])
        grp = next((g for g in groups if g["key"] == ref["group"]), None)
        if grp is None or set(int(c) for c in grp["classes"]) != cls:
            raise ValueError(f"the reference for {ref['group']} does not use the classes of that group")
        v = float(rows[(rows["nuts2"] == ref["nuts2"]) & (rows["group"] == ref["group"])]["ha"].sum())
        gate(f"{grp['name']} in {ref['nuts2']}, against the earlier THRIVE crop count (ha)", v, float(ref["hectares"]), float(val.get("reference_tolerance", 0.02)))
    cap = float(val.get("outside_share_max", 0.02))
    result_checks.append({"check": "Crop pixels outside the ELSTAT boundaries (share)", "thrive": outside_share, "reference": cap, "difference_rel": outside_share, "tolerance": cap, "passed": bool(outside_share <= cap)})

    def stop_if_failed():
        (out_dir / "checks.json").write_text(json.dumps(result_checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        failed = [c for c in result_checks if not c["passed"]]
        if failed:
            raise ValueError("checks failed: " + "; ".join(f"{c['check']}: {c['thrive']:,.4f} against {c['reference']:,.4f}" for c in failed))

    stop_if_failed()
    if not stated:
        raise ValueError("no crop group of the map matches the Eurostat area of Greece: " + "; ".join(f"{r.name} ratio {r.ratio}" for r in nat.itertuples()))

    cells = np.sort(rows["cell"].unique())
    last = datetime.now(timezone.utc).year
    heat, heat_used, heat_skipped = heat_by_cell(cells, grid, munis.total_bounds, ht, files, year_paths, work, last)
    heat_years = sorted(heat.columns)
    rule_t, rule_days = int(ht["rule_threshold"]), float(ht["rule_days"])
    mean_days = heat.mean(axis=1, skipna=True)
    md = mean_days.reindex(rows["cell"]).to_numpy()
    rows["hot"] = rows["ha"] * (np.nan_to_num(md, nan=-1.0) >= rule_days)
    no_heat = np.isnan(md)
    no_heat_ha = float(rows.loc[no_heat, "ha"].sum())
    st_ha = float(rows.loc[rows["group"].isin(stated), "ha"].sum())
    no_heat_share = float(rows.loc[no_heat & rows["group"].isin(stated).to_numpy(), "ha"].sum()) / st_ha if st_ha else 0.0
    cap_h = float(ht.get("max_no_heat_share", 0.001))
    result_checks.append({"check": f"Stated crop land more than {float(ht['max_nearest_km']):g} km from any valid temperature pixel, left without heat data (share)", "thrive": no_heat_share, "reference": cap_h, "difference_rel": no_heat_share, "tolerance": cap_h, "passed": bool(no_heat_share <= cap_h)})
    stop_if_failed()

    rule = f"τουλάχιστον {rule_days:g} ημέρες στους {rule_t} °C και άνω ανά Καλοκαίρι, μέσος όρος {heat_years[0]} έως {heat_years[-1]}"
    hd = heads(groups, stated, rule, float(fc["deep_m"]), first_fire)
    cols = ordered(stated)
    st_rows = rows[rows["group"].isin(stated) & rows["verified"]]
    dm = summarise(st_rows, ["code"], groups, stated) if len(st_rows) else pd.DataFrame(columns=cols)
    dm = munis[["code", "name", "unit", "region"]].set_index("code").join(dm, how="left").fillna({c: 0.0 for c in cols})
    dm = dm.sort_values("ha_all", ascending=False).reset_index()
    du = summarise(st_rows, ["unit_code"], groups, stated) if len(st_rows) else pd.DataFrame(columns=cols)
    units = munis[["unit_code", "unit", "region"]].drop_duplicates("unit_code").set_index("unit_code")
    du = units.join(du, how="left").fillna({c: 0.0 for c in cols}).sort_values("ha_all", ascending=False).reset_index()
    dr = summarise(st_rows, ["region_code"], groups, stated) if len(st_rows) else pd.DataFrame(columns=cols)
    regs = munis[["region_code", "region", "nuts2"]].drop_duplicates("region_code").set_index("region_code")
    dr = regs.join(dr, how="left").fillna({c: 0.0 for c in cols}).sort_values("ha_all", ascending=False).reset_index()
    nuts_of_unit = munis.drop_duplicates("unit_code").set_index("unit_code")["nuts2"]
    dm["nuts2"] = munis.set_index("code")["nuts2"].reindex(dm["code"]).to_numpy()
    du["nuts2"] = nuts_of_unit.reindex(du["unit_code"]).to_numpy()
    for frame in (dm, du, dr):
        for k in stated:
            off = ~np.array([(n, k) in verified for n in frame["nuts2"]])
            for m in MEASURES:
                frame.loc[off, f"{m}_{k}"] = np.nan
    verified_share = {k: float(st_rows.loc[st_rows["group"] == k, "ha"].sum()) / float(rows.loc[rows["group"] == k, "ha"].sum()) if float(rows.loc[rows["group"] == k, "ha"].sum()) else 0.0 for k in stated}

    yearly = []
    for y in heat_years:
        hot_y = heat[y].reindex(rows["cell"]).to_numpy() >= rule_days
        tmp = rows.assign(h=rows["ha"] * hot_y)
        tmp = tmp[~tmp["group"].isin(stated) | tmp["verified"]]
        for (n2c, grp), v in tmp.groupby(["nuts2", "group"])["h"].sum().items():
            yearly.append({"year": int(y), "nuts2": n2c, "group": grp, "hot_ha": float(v)})
        for grp, v in tmp.groupby("group")["h"].sum().items():
            yearly.append({"year": int(y), "nuts2": country, "group": grp, "hot_ha": float(v)})
    yr = pd.DataFrame(yearly)
    names = {g["key"]: g["name"] for g in groups}
    yr_nat = yr[(yr["nuts2"] == country) & (yr["group"].isin(stated))].pivot(index="year", columns="group", values="hot_ha").reindex(columns=stated).fillna(0.0)
    yr_nat.columns = [f"{names[k]}, ha με τουλάχιστον {rule_days:g} ημέρες στους {rule_t} °C" for k in stated]
    yr_reg = yr[(yr["nuts2"] != country) & (yr["group"].isin(stated))].copy()
    yr_reg["Ομάδα"] = yr_reg["group"].map(names)
    yr_reg = yr_reg.pivot_table(index=["nuts2", "year"], columns="Ομάδα", values="hot_ha", aggfunc="sum").fillna(0.0).reset_index()

    un_rows = rows[~(rows["group"].isin(stated) & rows["verified"])].copy()
    un_rows["reason"] = np.where(un_rows["group"].isin(stated), "Περιφερειακός έλεγχος Eurostat", "Εθνικός έλεγχος Eurostat")
    un = un_rows.groupby(["region_code", "group", "reason"])[MEASURES].sum().reset_index() if len(un_rows) else pd.DataFrame()

    totals_out = {k: {m: float((st_rows if k in stated else rows).loc[lambda d: d["group"] == k, m].sum()) for m in MEASURES} for k in [g["key"] for g in groups]}
    map_totals = {k: {m: float(rows.loc[rows["group"] == k, m].sum()) for m in MEASURES} for k in [g["key"] for g in groups]}
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "started": started,
        "country": country,
        "municipalities": int(len(munis)),
        "groups": [{"key": g["key"], "name": g["name"], "classes": [int(c) for c in g["classes"]], "stated": g["key"] in stated, "map_ha": float(nat.loc[g["key"], "map_ha"]), "eurostat_ha": None if pd.isna(nat.loc[g["key"], "eurostat_ha"]) else float(nat.loc[g["key"], "eurostat_ha"]), "ratio": None if pd.isna(nat.loc[g["key"], "ratio"]) else float(nat.loc[g["key"], "ratio"])} for g in groups],
        "stated": stated,
        "totals": totals_out,
        "map_totals": map_totals,
        "verified_regions": {k: sorted(n for n, g in verified if g == k) for k in stated},
        "verified_share": verified_share,
        "flood_rp": rp,
        "deep_m": float(fc["deep_m"]),
        "first_fire_year": first_fire,
        "rule_threshold": rule_t,
        "rule_days": rule_days,
        "season": list(ht["season"]),
        "heat_years": [int(y) for y in heat_years],
        "heat_skipped": heat_skipped,
        "no_heat_ha": no_heat_ha,
        "no_heat_squares": int(np.isnan(mean_days.to_numpy()).sum()),
        "eurostat_year": int(ec["year"]),
        "eurostat_tolerance": float(ec["tolerance"]),
        "eurostat_updated": payload.get("updated"),
        "tiles": len(tiles_used),
        "tile_coverage": coverage,
        "outside_share": outside_share,
        "checks": result_checks,
        "fire_layer": fire_info,
        "method": "Every 10 m pixel of the EU crop map 2022 is placed in an ELSTAT municipality and a 1 km square of the EPSG:3035 grid. It counts in the flood zone when the JRC flood map pixel under its centre is wet (depth above 0, not permanent water), in deep water when that depth is at least the stated metres outside the JRC spurious-depth areas, as burnt when its centre lies in an EFFIS burnt area since the first year, and as hot when its 1 km square averages at least the stated hot days per Summer in the European Drought Observatory, read as in the THRIVE heat study.",
    }
    teaser = {
        "groups": [[k, names[k]] for k in stated],
        "heat": [rule_days, rule_t, heat_years[0], heat_years[-1]],
        "flood": [rp, float(fc["deep_m"])],
        "fire": first_fire,
        "total": {k: [round(totals_out[k][m]) for m in MEASURES] for k in stated},
        "m": {r["code"]: [None if pd.isna(r[f"{m}_{k}"]) else round(float(r[f"{m}_{k}"])) for k in stated for m in MEASURES] for r in dm.to_dict("records")},
    }
    sources = {
        "cropmap": {"name": cm["name"], "url": cm["base"], "tiles": tiles_used},
        "flood": {"name": fc["name"], "url": fc["base_url"], "doi": fc.get("doi"), "licence": fc.get("licence"), "sha256": {k: digests[k] for k in (f"rp{rp}", "permanent", "spurious")}},
        "effis": {"name": ef["name"], "url": ef["url"], "licence": ef.get("licence"), "sha256": digests["effis"]},
        "heat": {"name": ht["name"], "url": ht["base"] + ht["tmax_dir"] + "/", "years": heat_used},
        "eurostat": {"name": ec["name"], "url": url_es, "updated": payload.get("updated"), "sha256": sha256(raw)},
        "nuts2": {"name": n2["name"], "url": n2["url"], "sha256": sha256(nuts_bytes)},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "admin": {"name": ad["name"], "url": ad["url"], "sha256": digests["admin"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    reg_md = dr[["region", "nuts2"] + [f"ha_{k}" for k in stated] + ["ha_all", "share_wet", "share_burnt", "share_hot"]].rename(columns={"region": "Region", "nuts2": "NUTS 2", "ha_all": "Stated crops (ha)", "share_wet": "Flood zone (%)", "share_burnt": "Burnt (%)", "share_hot": "Heat (%)", **{f"ha_{k}": f"{names[k]} (ha)" for k in stated}})
    (out_dir / "report.md").write_text(report(summary, es, reg_md), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    base = {"code": "Κωδικός Δήμου (ΕΛΣΤΑΤ)", "name": "Δήμος", "unit": "Περιφερειακή Ενότητα", "region": "Περιφέρεια", "unit_code": "Κωδικός Περιφερειακής Ενότητας (ΕΛΣΤΑΤ)", "region_code": "Κωδικός Περιφέρειας (ΕΛΣΤΑΤ)", "nuts2": "NUTS 2"}
    es_out = es.rename(columns={"geo": "Περιοχή (NUTS)", "group": "Κωδικός ομάδας", "name": "Καλλιέργεια", "map_ha": "Χάρτης JRC 2022 (ha)", "eurostat_ha": f"Eurostat {int(ec['year'])} (ha)", "ratio": "Λόγος χάρτη προς Eurostat", "within": f"Εντός ±{int(float(ec['tolerance']) * 100)}%"})
    notes = pd.DataFrame({"Σημείωση": [
        "Μέτρηση έκθεσης, όχι εκτίμηση ζημιάς.",
        "Καλλιέργειες: Ευρωπαϊκός χάρτης καλλιεργειών 2022 του JRC (EUCROPMAP), εικονοστοιχεία 10 m, ίδιες εκτάσεις για κάθε έτος.",
        f"Δηλώνονται μόνο οι καλλιέργειες των οποίων η έκταση στον χάρτη, για όλη την Ελλάδα, απέχει έως ±{int(float(ec['tolerance']) * 100)}% από την έκταση της Eurostat του {int(ec['year'])}.",
        f"Επιπλέον, μια καλλιέργεια δίνεται σε μια Περιφέρεια, και στους Δήμους και τις Περιφερειακές Ενότητές της, μόνο όταν και εκεί η έκταση στον χάρτη απέχει έως ±{int(float(ec['tolerance']) * 100)}% από την έκταση της Eurostat. Όπου δεν ισχύει αυτό, τα κελιά μένουν κενά και η έκταση εμφανίζεται στο φύλλο «Χωρίς επαλήθευση». Τα σύνολα αφορούν μόνο τις επαληθευμένες Περιφέρειες.",
        *[f"{names[k]}: οι επαληθευμένες Περιφέρειες καλύπτουν το {100 * verified_share[k]:.0f}% της έκτασης του χάρτη για όλη την Ελλάδα." for k in stated],
        f"Πλημμύρα: ζώνη {rp} ετών του JRC (EFAS, έκδοση 3), χωρίς τα μόνιμα νερά· βάθος {float(fc['deep_m']):g} m και άνω εκτός των περιοχών που το JRC σημειώνει ως αναξιόπιστες.",
        f"Πυρκαγιές: καμένες εκτάσεις EFFIS από το {first_fire}· έκταση που κάηκε δύο φορές μετρά μία φορά.",
        f"Καύσωνας: {rule}, στο τετράγωνο 1 km, από τη μέγιστη θερμοκρασία του Ευρωπαϊκού Παρατηρητηρίου Ξηρασίας (Copernicus, JRC MARS, πλέγμα 10 km), όπως στη μελέτη καυσώνων του THRIVE.",
        f"Τετράγωνα που απέχουν περισσότερο από {float(ht['max_nearest_km']):g} km από έγκυρο εικονοστοιχείο θερμοκρασίας μένουν χωρίς στοιχεία καυσώνα και δεν μετρώνται ως εκτεθειμένα. Πλήθος τετραγώνων: {int(np.isnan(mean_days.to_numpy()).sum())}, με {gr_num(no_heat_ha, 1)} εκτάρια όλων των ομάδων.",
        "Όρια Δήμων: ΕΛΣΤΑΤ, Απογραφή 2021· Περιφερειακές Ενότητες και Περιφέρειες: ΕΛΣΤΑΤ, Μόνιμος πληθυσμός 2021.",
    ]})
    with pd.ExcelWriter(out_dir / "crops-national.xlsx") as xw:
        dm.rename(columns={**base, **hd})[[base[c] for c in ("code", "name", "unit", "region")] + [hd[c] for c in cols]].to_excel(xw, sheet_name="Δήμοι", index=False)
        du.rename(columns={**base, **hd})[[base[c] for c in ("unit_code", "unit", "region")] + [hd[c] for c in cols]].to_excel(xw, sheet_name="Περιφερειακές Ενότητες", index=False)
        dr.rename(columns={**base, **hd})[[base[c] for c in ("region_code", "region", "nuts2")] + [hd[c] for c in cols]].to_excel(xw, sheet_name="Περιφέρειες", index=False)
        yr_nat.reset_index().rename(columns={"year": "Έτος"}).to_excel(xw, sheet_name="Καύσωνας ανά έτος", index=False)
        yr_reg.rename(columns={"nuts2": "NUTS 2", "year": "Έτος"}).to_excel(xw, sheet_name="Καύσωνας ανά Περιφέρεια", index=False)
        es_out.to_excel(xw, sheet_name="Έλεγχος Eurostat", index=False)
        if len(un):
            un.assign(group=un["group"].map(names)).rename(columns={"region_code": base["region_code"], "group": "Καλλιέργεια", "reason": "Λόγος", "ha": "Εκτάρια", "wet": "Σε ζώνη πλημμύρας (ha)", "deep": f"Σε βάθος {float(fc['deep_m']):g} m και άνω (ha)", "burnt": "Σε καμένες εκτάσεις (ha)", "hot": "Σε περιοχές με καύσωνα (ha)"}).to_excel(xw, sheet_name="Χωρίς επαλήθευση", index=False)
        pd.DataFrame(result_checks).rename(columns={"check": "Έλεγχος", "thrive": "THRIVE", "reference": "Αναφορά", "difference_rel": "Σχετική διαφορά", "tolerance": "Όριο", "passed": "Πέρασε"}).to_excel(xw, sheet_name="Έλεγχοι", index=False)
        notes.to_excel(xw, sheet_name="Σημειώσεις", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
