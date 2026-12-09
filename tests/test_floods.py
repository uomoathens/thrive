import json
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("rasterio")

from thrive.data.floods import exposure, flood_masks, monotonic_check, pixel_areas, run, scenario_table


def test_pixel_areas_on_the_sphere_shrink_towards_the_pole():
    from rasterio.crs import CRS
    from rasterio.transform import from_origin

    tr = from_origin(20.0, 40.0, 3 / 3600, 3 / 3600)
    a = pixel_areas(tr, 2, CRS.from_epsg(4326))
    assert a[0] < a[1]
    assert a[0] == pytest.approx(92.6 * 71.0, rel=0.01)
    assert pixel_areas(from_origin(0, 0, 100, 100), 3, CRS.from_epsg(3035)).tolist() == [10000.0] * 3


def test_permanent_water_is_not_flood_and_spurious_depths_are_not_deep():
    depth = np.array([[0.0, 0.5, 2.0, 3.0, np.nan]], dtype="float32")
    permanent = np.array([[0, 0, 0, 1, 0]], dtype="float32")
    spurious = np.array([[0, 0, 1, 0, 0]], dtype="float32")
    wet, deep = flood_masks(depth, permanent, spurious, 1.0)
    assert wet.tolist() == [[False, True, True, False, False]]
    assert deep.tolist() == [[False, False, False, False, False]]
    wet, deep = flood_masks(depth, None, None, 1.0)
    assert deep.tolist() == [[False, False, True, True, False]]


def test_residents_follow_the_flooded_share_of_the_land_of_each_square():
    land = pd.DataFrame({"piece_id": [0, 1, 2], "cell_id": [0, 0, 1], "code": ["0001", "0002", "0002"], "population": [100.0, 100.0, 40.0], "older": [20.0, 20.0, 8.0]})
    piece = np.array([[0, 0, 1, 1, 2, 2, -1, -1]])
    muni = np.array([[0, 0, 1, 1, 1, 1, 1, -1]])
    area = np.array([1.0e4])
    wet = np.array([[True, False, True, True, False, False, True, True]])
    deep = np.array([[True, False, False, False, False, False, False, False]])
    p, a = exposure(land, piece, muni, area, wet, deep, ["0001", "0002"])
    t = scenario_table(p, a)
    assert t.loc["0001", "residents"] == pytest.approx(25.0)
    assert t.loc["0002", "residents"] == pytest.approx(50.0)
    assert t.loc["0001", "older"] == pytest.approx(5.0)
    assert t.loc["0001", "residents_deep"] == pytest.approx(25.0)
    assert t.loc["0001", "flooded_ha"] == pytest.approx(1.0)
    assert t.loc["0002", "flooded_ha"] == pytest.approx(3.0)
    assert t.loc["0002", "flooded_share_pct"] == pytest.approx(60.0)


def test_a_rarer_flood_must_cover_at_least_as_much_as_a_frequent_one():
    lo = pd.DataFrame({"flooded_ha": [10.0], "residents": [5.0]}, index=["0001"])
    hi = pd.DataFrame({"flooded_ha": [20.0], "residents": [9.0]}, index=["0001"])
    assert monotonic_check({10: lo, 100: hi}, 0.01)["ok"].all()
    assert not monotonic_check({10: hi, 100: lo}, 0.01)["ok"].all()


def shapefile_zip(gdf, path: Path, stem: str):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        gdf.to_file(Path(tmp) / f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for p in Path(tmp).iterdir():
                z.write(p, f"folder/{p.name}")


def raster(path: Path, data: np.ndarray, x0: float, y0: float, step: float):
    import rasterio
    from rasterio.transform import from_origin

    with rasterio.open(path, "w", driver="GTiff", height=data.shape[0], width=data.shape[1], count=1, dtype="float32", crs="EPSG:3035", transform=from_origin(x0, y0, step, step), nodata=-9999.0) as dst:
        dst.write(data.astype("float32"), 1)


def test_run_writes_the_municipal_table_the_preview_and_checks_the_census(tmp_path):
    import geopandas as gpd
    from shapely.geometry import Point, box

    munis = gpd.GeoDataFrame({"CODE": ["0001", "0002"], "NAME_GR": ["ΔΗΜΟΣ Α", "ΔΗΜΟΣ Β"]}, geometry=[box(5000000, 2000000, 5002000, 2001000), box(5002000, 2000000, 5004000, 2001000)], crs=3035).to_crs(2100)
    mz = tmp_path / "munis.zip"
    shapefile_zip(munis, mz, "Municipalities2021")
    grid = gpd.GeoDataFrame({"T": [100, 60, 0], "Y_GE65": [30, 10, 0]}, geometry=[Point(5000500, 2000500), Point(5002500, 2000500), Point(5003500, 2000500)], crs=3035)
    gp = tmp_path / "grid.gpkg"
    grid.to_file(gp, layer="census", driver="GPKG")
    x0, y0, step = 4999000.0, 2002000.0, 100.0
    shape = (40, 60)
    rp = {}
    for years, cols in ((10, 2), (100, 5), (500, 8)):
        d = np.zeros(shape)
        d[10:20, 10:10 + cols] = 1.5
        rp[years] = d
    rp[500][10:20, 30:32] = 0.4
    paths = {}
    for years, d in rp.items():
        paths[f"rp{years}"] = tmp_path / f"rp{years}.tif"
        raster(paths[f"rp{years}"], d, x0, y0, step)
    paths["permanent"] = tmp_path / "perm.tif"
    raster(paths["permanent"], np.zeros(shape), x0, y0, step)
    paths["spurious"] = tmp_path / "spur.tif"
    raster(paths["spurious"], np.zeros(shape), x0, y0, step)
    cfg = (Path(__file__).resolve().parents[1] / "config" / "floods.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2").replace("population = 10482487", "population = 160")
    cfg = cfg.replace('sha256 = "b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174"\n', "")
    cp = tmp_path / "floods.toml"
    cp.write_text(cfg, encoding="utf-8")
    out = tmp_path / "out"
    summary = run(cp, out, fetcher=lambda url: b"", raster_paths=paths, grid_path=gp, munis_path=mz)
    tot = summary["totals"]
    assert tot[100]["flooded_ha"] == pytest.approx(50.0, rel=1e-6)
    assert tot[100]["residents"] == pytest.approx(50.0, rel=1e-6)
    assert tot[100]["older"] == pytest.approx(15.0, rel=1e-6)
    assert tot[100]["residents_deep"] == pytest.approx(50.0, rel=1e-6)
    assert tot[10]["residents"] == pytest.approx(20.0, rel=1e-6)
    assert tot[500]["residents"] == pytest.approx(80.0 + 60.0 * 0.2, rel=1e-6)
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["res"] == [20, 50, 92] and teaser["main"] == 100
    assert teaser["m"]["0001"][4] == 50 and teaser["m"]["0002"][5] == 12
    book = pd.read_excel(out / "floods.xlsx", sheet_name=None)
    assert set(book) >= {"Δήμοι", "Ελλάδα", "Έλεγχος", "Πηγές"}
    swapped = dict(paths, rp10=paths["rp500"], rp500=paths["rp10"])
    with pytest.raises(ValueError):
        run(cp, tmp_path / "out2", fetcher=lambda url: b"", raster_paths=swapped, grid_path=gp, munis_path=mz)
    cp.write_text(cfg.replace("population = 160", "population = 1000"), encoding="utf-8")
    with pytest.raises(ValueError):
        run(cp, tmp_path / "out3", fetcher=lambda url: b"", raster_paths=paths, grid_path=gp, munis_path=mz)
