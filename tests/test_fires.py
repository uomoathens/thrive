import json
import zipfile
from pathlib import Path

import pandas as pd
import pytest

from thrive.data.fires import burnt_pieces, by_municipality, by_year, events, fire_area, pieces, run, union_pieces


def cells_and_munis():
    import geopandas as gpd
    from shapely.geometry import box

    cells = gpd.GeoDataFrame({"cell_id": [0, 1], "population": [100.0, 40.0], "older": [20.0, 10.0]}, geometry=[box(0, 0, 1000, 1000), box(1000, 0, 2000, 1000)], crs=3035)
    munis = gpd.GeoDataFrame({"code": ["0001", "0002"], "name": ["ΔΗΜΟΣ Α", "ΔΗΜΟΣ Β"]}, geometry=[box(0, 0, 1500, 1000), box(1500, 0, 3000, 1000)], crs=3035)
    munis["area_ha"] = munis.geometry.area / 1e4
    return cells, munis


def fires_frame(geoms, years):
    import geopandas as gpd

    return gpd.GeoDataFrame({"fire_id": [f"f{i}" for i in range(len(geoms))], "fire_date": pd.to_datetime([f"{y}-08-01" for y in years]), "fire_year": years}, geometry=geoms, crs=3035)


def test_residents_follow_the_burnt_share_of_each_square_and_municipality():
    from shapely.geometry import box

    cells, munis = cells_and_munis()
    land = pieces(cells, munis)
    assert len(land) == 3
    fires = fires_frame([box(0, 0, 500, 1000), box(1500, 0, 2000, 1000)], [2021, 2023])
    hit = burnt_pieces(land, fires)
    union = union_pieces(land, hit)
    area, union_ha = fire_area(munis, fires)
    dm = by_municipality(munis, land, area, union_ha, union).set_index("code")
    assert dm.loc["0001", "residents_burnt"] == pytest.approx(50.0)
    assert dm.loc["0001", "older_burnt"] == pytest.approx(10.0)
    assert dm.loc["0002", "residents_burnt"] == pytest.approx(20.0)
    assert dm.loc["0001", "burnt_ha"] == pytest.approx(50.0)
    assert dm.loc["0002", "burnt_ha"] == pytest.approx(50.0)
    assert dm.loc["0001", "residents_grid"] == pytest.approx(120.0)
    assert dm.loc["0002", "residents_grid"] == pytest.approx(20.0)
    assert dm.loc["0002", "burnt_share_pct"] == pytest.approx(100.0 * 50 / 150)


def test_a_place_burnt_twice_counts_once_in_the_totals_and_once_in_each_year():
    from shapely.geometry import box

    cells, munis = cells_and_munis()
    land = pieces(cells, munis)
    fires = fires_frame([box(0, 0, 500, 1000), box(0, 0, 500, 1000)], [2018, 2024])
    hit = burnt_pieces(land, fires)
    union = union_pieces(land, hit)
    area, union_ha = fire_area(munis, fires)
    dm = by_municipality(munis, land, area, union_ha, union).set_index("code")
    assert dm.loc["0001", "residents_burnt"] == pytest.approx(50.0)
    assert dm.loc["0001", "fires"] == 2
    yr = by_year(area, hit).set_index("year")
    assert yr.loc[2018, "residents"] == pytest.approx(50.0)
    assert yr.loc[2024, "residents"] == pytest.approx(50.0)


def test_burnt_land_without_residents_still_counts_as_burnt_area():
    from shapely.geometry import box

    cells, munis = cells_and_munis()
    land = pieces(cells, munis)
    fires = fires_frame([box(2000, 0, 3000, 1000)], [2023])
    hit = burnt_pieces(land, fires)
    union = union_pieces(land, hit)
    area, union_ha = fire_area(munis, fires)
    dm = by_municipality(munis, land, area, union_ha, union).set_index("code")
    assert dm.loc["0002", "burnt_ha"] == pytest.approx(100.0)
    assert dm.loc["0002", "residents_burnt"] == 0.0
    ev = events(area, hit, munis, 5)
    assert ev.loc[0, "main_code"] == "0002" and ev.loc[0, "burnt_ha"] == pytest.approx(100.0) and ev.loc[0, "residents"] == 0.0


def test_people_live_on_land_only_so_a_coastal_square_counts_its_land():
    import geopandas as gpd
    from shapely.geometry import box

    cells = gpd.GeoDataFrame({"cell_id": [0], "population": [100.0], "older": [0.0]}, geometry=[box(0, 0, 1000, 1000)], crs=3035)
    munis = gpd.GeoDataFrame({"code": ["0001"], "name": ["ΔΗΜΟΣ Α"]}, geometry=[box(0, 0, 500, 1000)], crs=3035)
    munis["area_ha"] = munis.geometry.area / 1e4
    land = pieces(cells, munis)
    fires = fires_frame([box(0, 0, 250, 1000)], [2021])
    hit = burnt_pieces(land, fires)
    assert hit["residents"].sum() == pytest.approx(50.0)


def shapefile_zip(gdf, path: Path, stem: str):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        gdf.to_file(Path(tmp) / f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for p in Path(tmp).iterdir():
                z.write(p, f"folder/{p.name}")


def test_run_writes_the_municipal_table_the_preview_and_checks_the_census(tmp_path):
    import geopandas as gpd
    from shapely.geometry import Point, box

    munis = gpd.GeoDataFrame({"CODE": ["0001", "0002"], "NAME_GR": ["ΔΗΜΟΣ Α", "ΔΗΜΟΣ Β"]}, geometry=[box(5000000, 2000000, 5002000, 2001000), box(5002000, 2000000, 5004000, 2001000)], crs=3035).to_crs(2100)
    mz = tmp_path / "munis.zip"
    shapefile_zip(munis, mz, "Municipalities2021")
    grid = gpd.GeoDataFrame({"T": [100, 60, 0], "Y_GE65": [30, 10, 0]}, geometry=[Point(5000500, 2000500), Point(5002500, 2000500), Point(5003500, 2000500)], crs=3035)
    gp = tmp_path / "grid.gpkg"
    grid.to_file(gp, layer="census", driver="GPKG")
    fires = gpd.GeoDataFrame({"id": ["1", "2"], "FIREDATE": ["2021-08-03 10:00:00", "2023-07-20 12:00:00"]}, geometry=[box(5000000, 2000000, 5000500, 2001000), box(5003000, 2000000, 5004000, 2001000)], crs=3035).to_crs(4326)
    fz = tmp_path / "effis.zip"
    shapefile_zip(fires, fz, "modis.ba.poly")
    nuts = gpd.GeoDataFrame({"NUTS_ID": ["EL999"], "NAME_LATN": ["Test"]}, geometry=[box(5000000, 2000000, 5004000, 2001000)], crs=3035).to_crs(4326)
    nuts_bytes = nuts.to_json().encode()
    cfg = (Path(__file__).resolve().parents[1] / "config" / "fires.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2").replace("population = 10482487", "population = 160")
    cfg = cfg.split("[[validation.burnt]]")[0].replace('sha256 = "b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174"\n', "")
    cp = tmp_path / "fires.toml"
    cp.write_text(cfg, encoding="utf-8")
    out = tmp_path / "out"
    summary = run(cp, out, fetcher=lambda url: nuts_bytes, effis_path=fz, grid_path=gp, munis_path=mz)
    assert summary["fires"] == 2
    assert summary["residents_burnt"] == pytest.approx(50.0, rel=1e-3)
    assert summary["burnt_ha"] == pytest.approx(150.0, rel=1e-3)
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["m"]["0001"][2] == 50 and teaser["m"]["0002"][0] == 100 and teaser["m"]["0002"][2] == 0
    assert (out / "fires.xlsx").exists()
    book = pd.read_excel(out / "fires.xlsx", sheet_name=None)
    assert set(book) >= {"Δήμοι", "Ανά έτος", "Μεγάλες πυρκαγιές", "Πηγές"}
    bad = cfg.replace("population = 160", "population = 1000")
    cp.write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError):
        run(cp, tmp_path / "out2", fetcher=lambda url: nuts_bytes, effis_path=fz, grid_path=gp, munis_path=mz)
