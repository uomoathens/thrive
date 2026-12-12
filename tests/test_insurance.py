import json
from pathlib import Path

import pandas as pd
import pytest

from thrive.data.insurance import run

HIST = ["DB version", "ID", "Country", "ISO code", "Peril", "Economic losses CatDat (Million EUR, adj.)", "Insured losses data CatDat (Million EUR, Adj.)", "Economic losses EMDAT (Million EUR, Adj.)", "Insured losses data EMDAT (Million EUR, Adj.)", "Insured losses (%) Catdat", "Insured losses (%) EMDAT", "Uninsured losses (%)", "Historical score", "Annual economic losses normalized by GDP (per mil) CatDat", "Annual economic losses normalized by GDP (per mil) EMDAT", "Annual economic losses normalized by GDP (per mil)", "log Annual economic losses normalized by GDP (per mil)", "Risk estimation", "Insurance penetration", "Estimated score", "Comment hist", "Comment est"]
SCHEME = ["DB Version", "ID", "Country", "Asset", "Peril", "Risk-based or flat premium", "Premium calculation restricted by the legislation", "banks provide with mortgages only in the case of coverage insurance? Is it mandatory by law to have an insurance coverage for mortgages?", "mandatory by law to have an insurance coverage", "national primary insurance scheme based on the private sector, public sector or public-private partnership", "national reinsurance scheme based on the private sector, public sector or public-private partnership", "systematic mechanism in place which provides post disaster relief funds? Or are there ad-hoc possibilities of compensations? Or would it Not be possible?", "percentage of the population or companies finding insurance unaffordable", "What is the uptake of insurance coverage", "estimation of the insurance penetration", "availability of insurance coverage", "Deductible", "Limit", "reste", "Comment", "Insurance penetration score"]
GREECE_2025 = {
    "Coastal Flood": (0, 0, 0, 0, 100, 1, 4, 1.5),
    "Earthquake": (13320.281146347357, 301.03991144157976, 2, 0, 98, 3.6, 4, 4),
    "Flood*": (7184.6232559580149, 649.85565459384952, 9, 0, 91, 1.3, 4, 1.5),
    "Wildfire": (4416.3658714151825, 153.68681950130389, 3, 0, 97, 2.8, 4, 3),
    "Windstorm": (4077.8836344691031, 152.32042508375378, 4, 5, 95.5, 1.7, 4, 2),
}


def workbook(path: Path, change: dict | None = None):
    rows = []
    for version in (2024, 2025):
        for peril, (econ, ins, pc, pe, un, risk, pen, score) in GREECE_2025.items():
            if change and version == 2025 and peril in change:
                pc = change[peril]
            rows.append([version, f"Greece{peril}", "Greece", "EL", peril, econ * (0.9 if version == 2024 else 1), ins, 0, 0, pc, pe, un, 3, 0, 0, 0, 0, risk, pen, score, "", ""])
        rows.append([version, "AustriaFlood*", "Austria", "AT", "Flood*", 100, 50, 0, 0, 50, 0, 50, 1, 0, 0, 0, 0, 1, 1, 1, "", ""])
    sch = [[2025, f"Greece{p}{a}", "Greece", a, p, "Risk-based", "No", "N/A", "No", "Private", "Private", "Mechanism in place", "N/A", "low", "0%-25%", "high", 0, 0, 0, "", 4] for p in ("Earthquake", "Flood*", "Wildfire") for a in ("Residential", "Commercial")]
    with pd.ExcelWriter(path) as xw:
        pd.DataFrame(rows, columns=HIST).to_excel(xw, sheet_name="Historical and estimated pg", index=False)
        pd.DataFrame(sch, columns=SCHEME).to_excel(xw, sheet_name="Country insurance scheme", index=False)


def setup(tmp_path: Path, change: dict | None = None, failed_buildings: bool = False):
    wb = tmp_path / "eiopa.xlsx"
    workbook(wb, change)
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
    cp = Path(__file__).resolve().parents[1] / "config" / "insurance.toml"
    cfg = tmp_path / "insurance.toml"
    cfg.write_text(cp.read_text(encoding="utf-8").replace('sha256 = "7bca25fef57294a7b9a75531658d530187622e03e084460082de3d6be79d5534"\n', ""), encoding="utf-8")
    return cfg, {"eiopa_path": wb, "admin_path": ap, "buildings_dir": bdir}


def test_run_takes_the_newest_eiopa_version_and_links_it_to_the_buildings_study(tmp_path):
    cfg, kw = setup(tmp_path)
    out = tmp_path / "out"
    s = run(cfg, out, **kw)
    assert s["eiopa_version"] == 2025 and s["country"] == "Greece"
    assert s["all_perils"]["insured_pct"] == pytest.approx(100 * 1256.902 / 28999.154, rel=1e-4)
    assert s["all_perils"]["insured_pct"] < 5
    perils = {p["peril"]: p for p in s["perils"]}
    assert perils["Flood*"]["uninsured_pct"] == 91 and perils["Flood*"]["tot_wet"] == 60 and perils["Flood*"]["res_deep"] == 20
    assert perils["Wildfire"]["tot_burnt"] == 35 and "tot_wet" not in perils["Wildfire"]
    assert perils["Earthquake"]["econ_meur"] == pytest.approx(13320.281146347357)
    assert all(c["passed"] for c in s["checks"])
    book = pd.read_excel(out / "insurance.xlsx", sheet_name=None)
    assert set(book) >= {"Ελλάδα", "Περιφέρειες", "Ασφαλιστική κάλυψη", "Έλεγχοι", "Σημειώσεις", "Πηγές"}
    reg = book["Περιφέρειες"].set_index("Περιφέρεια")
    assert reg.loc["ΠΕΡΙΦΕΡΕΙΑ ΒΗΤΑ", "Σύνολο, σε καμένες εκτάσεις από το 2016 (m²)"] == 35
    assert reg.loc["ΠΕΡΙΦΕΡΕΙΑ ΑΛΦΑ", "Πλημμύρα: χωρίς ασφάλιση σε εθνικό επίπεδο (%, EIOPA)"] == 91
    notes = " ".join(book["Σημειώσεις"]["Σημείωση"])
    assert "28.999 εκ. € οικονομικές ζημιές, 1.257 εκ. € ασφαλισμένες (4,3%)" in notes
    assert not any(c.endswith("(€)") for c in reg.columns)


def test_run_stops_when_the_eiopa_percentages_do_not_match_the_amounts(tmp_path):
    cfg, kw = setup(tmp_path, change={"Flood*": 30})
    with pytest.raises(ValueError, match="checks failed"):
        run(cfg, tmp_path / "out", **kw)


def test_run_refuses_a_buildings_study_that_failed_its_checks(tmp_path):
    cfg, kw = setup(tmp_path, failed_buildings=True)
    with pytest.raises(ValueError, match="did not pass"):
        run(cfg, tmp_path / "out", **kw)


def test_run_needs_the_buildings_study(tmp_path):
    cfg, kw = setup(tmp_path)
    kw["buildings_dir"] = tmp_path / "missing"
    with pytest.raises(RuntimeError, match="preflight failed"):
        run(cfg, tmp_path / "out", **kw)
