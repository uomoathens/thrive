import json
import re
from pathlib import Path

import pandas as pd
import pytest

from thrive.data.communications import national, norm, run


def kpi_book(path: Path, change: dict | None = None):
    rows = [
        ["Greece", "EL", "EL61", "Overall", 1000, 600, 600, 990, 500],
        ["Greece", "EL", "EL61", "Rural", 200, 20, 20, 180, 40],
        ["Greece", "EL", "EL64", "Overall", 500, 50, 50, 495, 200],
        ["Greece", "EL", "EL64", "Rural", 250, 0, 0, 240, 60],
        ["Austria", "AT", "AT11", "Overall", 9, 9, 9, 9, 9],
    ]
    for (i, j), v in (change or {}).items():
        rows[i][j] = v
    d = pd.DataFrame(rows, columns=["Country name", "Country code", "NUTS2 Code", "Type", "Base HH", "Overall FTTP & DOCSIS 3.1 coverage", "FTTP", "5G", "5G in the 3.4 - 3.8 GHz band"])
    d.to_excel(path, sheet_name="Data source", index=False)


def dataset_book(path: Path, g5: float = 1485.0):
    head = [None, None, None, "Country", "Metric", "Geography level", "Unit", "2024", "2025"]
    body = [
        [None, None, None, "Greece", "Households", "Total", "###", 1490, 1500],
        [None, None, None, "Greece", "FTTP", "Total", "Households", 600, 650],
        [None, None, None, "Greece", "5G", "Total", "Households", 1400, g5],
        [None, None, None, "Greece", "5G in the 3.4\u20133.8 GHz band", "Total", "Households", 600, 700],
        [None, None, None, "Greece", "5G", "Rural", "Rural Households", 400, 420],
        [None, None, None, "Austria", "5G", "Total", "Households", 1, 1],
    ]
    d = pd.DataFrame([[None] * 9] * 6 + [head] + body)
    d.to_excel(path, sheet_name="Data", index=False, header=False)


def setup(tmp_path: Path, change: dict | None = None, g5: float = 1485.0, failed_buildings: bool = False):
    kb = tmp_path / "kpi.xlsx"
    kpi_book(kb, change)
    db = tmp_path / "dataset.xlsx"
    dataset_book(db, g5)
    admin = pd.DataFrame([
        ["1", "3", "1", "31", "", "ΠΕΡΙΦΕΡΕΙΑ ΑΛΦΑ", "100"],
        ["2", "3", "1", "32", "", "ΠΕΡΙΦΕΡΕΙΑ ΒΗΤΑ", "100"],
        ["3", "4", "1", "31", "00", "ΠΕΡΙΦΕΡΕΙΑΚΗ ΕΝΟΤΗΤΑ ΔΟΚΙΜΗΣ", "100"],
        ["4", "5", "1", "31", "0001", "ΔΗΜΟΣ Α", "60"],
        ["5", "5", "1", "32", "0002", "ΔΗΜΟΣ Β", "40"],
    ], columns=["Α/Α", "Επίπεδο", "NUTS1", "NUTS2", "Κωδικός", "Περιγραφή", "Πληθυσμός"])
    ap = tmp_path / "admin.xlsx"
    admin.to_excel(ap, index=False)
    bdir = tmp_path / "buildings"
    bdir.mkdir()
    measures = ["all", "wet", "rare", "deep", "burnt"]
    m = {"0001": [100, 50, 60, 20, 0, 40, 10, 15, 5, 0, 140, 60, 75, 25, 0], "0002": [80, 0, 0, 0, 30, 20, 0, 0, 0, 5, 100, 0, 0, 0, 35]}
    totals = {f"{k}_{x}": float(sum(v[i * 5 + j] for v in m.values())) for i, k in enumerate(["res", "nres", "tot"]) for j, x in enumerate(measures)}
    checks = [{"check": "x", "passed": not failed_buildings}]
    (bdir / "summary.json").write_text(json.dumps({"generated": "2026-12-14 03:00 UTC", "main_rp": 100, "rare_rp": 500, "deep_m": 1.0, "first_fire_year": 2016, "totals": totals, "checks": checks}), encoding="utf-8")
    (bdir / "teaser.json").write_text(json.dumps({"kinds": ["res", "nres", "tot"], "m": m}), encoding="utf-8")
    text = (Path(__file__).resolve().parents[1] / "config" / "communications.toml").read_text(encoding="utf-8")
    text = re.sub(r'sha256 = "[0-9a-f]{64}"\n', "", text)
    text = re.sub(r"\[regions\]\n(?:\"\d+\" = \"EL\d+\"\n)+", '[regions]\n"31" = "EL61"\n"32" = "EL64"\n', text)
    cfg = tmp_path / "communications.toml"
    cfg.write_text(text, encoding="utf-8")
    return cfg, {"kpi_path": kb, "dataset_path": db, "admin_path": ap, "buildings_dir": bdir}


def test_dashes_and_entities_do_not_break_a_name():
    assert norm("5G in the 3.4\u20133.8 GHz band") == norm("5G in the 3.4-3.8 GHz band")
    assert norm("Overall FTTP &amp; DOCSIS 3.1 coverage") == norm("overall FTTP & DOCSIS  3.1 coverage")


def test_the_national_figures_are_read_from_the_year_column(tmp_path):
    p = tmp_path / "d.xlsx"
    dataset_book(p)
    cfg = {"sheet": "Data", "country": "Greece", "year": "2025", "metrics": {"g5": "5G", "g5_mid": "5G in the 3.4-3.8 GHz band", "fttp": "FTTP"}}
    n = national(p, cfg)
    assert n[("g5", "Total")] == 1485.0 and n[("g5", "Rural")] == 420.0 and n[("g5_mid", "Total")] == 700.0 and n[("fttp", "Rural")] is None


def test_run_gives_the_coverage_of_each_region_beside_its_built_up_exposure(tmp_path):
    cfg, kw = setup(tmp_path)
    out = tmp_path / "out"
    s = run(cfg, out, **kw)
    r = {x["nuts2"]: x for x in s["regions"]}
    assert r["EL61"]["g5_pct"] == pytest.approx(99.0) and r["EL61"]["g5_mid_pct"] == pytest.approx(50.0) and r["EL61"]["fttp_pct"] == pytest.approx(60.0)
    assert r["EL61"]["g5_mid_without"] == pytest.approx(500.0) and r["EL64"]["fttp_rural_pct"] == pytest.approx(0.0)
    assert r["EL61"]["built_wet_pct"] == pytest.approx(100 * 60 / 140) and r["EL64"]["built_burnt_pct"] == pytest.approx(35.0)
    assert s["national"]["g5_pct"] == pytest.approx(100 * 1485 / 1500)
    assert all(c["passed"] for c in s["checks"])
    teaser = json.loads((out / "teaser.json").read_text(encoding="utf-8"))
    assert teaser["r"]["31"][:3] == [99.0, 50.0, 60.0]
    book = pd.read_excel(out / "communications.xlsx", sheet_name=None)
    assert set(book) >= {"Περιφέρειες", "Ελλάδα", "Έλεγχοι", "Σημειώσεις", "Πηγές"}
    assert book["Περιφέρειες"]["Νοικοκυριά"].tolist() == [1000, 500]
    for f in ("report.md", "summary.json", "sources.json", "checks.json", "preflight.json"):
        assert (out / f).exists()


def test_run_stops_when_the_regions_do_not_add_up_to_the_national_figure(tmp_path):
    cfg, kw = setup(tmp_path, g5=1600.0)
    with pytest.raises(ValueError, match="Sum of the 13 regions"):
        run(cfg, tmp_path / "out", **kw)


def test_run_stops_when_coverage_exceeds_the_households(tmp_path):
    cfg, kw = setup(tmp_path, change={(0, 7): 1200})
    with pytest.raises(ValueError, match="never exceed"):
        run(cfg, tmp_path / "out", **kw)


def test_run_stops_when_a_region_is_missing(tmp_path):
    cfg, kw = setup(tmp_path, change={(2, 2): "EL65"})
    with pytest.raises(ValueError, match="NUTS 2 regions"):
        run(cfg, tmp_path / "out", **kw)


def test_run_refuses_a_buildings_study_that_failed_its_checks(tmp_path):
    cfg, kw = setup(tmp_path, failed_buildings=True)
    with pytest.raises(ValueError, match="buildings study did not pass"):
        run(cfg, tmp_path / "out", **kw)
