import argparse
import sys

from thrive import __version__
from thrive.allocate import allocate, project_values
from thrive.audit import certify
from thrive.book import BOOK, PHASE_NOTES, PHASES, frameworks_for
from thrive.examples import (
    IDENTITY_CHANGES,
    LEVEE_COST,
    NEED_CHANGES,
    biased_decide,
    fair_decide,
    liscow_levees,
    need_blind_decide,
    recovery_example,
    triage_cases,
)
from thrive.recovery import robust_recovery
from thrive.weights import crossover


def _info() -> str:
    lines = [f"THRIVE {__version__}", "", "Companion software to the book:", f"  {BOOK.citation()}", ""]
    for phase in PHASES:
        lines.append(phase)
        if phase in PHASE_NOTES:
            lines.append(f"  {PHASE_NOTES[phase]}")
        for f in frameworks_for(phase):
            lines.append(f"  {f.acronym:<11} Table {f.table:<4} {f.name}")
    return "\n".join(lines)


def _demo() -> str:
    out = ["Examples only. None of these numbers is a THRIVE result.", "", "1. Which levee gets built? (example of Z. Liscow, NBER 2023)"]
    levees = liscow_levees()
    for eta in (0.0, 0.5, 1.0, 2.0):
        a, b = project_values(levees, eta)
        plan = allocate(levees, LEVEE_COST, eta)
        out.append(f"   eta {eta:.1f}: A €{a / 1e6:.1f}m, B €{b / 1e6:.1f}m, funded: {', '.join(plan.selected)}")
    flip = crossover(lambda e: project_values(levees, e)[0] - project_values(levees, e)[1])
    passes = crossover(lambda e: project_values(levees, e)[1] - LEVEE_COST)
    out.append(f"   B overtakes A at eta {flip:.2f} and passes the €10m cost at eta {passes:.2f}")
    out += ["", "2. Who recovered first? (made-up curves)"]
    groups = recovery_example()
    finding = robust_recovery(groups, {g: 1.0 for g in groups}, [0.90, 0.97])
    for a, days, order in zip(finding.alphas, finding.days, finding.orders):
        out.append(f"   recovered = {a:.0%}: " + ", ".join(f"{g} day {d}" for g, d in days.items()) + f"; first: {order[0]}")
    out.append(f"   same order under every threshold: {'yes' if finding.stable else 'no, so no finding is kept'}")
    out += ["", "3. Fairness check on three made-up decision rules"]
    cases = triage_cases()
    for label, rule in (("fair rule", fair_decide), ("rule that marks down foreign names", biased_decide), ("rule that ignores need", need_blind_decide)):
        cert = certify(cases, rule, IDENTITY_CHANGES, NEED_CHANGES)
        why = "" if cert.passed else " (" + ", ".join(c.name for c in cert.failures()) + ")"
        out.append(f"   {label}: {'PASS' if cert.passed else 'FAIL'}{why}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="thrive", description="THRIVE: who is protected first, and who recovers?")
    parser.add_argument("--version", action="version", version=f"thrive {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("info", help="show the book and the frameworks each phase builds on")
    sub.add_parser("cite", help="print the citation of the book")
    sub.add_parser("demo", help="run the worked examples of the README")
    pb = sub.add_parser("phase-b", help="who was in the water of Storm Daniel: Copernicus flood extent against the 1 km population grid")
    pb.add_argument("--config", default="config/phase-b.toml")
    pb.add_argument("--out", default="results/phase-b")
    pt = sub.add_parser("thriving", help="when did the flooded land of Thessaly come back: Sentinel-2 greenness after Storm Daniel")
    pt.add_argument("--config", default="config/thriving.toml")
    pt.add_argument("--out", default="results/thriving")
    pc = sub.add_parser("phase-c", help="replicate the wildfire result of the Hellenic Parliamentary Budget Office: growth of Greek regions after a fire")
    pc.add_argument("--config", default="config/phase-c.toml")
    pc.add_argument("--out", default="results/phase-c")
    pf = sub.add_parser("fires", help="who lives where wildfires burnt in Greece: EFFIS burnt areas against the 1 km population grid, for every municipality")
    pf.add_argument("--config", default="config/fires.toml")
    pf.add_argument("--out", default="results/fires")
    pl = sub.add_parser("floods", help="who lives where rivers can flood in Greece: JRC flood hazard maps for 10, 100 and 500 years against the 1 km population grid, for every municipality")
    pl.add_argument("--config", default="config/floods.toml")
    pl.add_argument("--out", default="results/floods")
    ph = sub.add_parser("heat", help="hot days where people live in Greece: daily maximum temperature of the European Drought Observatory against the 1 km population grid, for every municipality")
    ph.add_argument("--config", default="config/heat.toml")
    ph.add_argument("--out", default="results/heat")
    pp = sub.add_parser("crops-probe", help="check whether the open data for a study of heat and drought damage to crops in Thessaly can be downloaded and used")
    pp.add_argument("--config", default="config/crops-probe.toml")
    pp.add_argument("--out", default="results/crops-probe")
    ph = sub.add_parser("crops-heat", help="estimate whether cotton and maize in Thessaly are less green in ten-day periods with more hot days")
    ph.add_argument("--config", default="config/crops-heat.toml")
    ph.add_argument("--out", default="results/crops-heat")
    pe = sub.add_parser("crops-exposure", help="count the hot days of every Summer on the cotton and maize of Thessaly")
    pe.add_argument("--config", default="config/crops-exposure.toml")
    pe.add_argument("--out", default="results/crops-exposure")
    pn = sub.add_parser("crops-national", help="hectares of each crop in the flood, fire and heat zones of every municipality of Greece, stated only where the crop map matches Eurostat")
    pn.add_argument("--config", default="config/crops-national.toml")
    pn.add_argument("--out", default="results/crops-national")
    pu = sub.add_parser("buildings", help="square metres of built-up surface in the flood and fire zones of every municipality of Greece, checked against the ELSTAT Buildings Census 2021")
    pu.add_argument("--config", default="config/buildings.toml")
    pu.add_argument("--out", default="results/buildings")
    pg = sub.add_parser("energy", help="operating power stations of the RAAEY geoportal in the flood and fire zones of every region of Greece, stated only where they cover the DAPEEP capacity")
    pg.add_argument("--config", default="config/energy.toml")
    pg.add_argument("--out", default="results/energy")
    pu = sub.add_parser("energy-units", help="thermal and large hydro production units of ENTSO-E in the flood and fire zones of every region of Greece")
    pu.add_argument("--config", default="config/energy-units.toml")
    pu.add_argument("--out", default="results/energy-units")
    pi = sub.add_parser("insurance", help="the EIOPA insurance protection gap for Greece next to the built-up surface in the flood and fire zones, without any loss in euro below the national level")
    pi.add_argument("--config", default="config/insurance.toml")
    pi.add_argument("--out", default="results/insurance")
    pc = sub.add_parser("communications", help="household coverage by 5G and fibre of every region of Greece (European Commission, NUTS 2) beside its built-up surface in the flood and fire zones")
    pc.add_argument("--config", default="config/communications.toml")
    pc.add_argument("--out", default="results/communications")
    pk = sub.add_parser("crops-check", help="placebo and unseen-Summer checks of the crops heat estimates")
    pk.add_argument("--config", default="config/crops-check.toml")
    pk.add_argument("--out", default="results/crops-check")
    ps = sub.add_parser("site", help="update the page and the README from the latest results, or stop if a stated finding no longer holds")
    ps.add_argument("--root", default=".")
    ps.add_argument("--report", default=None)
    args = parser.parse_args(argv)
    if args.command == "info":
        print(_info())
    elif args.command == "cite":
        print(BOOK.citation())
    elif args.command == "demo":
        print(_demo())
    elif args.command == "phase-b":
        from pathlib import Path

        from thrive.data.phase_b import run as run_b

        summary = run_b(Path(args.config), Path(args.out))
        print(f"Phase B done: {summary['population_exposed']:,.0f} residents in flooded cells, {summary['flooded_km2']:,.0f} km2 flooded")
    elif args.command == "thriving":
        from pathlib import Path

        from thrive.data.thriving import run as run_t

        summary = run_t(Path(args.config), Path(args.out))
        print(f"Thriving done: {summary['items_used']} scenes used, direction: {summary['direction']}")
    elif args.command == "heat":
        from pathlib import Path

        from thrive.data.heat import run as run_h

        summary = run_h(Path(args.config), Path(args.out))
        print(f"Heat done: {len(summary['years'])} Summers, {summary['municipalities']} municipalities")
    elif args.command == "floods":
        from pathlib import Path

        from thrive.data.floods import run as run_l

        summary = run_l(Path(args.config), Path(args.out))
        main = summary["totals"][summary["main_return_period"]]
        print(f"Floods done: {main['residents']:,.0f} residents in the {summary['main_return_period']}-year flood zone, {summary['municipalities_hit']} of {summary['municipalities']} municipalities")
    elif args.command == "fires":
        from pathlib import Path

        from thrive.data.fires import run as run_f

        summary = run_f(Path(args.config), Path(args.out))
        print(f"Fires done: {summary['fires']} fires, {summary['municipalities_hit']} of {summary['municipalities']} municipalities")
    elif args.command == "phase-c":
        from pathlib import Path

        from thrive.data.phase_c import run as run_c

        summary = run_c(Path(args.config), Path(args.out))
        if not summary["replicated"]:
            print("Phase C done: the result of the Parliamentary Budget Office was NOT replicated; see report.md")
            return 3
        print(f"Phase C done: replicated on {summary['gate_observations']} observations in {summary['regions']} regions")
    elif args.command == "crops-probe":
        from pathlib import Path

        from thrive.data.crops_probe import run as run_p

        summary = run_p(Path(args.config), Path(args.out))
        print(f"Crops probe done: drought data ready {summary['edo_ready']}, cotton mapped {summary['cotton_mapped']}; see report.md")
    elif args.command == "crops-heat":
        from pathlib import Path

        from thrive.data.crops_heat import run as run_h

        summary = run_h(Path(args.config), Path(args.out))
        print(f"Crops heat done: {summary['cells']} squares, {summary['scenes_used']} scenes used, verdict: {summary['verdict']}")
    elif args.command == "crops-exposure":
        from pathlib import Path

        from thrive.data.crops_exposure import run as run_e

        summary = run_e(Path(args.config), Path(args.out))
        print(f"Crops exposure done: {summary['squares']} squares, Summers {', '.join(str(y) for y in summary['years'])}")
    elif args.command == "crops-national":
        from pathlib import Path

        from thrive.data.crops_national import run as run_n

        summary = run_n(Path(args.config), Path(args.out))
        print(f"Crops national done: stated {', '.join(summary['stated'])}, {summary['tiles']} crop map tiles, Summers {summary['heat_years'][0]} to {summary['heat_years'][-1]}")
    elif args.command == "buildings":
        from pathlib import Path

        from thrive.data.buildings import run as run_u

        summary = run_u(Path(args.config), Path(args.out))
        print(f"Buildings done: {summary['totals']['tot_all']:,.0f} m2 of built-up surface, split stated {summary['split_stated']}")
    elif args.command == "energy":
        from pathlib import Path

        from thrive.data.energy import run as run_g

        summary = run_g(Path(args.config), Path(args.out))
        print(f"Energy done: stated {', '.join(summary['stated'])}")
    elif args.command == "energy-units":
        from pathlib import Path

        from thrive.data.energy_units import run as run_u

        summary = run_u(Path(args.config), Path(args.out))
        print(f"Energy units done: {summary['units_counted']} units, {summary['mw_counted']:,.0f} MW, ENTSO-E {summary['entsoe_year']}")
    elif args.command == "insurance":
        from pathlib import Path

        from thrive.data.insurance import run as run_i

        summary = run_i(Path(args.config), Path(args.out))
        print(f"Insurance done: EIOPA version {summary['eiopa_version']}, all perils insured {summary['all_perils']['insured_pct']:.1f}%")
    elif args.command == "communications":
        from pathlib import Path

        from thrive.data.communications import run as run_c

        summary = run_c(Path(args.config), Path(args.out))
        print(f"Communications done: 5G at 3.4 to 3.8 GHz {summary['national']['g5_mid_pct']:.1f}% of households, FTTP {summary['national']['fttp_pct']:.1f}%")
    elif args.command == "crops-check":
        from pathlib import Path

        from thrive.data.crops_check import run as run_k

        summary = run_k(Path(args.config), Path(args.out))
        print(f"Crops check done: verdict {summary['verdict']}")
    elif args.command == "site":
        from pathlib import Path

        from thrive.site import SiteError, build

        try:
            out = build(Path(args.root))
        except SiteError as exc:
            lines = ["The page and the README were not changed, because these statements no longer match the latest results:", ""] + [f"- {p}" for p in exc.problems]
            text = "\n".join(lines)
            print(text)
            if args.report:
                Path(args.report).write_text(text + "\n", encoding="utf-8")
            return 2
        print("Updated: " + ", ".join(out["changed"]) if out["changed"] else "Page and README already match the latest results")
    else:
        parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
