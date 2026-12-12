import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_national import admin_table, load_config
from thrive.data.download import fetch_to_file, sha256
from thrive.data.insurance import buildings_by_region

DASHES = {0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: "-", 0x2212: "-"}
TECH = ["g5", "g5_mid", "fttp", "vhcn"]


def norm(s) -> str:
    return " ".join(str(s).translate(DASHES).replace("&amp;", "&").split()).lower()


def kpi_table(path: Path, cfg: dict) -> pd.DataFrame:
    d = pd.read_excel(path, sheet_name=cfg["sheet"])
    cols = {norm(c): c for c in d.columns}
    want = cfg["columns"]
    missing = [v for v in want.values() if norm(v) not in cols]
    if missing:
        raise KeyError(f"the Commission KPI workbook has no column {missing}")
    d = d.rename(columns={cols[norm(v)]: k for k, v in want.items()})[list(want)]
    d = d[d["country"].astype(str).str.strip() == cfg["country"]].copy()
    d["type"] = d["type"].astype(str).str.strip()
    for k in ["households"] + TECH:
        d[k] = pd.to_numeric(d[k], errors="coerce")
    return d


def national(path: Path, cfg: dict) -> dict:
    raw = pd.read_excel(path, sheet_name=cfg["sheet"], header=None, dtype=str)
    hit = [i for i in range(min(len(raw), 50)) if {"country", "metric"} <= {norm(v) for v in raw.iloc[i].dropna()}]
    if not hit:
        raise ValueError("the Commission dataset has no header row with Country and Metric")
    head = [norm(v) if isinstance(v, str) else "" for v in raw.iloc[hit[0]]]
    ci, mi, gi = head.index("country"), head.index("metric"), head.index("geography level")
    if cfg["year"] not in head:
        raise ValueError(f"the Commission dataset has no column for {cfg['year']}")
    yi = head.index(cfg["year"])
    body = raw.iloc[hit[0] + 1:]
    body = body[body[ci].astype(str).str.strip() == cfg["country"]]
    out = {}
    for key, metric in cfg["metrics"].items():
        for level in ("Total", "Rural"):
            r = body[(body[mi].map(norm) == norm(metric)) & (body[gi].astype(str).str.strip() == level)]
            v = pd.to_numeric(r[yi], errors="coerce").dropna() if len(r) else pd.Series(dtype=float)
            out[(key, level)] = float(v.iloc[0]) if len(v) else None
    return out


def run(config_path: Path, out_dir: Path, kpi_path: Path | None = None, dataset_path: Path | None = None, admin_path: Path | None = None, buildings_dir: Path | None = None) -> dict:
    cfg = load_config(config_path)
    kp, ds, rg, bd, ad = cfg["kpi"], cfg["dataset"], cfg["regions"], cfg["buildings"], cfg["admin"]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-communications-"))
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    for key, conf, given in (("kpi", kp, kpi_path), ("dataset", ds, dataset_path), ("admin", ad, admin_path)):
        if given is not None:
            paths[key] = Path(given)
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": conf["name"], "url": str(given), "ok": True, "error": None})
        else:
            p = work / f"{key}.xlsx"
            digests[key] = check(conf["name"], conf["url"], lambda u=conf["url"], p=p: fetch_to_file(u, p))
            paths[key] = p
    bdir = Path(buildings_dir) if buildings_dir is not None else Path(bd["dir"])
    for f in ("summary.json", "teaser.json"):
        ok = (bdir / f).exists()
        checks.append({"check": f"THRIVE buildings study, {f}", "url": str(bdir / f), "ok": ok, "error": None if ok else "missing: run the buildings study first"})
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    for key, conf in (("kpi", kp), ("dataset", ds), ("admin", ad)):
        if conf.get("sha256") and digests[key] != conf["sha256"]:
            raise ValueError(f"the file {key} has SHA-256 {digests[key]}, expected {conf['sha256']}: a new edition needs a new check of the config")

    k = kpi_table(paths["kpi"], kp)
    nuts = sorted(set(rg.values()))
    result_checks = []
    for t in ("Overall", "Rural"):
        got = sorted(k.loc[k["type"] == t, "nuts2"].astype(str).str.strip())
        result_checks.append({"check": f"NUTS 2 regions of Greece in the KPI workbook, {t}", "thrive": float(len(got)), "reference": float(len(nuts)), "difference_rel": 0.0 if got == nuts else 1.0, "tolerance": 0.0, "passed": got == nuts})
    ov = k[k["type"] == "Overall"].set_index("nuts2")
    ru = k[k["type"] == "Rural"].set_index("nuts2")
    over = [f"{n} {c}" for n in ov.index for c in TECH if not (0 <= ov.loc[n, c] <= ov.loc[n, "households"])]
    result_checks.append({"check": "Covered households never exceed the households of the region", "thrive": float(len(over)), "reference": 0.0, "difference_rel": float(len(over)), "tolerance": 0.0, "passed": not over})
    nat = national(paths["dataset"], ds)
    tol = float(ds["tolerance"])
    for key, col in (("households", "households"), ("fttp", "fttp"), ("g5", "g5"), ("g5_mid", "g5_mid")):
        ref = nat.get((key, "Total"))
        if ref is None:
            continue
        v = float(ov[col].sum())
        rel = abs(v - ref) / ref if ref else 1.0
        result_checks.append({"check": f"Sum of the 13 regions against the national figure of the study, {col} (households)", "thrive": v, "reference": ref, "difference_rel": rel, "tolerance": tol, "passed": bool(rel <= tol)})
    admin = admin_table(paths["admin"]).set_index("code")
    regions, bsum, kinds = buildings_by_region(bdir, admin)
    codes = sorted(regions["region_code"].astype(str))
    result_checks.append({"check": "ELSTAT regions of the buildings study mapped to NUTS 2", "thrive": float(len(set(codes) & set(rg))), "reference": float(len(rg)), "difference_rel": 0.0 if set(codes) == set(rg) else 1.0, "tolerance": 0.0, "passed": set(codes) == set(rg)})
    (out_dir / "checks.json").write_text(json.dumps(result_checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    failed = [c for c in result_checks if not c["passed"]]
    if failed:
        raise ValueError("checks failed: " + "; ".join(f"{c['check']}: {c['thrive']:,.2f} against {c['reference']:,.2f}" for c in failed))

    rows = []
    for r in regions.itertuples():
        n = rg[str(r.region_code)]
        o, u = ov.loc[n], ru.loc[n]
        hh = float(o["households"])
        row = {"region_code": str(r.region_code), "region": r.region, "nuts2": n, "households": hh, "households_rural": float(u["households"])}
        for c in TECH:
            row[f"{c}_pct"] = 100.0 * float(o[c]) / hh if hh else np.nan
            row[f"{c}_without"] = hh - float(o[c])
            row[f"{c}_rural_pct"] = 100.0 * float(u[c]) / float(u["households"]) if float(u["households"]) else np.nan
        tot = float(getattr(r, "tot_all"))
        for m in ("wet", "rare", "deep", "burnt"):
            row[f"built_{m}_pct"] = 100.0 * float(getattr(r, f"tot_{m}")) / tot if tot else np.nan
        rows.append(row)
    t = pd.DataFrame(rows).sort_values("region_code").reset_index(drop=True)
    hh_all = float(t["households"].sum())
    nat_row = {"households": hh_all}
    for c in TECH:
        nat_row[f"{c}_pct"] = 100.0 * float(ov[c].sum()) / hh_all
        nat_row[f"{c}_without"] = hh_all - float(ov[c].sum())
        nat_row[f"{c}_rural_pct"] = 100.0 * float(ru[c].sum()) / float(ru["households"].sum())
    main_rp, rare_rp, deep_m, first_fire = bsum["main_rp"], bsum["rare_rp"], bsum["deep_m"], bsum["first_fire_year"]
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "reference": "mid-2025",
        "national": nat_row,
        "regions": t.replace({np.nan: None}).to_dict("records"),
        "buildings_generated": bsum.get("generated"),
        "checks": result_checks,
        "method": "Household coverage by 5G, 5G in the 3.4-3.8 GHz band, FTTP and fixed very high capacity networks comes from the European Commission Digital Decade 2026 KPI workbook at NUTS 2 level (Connectivity Coverage in Europe 2025, mid-2025, data collected from the national regulators). The share of built-up surface in the flood zones and burnt areas comes from the THRIVE buildings study. The positions of mobile base stations are not public in bulk, so the exposure of the network itself is not measured.",
    }
    teaser = {"rp": [main_rp, rare_rp, deep_m], "fire": first_fire, "r": {row["region_code"]: [round(row[f"{c}_pct"], 1) for c in TECH] + [round(row[f"built_{m}_pct"], 2) for m in ("wet", "deep", "burnt")] for row in rows}}
    sources = {
        "kpi": {"name": kp["name"], "url": kp["url"], "page": kp["page"], "licence": kp["licence"], "sha256": digests["kpi"]},
        "dataset": {"name": ds["name"], "url": ds["url"], "sha256": digests["dataset"]},
        "buildings": {"name": "THRIVE, built-up surface in the flood and fire zones of Greece", "url": str(bdir), "generated": bsum.get("generated")},
        "admin": {"name": ad["name"], "url": ad["url"], "sha256": digests["admin"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    lines = ["# Connectivity gaps and the flood and fire zones of Greece", "", "Generated automatically by `thrive communications`. Household coverage, mid-2025, European Commission (Digital Decade 2026, NUTS 2). Built-up surface from the THRIVE buildings study.", "", "| Region | NUTS 2 | Households | 5G (%) | 5G 3.4-3.8 GHz (%) | FTTP (%) | Built-up in flood zone (%) | Built-up burnt (%) |", "|---|---|---|---|---|---|---|---|"]
    for row in rows:
        lines.append(f"| {row['region']} | {row['nuts2']} | {row['households']:,.0f} | {row['g5_pct']:.1f} | {row['g5_mid_pct']:.1f} | {row['fttp_pct']:.1f} | {row['built_wet_pct']:.2f} | {row['built_burnt_pct']:.2f} |")
    lines += ["", "## Checks", ""] + [f"- {c['check']}: {c['thrive']:,.0f} against {c['reference']:,.0f}: {'passed' if c['passed'] else 'FAILED'}" for c in result_checks]
    lines += ["", "## Limits", "", "- Coverage is household-weighted and given by region; it says where connectivity is missing, not whether the network itself lies in a flood zone or a burnt area.", "- The positions of mobile base stations are kept by EETT and by the Broadband Map of the Ministry of Digital Governance and are not published in bulk."]
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "teaser.json").write_text(json.dumps(teaser, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    hd = {
        "region_code": "Κωδικός Περιφέρειας (ΕΛΣΤΑΤ)", "region": "Περιφέρεια", "nuts2": "NUTS 2", "households": "Νοικοκυριά", "households_rural": "Νοικοκυριά σε αγροτικές περιοχές",
        "g5_pct": "Κάλυψη 5G (%)", "g5_mid_pct": "Κάλυψη 5G στα 3,4 έως 3,8 GHz (%)", "fttp_pct": "Οπτική ίνα έως το σπίτι, FTTP (%)", "vhcn_pct": "Δίκτυα πολύ υψηλής χωρητικότητας, FTTP και DOCSIS 3.1 (%)",
        "g5_without": "Νοικοκυριά χωρίς 5G", "g5_mid_without": "Νοικοκυριά χωρίς 5G στα 3,4 έως 3,8 GHz", "fttp_without": "Νοικοκυριά χωρίς FTTP", "vhcn_without": "Νοικοκυριά χωρίς δίκτυο πολύ υψηλής χωρητικότητας",
        "g5_rural_pct": "Κάλυψη 5G, αγροτικές περιοχές (%)", "g5_mid_rural_pct": "Κάλυψη 5G στα 3,4 έως 3,8 GHz, αγροτικές περιοχές (%)", "fttp_rural_pct": "FTTP, αγροτικές περιοχές (%)", "vhcn_rural_pct": "Δίκτυα πολύ υψηλής χωρητικότητας, αγροτικές περιοχές (%)",
        "built_wet_pct": f"Δομημένη επιφάνεια σε ζώνη πλημμύρας 1:{main_rp} (%)", "built_rare_pct": f"Δομημένη επιφάνεια σε ζώνη πλημμύρας 1:{rare_rp} (%)", "built_deep_pct": f"Δομημένη επιφάνεια σε βάθος {deep_m:g} m και άνω (%)", "built_burnt_pct": f"Δομημένη επιφάνεια σε καμένες εκτάσεις από το {first_fire} (%)",
    }
    order = ["region_code", "region", "nuts2", "households", "g5_pct", "g5_mid_pct", "fttp_pct", "vhcn_pct", "g5_without", "g5_mid_without", "fttp_without", "vhcn_without", "households_rural", "g5_rural_pct", "g5_mid_rural_pct", "fttp_rural_pct", "vhcn_rural_pct", "built_wet_pct", "built_rare_pct", "built_deep_pct", "built_burnt_pct"]
    notes = pd.DataFrame({"Σημείωση": [
        "Μέτρηση έκθεσης και ψηφιακού κενού, όχι εκτίμηση ζημιάς.",
        "Κάλυψη νοικοκυριών στα μέσα του 2025: Ευρωπαϊκή Επιτροπή, Ψηφιακή Δεκαετία 2026, δείκτες συνδεσιμότητας σε επίπεδο NUTS 2, από τη μελέτη Connectivity Coverage in Europe 2025. Τα στοιχεία συλλέγονται από τις Εθνικές Ρυθμιστικές Αρχές. Άδεια CC BY 4.0, © Ευρωπαϊκή Ένωση 2026.",
        "Το άθροισμα των 13 Περιφερειών ελέγχεται με τον εθνικό αριθμό του τελικού συνόλου δεδομένων της ίδιας μελέτης.",
        "Δομημένη επιφάνεια σε ζώνες πλημμύρας και καμένες εκτάσεις: μελέτη κτιρίων του THRIVE (GHS-BUILT-S του JRC, ζώνες πλημμύρας του JRC, καμένες εκτάσεις EFFIS).",
        "Οι θέσεις των σταθμών βάσης κινητής τηλεφωνίας δεν διατίθενται συνολικά από την ΕΕΤΤ ή τον Χάρτη Ευρυζωνικότητας και Μητρώο Δικτύων. Γι' αυτό δεν μετράται αν το ίδιο το δίκτυο βρίσκεται σε ζώνη πλημμύρας ή σε καμένη έκταση.",
    ]})
    with pd.ExcelWriter(out_dir / "communications.xlsx") as xw:
        t[order].rename(columns=hd).to_excel(xw, sheet_name="Περιφέρειες", index=False)
        pd.DataFrame([{hd[c]: nat_row[c] for c in nat_row}]).to_excel(xw, sheet_name="Ελλάδα", index=False)
        pd.DataFrame(result_checks).rename(columns={"check": "Έλεγχος", "thrive": "THRIVE", "reference": "Αναφορά", "difference_rel": "Σχετική διαφορά", "tolerance": "Όριο", "passed": "Πέρασε"}).to_excel(xw, sheet_name="Έλεγχοι", index=False)
        notes.to_excel(xw, sheet_name="Σημειώσεις", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
