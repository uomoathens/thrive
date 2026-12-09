import json
import pathlib
import tempfile
import tomllib
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from thrive.data.download import Fetcher, fetch, fetch_to_file, sha256
from thrive.data.phase_b import grid_cells, grid_source
from thrive.data.phase_c import burnt_by_region, fire_polygons, region_polygons


def load_config(path: Path) -> dict:
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


def municipalities(zip_path: Path, cfg: dict, crs: int):
    import geopandas as gpd

    with tempfile.TemporaryDirectory() as tmp:
        stem = None
        with zipfile.ZipFile(zip_path) as z:
            for n in z.namelist():
                if n.endswith("/"):
                    continue
                p = pathlib.Path(n)
                if p.suffix.lower() in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
                    (Path(tmp) / p.name).write_bytes(z.read(n))
                    if p.suffix.lower() == ".shp":
                        stem = p.stem
        if stem is None:
            raise ValueError("the archive of the municipalities holds no shapefile")
        gdf = gpd.read_file(Path(tmp) / f"{stem}.shp")
    if gdf.crs is None:
        gdf = gdf.set_crs(int(cfg.get("crs_fallback", 2100)))
    for f in (cfg["code"], cfg["name_field"]):
        if f not in gdf.columns:
            raise ValueError(f"the municipalities have no field {f}; fields: {list(gdf.columns)}")
    out = gpd.GeoDataFrame({
        "code": gdf[cfg["code"]].astype(str).str.strip().str.zfill(4).to_numpy(),
        "name": gdf[cfg["name_field"]].astype(str).str.strip().to_numpy(),
    }, geometry=gdf.geometry.to_numpy(), crs=gdf.crs).to_crs(crs)
    out["geometry"] = out.geometry.make_valid()
    out = out.dissolve(by=["code", "name"]).reset_index()
    out["area_ha"] = out.geometry.area / 1e4
    return out


def pieces(cells, munis):
    import geopandas as gpd

    cells = cells[["cell_id", "population", "older", "geometry"]]
    land = gpd.overlay(cells, munis[["code", "geometry"]], how="intersection", keep_geom_type=True)
    land["land_m2"] = land.geometry.area
    total = land.groupby("cell_id")["land_m2"].sum().rename("cell_land_m2")
    land = land.merge(total, left_on="cell_id", right_index=True)
    land = land[land["cell_land_m2"] > 0].reset_index(drop=True)
    land["piece_id"] = range(len(land))
    return gpd.GeoDataFrame(land, geometry="geometry", crs=cells.crs)


def burnt_pieces(land, fires):
    import geopandas as gpd

    hit = gpd.overlay(land[["piece_id", "cell_id", "code", "population", "older", "cell_land_m2", "geometry"]], fires[["fire_id", "fire_date", "fire_year", "geometry"]], how="intersection", keep_geom_type=True)
    hit["burnt_m2"] = hit.geometry.area
    hit = hit[hit["burnt_m2"] > 0].copy()
    hit["residents"] = hit["population"] * hit["burnt_m2"] / hit["cell_land_m2"]
    hit["older_in"] = hit["older"] * hit["burnt_m2"] / hit["cell_land_m2"]
    return hit


def union_pieces(land, hit):
    import geopandas as gpd

    if hit.empty:
        return pd.DataFrame(columns=["piece_id", "code", "burnt_m2", "residents", "older_in"])
    u = hit[["piece_id", "geometry"]].dissolve(by="piece_id").reset_index()
    u["burnt_m2"] = u.geometry.area
    u = u.merge(land[["piece_id", "code", "population", "older", "cell_land_m2"]], on="piece_id")
    u["residents"] = u["population"] * u["burnt_m2"] / u["cell_land_m2"]
    u["older_in"] = u["older"] * u["burnt_m2"] / u["cell_land_m2"]
    return pd.DataFrame(u.drop(columns="geometry"))


def fire_area(munis, fires):
    import geopandas as gpd

    a = gpd.overlay(munis[["code", "geometry"]], fires[["fire_id", "fire_date", "fire_year", "geometry"]], how="intersection", keep_geom_type=True)
    a["burnt_m2"] = a.geometry.area
    a = a[a["burnt_m2"] > 0].copy()
    if a.empty:
        return a, pd.Series(dtype=float)
    u = a[["code", "geometry"]].dissolve(by="code")
    return a, (u.geometry.area / 1e4).rename("burnt_ha")


def by_municipality(munis, land, area, union_ha, union) -> pd.DataFrame:
    base = munis[["code", "name", "area_ha"]].copy()
    w = land.assign(p=land["population"] * land["land_m2"] / land["cell_land_m2"], o=land["older"] * land["land_m2"] / land["cell_land_m2"])
    grid = w.groupby("code").agg(residents_grid=("p", "sum"), older_grid=("o", "sum"))
    u = union.groupby("code").agg(residents_burnt=("residents", "sum"), older_burnt=("older_in", "sum")) if len(union) else pd.DataFrame(columns=["residents_burnt", "older_burnt"])
    fires = area.groupby("code")["fire_id"].nunique().rename("fires") if len(area) else pd.Series(dtype=int, name="fires")
    out = base.merge(grid, left_on="code", right_index=True, how="left").merge(union_ha, left_on="code", right_index=True, how="left")
    out = out.merge(u, left_on="code", right_index=True, how="left").merge(fires, left_on="code", right_index=True, how="left")
    out = out.fillna({"residents_grid": 0.0, "older_grid": 0.0, "burnt_ha": 0.0, "residents_burnt": 0.0, "older_burnt": 0.0, "fires": 0})
    out["burnt_share_pct"] = 100.0 * out["burnt_ha"] / out["area_ha"]
    out["fires"] = out["fires"].astype(int)
    return out.sort_values(["residents_burnt", "burnt_ha"], ascending=False).reset_index(drop=True)


def by_year(area, hit) -> pd.DataFrame:
    cols = ["year", "fires", "burnt_ha", "residents", "older"]
    if len(area) == 0:
        return pd.DataFrame(columns=cols)
    a = area.groupby("fire_year").agg(fires=("fire_id", "nunique"), burnt_ha=("burnt_m2", lambda s: s.sum() / 1e4))
    h = hit.groupby("fire_year").agg(residents=("residents", "sum"), older=("older_in", "sum")) if len(hit) else pd.DataFrame(columns=["residents", "older"])
    out = a.join(h, how="left").fillna({"residents": 0.0, "older": 0.0}).reset_index().rename(columns={"fire_year": "year"})
    out["year"] = out["year"].astype(int)
    return out[cols]


def events(area, hit, munis, top: int) -> pd.DataFrame:
    cols = ["fire_id", "date", "year", "burnt_ha", "residents", "older", "main_code", "main_name", "municipalities"]
    if len(area) == 0:
        return pd.DataFrame(columns=cols)
    names = dict(zip(munis["code"], munis["name"]))
    res = hit.groupby("fire_id").agg(residents=("residents", "sum"), older=("older_in", "sum")) if len(hit) else pd.DataFrame(columns=["residents", "older"])
    rows = []
    for fid, g in area.groupby("fire_id"):
        per = g.groupby("code")["burnt_m2"].sum().sort_values(ascending=False)
        main = per.index[0]
        d = g["fire_date"].iloc[0]
        rows.append({
            "fire_id": fid,
            "date": pd.Timestamp(d).date().isoformat() if pd.notna(d) else "",
            "year": int(g["fire_year"].iloc[0]),
            "burnt_ha": per.sum() / 1e4,
            "residents": float(res["residents"].get(fid, 0.0)) if len(res) else 0.0,
            "older": float(res["older"].get(fid, 0.0)) if len(res) else 0.0,
            "main_code": main,
            "main_name": names.get(main, main),
            "municipalities": ", ".join(names.get(c, c) for c in per.index),
        })
    return pd.DataFrame(rows, columns=cols).sort_values("burnt_ha", ascending=False).head(top).reset_index(drop=True)


def burnt_check(fires, regions, cfg_val: dict, tolerance: float) -> pd.DataFrame:
    burnt = burnt_by_region(fires, regions)
    rows = []
    for item in cfg_val.get("burnt", []):
        sel = burnt[(burnt["region_id"] == item["region_id"]) & (burnt["year"] == int(item["year"]))]
        ha = float(sel["burnt_ha"].sum())
        ref = float(item["hectares"])
        rel = abs(ha - ref) / ref if ref else None
        rows.append({"region_id": item["region_id"], "year": int(item["year"]), "burnt_ha_thrive": ha, "burnt_ha_reference": ref, "difference_rel": rel, "within_tolerance": rel is not None and rel <= tolerance})
    return pd.DataFrame(rows)


def run(config_path: Path, out_dir: Path, fetcher: Fetcher = fetch, effis_path: Path | None = None, grid_path: Path | None = None, munis_path: Path | None = None) -> dict:
    cfg = load_config(config_path)
    ef, g, rg, mc, an, val = cfg["effis"], cfg["grid"], cfg["regions"], cfg["municipalities"], cfg["analysis"], cfg.get("validation", {})
    crs = int(an["crs"])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-fires-"))
    checks, digests = [], {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    nuts_bytes = check("GISCO NUTS 3 regions", rg["url"], lambda: fetcher(rg["url"]))
    paths = {}
    for key, label, url, given in (("effis", "EFFIS burnt areas", ef["url"], effis_path), ("grid", g["name"], g["url"], grid_path), ("munis", mc["name"], mc["url"], munis_path)):
        if given is None:
            p = work / Path(url.split("?")[0]).name
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
        else:
            paths[key] = Path(given)
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given), "ok": True, "error": None})
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    if mc.get("sha256") and digests["munis"] != mc["sha256"]:
        raise ValueError(f"the municipalities file has SHA-256 {digests['munis']}, expected {mc['sha256']}")
    regions = region_polygons(nuts_bytes, rg["country"], crs)
    munis = municipalities(paths["munis"], mc, crs)
    if len(munis) != int(mc["expected"]):
        raise ValueError(f"{len(munis)} municipalities found, expected {mc['expected']}")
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
    fires, fire_info = fire_polygons(layer_path, ef, regions, crs)
    first = int(ef["first_year"])
    fires = fires[fires["fire_year"].notna() & (fires["fire_year"] >= first)].copy()
    unparsed = fire_info["unparsed_dates"] / max(fire_info["features_in_box"], 1)
    if unparsed > float(ef["max_unparsed_share"]):
        raise ValueError(f"{fire_info['unparsed_dates']} of {fire_info['features_in_box']} fire dates could not be read")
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
    hit = burnt_pieces(land, fires)
    union = union_pieces(land, hit)
    area, union_ha = fire_area(munis, fires)
    dm = by_municipality(munis, land, area, union_ha, union)
    yr = by_year(area, hit)
    ev = events(area, hit, munis, int(an.get("top_events", 20)))
    chk = burnt_check(fires, regions, val, float(val.get("hectares_tolerance", 0.05)))
    if not chk.empty and not bool(chk["within_tolerance"].all()):
        bad = chk[~chk["within_tolerance"]]
        raise ValueError("burnt areas differ from the reference: " + "; ".join(f"{r.region_id} {r.year}: {r.burnt_ha_thrive:,.0f} ha against {r.burnt_ha_reference:,.0f} ha" for r in bad.itertuples()))
    years = [int(fires["fire_year"].min()), int(fires["fire_year"].max())] if len(fires) else [first, first]
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "years": years,
        "fires": int(area["fire_id"].nunique()) if len(area) else 0,
        "burnt_ha": float(union_ha.sum()) if len(union_ha) else 0.0,
        "residents_burnt": float(union["residents"].sum()) if len(union) else 0.0,
        "older_burnt": float(union["older_in"].sum()) if len(union) else 0.0,
        "residents_grid": grid_total,
        "municipalities": int(len(munis)),
        "municipalities_hit": int((dm["burnt_ha"] > 0).sum()),
        "grid": {"population": pop_col, "older": older_col, **grid_info},
        "fire_layer": fire_info,
        "check": chk.to_dict("records"),
        "method": "Residents are spread evenly over the land of each 1 km square of the census grid. A square counts with the share of its land inside a burnt area of EFFIS. A place burnt twice counts once in the totals, and once in each year.",
    }
    teaser = {
        "years": years,
        "burnt_ha": round(summary["burnt_ha"]),
        "residents": round(summary["residents_burnt"]),
        "older": round(summary["older_burnt"]),
        "hit": summary["municipalities_hit"],
        "m": {r.code: [round(r.burnt_ha), round(r.burnt_share_pct, 2), round(r.residents_burnt), round(r.older_burnt), int(r.fires)] for r in dm.itertuples()},
        "events": [[r.year, r.date, round(r.burnt_ha), round(r.residents), round(r.older), r.main_code] for r in ev.head(10).itertuples()],
        "by_year": [[int(r.year), int(r.fires), round(r.burnt_ha), round(r.residents)] for r in yr.itertuples()],
    }
    sources = {
        "effis": {"name": "Copernicus EFFIS, burnt areas", "url": ef["url"], "licence": ef.get("licence"), "sha256": digests["effis"]},
        "grid": {"name": g["name"], "url": g["url"], "sha256": digests["grid"]},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "regions": {"name": "Eurostat GISCO NUTS 2021, level 3", "url": rg["url"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with pd.ExcelWriter(out_dir / "fires.xlsx") as xw:
        dm.rename(columns={"code": "Κωδικός Δήμου (ΕΛΣΤΑΤ)", "name": "Δήμος", "area_ha": "Έκταση (ha)", "residents_grid": "Κάτοικοι (πλέγμα απογραφής)", "older_grid": "65 ετών και άνω (πλέγμα)", "burnt_ha": "Καμένη έκταση (ha)", "residents_burnt": "Κάτοικοι στις καμένες εκτάσεις", "older_burnt": "65 ετών και άνω στις καμένες εκτάσεις", "fires": "Πυρκαγιές", "burnt_share_pct": "Ποσοστό του Δήμου που κάηκε (%)"}).to_excel(xw, sheet_name="Δήμοι", index=False)
        yr.rename(columns={"year": "Έτος", "fires": "Πυρκαγιές", "burnt_ha": "Καμένη έκταση (ha)", "residents": "Κάτοικοι στις καμένες εκτάσεις", "older": "65 ετών και άνω"}).to_excel(xw, sheet_name="Ανά έτος", index=False)
        ev.rename(columns={"fire_id": "Κωδικός EFFIS", "date": "Ημερομηνία", "year": "Έτος", "burnt_ha": "Καμένη έκταση (ha)", "residents": "Κάτοικοι στην καμένη έκταση", "older": "65 ετών και άνω", "main_code": "Κωδικός κύριου Δήμου", "main_name": "Κύριος Δήμος", "municipalities": "Δήμοι"}).to_excel(xw, sheet_name="Μεγάλες πυρκαγιές", index=False)
        chk.to_excel(xw, sheet_name="Έλεγχος", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"], "SHA-256": v.get("sha256", "")} for k, v in sources.items() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
