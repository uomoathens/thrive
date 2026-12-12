import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_national import admin_table, load_config
from thrive.data.download import Fetcher, fetch, fetch_to_file, sha256

H = {
    "version": "DB version",
    "country": "Country",
    "iso": "ISO code",
    "peril": "Peril",
    "econ": "Economic losses CatDat (Million EUR, adj.)",
    "insured": "Insured losses data CatDat (Million EUR, Adj.)",
    "ins_pct": "Insured losses (%) Catdat",
    "ins_pct_emdat": "Insured losses (%) EMDAT",
    "unins_pct": "Uninsured losses (%)",
    "risk": "Risk estimation",
    "penetration": "Insurance penetration",
    "score": "Estimated score",
}
S = {
    "version": "DB Version",
    "country": "Country",
    "asset": "Asset",
    "peril": "Peril",
    "premium": "Risk-based or flat premium",
    "mandatory": "mandatory by law to have an insurance coverage",
    "uptake": "What is the uptake of insurance coverage",
    "penetration": "estimation of the insurance penetration",
    "availability": "availability of insurance coverage",
    "relief": "systematic mechanism in place which provides post disaster relief funds? Or are there ad-hoc possibilities of compensations? Or would it Not be possible?",
}
MEASURES = ["all", "wet", "rare", "deep", "burnt"]


def gr(v: float) -> str:
    return f"{v:,.0f}".replace(",", ".")


def find(columns, name: str):
    norm = {" ".join(str(c).split()).lower(): c for c in columns}
    key = " ".join(name.split()).lower()
    if key not in norm:
        raise KeyError(f"the EIOPA workbook has no column «{name}»")
    return norm[key]


def historical(path: Path, cfg: dict) -> tuple[pd.DataFrame, int, str]:
    d = pd.read_excel(path, sheet_name=cfg["historical_sheet"])
    c = {k: find(d.columns, v) for k, v in H.items()}
    d = d.rename(columns={v: k for k, v in c.items()})[list(H)]
    d["version"] = pd.to_numeric(d["version"], errors="coerce")
    g = d[d["iso"].astype(str).str.strip() == cfg["country"]]
    if g.empty:
        raise ValueError(f"the EIOPA workbook has no rows for {cfg['country']}")
    version = int(g["version"].max())
    if version < int(cfg["min_version"]):
        raise ValueError(f"the newest EIOPA data for {cfg['country']} are of version {version}, expected at least {cfg['min_version']}")
    g = g[g["version"] == version].copy()
    for k in ("econ", "insured", "ins_pct", "ins_pct_emdat", "unins_pct", "risk", "penetration", "score"):
        g[k] = pd.to_numeric(g[k], errors="coerce")
    g["peril"] = g["peril"].astype(str).str.strip()
    missing = sorted(set(cfg["perils"]) - set(g["peril"]))
    if missing:
        raise ValueError(f"the EIOPA data of {version} have no rows for {missing}")
    return g.set_index("peril"), version, str(g["country"].iloc[0]).strip()


def scheme(path: Path, cfg: dict, country: str, version: int) -> pd.DataFrame:
    d = pd.read_excel(path, sheet_name=cfg["scheme_sheet"])
    c = {k: find(d.columns, v) for k, v in S.items()}
    d = d.rename(columns={v: k for k, v in c.items()})[list(S)]
    d["version"] = pd.to_numeric(d["version"], errors="coerce")
    g = d[(d["country"].astype(str).str.strip() == country) & (d["version"] == version)]
    if g.empty:
        raise ValueError(f"the EIOPA insurance scheme sheet has no rows for {country} in {version}")
    return g.drop(columns=["version", "country"]).reset_index(drop=True)


def consistency(h: pd.DataFrame, tol: float) -> list[dict]:
    out = []
    for peril, r in h.iterrows():
        if not np.isfinite(r["econ"]) or r["econ"] <= 0:
            continue
        own = 100.0 * r["insured"] / r["econ"]
        out.append({"check": f"{peril}: insured share from the amounts against the EIOPA percentage (points)", "thrive": own, "reference": float(r["ins_pct"]), "difference_rel": abs(own - float(r["ins_pct"])), "tolerance": tol, "passed": bool(abs(own - float(r["ins_pct"])) <= tol)})
        src = [float(r["ins_pct"])] + ([float(r["ins_pct_emdat"])] if np.isfinite(r["ins_pct_emdat"]) and r["ins_pct_emdat"] > 0 else [])
        exp = 100.0 - float(np.mean(src))
        out.append({"check": f"{peril}: uninsured share against 100 minus the insured shares of the sources (points)", "thrive": float(r["unins_pct"]), "reference": exp, "difference_rel": abs(float(r["unins_pct"]) - exp), "tolerance": tol, "passed": bool(abs(float(r["unins_pct"]) - exp) <= tol)})
    return out


def buildings_by_region(bdir: Path, admin: pd.DataFrame) -> tuple[pd.DataFrame, dict, list]:
    summary = json.loads((bdir / "summary.json").read_text(encoding="utf-8"))
    teaser = json.loads((bdir / "teaser.json").read_text(encoding="utf-8"))
    failed = [c["check"] for c in summary.get("checks", []) if not c.get("passed") and c.get("gate", True)]
    if failed:
        raise ValueError("the buildings study did not pass its checks: " + "; ".join(failed))
    kinds = teaser["kinds"]
    rows = []
    for code, vals in teaser["m"].items():
        row = {"code": code}
        for i, k in enumerate(kinds):
            for j, m in enumerate(MEASURES):
                row[f"{k}_{m}"] = float(vals[i * len(MEASURES) + j])
        rows.append(row)
    m = pd.DataFrame(rows).set_index("code")
    missing = sorted(set(m.index) - set(admin.index))
    if missing:
        raise ValueError(f"the buildings study lists municipalities that ELSTAT does not: {missing[:5]}")
    m = m.join(admin[["region_code", "region"]])
    r = m.groupby(["region_code", "region"]).sum(numeric_only=True).reset_index()
    return r, summary, kinds


def run(config_path: Path, out_dir: Path, fetcher: Fetcher = fetch, eiopa_path: Path | None = None, admin_path: Path | None = None, buildings_dir: Path | None = None) -> dict:
    cfg = load_config(config_path)
    ei, links, sp, rg, bd, ad = cfg["eiopa"], cfg["link"], cfg["speech"], cfg["regulation"], cfg["buildings"], cfg["admin"]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-insurance-"))
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    for key, label, url, given in (("eiopa", ei["name"], ei["url"], eiopa_path), ("admin", ad["name"], ad["url"], admin_path)):
        if given is not None:
            paths[key] = Path(given)
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given), "ok": True, "error": None})
        else:
            p = work / f"{key}.xlsx"
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
    bdir = Path(buildings_dir) if buildings_dir is not None else Path(bd["dir"])
    for f in ("summary.json", "teaser.json"):
        ok = (bdir / f).exists()
        checks.append({"check": f"THRIVE buildings study, {f}", "url": str(bdir / f), "ok": ok, "error": None if ok else "missing: run the buildings study first"})
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    if ad.get("sha256") and digests["admin"] != ad["sha256"]:
        raise ValueError(f"the ELSTAT population file has SHA-256 {digests['admin']}, expected {ad['sha256']}")

    h, version, country = historical(paths["eiopa"], ei)
    sc = scheme(paths["eiopa"], ei, country, version)
    result_checks = consistency(h, float(ei["share_tolerance_points"]))
    (out_dir / "checks.json").write_text(json.dumps(result_checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    failed = [c for c in result_checks if not c["passed"]]
    if failed:
        raise ValueError("checks failed: " + "; ".join(f"{c['check']}: {c['thrive']:.2f} against {c['reference']:.2f}" for c in failed))

    admin = admin_table(paths["admin"]).set_index("code")
    regions, bsum, kinds = buildings_by_region(bdir, admin)
    tot_econ = float(h["econ"].sum())
    tot_ins = float(h["insured"].sum())
    all_perils_insured = 100.0 * tot_ins / tot_econ if tot_econ else float("nan")
    totals = bsum["totals"]
    rows = []
    for ln in links:
        r = h.loc[ln["peril"]]
        row = {"peril": ln["peril"], "name": ln["name"], "econ_meur": float(r["econ"]), "insured_meur": float(r["insured"]), "insured_pct": float(r["ins_pct"]), "uninsured_pct": float(r["unins_pct"]), "risk": float(r["risk"]), "penetration_score": float(r["penetration"]), "score": float(r["score"])}
        for m in ln["measures"]:
            row[f"tot_{m}"] = float(totals[f"tot_{m}"])
            if "res" in kinds:
                row[f"res_{m}"] = float(totals[f"res_{m}"])
                row[f"nres_{m}"] = float(totals[f"nres_{m}"])
        rows.append(row)
    nat = pd.DataFrame(rows)
    main_rp, rare_rp, deep_m, first_fire = bsum["main_rp"], bsum["rare_rp"], bsum["deep_m"], bsum["first_fire_year"]
    unins = {ln["peril"]: float(h.loc[ln["peril"], "unins_pct"]) for ln in links}
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "eiopa_version": version,
        "country": country,
        "perils": rows,
        "all_perils": {"econ_meur": tot_econ, "insured_meur": tot_ins, "insured_pct": all_perils_insured},
        "buildings_generated": bsum.get("generated"),
        "buildings_split_stated": bool("res" in kinds),
        "checks": result_checks,
        "method": "National losses and insured losses since 1980 come from the EIOPA dashboard input data (CatDat, adjusted). The built-up surface in the flood zones and the burnt areas comes from the THRIVE buildings study. No loss in euro is estimated for any municipality or region.",
    }
    sources = {
        "eiopa": {"name": ei["name"], "url": ei["url"], "page": ei["page"], "sha256": digests["eiopa"]},
        "speech": {"name": sp["name"], "url": sp["url"]},
        "regulation": {"name": rg["name"], "url": rg["url"]},
        "buildings": {"name": "THRIVE, built-up surface in the flood and fire zones of Greece", "url": str(bdir), "generated": bsum.get("generated")},
        "admin": {"name": ad["name"], "url": ad["url"], "sha256": digests["admin"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    lines = [
        "# Insurance protection gap and the built-up surface at risk in Greece",
        "",
        "Generated automatically by `thrive insurance`. No loss in euro is estimated for any municipality or region: there are no official insurance data below the national level.",
        "",
        f"EIOPA data version {version}, losses since 1980. All perils together: {tot_econ:,.0f} million EUR of economic losses, {tot_ins:,.0f} million EUR insured ({all_perils_insured:.1f}%).",
        "",
        "| Peril | Economic losses (m EUR) | Insured (m EUR) | Uninsured (%) | EIOPA score |",
        "|---|---|---|---|---|",
    ]
    for r in nat.itertuples():
        lines.append(f"| {r.peril} | {r.econ_meur:,.0f} | {r.insured_meur:,.0f} | {r.uninsured_pct:g} | {r.score:g} |")
    lines += ["", f"Built-up surface (THRIVE buildings study, {bsum.get('generated')}): {totals['tot_wet']:,.0f} m2 in the {main_rp}-year flood zone, {totals['tot_rare']:,.0f} m2 in the {rare_rp}-year zone, {totals['tot_deep']:,.0f} m2 in water of at least {deep_m:g} m, {totals['tot_burnt']:,.0f} m2 in areas burnt since {first_fire}.", "", "## Checks", ""]
    for c in result_checks:
        lines.append(f"- {c['check']}: {c['thrive']:.2f} against {c['reference']:.2f}: {'passed' if c['passed'] else 'FAILED'}")
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    label = {"res": "Κατοικίες", "nres": "Άλλες χρήσεις", "tot": "Σύνολο"}
    where = {"all": "δομημένη επιφάνεια (m²)", "wet": f"σε ζώνη πλημμύρας 1:{main_rp} (m²)", "rare": f"σε ζώνη πλημμύρας 1:{rare_rp} (m²)", "deep": f"σε βάθος {deep_m:g} m και άνω (m²)", "burnt": f"σε καμένες εκτάσεις από το {first_fire} (m²)"}
    hd = {"peril": "Κίνδυνος (EIOPA)", "name": "Κίνδυνος", "econ_meur": "Οικονομικές ζημιές από το 1980 (εκ. €, EIOPA)", "insured_meur": "Ασφαλισμένες ζημιές από το 1980 (εκ. €, EIOPA)", "insured_pct": "Ασφαλισμένες (%)", "uninsured_pct": "Χωρίς ασφάλιση (%)", "risk": "Εκτίμηση κινδύνου (EIOPA, 0 έως 4)", "penetration_score": "Ασφαλιστική διείσδυση (βαθμός EIOPA, 0 έως 4)", "score": "Εκτιμώμενο ασφαλιστικό κενό (βαθμός EIOPA, 0 έως 4)"}
    hd.update({f"{k}_{m}": f"{label[k]}, {where[m]}" for k in ("res", "nres", "tot") for m in MEASURES})
    reg = regions.copy()
    flood = [f"{k}_{m}" for k in kinds for m in ("wet", "rare", "deep")]
    fire = [f"{k}_burnt" for k in kinds]
    reg = reg[["region_code", "region"] + [f"{k}_all" for k in kinds] + flood + fire].rename(columns={"region_code": "Κωδικός Περιφέρειας (ΕΛΣΤΑΤ)", "region": "Περιφέρεια", **hd})
    reg["Πλημμύρα: χωρίς ασφάλιση σε εθνικό επίπεδο (%, EIOPA)"] = unins.get("Flood*")
    reg["Πυρκαγιά: χωρίς ασφάλιση σε εθνικό επίπεδο (%, EIOPA)"] = unins.get("Wildfire")
    scheme_out = sc.rename(columns={"asset": "Ακίνητα", "peril": "Κίνδυνος", "premium": "Ασφάλιστρο", "mandatory": "Υποχρεωτική ασφάλιση", "uptake": "Χρήση ασφάλισης", "penetration": "Εκτίμηση ασφαλιστικής διείσδυσης", "availability": "Διαθεσιμότητα κάλυψης", "relief": "Μηχανισμός αρωγής μετά την καταστροφή"})
    notes = pd.DataFrame({"Σημείωση": [
        "Δεν δίνεται εκτίμηση ζημίας σε ευρώ ανά Δήμο ή Περιφέρεια· δεν υπάρχουν επίσημα στοιχεία ασφάλισης κάτω από το εθνικό επίπεδο.",
        f"Ζημιές και ασφαλισμένες ζημιές από το 1980: EIOPA, δεδομένα του πίνακα για το ασφαλιστικό κενό, έκδοση {version} (CatDat, προσαρμοσμένες τιμές).",
        f"Όλοι οι κίνδυνοι μαζί: {gr(tot_econ)} εκ. € οικονομικές ζημιές, {gr(tot_ins)} εκ. € ασφαλισμένες ({f'{all_perils_insured:.1f}'.replace('.', ',')}%).",
        "Η Πρόεδρος της EIOPA ανέφερε στην Αθήνα (10.06.2026) ότι από το 1980 έχει καλυφθεί λιγότερο από περίπου το 5% για όλους τους κινδύνους.",
        "Δομημένη επιφάνεια σε ζώνες κινδύνου: μελέτη κτιρίων του THRIVE (JRC GHS-BUILT-S 2020, ζώνες πλημμύρας JRC, καμένες εκτάσεις EFFIS).",
        "Ο δείκτης 3 του Παραρτήματος V της πρότασης COM(2026) 730 (ποσοστό μη ασφαλισμένων ζημιών) είναι δείκτης σε επίπεδο Ένωσης· το κεφάλαιο τον στηρίζει με την εθνική εικόνα.",
    ]})
    with pd.ExcelWriter(out_dir / "insurance.xlsx") as xw:
        nat.rename(columns=hd).to_excel(xw, sheet_name="Ελλάδα", index=False)
        reg.to_excel(xw, sheet_name="Περιφέρειες", index=False)
        scheme_out.to_excel(xw, sheet_name="Ασφαλιστική κάλυψη", index=False)
        pd.DataFrame(result_checks).rename(columns={"check": "Έλεγχος", "thrive": "THRIVE", "reference": "Αναφορά", "difference_rel": "Διαφορά", "tolerance": "Όριο", "passed": "Πέρασε"}).to_excel(xw, sheet_name="Έλεγχοι", index=False)
        notes.to_excel(xw, sheet_name="Σημειώσεις", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
