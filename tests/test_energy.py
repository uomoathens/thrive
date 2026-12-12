import json
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("rasterio")
pytest.importorskip("scipy")

from thrive.data.energy import read_layer, run, sample_points

OP = "ΑΔΕΙΑ ΛΕΙΤΟΥΡΓΙΑΣ"


def shapefile_zip(gdf, path: Path, stem: str):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        gdf.to_file(Path(tmp) / f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for p in Path(tmp).iterdir():
                z.write(p, f"folder/{p.name}")


def raster(path: Path, data: np.ndarray, x0: float, y1: float, res: float):
    import rasterio
    from rasterio.transform import from_origin

    with rasterio.open(path, "w", driver="GTiff", height=data.shape[0], width=data.shape[1], count=1, dtype="float32", crs="EPSG:3035", transform=from_origin(x0, y1, res, res)) as dst:
        dst.write(data.astype("float32"), 1)


def layer(rows: list[dict], geoms: list, matched: int | None = None) -> bytes:
    import geopandas as gpd

    if not rows:
        return json.dumps({"type": "FeatureCollection", "features": [], "numberMatched": 0, "numberReturned": 0}).encode()
    g = gpd.GeoDataFrame(rows, geometry=geoms, crs=3035).to_crs(2100)
    d = json.loads(g.to_json())
    d["numberMatched"] = len(rows) if matched is None else matched
    d["numberReturned"] = len(rows)
    return json.dumps(d).encode()


def test_a_wfs_layer_that_was_cut_short_is_refused():
    from shapely.geometry import Point

    raw = layer([{"aa": "1"}], [Point(5000000, 2000000)], matched=5)
    with pytest.raises(ValueError, match="returned 1 of 5"):
        read_layer(raw, "EPSG:2100", 3035)


def test_points_share_the_capacity_and_a_site_is_sampled_evenly():
    import geopandas as gpd
    from shapely.geometry import MultiPoint, box

    g = gpd.GeoDataFrame({"mw": [4.0, 10.0], "aa": ["a", "b"]}, geometry=[MultiPoint([(0, 0), (100, 0)]), box(0, 0, 100, 200)], crs=3035)
    p = sample_points(g, "mw", "aa", 50, "t")
    assert p.groupby("station")["mw"].sum().to_dict() == {"t|a": 4.0, "t|b": 10.0}
    assert (p["station"] == "t|a").sum() == 2 and (p["station"] == "t|b").sum() == 8


def setup(tmp_path: Path, wind_station_mw: float = 6.0):
    import geopandas as gpd
    from shapely.geometry import MultiPoint, Point, box

    munis = gpd.GeoDataFrame({"CODE": ["0001", "0002"], "NAME_GR": ["ΔΗΜΟΣ Α", "ΔΗΜΟΣ Β"]}, geometry=[box(5000000, 2000000, 5002000, 2001000), box(5002000, 2000000, 5004000, 2001000)], crs=3035).to_crs(2100)
    mz = tmp_path / "munis.zip"
    shapefile_zip(munis, mz, "Municipalities2021")
    admin = pd.DataFrame([
        ["1", "3", "1", "31", "", "ΠΕΡΙΦΕΡΕΙΑ ΑΛΦΑ", "100"],
        ["2", "3", "1", "32", "", "ΠΕΡΙΦΕΡΕΙΑ ΒΗΤΑ", "100"],
        ["3", "4", "1", "31", "00", "ΠΕΡΙΦΕΡΕΙΑΚΗ ΕΝΟΤΗΤΑ ΔΟΚΙΜΗΣ", "100"],
        ["4", "5", "1", "31", "0001", "ΔΗΜΟΣ Α", "60"],
        ["5", "5", "1", "32", "0002", "ΔΗΜΟΣ Β", "40"],
    ], columns=["Α/Α", "Επίπεδο", "NUTS1", "NUTS2", "Κωδικός", "Περιγραφή", "Πληθυσμός"])
    ap = tmp_path / "admin.xlsx"
    admin.to_excel(ap, index=False)
    d = np.zeros((10, 40), dtype="float32")
    d[:, 0:5] = 2.0
    d[:, 5:10] = 0.5
    raster(tmp_path / "rp100.tif", d, 5000000, 2001000, 100)
    raster(tmp_path / "perm.tif", np.zeros((10, 40)), 5000000, 2001000, 100)
    raster(tmp_path / "spur.tif", np.zeros((10, 40)), 5000000, 2001000, 100)
    fires = gpd.GeoDataFrame({"id": ["1", "2"], "FIREDATE": ["2021-08-03 10:00:00", "2012-07-01 10:00:00"]}, geometry=[box(5002000, 2000000, 5002500, 2001000), box(5003000, 2000000, 5004000, 2001000)], crs=3035).to_crs(4326)
    fz = tmp_path / "effis.zip"
    shapefile_zip(fires, fz, "modis.ba.poly")
    wfs = {
        "V_SDI_R_ANEMOGENNHTRIES_GEO": layer(
            [{"aa": "W1", "power_anemogennhtrias": 2.0, "katastash_descr": OP}, {"aa": "W1", "power_anemogennhtrias": 2.0, "katastash_descr": OP}, {"aa": "W2", "power_anemogennhtrias": 2.0, "katastash_descr": OP}, {"aa": "W3", "power_anemogennhtrias": 3.0, "katastash_descr": "ΑΔΕΙΑ ΠΑΡΑΓΩΓΗΣ"}],
            [Point(5000250, 2000500), Point(5001500, 2000500), Point(5002250, 2000500), Point(5001700, 2000500)]),
        "V_SDI_R_AIOLIKA_ALL": layer([{"aa": "W1", "power_mw": wind_station_mw - 2.0, "katastash_descr": OP}, {"aa": "W2", "power_mw": 2.0, "katastash_descr": OP}], [box(5000000, 2000000, 5002000, 2001000), box(5002000, 2000000, 5003000, 2001000)]),
        "V_SDI_R_PHOTOVOLTAICS_ALL": layer([{"aa": "P1", "power_mw": 10.0, "katastash_descr": OP}, {"aa": "P2", "power_mw": 50.0, "katastash_descr": "ΑΠΟΡΡΙΠΤΙΚΗ ΑΠΟΦΑΣΗ"}], [box(5003200, 2000200, 5003800, 2000800), box(5000000, 2000000, 5001000, 2001000)]),
        "v_sdi_r_ape_storage_all": layer([{"aa": "S1", "power_mw": 1.0, "katastash_descr": OP, "texnologia_ape": "ΦΩΤΟΒΟΛΤΑΪΚΑ"}, {"aa": "S2", "power_mw": 5.0, "katastash_descr": OP, "texnologia_ape": "ΑΙΟΛΙΚΑ"}], [box(5000600, 2000200, 5000900, 2000800), box(5001000, 2000200, 5001500, 2000800)]),
        "V_HYDRO_GROUPED_ALL": layer([{"aa": "H1", "power_mw": 1.0, "katastash_descr": OP}], [MultiPoint([(5000100, 2000500), (5001800, 2000500)])]),
        "V_SDI_R_BIOMAZA_ALL": layer([], []),
        "V_SDI_R_SITHYA_ALL": layer([], []),
        "V_SDI_R_ISLANDS_HYBRID_ALL": layer([], []),
    }
    cfg = (Path(__file__).resolve().parents[1] / "config" / "energy.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2")
    for h in ("b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174", "7bca25fef57294a7b9a75531658d530187622e03e084460082de3d6be79d5534"):
        cfg = cfg.replace(f'sha256 = "{h}"\n', "")
    cfg = cfg.replace("mw = 5695", "mw = 6")
    cfg = cfg.replace("reference_mw = 5016", "reference_mw = 6").replace("reference_mw = 7545", "reference_mw = 11").replace("reference_mw = 296", "reference_mw = 1")
    cp = tmp_path / "energy.toml"
    cp.write_text(cfg, encoding="utf-8")

    def fetcher(url):
        for k, v in wfs.items():
            if f"rae_status%3A{k}&" in url:
                return v
        raise AssertionError(url)

    kw = {"fetcher": fetcher, "flood_paths": {"rp100": tmp_path / "rp100.tif", "permanent": tmp_path / "perm.tif", "spurious": tmp_path / "spur.tif"}, "effis_path": fz, "munis_path": mz, "admin_path": ap}
    return cp, kw


def test_run_counts_operating_capacity_in_each_zone_and_states_only_covered_technologies(tmp_path):
    cp, kw = setup(tmp_path)
    out = tmp_path / "out"
    s = run(cp, out, **kw)
    assert s["stated"] == ["wind", "pv", "small_hydro"]
    t = s["totals"]
    assert [t["wind"][c] for c in ("mw_all", "mw_wet", "mw_deep", "mw_burnt", "mw_near", "n_all", "n_wet", "n_burnt")] == [6.0, 2.0, 2.0, 2.0, 4.0, 2, 1, 1]
    assert t["pv"]["mw_all"] == pytest.approx(11.0) and t["pv"]["mw_wet"] == pytest.approx(1.0) and t["pv"]["mw_deep"] == pytest.approx(0.0)
    assert t["pv"]["mw_burnt"] == pytest.approx(0.0) and t["pv"]["mw_near"] == pytest.approx(5.0)
    assert t["small_hydro"]["mw_wet"] == pytest.approx(0.5) and t["small_hydro"]["n_wet"] == 1
    techs = {x["key"]: x for x in s["techs"]}
    assert techs["biomass"]["stated"] is False and techs["wind"]["coverage"] == pytest.approx(1.0)
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert set(teaser["r"]) == {"31", "32"}
    assert teaser["r"]["31"]["wind"][0] == pytest.approx(4.0) and teaser["r"]["32"]["wind"][3] == pytest.approx(2.0)
    book = pd.read_excel(out / "energy.xlsx", sheet_name=None)
    assert set(book) >= {"Περιφέρειες", "Ελλάδα", "Έλεγχος ΔΑΠΕΕΠ", "Έλεγχοι", "Σημειώσεις", "Πηγές"}
    assert all(c["passed"] for c in s["checks"])
    for f in ("report.md", "summary.json", "sources.json", "checks.json", "preflight.json"):
        assert (out / f).exists()


def test_run_stops_when_turbines_and_wind_farms_disagree(tmp_path):
    cp, kw = setup(tmp_path, wind_station_mw=8.0)
    with pytest.raises(ValueError, match="turbines"):
        run(cp, tmp_path / "out", **kw)


def test_run_stops_when_wind_disagrees_with_the_external_statistic(tmp_path):
    cp, kw = setup(tmp_path)
    cp.write_text(cp.read_text(encoding="utf-8").replace("mw = 6\n", "mw = 9\n"), encoding="utf-8")
    with pytest.raises(ValueError, match="ΕΛΕΤΑΕΝ"):
        run(cp, tmp_path / "out", **kw)
