"""Run the month-end close end to end without an AI client.

python scripts/close_demo.py 2026-10

Works on a fresh copy of the synthetic database in a temp folder, so it can be run
again and again and never touches data/fpa.db. Every checkpoint is approved as
"Demo User" so you can see the whole flow; with an AI client, those approvals only
come from a person in chat. The close pack is saved to exports/close_<period>.xlsx.
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fpa_variance_mcp.close import CloseManager  # noqa: E402
from fpa_variance_mcp.export import DEFAULT_EXPORT_DIR  # noqa: E402
from fpa_variance_mcp.sample_data import build  # noqa: E402
from fpa_variance_mcp.variance import FPAData, _fmt_money, _fmt_pct  # noqa: E402

APPROVER = "Demo User"


def show(res: dict) -> None:
    for e in res["steps_run"]:
        print(f"  [{e['step']:<10}] {e['actor']:<10} {e['result']}")
    cp = res["checkpoint"]
    if cp:
        print(f"  >> CHECKPOINT ({cp['type']}), waiting on a person. Needed: {cp['needed']}")
        print(f"     Why: {cp['why']}")


def commentary_from(cp: dict) -> str:
    """What the AI client would draft: built only from figures in the stored reports."""
    lines = {l["line"]: l for l in cp["consolidated"]["lines"]}
    e, r = lines["ebitda"], lines["revenue"]
    b = cp["consolidated"]["revenue_bridge"]
    movers = cp["consolidated"]["ebitda_movers"]
    out = [
        f"October EBITDA was {_fmt_money(e['actual'])} against a {_fmt_money(e['budget'])} budget, "
        f"{_fmt_money(abs(e['variance']))} {'favorable' if e['favorable'] else 'unfavorable'} "
        f"({_fmt_pct(e['variance_pct'])}).",
        f"Revenue was {_fmt_money(abs(r['variance']))} under budget: volume {_fmt_money(b['volume_effect'])} "
        f"offset by rate/mix of {_fmt_money(b['rate_effect'])}.",
        "Divisions: " + "; ".join(f"{m['division']} {_fmt_money(m['ebitda_variance'])}" for m in movers) + ".",
    ]
    for x in cp["review_items"][:3]:
        out.append(f"Review: {x['division']} {x['label'].lower()} {_fmt_money(x['variance'])} vs budget "
                   f"({_fmt_pct(x['variance_pct'])}); {x['division']} EBITDA {_fmt_money(x['division_ebitda_variance'])}.")
    return "\n".join(out)


def main() -> None:
    period = sys.argv[1] if len(sys.argv) > 1 else "2026-10"
    tmp = Path(tempfile.mkdtemp())
    build(tmp / "fpa.db")
    data = FPAData(tmp / "fpa.db")
    cm = CloseManager(data, export_dir=DEFAULT_EXPORT_DIR)

    print(f"MONTH-END CLOSE {period}  (synthetic data, approvals auto-given as '{APPROVER}')\n")
    run = cm.start_close(period)
    cid = run["close_id"]
    print(f"start_close -> close {cid}, step {run['step']}")

    print("\nadvance_close")
    res = cm.advance_close(cid)
    pull = next(e for e in res["steps_run"] if e["step"] == "PULL")["details"]
    print(f"  Pulled {pull['rows']} GL rows totaling {_fmt_money(pull['total'])}: "
          + ", ".join(f"{k} {v['rows']} rows" for k, v in pull["by_erp"].items()))
    show(res)

    if res["checkpoint"] and res["checkpoint"]["type"] == "mapping":
        for p in res["checkpoint"]["proposals"]:
            print(f"     Proposed: {p['source_erp']} {p['native_account']} ({p['division']}, "
                  f"{_fmt_money(p['amount'])}) -> {p['proposed_line']}. {p['rationale']}")
            print(f"  {APPROVER} approves via add_account_mapping")
            data.add_account_mapping(p["source_erp"], p["native_account"], p["proposed_line"], APPROVER,
                                     f"Accepted suggested mapping (nearest account {p['based_on']})")
        print("\nadvance_close")
        res = cm.advance_close(cid)
        show(res)

    cp = res["checkpoint"]
    print("\n     Top review items (division P&L lines, by effect on EBITDA):")
    print(f"     {'':<3}{'Division':<11}{'Line':<16}{'Variance':>9}{'Effect on EBITDA':>18}{'Division EBITDA var':>21}")
    for x in cp["review_items"][:5]:
        print(f"     {str(x['rank']) + '.':<3}{x['division']:<11}{x['label']:<16}{_fmt_money(x['variance']):>9}"
              f"{_fmt_money(x['effect_on_ebitda']):>18}{_fmt_money(x['division_ebitda_variance']):>21}")

    print("\nsubmit_commentary with a made-up figure")
    try:
        cm.submit_commentary(cid, "EBITDA beat budget by $4.25M on strong October billings.")
    except ValueError as e:
        print(f"  REJECTED: {e}")

    text = commentary_from(cp)
    print("\nsubmit_commentary (figures from the reports)")
    cm.submit_commentary(cid, text)
    for line in text.splitlines():
        print(f"  | {line}")
    print("\nTry final sign-off before the commentary is approved")
    try:
        cm.approve_checkpoint(cid, "final", APPROVER)
    except ValueError as e:
        print(f"  REFUSED: {e}")
    cm.approve_checkpoint(cid, "commentary", APPROVER, "Demo approval")
    print(f"approve_checkpoint commentary by {APPROVER}")

    print("\nadvance_close")
    res = cm.advance_close(cid)
    show(res)

    out = cm.approve_checkpoint(cid, "final", APPROVER, "Demo sign-off")
    print(f"\napprove_checkpoint final by {APPROVER} -> {out['status']}")

    s = out["summary"]
    e = s["ebitda"]
    repo = Path(__file__).resolve().parents[1]
    pack = Path(s["pack_path"])
    print("\nCLOSE SUMMARY")
    print(f"  Status: {s['status']}")
    print(f"  EBITDA {_fmt_money(e['actual'])} vs budget {_fmt_money(e['budget'])}: "
          f"{_fmt_money(e['variance'])} ({_fmt_pct(e['variance_pct'])}), "
          f"{'favorable' if e['favorable'] else 'unfavorable'}")
    print("  Top drivers: " + ", ".join(f"{m['division']} {_fmt_money(m['ebitda_variance'])}" for m in s["top_drivers"]))
    print(f"  Open items: {', '.join(s['open_items']) or 'none'}; {s['review_item_count']} flagged lines reviewed")
    print(f"  Close pack: {pack.relative_to(repo) if pack.is_relative_to(repo) else pack}")

    print("\nCLOSE LOG")
    for e in cm.get_close_log(cid):
        print(f"  {e['logged_at']}  {e['step']:<10} {e['actor']:<10} {e['result']}")

    print("\nA closed run can't be changed:")
    try:
        cm.submit_commentary(cid, "late edit")
    except ValueError as e:
        print(f"  REFUSED: {e}")


if __name__ == "__main__":
    main()
