import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("rasterio")
pytest.importorskip("scipy")

from thrive.data.energy_units import entsoe_url, locate, parse_units, run

NS = "urn:iec62325.351:tc57wg16:451-6:generationloaddocument:3:0"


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


def doc(units: list[tuple]) -> bytes:
    series = "".join(f"<TimeSeries><mRID>{i}</mRID><registeredResource.mRID codingScheme=\"A01\">{e}</registeredResource.mRID><registeredResource.name>{n}</registeredResource.name><MktPSRType><psrType>{t}</psrType></MktPSRType><Period><timeInterval><start>2026-01-01T00:00Z</start><end>2027-01-01T00:00Z</end></timeInterval><resolution>P1Y</resolution><Point><position>1</position><quantity>{q}</quantity></Point></Period></TimeSeries>" for i, (e, n, t, q) in enumerate(units, 1))
    return f'<?xml version="1.0" encoding="UTF-8"?><GL_MarketDocument xmlns="{NS}"><mRID>x</mRID>{series}</GL_MarketDocument>'.encode()


def test_units_are_read_whatever_the_namespace():
    d = parse_units(doc([("29WAA", "A", "B02", "300"), ("29WBB", "B", "B04", "417.5"), ("29WCC", "C", "B16", "5")]))
    assert d.set_index("eic")["mw"].to_dict() == {"29WAA": 300.0, "29WBB": 417.5, "29WCC": 5.0}
    assert list(d["psr"]) == ["B02", "B04", "B16"]


def test_an_empty_answer_is_no_units_and_a_refusal_stops():
    ack = b'<Acknowledgement_MarketDocument xmlns="urn:x"><Reason><code>999</code><text>No matching data found</text></Reason></Acknowledgement_MarketDocument>'
    assert len(parse_units(ack)) == 0
    bad = b'<Acknowledgement_MarketDocument xmlns="urn:x"><Reason><code>401</code><text>Unauthorized</text></Reason></Acknowledgement_MarketDocument>'
    with pytest.raises(ValueError, match="refused"):
        parse_units(bad)


def test_the_request_names_the_greek_zone_and_the_whole_year():
    from thrive.data.crops_national import load_config

    cfg = load_config(Path(__file__).resolve().parents[1] / "config" / "energy-units.toml")
    u = entsoe_url(cfg["entsoe"], 2026)
    assert "documentType=A71" in u and "processType=A33" in u and "in_Domain=10YGR-HTSO-----Y" in u
    assert "periodStart=202601010000" in u and "periodEnd=202701010000" in u and "securityToken" not in u


def test_units_are_placed_by_either_eic_and_the_config_wins():
    jrc = pd.DataFrame({"eic_p": ["29WP1", "29WP2"], "eic_g": ["29WG1", "29WG2"], "name_g": ["a", "b"], "lat": [37.4, 38.0], "lon": [22.1, 23.0]})
    u = pd.DataFrame({"eic": ["29WG1", "29WP2", "29WNEW"], "name": ["a", "b", "c"], "psr": ["B02"] * 3, "mw": [1.0, 2.0, 3.0]})
    out = locate(u, jrc, [{"eic": "29WP2", "lat": 39.0, "lon": 21.0, "source": "https://example.org/b"}])
    assert out["lat"].tolist()[:2] == [37.4, 39.0] and np.isnan(out["lat"].iloc[2])
    assert out["located_by"].tolist() == ["JRC-PPDB-OPEN", "https://example.org/b", ""]


def setup(tmp_path: Path, extra_unit: bool = False, edge_x: float = 5004800):
    import geopandas as gpd
    from pyproj import Transformer
    from shapely.geometry import box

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
    tr = Transformer.from_crs(3035, 4326, always_xy=True)
    pts = {"29WLIG": (5000250, 2000500), "29WGAS": (5000700, 2000500), "29WHYD": (5002250, 2000500), "29WOIL": (5003600, 2000500), "29WEDGE": (edge_x, 2000500)}
    ll = {k: tr.transform(*v) for k, v in pts.items()}
    rows = [{"eic_p": "29WP" + k[3:], "eic_g": k, "name_p": k, "name_g": k, "capacity_p": "1", "capacity_g": "1", "type_g": "x", "lat": ll[k][1], "lon": ll[k][0], "country": "Greece"} for k in ("29WLIG", "29WGAS", "29WHYD", "29WOIL", "29WEDGE")]
    rows.append({"eic_p": "29WX", "eic_g": "29WX", "name_p": "x", "name_g": "x", "capacity_p": "1", "capacity_g": "1", "type_g": "x", "lat": 45.0, "lon": 10.0, "country": "Italy"})
    jz = tmp_path / "jrc.zip"
    with zipfile.ZipFile(jz, "w") as z:
        z.writestr("JRC_OPEN_UNITS.csv", pd.DataFrame(rows).to_csv(index=False))
    units = [("29WLIG", "Lignite", "B02", "300"), ("29WGAS", "Gas", "B04", "400"), ("29WHYD", "Hydro", "B12", "200"), ("29WOIL", "Oil", "B06", "50"), ("29WEDGE", "Edge", "B04", "10"), ("29WPV", "PV park", "B16", "100")]
    if extra_unit:
        units.append(("29WNEW", "New gas", "B04", "800"))
    cfg = (Path(__file__).resolve().parents[1] / "config" / "energy-units.toml").read_text(encoding="utf-8")
    cfg = cfg.replace("expected = 333", "expected = 2")
    for h in ("b16817eb6f1a2c2527a598c3d7e6c0a16a4bc017f756d64ceedcb963d96d1174", "7bca25fef57294a7b9a75531658d530187622e03e084460082de3d6be79d5534", "3eb7cec2c6960ae4aeff2614cd8cf732cf39ef94eb1b64f9e0af97573fd38e65"):
        cfg = cfg.replace(f'sha256 = "{h}"\n', "")
    cp = tmp_path / "energy-units.toml"
    cp.write_text(cfg, encoding="utf-8")
    from datetime import datetime, timezone

    year = datetime.now(timezone.utc).year
    kw = {"xml_by_year": {year: doc(units)}, "flood_paths": {"rp100": tmp_path / "rp100.tif", "permanent": tmp_path / "perm.tif", "spurious": tmp_path / "spur.tif"}, "effis_path": fz, "munis_path": mz, "admin_path": ap, "jrc_path": jz}
    return cp, kw


def test_run_counts_each_unit_in_its_region_and_zone(tmp_path):
    cp, kw = setup(tmp_path)
    out = tmp_path / "out"
    s = run(cp, out, **kw)
    assert s["units_listed"] == 6 and s["units_counted"] == 5 and s["mw_counted"] == pytest.approx(960.0)
    t = s["totals"]
    assert t["B02"]["mw_wet"] == 300 and t["B02"]["mw_deep"] == 300
    assert t["B04"]["mw_all"] == 410 and t["B04"]["mw_wet"] == 400 and t["B04"]["mw_deep"] == 0
    assert t["B12"]["mw_burnt"] == 200 and t["B06"]["mw_burnt"] == 0 and t["B06"]["mw_near"] == 0
    assert len(s["snapped"]) == 1 and s["snapped"][0]["eic"] == "29WEDGE"
    book = pd.read_excel(out / "energy-units.xlsx", sheet_name=None)
    assert set(book) >= {"Περιφέρειες", "Ελλάδα", "Έλεγχοι", "Σημειώσεις", "Πηγές"}
    reg = book["Περιφέρειες"]
    assert set(reg["Περιφέρεια"]) == {"ΠΕΡΙΦΕΡΕΙΑ ΑΛΦΑ", "ΠΕΡΙΦΕΡΕΙΑ ΒΗΤΑ"}
    for f in ("report.md", "summary.json", "sources.json", "checks.json", "preflight.json"):
        assert (out / f).exists()


def test_a_unit_without_coordinates_stops_and_is_listed(tmp_path):
    cp, kw = setup(tmp_path, extra_unit=True)
    with pytest.raises(ValueError, match="29WNEW"):
        run(cp, tmp_path / "out", **kw)
    assert "29WNEW" in (tmp_path / "out" / "unlocated.json").read_text(encoding="utf-8")


def test_a_missing_token_stops_before_any_work(tmp_path, monkeypatch):
    cp, kw = setup(tmp_path)
    kw.pop("xml_by_year")
    monkeypatch.delenv("ENTSOE_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="ENTSOE_TOKEN"):
        run(cp, tmp_path / "out", **kw)


def test_a_unit_far_from_every_municipality_stops(tmp_path):
    cp, kw = setup(tmp_path, edge_x=5007000)
    with pytest.raises(ValueError, match="29WEDGE"):
        run(cp, tmp_path / "out", **kw)
