import json
import tempfile
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_national import admin_table, load_config, polygons
from thrive.data.download import Fetcher, fetch, fetch_to_file, sha256
from thrive.data.fires import municipalities
from thrive.data.floods import flood_masks, read_on, window_grid
from thrive.data.phase_c import fire_polygons

MEASURES = ["all", "wet", "deep", "burnt", "near"]


def gr_num(v: float, digits: int = 0) -> str:
    return f"{v:,.{digits}f}".replace(",", "#").replace(".", ",").replace("#", ".")


def wfs_url(cfg: dict, layer: str) -> str:
    params = [("service", "WFS"), ("version", "2.0.0"), ("request", "GetFeature"), ("typeNames", f"{cfg['workspace']}:{layer}"), ("outputFormat", "application/json"), ("srsName", cfg["srs"])]
    return cfg["wfs"] + "?" + urllib.parse.urlencode(params)


def read_layer(raw: bytes, srs: str, crs: int):
    import geopandas as gpd

    payload = json.loads(raw)
    feats = payload.get("features", [])
    matched = payload.get("numberMatched", payload.get("totalFeatures"))
    returned = payload.get("numberReturned", len(feats))
    if matched is not None and int(matched) != len(feats):
        raise ValueError(f"the WFS layer returned {len(feats)} of {matched} features")
    if returned is not None and int(returned) != len(feats):
        raise ValueError(f"the WFS layer says it returned {returned} features but holds {len(feats)}")
    if not feats:
        return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=crs), {"matched": 0}
    gdf = gpd.GeoDataFrame.from_features(feats, crs=srs)
    return gdf.to_crs(crs), {"matched": len(feats)}


def sample_points(gdf, power: str, station: str, step: float, tag: str) -> pd.DataFrame:
    import shapely

    rows_x, rows_y, rows_w, rows_s = [], [], [], []
    for idx, (geom, mw, st) in enumerate(zip(gdf.geometry, pd.to_numeric(gdf[power], errors="coerce").fillna(0.0), gdf[station].astype(str))):
        if geom is None or geom.is_empty or mw <= 0:
            continue
        key = f"{tag}|{st}|{idx}" if st in ("", "None", "nan") else f"{tag}|{st}"
        if geom.geom_type in ("Point", "MultiPoint"):
            pts = shapely.get_parts(geom)
            xs, ys = shapely.get_x(pts), shapely.get_y(pts)
        else:
            minx, miny, maxx, maxy = geom.bounds
            gx = np.arange(np.floor(minx / step) * step + step / 2, maxx, step)
            gy = np.arange(np.floor(miny / step) * step + step / 2, maxy, step)
            if len(gx) and len(gy):
                mx, my = np.meshgrid(gx, gy)
                mx, my = mx.ravel(), my.ravel()
                inside = shapely.contains_xy(geom, mx, my)
                xs, ys = mx[inside], my[inside]
            else:
                xs, ys = np.array([]), np.array([])
            if len(xs) == 0:
                rp = geom.representative_point()
                xs, ys = np.array([rp.x]), np.array([rp.y])
        n = len(xs)
        rows_x.append(xs)
        rows_y.append(ys)
        rows_w.append(np.full(n, float(mw) / n))
        rows_s.append(np.full(n, key, dtype=object))
    if not rows_x:
        return pd.DataFrame(columns=["x", "y", "mw", "station"])
    return pd.DataFrame({"x": np.concatenate(rows_x), "y": np.concatenate(rows_y), "mw": np.concatenate(rows_w), "station": np.concatenate(rows_s)})


def flood_code(paths: dict, rp: int, munis, deep_m: float):
    bounds = munis.to_crs(4326).total_bounds
    rcrs, rtr, h, w = window_grid(paths[f"rp{rp}"], bounds)
    shape = (h, w)
    wet, deep = flood_masks(read_on(paths[f"rp{rp}"], rcrs, rtr, shape), read_on(paths["permanent"], rcrs, rtr, shape), read_on(paths["spurious"], rcrs, rtr, shape), deep_m)
    return wet.astype(np.uint8) | (deep.astype(np.uint8) << 1), rtr, rcrs


def hazards(pts: pd.DataFrame, crs: int, munis, flood, fires, near_m: float) -> pd.DataFrame:
    import geopandas as gpd
    from pyproj import Transformer
    from rasterio.transform import rowcol

    out = pts.copy()
    g = gpd.GeoSeries(gpd.points_from_xy(out["x"], out["y"]), crs=crs)
    mi, pi = munis.sindex.query(g, predicate="within") if len(g) else (np.array([], int), np.array([], int))
    lab = np.full(len(out), -1, dtype=np.int64)
    lab[mi] = munis["mid"].to_numpy()[pi]
    out["mid"] = lab
    code, ftr, fcrs = flood
    tx, ty = Transformer.from_crs(crs, fcrs, always_xy=True).transform(out["x"].to_numpy(), out["y"].to_numpy())
    rr, cc = rowcol(ftr, tx, ty)
    rr, cc = np.asarray(rr), np.asarray(cc)
    ok = (rr >= 0) & (rr < code.shape[0]) & (cc >= 0) & (cc < code.shape[1])
    fc = np.zeros(len(out), dtype=np.uint8)
    fc[ok] = code[rr[ok], cc[ok]]
    out["wet"] = (fc & 1) > 0
    out["deep"] = (fc & 2) > 0
    burnt = np.zeros(len(out), dtype=bool)
    near = np.zeros(len(out), dtype=bool)
    if fires is not None and len(fires) and len(g):
        bi, _ = fires.sindex.query(g, predicate="intersects")
        burnt[np.unique(bi)] = True
        ni, _ = fires.sindex.query(g, predicate="dwithin", distance=near_m)
        near[np.unique(ni)] = True
    out["burnt"] = burnt
    out["near"] = near
    return out


def station_table(pts: pd.DataFrame, region_of: pd.Series) -> pd.DataFrame:
    p = pts[pts["mid"] >= 0].copy()
    p["region_code"] = region_of.reindex(p["mid"]).to_numpy()
    agg = {"all": ("mw", "sum")}
    for m in MEASURES[1:]:
        p[f"mw_{m}"] = p["mw"] * p[m]
        agg[m] = (f"mw_{m}", "sum")
    st = p.groupby(["tech", "station"]).agg(**agg)
    main = p.groupby(["tech", "station", "region_code"])["mw"].sum().reset_index().sort_values("mw", ascending=False).drop_duplicates(["tech", "station"]).set_index(["tech", "station"])["region_code"]
    st["region_code"] = main.reindex(st.index)
    return st.reset_index()


def region_table(pts: pd.DataFrame, stations: pd.DataFrame, region_of: pd.Series) -> pd.DataFrame:
    p = pts[pts["mid"] >= 0].copy()
    p["region_code"] = region_of.reindex(p["mid"]).to_numpy()
    rows = {}
    for m in MEASURES:
        w = p["mw"] if m == "all" else p["mw"] * p[m]
        rows[f"mw_{m}"] = w.groupby([p["region_code"], p["tech"]]).sum()
    t = pd.DataFrame(rows)
    for m in MEASURES:
        s = stations if m == "all" else stations[stations[m] > 0]
        t[f"n_{m}"] = s.groupby(["region_code", "tech"]).size()
    return t.fillna(0.0)


def report(s: dict, nat: pd.DataFrame) -> str:
    def f(v):
        return f"{v:,.0f}" if isinstance(v, (int, float, np.floating, np.integer)) and abs(v) >= 10 else (f"{v:.2f}" if isinstance(v, (float, np.floating)) else str(v))

    lines = [
        "# Power generation in the flood and fire zones of Greece",
        "",
        "Generated automatically by `thrive energy`. `sources.json` records every file and service that was read.",
        "",
        f"This is a count of exposure, not of damage. The stations with an operating licence in the geoportal of the Greek Regulatory Authority for Waste, Energy and Water (RAAEY) are checked against the JRC {s['flood_rp']}-year river flood zone (and depth of at least {s['deep_m']:g} m), the EFFIS burnt areas since {s['first_fire_year']}, and a distance of {s['near_m']:g} m from them. Wind farms are placed by their turbines; other stations by their mapped sites, with the capacity spread evenly over the site.",
        "",
        f"A technology is stated only when the operating capacity in the geoportal reaches at least {s['min_coverage']:.0%} of the capacity that DAPEEP reports for all of Greece in {s['reference_month']}. Stated: {', '.join(t['name'] for t in s['techs'] if t['stated']) or 'none'}.",
        "",
        "Thermal power stations and large hydro are not in the geoportal and are not counted here. Results are given by region only; the positions of stations are not published (Article 5(4) of the proposal).",
        "",
        "## Coverage against DAPEEP",
        "",
        "| Technology | Geoportal (MW) | DAPEEP (MW) | Coverage | Stated |",
        "|---|---|---|---|---|",
    ]
    for t in s["techs"]:
        lines.append(f"| {t['name']} | {t['mw']:,.0f} | {t['reference_mw']:,.0f} | {t['coverage']:.0%} | {'yes' if t['stated'] else 'no'} |")
    lines += ["", "## Greece, stated technologies", "", "| " + " | ".join(nat.columns) + " |", "|" + "---|" * len(nat.columns)]
    for _, r in nat.iterrows():
        lines.append("| " + " | ".join(f(r[c]) for c in nat.columns) + " |")
    lines += ["", "## Checks", ""]
    for c in s["checks"]:
        lines.append(f"- {c['check']}: {f(c['thrive'])} against {f(c['reference'])}: {'passed' if c['passed'] else 'FAILED'}")
    lines += ["", "## Limits", "", "- Exposure is not damage.", "- Only stations with an operating licence in the geoportal are counted; stations exempt from licensing are not in it.", "- The capacity of a station is spread evenly over its mapped site or its mapped points."]
    return "\n".join(lines) + "\n"


def run(config_path: Path, out_dir: Path, fetcher: Fetcher = fetch, flood_paths: dict | None = None, effis_path: Path | None = None, munis_path: Path | None = None, admin_path: Path | None = None) -> dict:
    import geopandas as gpd

    cfg = load_config(config_path)
    ra, techs, ref, ad, mc, fc, ef, an, val = cfg["raaey"], cfg["tech"], cfg["reference"], cfg["admin"], cfg["municipalities"], cfg["flood"], cfg["effis"], cfg["analysis"], cfg.get("validation", {})
    crs = int(an["crs"])
    rp = int(fc["return_period"])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-energy-"))
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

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
    layers = sorted({ly["layer"] for t in techs for ly in t["layer"]} | {ra["wind_check_layer"]})
    raw = {}
    for ly in layers:
        url = wfs_url(ra, ly)
        raw[ly] = check(f"RAAEY WFS layer {ly}", url, lambda u=url: fetcher(u))
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    if mc.get("sha256") and digests["munis"] != mc["sha256"]:
        raise ValueError(f"the municipalities file has SHA-256 {digests['munis']}, expected {mc['sha256']}")
    if ad.get("sha256") and digests["admin"] != ad["sha256"]:
        raise ValueError(f"the ELSTAT population file has SHA-256 {digests['admin']}, expected {ad['sha256']}")

    munis = municipalities(paths["munis"], mc, crs).reset_index(drop=True)
    if len(munis) != int(mc["expected"]):
        raise ValueError(f"{len(munis)} municipalities found, expected {mc['expected']}")
    munis["mid"] = np.arange(len(munis))
    admin = admin_table(paths["admin"]).set_index("code")
    if set(admin.index) != set(munis["code"]):
        raise ValueError(f"the ELSTAT population file and the boundaries list different municipalities: {sorted(set(admin.index) ^ set(munis['code']))[:5]}")
    munis = munis.join(admin, on="code")
    region_of = munis.set_index("mid")["region_code"]
    region_names = munis.drop_duplicates("region_code").set_index("region_code")["region"]

    frames, layer_info = {}, {}
    for ly in layers:
        gdf, info = read_layer(raw[ly], ra["srs"], crs)
        frames[ly] = gdf
        layer_info[ly] = {**info, "sha256": sha256(raw[ly])}
    op = ra["operating"]
    sf = ra["status_field"]

    def operating(gdf):
        if gdf.empty:
            return gdf
        if sf not in gdf.columns:
            raise ValueError(f"a RAAEY layer has no field {sf}")
        return gdf[gdf[sf].astype(str).str.strip() == op]

    step = float(ra["polygon_step_m"])
    parts, tech_mw = [], {}
    for t in techs:
        total = 0.0
        for ly in t["layer"]:
            g = operating(frames[ly["layer"]])
            if ly.get("only_field"):
                g = g[g[ly["only_field"]].astype(str).str.strip() == ly["only_value"]]
            if g.empty:
                continue
            if ly["power"] not in g.columns:
                raise ValueError(f"the RAAEY layer {ly['layer']} has no field {ly['power']}")
            total += float(pd.to_numeric(g[ly["power"]], errors="coerce").fillna(0.0).sum())
            pts = sample_points(g, ly["power"], ly["station"], step, f"{t['key']}|{ly['layer']}")
            pts["tech"] = t["key"]
            parts.append(pts)
        tech_mw[t["key"]] = total
    pts = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["x", "y", "mw", "station", "tech"])

    flood = flood_code(paths, rp, munis, float(fc["deep_m"]))
    zp = paths["effis"]
    if zipfile.is_zipfile(zp):
        unpacked = work / "effis"
        with zipfile.ZipFile(zp) as zf:
            zf.extractall(unpacked)
        found = sorted(p for p in unpacked.rglob("*") if p.suffix.lower() in (".shp", ".gpkg"))
        if not found:
            raise ValueError("the EFFIS archive holds no vector layer")
        layer_path = found[0]
    else:
        layer_path = zp
    fires, fire_info = fire_polygons(layer_path, ef, munis, crs)
    first_fire = int(ef["first_year"])
    fires = fires[fires["fire_year"].notna() & (fires["fire_year"] >= first_fire)].copy()
    unparsed = fire_info["unparsed_dates"] / max(fire_info["features_in_box"], 1)
    if unparsed > float(ef["max_unparsed_share"]):
        raise ValueError(f"{fire_info['unparsed_dates']} of {fire_info['features_in_box']} fire dates could not be read")
    fu = polygons(gpd.GeoDataFrame({"v": [1]}, geometry=[fires.geometry.union_all()], crs=crs)) if len(fires) else None
    near_m = float(ef["near_m"])
    pts = hazards(pts, crs, munis, flood, fu, near_m)

    result_checks = []
    wc = operating(frames[ra["wind_check_layer"]])
    wind_station_mw = float(pd.to_numeric(wc["power_mw"], errors="coerce").fillna(0.0).sum()) if len(wc) else 0.0
    wtol = float(ra["wind_check_tolerance"])
    if wind_station_mw > 0:
        rel = abs(tech_mw["wind"] - wind_station_mw) / wind_station_mw
        result_checks.append({"check": "Operating wind turbines against operating wind farms in the geoportal (MW)", "thrive": tech_mw["wind"], "reference": wind_station_mw, "difference_rel": rel, "tolerance": wtol, "passed": bool(rel <= wtol)})
    for ex in cfg.get("external", []):
        ref_mw = float(ex["mw"])
        rel = abs(tech_mw[ex["tech"]] - ref_mw) / ref_mw
        result_checks.append({"check": f"Operating {ex['tech']} capacity against {ex['name']} (MW)", "thrive": tech_mw[ex["tech"]], "reference": ref_mw, "difference_rel": rel, "tolerance": float(ex["tolerance"]), "passed": bool(rel <= float(ex["tolerance"]))})
    total_mw = float(pts["mw"].sum())
    out_mw = float(pts.loc[pts["mid"] < 0, "mw"].sum())
    share = out_mw / total_mw if total_mw else 0.0
    cap = float(val.get("outside_share_max", 0.01))
    result_checks.append({"check": "Operating capacity outside the ELSTAT boundaries (share)", "thrive": share, "reference": cap, "difference_rel": share, "tolerance": cap, "passed": bool(share <= cap)})
    (out_dir / "checks.json").write_text(json.dumps(result_checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    failed = [c for c in result_checks if not c["passed"]]
    if failed:
        raise ValueError("checks failed: " + "; ".join(f"{c['check']}: {c['thrive']:,.4f} against {c['reference']:,.4f}" for c in failed))

    min_cov = float(ref["min_coverage"])
    tech_out = []
    for t in techs:
        cov = tech_mw[t["key"]] / float(t["reference_mw"]) if float(t["reference_mw"]) else 0.0
        tech_out.append({"key": t["key"], "name": t["name"], "mw": tech_mw[t["key"]], "reference_mw": float(t["reference_mw"]), "coverage": cov, "stated": bool(cov >= min_cov)})
    stated = [t["key"] for t in tech_out if t["stated"]]
    names = {t["key"]: t["name"] for t in techs}

    stations = station_table(pts, region_of)
    rt = region_table(pts, stations, region_of)
    rt = rt.reset_index()
    rt["region"] = rt["region_code"].map(region_names)
    rt["tech_name"] = rt["tech"].map(names)
    nat = rt.groupby("tech")[[f"mw_{m}" for m in MEASURES] + [f"n_{m}" for m in MEASURES]].sum().reset_index()
    nat["tech_name"] = nat["tech"].map(names)
    deep_m = float(fc["deep_m"])
    hd = {"region_code": "Κωδικός Περιφέρειας (ΕΛΣΤΑΤ)", "region": "Περιφέρεια", "tech_name": "Τεχνολογία", "mw_all": "Ισχύς σε λειτουργία (MW)", "mw_wet": f"Σε ζώνη πλημμύρας 1:{rp} (MW)", "mw_deep": f"Σε βάθος {deep_m:g} m και άνω (MW)", "mw_burnt": f"Μέσα σε καμένες εκτάσεις από το {first_fire} (MW)", "mw_near": f"Έως {near_m:g} m από καμένες εκτάσεις (MW)", "n_all": "Σταθμοί", "n_wet": f"Σταθμοί σε ζώνη πλημμύρας 1:{rp}", "n_deep": f"Σταθμοί σε βάθος {deep_m:g} m και άνω", "n_burnt": "Σταθμοί σε καμένες εκτάσεις", "n_near": f"Σταθμοί έως {near_m:g} m από καμένες εκτάσεις"}
    cols = ["mw_all", "mw_wet", "mw_deep", "mw_burnt", "mw_near", "n_all", "n_wet", "n_deep", "n_burnt", "n_near"]
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "flood_rp": rp,
        "deep_m": deep_m,
        "first_fire_year": first_fire,
        "near_m": near_m,
        "min_coverage": min_cov,
        "reference_month": ref["month"],
        "techs": tech_out,
        "stated": stated,
        "totals": {r["tech"]: {c: float(r[c]) for c in cols} for r in nat.to_dict("records")},
        "layers": layer_info,
        "checks": result_checks,
        "fire_layer": fire_info,
        "method": "Stations with an operating licence in the RAAEY geoportal. Wind farms are placed by their operating turbines with the capacity of each turbine; other stations by their mapped sites, sampled every 50 m, with the capacity spread evenly. A point counts in the flood zone when the JRC flood map pixel under it is wet (not permanent water), in deep water when its depth is at least the stated metres outside the JRC spurious-depth areas, and as burnt when it lies in an EFFIS burnt area since the first year. A station counts in a zone when any of its points does.",
    }
    nat_st = nat[nat["tech"].isin(stated)]
    teaser = {
        "techs": [[k, names[k]] for k in stated],
        "flood": [rp, deep_m],
        "fire": [first_fire, near_m],
        "total": {r["tech"]: [round(float(r[c]), 1) if c.startswith("mw") else int(r[c]) for c in cols] for r in nat_st.to_dict("records")},
        "r": {code: {r["tech"]: [round(float(r[c]), 1) if c.startswith("mw") else int(r[c]) for c in cols] for r in g.to_dict("records")} for code, g in rt[rt["tech"].isin(stated)].groupby("region_code")},
    }
    sources = {
        "raaey": {"name": ra["name"], "url": ra["wfs"], "layers": {ly: {"url": wfs_url(ra, ly), **layer_info[ly]} for ly in layers}},
        "reference": {"name": ref["name"], "url": ref["url"]},
        "external": [{"name": ex["name"], "url": ex["url"]} for ex in cfg.get("external", [])],
        "flood": {"name": fc["name"], "url": fc["base_url"], "doi": fc.get("doi"), "licence": fc.get("licence"), "sha256": {k: digests[k] for k in (f"rp{rp}", "permanent", "spurious")}},
        "effis": {"name": ef["name"], "url": ef["url"], "licence": ef.get("licence"), "sha256": digests["effis"]},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "admin": {"name": ad["name"], "url": ad["url"], "sha256": digests["admin"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    nat_md = nat_st[["tech_name", "mw_all", "mw_wet", "mw_deep", "mw_burnt", "mw_near", "n_all"]].rename(columns={"tech_name": "Technology", "mw_all": "Operating (MW)", "mw_wet": f"{rp}-year zone (MW)", "mw_deep": "Deep water (MW)", "mw_burnt": "Burnt (MW)", "mw_near": f"Within {near_m:g} m of burnt (MW)", "n_all": "Stations"})
    (out_dir / "report.md").write_text(report(summary, nat_md), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    cov = pd.DataFrame(tech_out).rename(columns={"key": "Κωδικός", "name": "Τεχνολογία", "mw": "Γεωπύλη ΡΑΑΕΥ, σε λειτουργία (MW)", "reference_mw": f"ΔΑΠΕΕΠ, {ref['month']} (MW)", "coverage": "Κάλυψη", "stated": f"Δηλώνεται (κάλυψη τουλάχιστον {min_cov:.0%})"})
    notes = pd.DataFrame({"Σημείωση": [
        "Μέτρηση έκθεσης, όχι εκτίμηση ζημιάς.",
        "Σταθμοί με άδεια λειτουργίας στον Γεωπληροφοριακό Χάρτη της ΡΑΑΕΥ. Οι θερμικοί σταθμοί και τα μεγάλα υδροηλεκτρικά δεν περιλαμβάνονται στον χάρτη και δεν μετρώνται εδώ.",
        f"Μια τεχνολογία δηλώνεται μόνο όταν η ισχύς της στον χάρτη φτάνει τουλάχιστον το {min_cov:.0%} της ισχύος που δίνει ο ΔΑΠΕΕΠ για όλη τη χώρα ({ref['month']}). Οι υπόλοιπες εμφανίζονται στο φύλλο «Μερική κάλυψη» και αφορούν μόνο τους αδειοδοτημένους σταθμούς.",
        *[f"Κάλυψη πάνω από 100% σημαίνει ότι ο χάρτης έχει περισσότερη ισχύ από όση καταγράφει ο ΔΑΠΕΕΠ. {next(t['name'] for t in techs if t['key'] == ex['tech'])}: η ισχύς συγκρίνεται και με: {ex['name']} ({gr_num(float(ex['mw']))} MW, όριο διαφοράς {float(ex['tolerance']):.0%})." for ex in cfg.get("external", [])],
        "Τα αιολικά τοποθετούνται με τις ανεμογεννήτριές τους· οι άλλοι σταθμοί με τον χώρο τους, με την ισχύ μοιρασμένη ομοιόμορφα.",
        f"Πλημμύρα: ζώνη {rp} ετών του JRC (EFAS, έκδοση 3), χωρίς τα μόνιμα νερά· βάθος {deep_m:g} m και άνω εκτός των περιοχών που το JRC σημειώνει ως αναξιόπιστες.",
        f"Πυρκαγιές: καμένες εκτάσεις EFFIS από το {first_fire}, και απόσταση έως {near_m:g} m από αυτές.",
        "Τα αποτελέσματα δίνονται μόνο ανά Περιφέρεια· οι θέσεις των σταθμών δεν δημοσιεύονται (άρθρο 5(4) της πρότασης Κανονισμού).",
    ]})
    with pd.ExcelWriter(out_dir / "energy.xlsx") as xw:
        main = rt[rt["tech"].isin(stated)].sort_values(["region_code", "tech"])
        main[["region_code", "region", "tech_name"] + cols].rename(columns=hd).to_excel(xw, sheet_name="Περιφέρειες", index=False)
        nat_st[["tech_name"] + cols].rename(columns=hd).to_excel(xw, sheet_name="Ελλάδα", index=False)
        part = rt[~rt["tech"].isin(stated)].sort_values(["region_code", "tech"])
        if len(part):
            part[["region_code", "region", "tech_name"] + cols].rename(columns=hd).to_excel(xw, sheet_name="Μερική κάλυψη", index=False)
        cov.to_excel(xw, sheet_name="Έλεγχος ΔΑΠΕΕΠ", index=False)
        pd.DataFrame(result_checks).rename(columns={"check": "Έλεγχος", "thrive": "THRIVE", "reference": "Αναφορά", "difference_rel": "Σχετική διαφορά", "tolerance": "Όριο", "passed": "Πέρασε"}).to_excel(xw, sheet_name="Έλεγχοι", index=False)
        notes.to_excel(xw, sheet_name="Σημειώσεις", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)] + [{"Πηγή": ex["name"], "Διεύθυνση": ex["url"]} for ex in cfg.get("external", [])]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
