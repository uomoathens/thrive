import io
import json
import os
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from thrive.data.crops_national import admin_table, load_config, polygons
from thrive.data.download import USER_AGENT, fetch_to_file, sha256
from thrive.data.energy import MEASURES, flood_code, hazards
from thrive.data.fires import municipalities
from thrive.data.phase_c import fire_polygons


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def child(el, name: str):
    for c in el:
        if local(c.tag) == name:
            return c
    return None


def find_all(el, name: str):
    return [c for c in el.iter() if local(c.tag) == name]


def parse_units(xml: bytes) -> pd.DataFrame:
    root = ET.fromstring(xml)
    if local(root.tag).startswith("Acknowledgement"):
        reason = " ".join((t.text or "").strip() for t in find_all(root, "text"))
        if "No matching data" in reason or "999" in " ".join((t.text or "") for t in find_all(root, "code")):
            return pd.DataFrame(columns=["eic", "name", "psr", "mw"])
        raise ValueError(f"ENTSO-E refused the request: {reason[:300]}")
    rows = []
    for ts in find_all(root, "TimeSeries"):
        eic = child(ts, "registeredResource.mRID")
        name = child(ts, "registeredResource.name")
        psr_el = child(ts, "MktPSRType")
        psr = child(psr_el, "psrType") if psr_el is not None else None
        qs = [float(q.text) for q in find_all(ts, "quantity") if q.text and q.text.strip()]
        if eic is None or psr is None or not qs:
            raise ValueError("an ENTSO-E time series lacks the unit code, the production type or the capacity")
        rows.append({"eic": eic.text.strip(), "name": (name.text or "").strip() if name is not None else "", "psr": psr.text.strip(), "mw": max(qs)})
    df = pd.DataFrame(rows, columns=["eic", "name", "psr", "mw"])
    if len(df) and df["eic"].duplicated().any():
        df = df.groupby("eic", as_index=False).agg(name=("name", "first"), psr=("psr", "first"), mw=("mw", "max"))
    return df


def entsoe_url(cfg: dict, year: int) -> str:
    params = [("documentType", cfg["document_type"]), ("processType", cfg["process_type"]), ("in_Domain", cfg["domain"]), ("periodStart", f"{year}01010000"), ("periodEnd", f"{year + 1}01010000")]
    return cfg["api"] + "?" + urllib.parse.urlencode(params)


def entsoe_fetch(url: str, token: str, retries: int = 4, timeout: int = 180) -> bytes:
    import time

    full = url + "&" + urllib.parse.urlencode([("securityToken", token)])
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(full, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            if exc.code in (400, 401, 403) and body:
                return body
            last = f"HTTP {exc.code}"
        except Exception as exc:
            last = type(exc).__name__
        time.sleep(2 ** attempt)
    raise RuntimeError(f"could not reach ENTSO-E ({last})")


def jrc_units(path: Path, cfg: dict) -> pd.DataFrame:
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if Path(n).name == cfg["member"]]
        if len(names) != 1:
            raise ValueError(f"the JRC archive holds {len(names)} files named {cfg['member']}")
        d = pd.read_csv(io.BytesIO(z.read(names[0])), dtype=str)
    need = {"eic_p", "eic_g", "name_g", "lat", "lon", "country", "type_g"}
    if not need <= set(d.columns):
        raise ValueError(f"the JRC units table lacks {sorted(need - set(d.columns))}")
    d = d[d["country"].str.strip() == cfg["country"]].copy()
    d["lat"] = pd.to_numeric(d["lat"], errors="coerce")
    d["lon"] = pd.to_numeric(d["lon"], errors="coerce")
    return d.dropna(subset=["lat", "lon"])


def locate(units: pd.DataFrame, jrc: pd.DataFrame, extra: list[dict]) -> pd.DataFrame:
    by = {}
    for r in jrc.itertuples():
        for k in (r.eic_g, r.eic_p):
            if isinstance(k, str) and k.strip():
                by.setdefault(k.strip(), (r.lat, r.lon, "JRC-PPDB-OPEN", r.name_g))
    for e in extra:
        by[str(e["eic"]).strip()] = (float(e["lat"]), float(e["lon"]), str(e["source"]), str(e.get("name", "")))
    out = units.copy()
    got = [by.get(e) for e in out["eic"]]
    out["lat"] = [g[0] if g else np.nan for g in got]
    out["lon"] = [g[1] if g else np.nan for g in got]
    out["located_by"] = [g[2] if g else "" for g in got]
    return out


def run(config_path: Path, out_dir: Path, xml_by_year: dict | None = None, token: str | None = None, flood_paths: dict | None = None, effis_path: Path | None = None, munis_path: Path | None = None, admin_path: Path | None = None, jrc_path: Path | None = None) -> dict:
    import geopandas as gpd

    cfg = load_config(config_path)
    es, jr, pl, ad, mc, fc, ef, an = cfg["entsoe"], cfg["jrc"], cfg["placement"], cfg["admin"], cfg["municipalities"], cfg["flood"], cfg["effis"], cfg["analysis"]
    extra = cfg.get("location", [])
    types = {str(k): v for k, v in es["types"].items()}
    crs = int(an["crs"])
    rp = int(fc["return_period"])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="thrive-energy-units-"))
    checks, digests, paths = [], {}, {}

    def check(name, url, fn):
        try:
            value = fn()
            checks.append({"check": name, "url": url, "ok": True, "error": None})
            return value
        except Exception as exc:
            checks.append({"check": name, "url": url, "ok": False, "error": str(exc)})
            return None

    items = [(f"rp{rp}", f"JRC river flood hazard, {rp}-year return period", fc["base_url"] + fc["depth_file"].format(rp=rp)), ("permanent", "JRC permanent water bodies", fc["base_url"] + fc["permanent_file"]), ("spurious", "JRC spurious depth areas", fc["base_url"] + fc["spurious_file"])]
    items += [("effis", ef["name"], ef["url"]), ("munis", mc["name"], mc["url"]), ("admin", ad["name"], ad["url"]), ("jrc", jr["name"], jr["url"])]
    given = {**(flood_paths or {}), "effis": effis_path, "munis": munis_path, "admin": admin_path, "jrc": jrc_path}
    for key, label, url in items:
        if given.get(key) is not None:
            paths[key] = Path(given[key])
            digests[key] = sha256(paths[key].read_bytes())
            checks.append({"check": label, "url": str(given[key]), "ok": True, "error": None})
        else:
            p = work / f"{key}-{Path(url.split('?')[0]).name}"
            digests[key] = check(label, url, lambda u=url, p=p: fetch_to_file(u, p))
            paths[key] = p
    year = datetime.now(timezone.utc).year
    raw, used_year = None, None
    if xml_by_year is None:
        tok = token or os.environ.get(es["token_env"], "")
        if not tok:
            checks.append({"check": es["name"], "url": entsoe_url(es, year), "ok": False, "error": f"the secret {es['token_env']} is not set"})
        else:
            for y in (year, year - 1):
                url = entsoe_url(es, y)
                body = check(f"{es['name']}, {y}", url, lambda u=url: entsoe_fetch(u, tok))
                if body is None:
                    break
                if len(parse_units(body)):
                    raw, used_year = body, y
                    break
    else:
        for y in (year, year - 1):
            if y in xml_by_year and len(parse_units(xml_by_year[y])):
                raw, used_year = xml_by_year[y], y
                break
        checks.append({"check": es["name"], "url": "given", "ok": raw is not None, "error": None if raw is not None else "no units given"})
    if raw is None and all(x["ok"] for x in checks):
        checks.append({"check": es["name"], "url": entsoe_url(es, year), "ok": False, "error": f"ENTSO-E holds no production units for {es['domain']} in {year} or {year - 1}"})
    (out_dir / "preflight.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not all(x["ok"] for x in checks):
        raise RuntimeError("preflight failed: " + " | ".join(f"{x['check']} {x['url']}: {x['error']}" for x in checks if not x["ok"]))
    for key, conf in (("munis", mc), ("admin", ad), ("jrc", jr)):
        if conf.get("sha256") and digests[key] != conf["sha256"]:
            raise ValueError(f"the file {key} has SHA-256 {digests[key]}, expected {conf['sha256']}")

    units_all = parse_units(raw)
    units = units_all[units_all["psr"].isin(types)].copy()
    units = locate(units, jrc_units(paths["jrc"], jr), extra)
    missing = units[units["lat"].isna()]
    if len(missing):
        (out_dir / "unlocated.json").write_text(json.dumps(missing[["eic", "name", "psr", "mw"]].to_dict("records"), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        raise ValueError(f"{len(missing)} ENTSO-E units ({missing['mw'].sum():,.0f} MW) have no coordinates; add each to [[location]] in the config with its official source: " + "; ".join(f"{r.eic} {r.name} ({r.mw:g} MW)" for r in missing.itertuples()))

    munis = municipalities(paths["munis"], mc, crs).reset_index(drop=True)
    if len(munis) != int(mc["expected"]):
        raise ValueError(f"{len(munis)} municipalities found, expected {mc['expected']}")
    munis["mid"] = np.arange(len(munis))
    admin = admin_table(paths["admin"]).set_index("code")
    if set(admin.index) != set(munis["code"]):
        raise ValueError("the ELSTAT population file and the boundaries list different municipalities")
    munis = munis.join(admin, on="code")
    pts = gpd.GeoDataFrame(units, geometry=gpd.points_from_xy(units["lon"], units["lat"]), crs=4326).to_crs(crs)
    p = pd.DataFrame({"x": pts.geometry.x, "y": pts.geometry.y, "mw": units["mw"].to_numpy(), "station": units["eic"].to_numpy(), "tech": units["psr"].to_numpy()})

    flood = flood_code(paths, rp, munis, float(fc["deep_m"]))
    zp = paths["effis"]
    if zipfile.is_zipfile(zp):
        unpacked = work / "effis"
        with zipfile.ZipFile(zp) as zf:
            zf.extractall(unpacked)
        found = sorted(q for q in unpacked.rglob("*") if q.suffix.lower() in (".shp", ".gpkg"))
        if not found:
            raise ValueError("the EFFIS archive holds no vector layer")
        layer_path = found[0]
    else:
        layer_path = zp
    fires, fire_info = fire_polygons(layer_path, ef, munis, crs)
    first_fire = int(ef["first_year"])
    unparsed = fire_info["unparsed_dates"] / max(fire_info["features_in_box"], 1)
    if unparsed > float(ef["max_unparsed_share"]):
        raise ValueError(f"{fire_info['unparsed_dates']} of {fire_info['features_in_box']} fire dates could not be read")
    fires = fires[fires["fire_year"].notna() & (fires["fire_year"] >= first_fire)].copy()
    fu = polygons(gpd.GeoDataFrame({"v": [1]}, geometry=[fires.geometry.union_all()], crs=crs)) if len(fires) else None
    near_m = float(ef["near_m"])
    h = hazards(p, crs, munis, flood, fu, near_m)
    snap = float(pl["snap_m"])
    outside = h["mid"] < 0
    snapped = []
    if outside.any():
        g = gpd.GeoSeries(gpd.points_from_xy(h.loc[outside, "x"], h.loc[outside, "y"]), crs=crs)
        idx, dist = munis.sindex.nearest(g, return_distance=True, return_all=False)
        for k, (i_pt, i_m) in enumerate(zip(idx[0], idx[1])):
            row = h.index[outside][i_pt]
            if dist[k] <= snap:
                h.loc[row, "mid"] = int(munis["mid"].iloc[i_m])
                snapped.append({"eic": h.loc[row, "station"], "distance_m": float(dist[k])})
    far = h[h["mid"] < 0]
    result_checks = [{"check": f"Units more than {snap:g} m from any ELSTAT municipality", "thrive": float(len(far)), "reference": 0.0, "difference_rel": float(len(far)), "tolerance": 0.0, "passed": bool(len(far) == 0)}]
    (out_dir / "checks.json").write_text(json.dumps(result_checks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if len(far):
        raise ValueError("checks failed: units far from Greece: " + ", ".join(far["station"].astype(str)))

    region_of = munis.set_index("mid")["region_code"]
    names = munis.drop_duplicates("region_code").set_index("region_code")["region"]
    h["region_code"] = region_of.reindex(h["mid"]).to_numpy()
    rows = []
    for (rc, t), g in h.groupby(["region_code", "tech"]):
        row = {"region_code": rc, "region": names.get(rc, rc), "tech": t, "tech_name": types[t], "mw_all": float(g["mw"].sum()), "n_all": int(len(g))}
        for m in MEASURES[1:]:
            row[f"mw_{m}"] = float(g.loc[g[m], "mw"].sum())
            row[f"n_{m}"] = int(g[m].sum())
        rows.append(row)
    rt = pd.DataFrame(rows)
    cols = [f"mw_{m}" for m in MEASURES] + [f"n_{m}" for m in MEASURES]
    nat = rt.groupby(["tech", "tech_name"])[cols].sum().reset_index()
    deep_m = float(fc["deep_m"])
    summary = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "entsoe_year": used_year,
        "units_listed": int(len(units_all)),
        "units_counted": int(len(units)),
        "mw_counted": float(units["mw"].sum()),
        "located_by": units["located_by"].value_counts().to_dict(),
        "snapped": snapped,
        "flood_rp": rp,
        "deep_m": deep_m,
        "first_fire_year": first_fire,
        "near_m": near_m,
        "totals": {r["tech"]: {c: float(r[c]) for c in cols} for r in nat.to_dict("records")},
        "checks": result_checks,
        "fire_layer": fire_info,
        "method": "Production units and their installed capacity come from ENTSO-E (14.1.B) for the Greek bidding zone; only the production types of the config are counted. Each unit is placed by its EIC code at the coordinates of JRC-PPDB-OPEN, or at coordinates given with an official source in the config. A unit counts in the flood zone when the JRC flood map pixel under it is wet, in deep water when its depth is at least the stated metres, and as burnt when it lies in an EFFIS burnt area since the first year.",
    }
    sources = {
        "entsoe": {"name": es["name"], "url": entsoe_url(es, used_year), "terms": es["terms"], "sha256": sha256(raw)},
        "jrc": {"name": jr["name"], "url": jr["url"], "doi": jr.get("doi"), "licence": jr.get("licence"), "sha256": digests["jrc"]},
        "extra_locations": [{"eic": e["eic"], "source": e["source"]} for e in extra],
        "flood": {"name": fc["name"], "url": fc["base_url"], "doi": fc.get("doi"), "sha256": {k: digests[k] for k in (f"rp{rp}", "permanent", "spurious")}},
        "effis": {"name": ef["name"], "url": ef["url"], "sha256": digests["effis"]},
        "municipalities": {"name": mc["name"], "url": mc["url"], "sha256": digests["munis"]},
        "admin": {"name": ad["name"], "url": ad["url"], "sha256": digests["admin"]},
        "retrieved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    lines = ["# Thermal and large hydro units in the flood and fire zones of Greece", "", "Generated automatically by `thrive energy-units`. Results are given by region only; the positions of units are not published (Article 5(4) of the proposal).", "", f"ENTSO-E year {used_year}: {len(units)} units, {units['mw'].sum():,.0f} MW.", "", "| Type | MW | Units | Flood zone (MW) | Deep water (MW) | Burnt (MW) | Within {near_m:g} m of burnt (MW) |".replace("{near_m:g}", f"{near_m:g}"), "|---|---|---|---|---|---|---|"]
    for r in nat.itertuples():
        lines.append(f"| {r.tech} | {r.mw_all:,.0f} | {r.n_all} | {r.mw_wet:,.0f} | {r.mw_deep:,.0f} | {r.mw_burnt:,.0f} | {r.mw_near:,.0f} |")
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    (out_dir / "sources.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    hd = {"region_code": "Κωδικός Περιφέρειας (ΕΛΣΤΑΤ)", "region": "Περιφέρεια", "tech_name": "Καύσιμο ή τύπος", "mw_all": "Εγκατεστημένη ισχύς (MW)", "mw_wet": f"Σε ζώνη πλημμύρας 1:{rp} (MW)", "mw_deep": f"Σε βάθος {deep_m:g} m και άνω (MW)", "mw_burnt": f"Μέσα σε καμένες εκτάσεις από το {first_fire} (MW)", "mw_near": f"Έως {near_m:g} m από καμένες εκτάσεις (MW)", "n_all": "Μονάδες", "n_wet": f"Μονάδες σε ζώνη πλημμύρας 1:{rp}", "n_deep": f"Μονάδες σε βάθος {deep_m:g} m και άνω", "n_burnt": "Μονάδες σε καμένες εκτάσεις", "n_near": f"Μονάδες έως {near_m:g} m από καμένες εκτάσεις"}
    order = ["mw_all", "mw_wet", "mw_deep", "mw_burnt", "mw_near", "n_all", "n_wet", "n_deep", "n_burnt", "n_near"]
    notes = pd.DataFrame({"Σημείωση": [
        "Μέτρηση έκθεσης, όχι εκτίμηση ζημιάς.",
        f"Μονάδες παραγωγής και εγκατεστημένη ισχύς: ENTSO-E, Installed Capacity per Production Unit (14.1.B), ελληνική ζώνη προσφορών, έτος {used_year}. Μετρώνται οι θερμικές μονάδες και τα μεγάλα υδροηλεκτρικά· οι ΑΠΕ μετρώνται χωριστά από τη ΡΑΑΕΥ.",
        "Θέσεις: JRC-PPDB-OPEN με αντιστοίχιση του κωδικού EIC κάθε μονάδας, ή συντεταγμένες με επίσημη πηγή στο config.",
        f"Πλημμύρα: ζώνη {rp} ετών του JRC (EFAS, έκδοση 3)· βάθος {deep_m:g} m και άνω. Πυρκαγιές: καμένες εκτάσεις EFFIS από το {first_fire}, και απόσταση έως {near_m:g} m.",
        "Τα αποτελέσματα δίνονται μόνο ανά Περιφέρεια· οι θέσεις των μονάδων δεν δημοσιεύονται (άρθρο 5(4) της πρότασης Κανονισμού).",
    ]})
    with pd.ExcelWriter(out_dir / "energy-units.xlsx") as xw:
        rt.sort_values(["region_code", "tech"])[["region_code", "region", "tech_name"] + order].rename(columns=hd).to_excel(xw, sheet_name="Περιφέρειες", index=False)
        nat[["tech_name"] + order].rename(columns=hd).to_excel(xw, sheet_name="Ελλάδα", index=False)
        pd.DataFrame(result_checks).rename(columns={"check": "Έλεγχος", "thrive": "THRIVE", "reference": "Αναφορά", "difference_rel": "Διαφορά", "tolerance": "Όριο", "passed": "Πέρασε"}).to_excel(xw, sheet_name="Έλεγχοι", index=False)
        notes.to_excel(xw, sheet_name="Σημειώσεις", index=False)
        pd.DataFrame([{"Πηγή": v["name"], "Διεύθυνση": v["url"]} for v in sources.values() if isinstance(v, dict)]).to_excel(xw, sheet_name="Πηγές", index=False)
    return summary
