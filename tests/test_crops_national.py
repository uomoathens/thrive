import json
import zipfile
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("rasterio")
pytest.importorskip("scipy")

from thrive.data.crops_national import Grid, eurostat_check, eurostat_rows, group_lookup, run

GROUPS = [
    {"key": "cereals", "name": "Σιτάρι και κριθάρι", "classes": [211, 212, 213], "eurostat_plus": ["C1110", "C1120", "C1300"], "eurostat_minus": []},
    {"key": "fodder", "name": "Κτηνοτροφικά φυτά", "classes": [250], "eurostat_plus": ["G0000"], "eurostat_minus": ["G3000"]},
]


def payload(values: dict, geos: list[str], year: int = 2022) -> dict:
    crops = sorted({c for _, c in values})
    index = {"crops": {c: i for i, c in enumerate(crops)}, "geo": {g: i for i, g in enumerate(geos)}, "time": {str(year): 0}}
    out = {}
    for (g, c), v in values.items():
        out[str(index["crops"][c] * len(geos) + index["geo"][g])] = v
    return {"id": ["crops", "geo", "time"], "size": [len(crops), len(geos), 1], "dimension": {d: {"category": {"index": index[d]}} for d in index}, "value": out, "updated": "2026-12-01"}


def test_a_crop_class_belongs_to_one_group_only():
    lut = group_lookup(GROUPS)
    assert lut[212] == 0 and lut[250] == 1 and lut[216] == -1
    with pytest.raises(ValueError):
        group_lookup(GROUPS + [{"key": "x", "name": "x", "classes": [213]}])


def test_eurostat_areas_add_and_subtract_the_listed_crops():
    stat = eurostat_rows(payload({("EL", "C1110"): 10.0, ("EL", "C1120"): 20.0, ("EL", "C1300"): 5.0, ("EL", "G0000"): 30.0, ("EL", "G3000"): 10.0}, ["EL"]))
    chk = eurostat_check({("EL", "cereals"): 35000.0, ("EL", "fodder"): 40000.0}, stat, GROUPS, ["EL"], 2022, 0.35).set_index("group")
    assert chk.loc["cereals", "eurostat_ha"] == pytest.approx(35000.0) and bool(chk.loc["cereals", "within"])
    assert chk.loc["fodder", "eurostat_ha"] == pytest.approx(20000.0) and not bool(chk.loc["fodder", "within"])


def test_a_missing_eurostat_value_never_passes():
    stat = eurostat_rows(payload({("EL", "C1110"): 10.0, ("EL", "C1120"): 20.0}, ["EL"]))
    chk = eurostat_check({("EL", "cereals"): 30000.0}, stat, GROUPS, ["EL"], 2022, 0.35).set_index("group")
    assert chk.loc["cereals", "eurostat_ha"] is None and not bool(chk.loc["cereals", "within"])


def test_the_grid_finds_the_square_of_a_point_and_its_centre():
    g = Grid((5000250.0, 2000100.0, 5003900.0, 2001900.0), 1000)
    assert (g.x0, g.y1, g.cols, g.rows) == (5000000.0, 2002000.0, 4, 2)
    idx = g.index(np.array([5000005.0, 5003995.0]), np.array([2001995.0, 2000005.0]))
    assert idx.tolist() == [0, 7]
    x, y = g.centres(idx)
    assert x.tolist() == [5000500.0, 5003500.0] and y.tolist() == [2001500.0, 2000500.0]


def shapefile_zip(gdf, path: Path, stem: str):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        gdf.to_file(Path(tmp) / f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for p in Path(tmp).iterdir():
                z.write(p, f"folder/{p.name}")


def raster(path: Path, data: np.ndarray, x0: float, y1: float, res: float, dtype: str):
    import rasterio
    from rasterio.transform import from_origin

    with rasterio.open(path, "w", driver="GTiff", height=data.shape[0], width=data.shape[1], count=1, dtype=dtype, crs="EPSG:3035", transform=from_origin(x0, y1, res, res)) as dst:
        dst.write(data.astype(dtype), 1)


def tmax_file(path: Path, year: int, nan_cols: tuple = ()):
    import rasterio
    from rasterio.transform import from_origin

    n = (date(year, 12, 31) - date(year, 1, 1)).days + 1
    data = np.full((n, 3, 6), 30.0, dtype="float32")
    s = (date(year, 6, 1) - date(year, 1, 1)).days
    data[s : s + 15, :, :3] = 40.0
    for c in nan_cols:
        data[:, :, c] = np.nan
    with rasterio.open(path, "w", driver="GTiff", height=3, width=6, count=n, dtype="float32", crs="EPSG:3035", transform=from_origin(4996000, 2004000, 2000, 2000), nodata=np.nan) as dst:
        dst.write(data)
        dst.update_tags(**{"NETCDF_DIM_time_VALUES": "{" + ",".join(str(i) for i in range(n)) + "}", "time#units": f"days since {year}-01-01"})


def setup(tmp_path: Path, strip_rows: int = 30, flood_ha: float = 100.0, nan_cols: tuple = (), max_km: float = 40, el61_maize: float = 0.05):
    import geopandas as gpd
    from shapely.geometry import box

    munis = gpd.GeoDataFrame({"CODE": ["0001", "0002"], "NAME_GR": ["ΔΗΜΟΣ Α", "ΔΗΜΟΣ Β"]}, geometry=[box(5000000, 2000000, 5002000, 2001000), box(5002000, 2000000, 5004000, 2001000)], crs=3035).to_crs(2100)
    mz = tmp_path / "munis.zip"
    shapefile_zip(munis, mz, "Municipalities2021")
    admin = pd.DataFrame([
        ["1", "3", "1", "31", "", "ΠΕΡΙΦΕΡΕΙΑ ΔΟΚΙΜΗΣ", "100"],
        ["2", "4", "1", "31", "00", "ΠΕΡΙΦΕΡΕΙΑΚΗ ΕΝΟΤΗΤΑ ΔΟΚΙΜΗΣ", "100"],
        ["3", "5", "1", "31", "0001", "ΔΗΜΟΣ Α", "60"],
        ["4", "5", "1", "31", "0002", "ΔΗΜΟΣ Β", "40"],
    ], columns=["Α/Α", "Επίπεδο", "NUTS1", "NUTS2", "Κωδικός", "Περιγραφή", "Πληθυσμός"])
    ap = tmp_path / "admin.xlsx"
    admin.to_excel(ap, index=False)
    nuts = gpd.GeoDataFrame({"NUTS_ID": ["EL61"], "NAME_LATN": ["Test"]}, geometry=[box(4999000, 1999000, 5005000, 2002000)], crs=3035).to_crs(4326)
    nuts_bytes = nuts.to_json().encode()
    crop = np.full((100, 400), 500, dtype="uint16")
    crop[:, 0:100] = 230
    crop[:, 100:200] = 216
    crop[:, 200:300] = 211
    tile = tmp_path / "EU27_Final_Filtered_Map_Masked_Map1_EPSG3035-0000000000-0000000000.tif"
    raster(tile, crop, 5000000, 2001000, 10, "uint16")
    depth = np.zeros((10, 40), dtype="float32")
    depth[:, 0:5] = 2.0
    depth[:, 5:10] = 0.5
    rp = tmp_path / "Europe_RP100_filled_depth.tif"
    raster(rp, depth, 5000000, 2001000, 100, "float32")
    perm = tmp_path / "Europe_permanent_water_bodies.tif"
    raster(perm, np.zeros((10, 40)), 5000000, 2001000, 100, "float32")
    spur = tmp_path / "Europe_spurious_depth_areas.tif"
    raster(spur, np.zeros((10, 40)), 5000000, 2001000, 100, "float32")
    fires = gpd.GeoDataFrame({"id": ["1", "2"], "FIREDATE": ["2021-08-03 10:00:00", "2012-07-01 10:00:00"]}, geometry=[box(5002000, 2000000, 5002500, 2001000), box(5003000, 2000000, 5004000, 2001000)], crs=3035).to_crs(4326)
    fz = tmp_path / "effis.zip"
    shapefile_zip(fires, fz, "modis.ba.poly")
    years = {}
    for y in range(2019, 2024):
        p = tmp_path / f"tmax_{y}.tif"
        tmax_file(p, y, nan_cols)
        years[y] = p
    stat = payload({
        ("EL", "I2300"): 0.1, ("EL61", "I2300"): 0.1,
        ("EL", "C1500"): 0.05, ("EL61", "C1500"): el61_maize, ("EL", "G3000"): 0.05, ("EL61", "G3000"): 0.05,
        ("EL", "C1110"): 0.02, ("EL", "C1120"): 0.02, ("EL", "C1300"): 0.01,
        ("EL", "I1120"): 0.1,
    }, ["EL", "EL61"])
    stat_bytes = json.dumps(stat).encode()
    cfg = (Path(__file__).resolve().parents[1] / "config" / "crops-national.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2").replace("strip_rows = 512", f"strip_rows = {strip_rows}")
    cfg = cfg.replace('sha256 = "b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174"\n', "").replace('sha256 = "7bca25fef57294a7b9a75531658d530187622e03e084460082de3d6be79d5534"\n', "")
    cfg = cfg.replace("max_nearest_km = 40", f"max_nearest_km = {max_km}")
    cfg = cfg.replace("flood_ha = 556115", f"flood_ha = {flood_ha}").replace("hectares = 97064.7", "hectares = 100").replace("hectares = 32631.0", "hectares = 100")
    cp = tmp_path / "crops-national.toml"
    cp.write_text(cfg, encoding="utf-8")

    def fetcher(url):
        return stat_bytes if url.startswith("https://ec.europa.eu/eurostat/") else nuts_bytes

    kw = {"fetcher": fetcher, "tile_paths": [tile], "flood_paths": {"rp100": rp, "permanent": perm, "spurious": spur}, "effis_path": fz, "munis_path": mz, "admin_path": ap, "year_paths": years}
    return cp, kw


def test_run_counts_each_crop_in_each_hazard_and_states_only_what_eurostat_confirms(tmp_path):
    cp, kw = setup(tmp_path)
    out = tmp_path / "out"
    s = run(cp, out, **kw)
    assert s["stated"] == ["maize", "cotton"]
    groups = {g["key"]: g for g in s["groups"]}
    assert groups["cereals"]["ratio"] == pytest.approx(2.0) and not groups["cereals"]["stated"]
    assert groups["sunflower"]["ratio"] == pytest.approx(0.0) and not groups["sunflower"]["stated"]
    assert groups["fodder"]["eurostat_ha"] is None and not groups["fodder"]["stated"]
    t = s["totals"]
    assert [round(t["cotton"][m], 6) for m in ("ha", "wet", "deep", "burnt", "hot")] == [100.0, 100.0, 50.0, 0.0, 100.0]
    assert [round(t["maize"][m], 6) for m in ("ha", "wet", "deep", "burnt", "hot")] == [100.0, 0.0, 0.0, 0.0, 100.0]
    assert [round(t["cereals"][m], 6) for m in ("ha", "wet", "deep", "burnt", "hot")] == [100.0, 0.0, 0.0, 50.0, 0.0]
    assert s["heat_years"] == [2019, 2020, 2021, 2022, 2023]
    assert all(c["passed"] for c in s["checks"])
    land = next(c for c in s["checks"] if c["check"].startswith("Land of the municipalities"))
    assert land["thrive"] == pytest.approx(400.0) and land["reference"] == pytest.approx(400.0, rel=1e-6)
    burnt = next(c for c in s["checks"] if c["check"].startswith("Land burnt"))
    assert burnt["thrive"] == pytest.approx(50.0)
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["groups"] == [["maize", "Καλαμπόκι"], ["cotton", "Βαμβάκι (κλάση βιομηχανικών φυτών)"]]
    assert teaser["m"]["0001"] == [100, 0, 0, 0, 100, 100, 100, 50, 0, 100]
    assert teaser["m"]["0002"] == [0] * 10
    book = pd.read_excel(out / "crops-national.xlsx", sheet_name=None)
    assert set(book) >= {"Δήμοι", "Περιφερειακές Ενότητες", "Περιφέρειες", "Καύσωνας ανά έτος", "Έλεγχος Eurostat", "Χωρίς επαλήθευση", "Έλεγχοι", "Σημειώσεις", "Πηγές"}
    dm = book["Δήμοι"].set_index("Κωδικός Δήμου (ΕΛΣΤΑΤ)")
    assert dm.loc[1, "Βαμβάκι (κλάση βιομηχανικών φυτών), σε ζώνη πλημμύρας 1:100 (ha)"] == pytest.approx(100.0)
    assert dm.loc[1, "Ποσοστό σε ζώνη πλημμύρας 1:100 (%)"] == pytest.approx(50.0)
    assert dm.loc[1, "Περιφερειακή Ενότητα"] == "ΠΕΡΙΦΕΡΕΙΑΚΗ ΕΝΟΤΗΤΑ ΔΟΚΙΜΗΣ"
    assert not any("Σιτάρι" in c for c in dm.columns)
    yr = book["Καύσωνας ανά έτος"]
    assert yr["Καλαμπόκι, ha με τουλάχιστον 10 ημέρες στους 37 °C"].tolist() == [100.0] * 5
    for f in ("report.md", "summary.json", "sources.json", "checks.json", "preflight.json"):
        assert (out / f).exists()


def test_strips_of_any_height_give_the_same_counts(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a, kw = setup(tmp_path / "a", strip_rows=7)
    b, kwb = setup(tmp_path / "b", strip_rows=512)
    sa = run(a, tmp_path / "a" / "out", **kw)
    sb = run(b, tmp_path / "b" / "out", **kwb)
    assert sa["totals"] == sb["totals"]


def test_run_stops_when_the_flood_zone_does_not_match_the_flood_study(tmp_path):
    cp, kw = setup(tmp_path, flood_ha=200.0)
    with pytest.raises(ValueError, match="checks failed"):
        run(cp, tmp_path / "out", **kw)
    checks = json.loads((tmp_path / "out" / "checks.json").read_text(encoding="utf-8"))
    assert any(not c["passed"] and "flood zone" in c["check"] for c in checks)


def test_a_square_far_from_any_temperature_pixel_is_left_without_heat_data(tmp_path):
    cp, kw = setup(tmp_path, nan_cols=(3, 4, 5), max_km=1)
    s = run(cp, tmp_path / "out", **kw)
    assert s["no_heat_ha"] == pytest.approx(100.0) and s["no_heat_squares"] == 1
    assert s["totals"]["cereals"]["hot"] == 0.0 and s["totals"]["cotton"]["hot"] == pytest.approx(100.0)
    check = next(c for c in s["checks"] if "without heat data" in c["check"])
    assert check["passed"] and check["thrive"] == 0.0


def test_run_stops_when_stated_crop_land_has_no_heat_data(tmp_path):
    cp, kw = setup(tmp_path, nan_cols=(0, 1, 2), max_km=1)
    with pytest.raises(ValueError, match="without heat data"):
        run(cp, tmp_path / "out", **kw)


def test_a_crop_that_fails_the_regional_eurostat_check_is_left_empty_there(tmp_path):
    cp, kw = setup(tmp_path, el61_maize=0.25)
    out = tmp_path / "out"
    s = run(cp, out, **kw)
    assert s["stated"] == ["maize", "cotton"]
    assert s["verified_regions"] == {"maize": [], "cotton": ["EL61"]}
    assert s["verified_share"]["maize"] == 0.0 and s["verified_share"]["cotton"] == 1.0
    assert s["totals"]["maize"]["ha"] == 0.0 and s["map_totals"]["maize"]["ha"] == pytest.approx(100.0)
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["m"]["0001"][:5] == [None] * 5 and teaser["m"]["0001"][5:] == [100, 100, 50, 0, 100]
    book = pd.read_excel(out / "crops-national.xlsx", sheet_name=None)
    dm = book["Δήμοι"].set_index("Κωδικός Δήμου (ΕΛΣΤΑΤ)")
    assert pd.isna(dm.loc[1, "Καλαμπόκι, εκτάρια"]) and dm.loc[1, "Όλες οι επαληθευμένες καλλιέργειες, εκτάρια"] == pytest.approx(100.0)
    un = book["Χωρίς επαλήθευση"]
    row = un[un["Καλλιέργεια"] == "Καλαμπόκι"].iloc[0]
    assert row["Λόγος"] == "Περιφερειακός έλεγχος Eurostat" and row["Εκτάρια"] == pytest.approx(100.0)
