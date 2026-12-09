import json
import zipfile
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("rasterio")
pytest.importorskip("scipy")

from thrive.data.heat import run, summer_days


def test_the_summer_runs_from_june_to_september():
    ds = [date(2021, 5, 31), date(2021, 6, 1), date(2021, 9, 30), date(2021, 10, 1)]
    assert summer_days(ds, 2021, "06-01", "09-30").tolist() == [False, True, True, False]


def shapefile_zip(gdf, path: Path, stem: str):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        gdf.to_file(Path(tmp) / f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for p in Path(tmp).iterdir():
                z.write(p, f"folder/{p.name}")


def tmax_file(path: Path, year: int, west: float, east: float, hot_days_west: int, gap: bool = False, last_day: date | None = None):
    import rasterio
    from rasterio.transform import from_origin

    first = date(year, 1, 1)
    end = last_day or date(year, 12, 31)
    n = (end - first).days + 1
    data = np.full((n, 3, 6), 30.0, dtype="float32")
    data[:, :, 3:] = east
    s = (date(year, 6, 1) - first).days
    if s < n:
        data[s : s + hot_days_west, :, :3] = west
    if gap:
        data[:, 1, 2] = np.nan
    with rasterio.open(path, "w", driver="GTiff", height=3, width=6, count=n, dtype="float32", crs="EPSG:3035", transform=from_origin(4996000, 2004000, 2000, 2000), nodata=np.nan) as dst:
        dst.write(data)
        dst.update_tags(**{"NETCDF_DIM_time_VALUES": "{" + ",".join(str(i) for i in range(n)) + "}", "time#units": f"days since {year}-01-01"})


def test_run_counts_hot_days_where_people_live(tmp_path):
    import geopandas as gpd
    from shapely.geometry import Point, box

    munis = gpd.GeoDataFrame({"CODE": ["0001", "0002"], "NAME_GR": ["ΔΗΜΟΣ Α", "ΔΗΜΟΣ Β"]}, geometry=[box(5000000, 2000000, 5002000, 2001000), box(5002000, 2000000, 5004000, 2001000)], crs=3035).to_crs(2100)
    mz = tmp_path / "munis.zip"
    shapefile_zip(munis, mz, "Municipalities2021")
    grid = gpd.GeoDataFrame({"T": [100, 60], "Y_GE65": [30, 10]}, geometry=[Point(5000500, 2000500), Point(5003500, 2000500)], crs=3035)
    gp = tmp_path / "grid.gpkg"
    grid.to_file(gp, layer="census", driver="GPKG")
    years = {}
    for y, hot in ((2020, 12), (2021, 8), (2022, 16), (2023, 12), (2024, 12)):
        years[y] = tmp_path / f"t{y}.tif"
        tmax_file(years[y], y, 38.0, 35.5, hot, gap=(y == 2021))
    years[2025] = tmp_path / "t2025.tif"
    tmax_file(years[2025], 2025, 38.0, 35.5, 12, last_day=date(2025, 8, 31))
    cfg = (Path(__file__).resolve().parents[1] / "config" / "heat.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2").replace("population = 10482487", "population = 160")
    cfg = cfg.replace('sha256 = "b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174"\n', "")
    cfg = cfg.replace("first_year = 2016", "first_year = 2020\nlast_year = 2025")
    cp = tmp_path / "heat.toml"
    cp.write_text(cfg, encoding="utf-8")
    out = tmp_path / "out"
    summary = run(cp, out, year_paths=years, grid_path=gp, munis_path=mz)
    assert summary["years"] == [2020, 2021, 2022, 2023, 2024]
    assert summary["skipped"][0]["year"] == 2025
    t = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    a, b = t["m"]["0001"], t["m"]["0002"]
    assert a[0] == 12.0 and a[1] == 12.0 and a[2] == 0.0
    assert b[0] == 122.0 and b[1] == 0.0
    assert a[3] == 100 and a[4] == 30 and b[3] == 0
    assert t["hot_res"] == 100 and t["hit"] == 1
    assert [r[4] for r in t["by_year"]] == [100, 0, 100, 100, 100]
    book = pd.read_excel(out / "heat.xlsx", sheet_name=None)
    assert set(book) >= {"Δήμοι", "Ανά έτος", "Έλεγχος", "Πηγές"}
    cp.write_text(cfg.replace("population = 160", "population = 1000"), encoding="utf-8")
    with pytest.raises(ValueError):
        run(cp, tmp_path / "out2", year_paths=years, grid_path=gp, munis_path=mz)
    cp.write_text(cfg.replace("summer_tmax_range = [24.0, 38.0]", "summer_tmax_range = [280.0, 320.0]"), encoding="utf-8")
    with pytest.raises(ValueError):
        run(cp, tmp_path / "out3", year_paths=years, grid_path=gp, munis_path=mz)
