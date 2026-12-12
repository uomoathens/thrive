import json
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("rasterio")
pytest.importorskip("scipy")

from thrive.data.buildings import census_table, run


def shapefile_zip(gdf, path: Path, stem: str):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        gdf.to_file(Path(tmp) / f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for p in Path(tmp).iterdir():
                z.write(p, f"folder/{p.name}")


def raster(path: Path, data: np.ndarray, x0: float, y1: float, res: float, dtype: str, crs: str = "EPSG:3035", nodata=None):
    import rasterio
    from rasterio.transform import from_origin

    with rasterio.open(path, "w", driver="GTiff", height=data.shape[0], width=data.shape[1], count=1, dtype=dtype, crs=crs, transform=from_origin(x0, y1, res, res), nodata=nodata) as dst:
        dst.write(data.astype(dtype), 1)


def census_xlsx(path: Path, rows: list[tuple[str, int, int, int]]):
    head = [[None] * 36 for _ in range(8)]
    head[4][:4] = ["Επίπεδο διοικητικής διαίρεσης", "Γεωγραφικός κωδικός", "Περιγραφή", "Σύνολο κτιρίων"]
    body = [["0", None, "ΣΥΝΟΛΟ ΧΩΡΑΣ", sum(r[1] for r in rows)] + [0] * 32]
    for code, total, excl, mixed in rows:
        line = ["5", f"111{code}", f"ΔΗΜΟΣ {code}", total] + [0] * 32
        line[5], line[21] = excl, mixed
        body.append(line)
    pd.DataFrame(head + body).to_excel(path, header=False, index=False)


def setup(tmp_path: Path, census_rows=None, ghs_crs: str = "EPSG:3035"):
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
    cp_ = tmp_path / "census.xlsx"
    census_xlsx(cp_, census_rows or [("0001", 100, 60, 20), ("0002", 60, 45, 5)])
    total = np.zeros((30, 60), dtype="float32")
    nres = np.zeros((30, 60), dtype="float32")
    total[10:20, 10:15] = 1000
    total[10:20, 15:20] = 1000
    nres[10:20, 15:20] = 400
    total[10:20, 30:40] = 500
    total[10:20, 0:10] = 300
    if ghs_crs == "EPSG:3035":
        raster(tmp_path / "total.tif", total, 4999000, 2002000, 100, "float32", nodata=-200)
        raster(tmp_path / "nres.tif", nres, 4999000, 2002000, 100, "float32", nodata=-200)
    else:
        from pyproj import Transformer

        x0, y1 = Transformer.from_crs(3035, ghs_crs, always_xy=True).transform(4999000, 2002000)
        x0, y1 = round(x0, -2), round(y1, -2)
        raster(tmp_path / "total.tif", total, x0, y1, 100, "float32", crs=ghs_crs, nodata=-200)
        raster(tmp_path / "nres.tif", nres, x0, y1, 100, "float32", crs=ghs_crs, nodata=-200)
    with zipfile.ZipFile(tmp_path / "total.zip", "w") as z:
        z.write(tmp_path / "total.tif", "GHS_TOTAL.tif")
    d100 = np.zeros((10, 40), dtype="float32")
    d100[:, 0:5] = 2.0
    d100[:, 5:10] = 0.5
    d500 = d100.copy()
    d500[:, 10:15] = 0.5
    raster(tmp_path / "rp100.tif", d100, 5000000, 2001000, 100, "float32")
    raster(tmp_path / "rp500.tif", d500, 5000000, 2001000, 100, "float32")
    raster(tmp_path / "perm.tif", np.zeros((10, 40)), 5000000, 2001000, 100, "float32")
    raster(tmp_path / "spur.tif", np.zeros((10, 40)), 5000000, 2001000, 100, "float32")
    fires = gpd.GeoDataFrame({"id": ["1", "2"], "FIREDATE": ["2021-08-03 10:00:00", "2012-07-01 10:00:00"]}, geometry=[box(5002000, 2000000, 5002500, 2001000), box(5003000, 2000000, 5004000, 2001000)], crs=3035).to_crs(4326)
    fz = tmp_path / "effis.zip"
    shapefile_zip(fires, fz, "modis.ba.poly")
    cfg = (Path(__file__).resolve().parents[1] / "config" / "buildings.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2").replace("strip_cells = 20", "strip_cells = 3")
    for h in ("b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174", "7bca25fef57294a7b9a75531658d530187622e03e084460082de3d6be79d5534", "8e03feb5834172765b7a45d505ccec62c1753ef3e7ebcafe47624886e06c7330"):
        cfg = cfg.replace(f'sha256 = "{h}"\n', "")
    cfg = cfg.replace("flood_ha_main = 556115", "flood_ha_main = 100").replace("flood_ha_rare = 600305", "flood_ha_rare = 150")
    cp = tmp_path / "buildings.toml"
    cp.write_text(cfg, encoding="utf-8")
    kw = {"ghs_paths": {"total": tmp_path / "total.zip", "nres": tmp_path / "nres.tif"}, "flood_paths": {"rp100": tmp_path / "rp100.tif", "rp500": tmp_path / "rp500.tif", "permanent": tmp_path / "perm.tif", "spurious": tmp_path / "spur.tif"}, "effis_path": fz, "munis_path": mz, "admin_path": ap, "census_path": cp_}
    return cp, kw


def test_the_census_table_gives_residential_buildings_as_exclusive_plus_mixed(tmp_path):
    p = tmp_path / "c.xlsx"
    census_xlsx(p, [("0001", 100, 60, 20), ("0002", 60, 45, 5)])
    t = census_table(p, {"first_row": 8, "total_column": 3, "residential_columns": [5, 21]})
    assert t.loc["0001", "buildings_res"] == 80 and t.loc["0001", "buildings_nres"] == 20
    assert t.loc["0002", "buildings"] == 60


def test_run_counts_built_up_surface_in_each_zone_and_states_the_split(tmp_path):
    cp, kw = setup(tmp_path)
    out = tmp_path / "out"
    s = run(cp, out, **kw)
    t = s["totals"]
    assert t["res_all"] == pytest.approx(130000.0) and t["nres_all"] == pytest.approx(20000.0)
    assert t["res_wet"] == pytest.approx(80000.0) and t["res_deep"] == pytest.approx(50000.0) and t["res_rare"] == pytest.approx(80000.0)
    assert t["nres_wet"] == pytest.approx(20000.0) and t["nres_deep"] == pytest.approx(0.0)
    assert t["res_burnt"] == pytest.approx(25000.0) and t["tot_burnt"] == pytest.approx(25000.0)
    assert s["split_stated"] is True
    assert all(c["passed"] for c in s["checks"])
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["kinds"] == ["res", "nres", "tot"]
    assert teaser["m"]["0001"][:5] == [80000, 80000, 80000, 50000, 0]
    assert teaser["m"]["0002"][:5] == [50000, 0, 0, 0, 25000]
    book = pd.read_excel(out / "buildings.xlsx", sheet_name=None)
    assert set(book) >= {"Δήμοι", "Περιφερειακές Ενότητες", "Περιφέρειες", "Απογραφή Κτιρίων", "Έλεγχοι", "Σημειώσεις", "Πηγές"}
    dm = book["Δήμοι"].set_index("Κωδικός Δήμου (ΕΛΣΤΑΤ)")
    assert dm.loc[1, "Άλλες χρήσεις, σε ζώνη πλημμύρας 1:100 (m²)"] == pytest.approx(20000.0)
    assert dm.loc[1, "Ποσοστό σε ζώνη πλημμύρας 1:100 (%)"] == pytest.approx(100.0)
    assert dm.loc[2, "Ποσοστό σε καμένες εκτάσεις από το 2016 (%)"] == pytest.approx(50.0)
    for f in ("report.md", "summary.json", "sources.json", "checks.json", "preflight.json"):
        assert (out / f).exists()


def test_only_the_total_is_stated_when_the_split_does_not_follow_the_census(tmp_path):
    cp, kw = setup(tmp_path, census_rows=[("0001", 100, 75, 5), ("0002", 90, 40, 10)])
    s = run(cp, tmp_path / "out", **kw)
    assert s["split_stated"] is False
    teaser = json.loads((tmp_path / "out" / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["kinds"] == ["tot"]
    book = pd.read_excel(tmp_path / "out" / "buildings.xlsx", sheet_name=None)
    assert "Χωρίς επαλήθευση" in book
    assert not any(c.startswith("Κατοικίες") for c in book["Δήμοι"].columns)


def test_run_stops_when_the_total_does_not_follow_the_census(tmp_path):
    cp, kw = setup(tmp_path, census_rows=[("0001", 50, 40, 0), ("0002", 90, 80, 0)])
    with pytest.raises(ValueError, match="Spearman"):
        run(cp, tmp_path / "out", **kw)


def test_a_mollweide_grid_keeps_the_surface_it_places_in_the_municipalities(tmp_path):
    import rasterio
    from pyproj import Transformer
    from shapely.geometry import box
    from shapely.ops import transform

    cp, kw = setup(tmp_path, ghs_crs="ESRI:54009")
    cp.write_text(cp.read_text(encoding="utf-8").replace("outside_share_max = 0.03", "outside_share_max = 1.0"), encoding="utf-8")
    s = run(cp, tmp_path / "out", **kw)
    assert "54009" in s["built_crs"] or "mollweide" in s["built_crs"].lower()
    to = Transformer.from_crs(3035, "ESRI:54009", always_xy=True).transform
    land = transform(to, box(5000000, 2000000, 5004000, 2001000))
    with rasterio.open(tmp_path / "total.tif") as ds:
        a = ds.read(1)
        expected = 0.0
        for r in range(ds.height):
            for c in range(ds.width):
                if a[r, c] > 0:
                    x0, y1 = ds.transform.c + c * ds.transform.a, ds.transform.f + r * ds.transform.e
                    cell = box(x0, y1 - 100, x0 + 100, y1)
                    expected += a[r, c] * cell.intersection(land).area / cell.area
    assert s["totals"]["tot_all"] == pytest.approx(expected, rel=0.01)
