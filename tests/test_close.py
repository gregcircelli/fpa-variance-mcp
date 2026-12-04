import asyncio
import json

import pytest
from openpyxl import load_workbook

from fpa_variance_mcp import FPAData
from fpa_variance_mcp.close import CloseManager, review_items, suggest_mapping, unsupported_figures
from fpa_variance_mcp.sample_data import build
from fpa_variance_mcp.variance import STD_LINES, _fmt_money, _fmt_pct

PERIOD = "2026-10"


@pytest.fixture()
def data(tmp_path):
    db = tmp_path / "fpa.db"
    build(db)
    return FPAData(db)


@pytest.fixture()
def cm(data, tmp_path):
    return CloseManager(data, export_dir=tmp_path / "exports")


def _to_commentary(cm, cid):
    """Start a close, approve the mapping as a named person, and advance to COMMENTARY."""
    res = cm.advance_close(cid)
    assert res["checkpoint"]["type"] == "mapping"
    for p in res["checkpoint"]["proposals"]:
        cm.data.add_account_mapping(p["source_erp"], p["native_account"], p["proposed_line"], "Pat Reviewer",
                                    "Matches 69000 other opex")
    res = cm.advance_close(cid)
    assert res["step"] == "COMMENTARY" and res["checkpoint"]["type"] == "commentary"
    return res


def _good_commentary(cp):
    e = next(l for l in cp["consolidated"]["lines"] if l["line"] == "ebitda")
    movers = cp["consolidated"]["ebitda_movers"]
    return (f"EBITDA {_fmt_money(e['actual'])} vs budget {_fmt_money(e['budget'])}, "
            f"{_fmt_money(abs(e['variance']))} unfavorable ({_fmt_pct(e['variance_pct'])}). "
            f"{movers[0]['division']} {_fmt_money(movers[0]['ebitda_variance'])}.")


def _closed(cm):
    cid = cm.start_close(PERIOD)["close_id"]
    cp = _to_commentary(cm, cid)["checkpoint"]
    cm.submit_commentary(cid, _good_commentary(cp))
    cm.approve_checkpoint(cid, "commentary", "Pat Reviewer", "Reads right")
    res = cm.advance_close(cid)
    assert res["step"] == "SIGNOFF" and res["checkpoint"]["type"] == "final"
    out = cm.approve_checkpoint(cid, "final", "Pat Reviewer", "Signed off")
    return cid, out


# ---------- OPEN ----------


def test_start_close_guards(cm):
    with pytest.raises(ValueError, match="No actuals"):
        cm.start_close("2026-12")
    cid = cm.start_close(PERIOD)["close_id"]
    with pytest.raises(ValueError, match="in progress"):
        cm.start_close(PERIOD)
    assert cm.close_status(cid)["step"] == "OPEN"


# ---------- MAPPING ----------


def test_mapping_checkpoint_blocks_until_mapped(cm):
    cid = cm.start_close(PERIOD)["close_id"]
    res = cm.advance_close(cid)
    assert res["step"] == "MAPPING" and res["checkpoint"]["type"] == "mapping"
    [p] = res["checkpoint"]["proposals"]
    assert (p["source_erp"], p["native_account"], p["proposed_line"], p["based_on"]) == \
        ("erp_c", "69250", "other_opex", "69000")
    assert "69000" in p["rationale"]
    # Advancing again without a mapping stays put, and nothing was mapped by the agent
    for _ in range(3):
        again = cm.advance_close(cid)
        assert again["step"] == "MAPPING" and again["checkpoint"]["type"] == "mapping"
    assert cm.data.unmapped_accounts(PERIOD)["unmapped"]
    with pytest.raises(ValueError):
        cm.submit_commentary(cid, "too early")
    # The waiting entry is logged once, however often it's polled
    assert sum(e["result"] == "waiting for mapping approval" for e in cm.get_close_log(cid)) == 1


def test_suggest_mapping_rule():
    existing = [("41100", "revenue"), ("51100", "direct_labor"), ("61100", "indirect_labor"), ("69000", "other_opex")]
    assert suggest_mapping("69250", existing)["proposed_line"] == "other_opex"
    assert suggest_mapping("51400", existing)["based_on"] == "51100"
    assert suggest_mapping("OH-TRAVEL", [("REV-SVC", "revenue"), ("OH-GEN", "other_opex")])["proposed_line"] == "other_opex"


# ---------- happy path ----------


def test_full_happy_path(cm):
    cid, out = _closed(cm)
    assert out["status"] == "CLOSED"
    st = cm.close_status(cid)
    assert st["status"] == "CLOSED" and st["step"] == "CLOSED" and not st["waiting_on_person"]
    assert [a["checkpoint"] for a in st["approvals"]] == ["mapping", "commentary", "final"]
    assert all(a["approved_by"] == "Pat Reviewer" for a in st["approvals"])
    assert len(st["report_ids"]) == 1 + 2 + 6  # consolidated, regions, divisions

    log = cm.get_close_log(cid)
    steps = [e["step"] for e in log]
    for s in ["OPEN", "PULL", "CHECKS", "MAPPING", "REPORTS", "COMMENTARY", "PACK", "SIGNOFF"]:
        assert s in steps, s
    order = [steps.index(s) for s in ["OPEN", "PULL", "CHECKS", "MAPPING", "REPORTS", "COMMENTARY", "PACK", "SIGNOFF"]]
    assert order == sorted(order)
    assert all(e["logged_at"] and e["actor"] and e["result"] for e in log)
    assert all(e["logged_at"].endswith(" UTC") for e in log)
    assert st["created_at"].endswith(" UTC") and st["closed_at"].endswith(" UTC")
    assert all(a["at"].endswith(" UTC") for a in st["approvals"])
    people = {e["actor"] for e in log if e["result"] in
              ("account mapped", "commentary approved", "final sign-off, period closed")}
    assert people == {"Pat Reviewer"}
    pull = next(e for e in log if e["step"] == "PULL")["details"]
    assert pull["rows"] == 31 and set(pull["by_erp"]) == {"erp_a", "erp_b", "erp_c"}

    s = out["summary"]
    assert s["status"] == "CLOSED" and s["open_items"] == [] and s["pack_path"].endswith("close_2026-10.xlsx")
    cons = cm.data.variance_report("consolidated", None, PERIOD)
    e = next(l for l in cons["lines"] if l["line"] == "ebitda")
    assert s["ebitda"]["actual"] == e["actual"] and s["ebitda"]["variance"] == e["variance"]


def test_review_items_division_pl_lines_ranked_by_effect_on_ebitda(cm):
    cid = cm.start_close(PERIOD)["close_id"]
    _to_commentary(cm, cid)
    with cm._con() as con:
        reports = cm._reports(con, cid)
    items = review_items(reports)
    assert items and [x["rank"] for x in items] == list(range(1, len(items) + 1))
    effects = [abs(x["effect_on_ebitda"]) for x in items]
    assert effects == sorted(effects, reverse=True)
    # Only the five P&L lines, only from division reports
    assert {x["line"] for x in items} <= set(STD_LINES)
    divisions = {r["scope"]["name"] for r in reports if r["scope"]["level"] == "division"}
    assert {x["division"] for x in items} <= divisions
    assert all("ebitda_impact" not in x and "scope" not in x for x in items)
    # Every flagged division P&L line is there, once
    flagged = [(r["scope"]["name"], l["line"]) for r in reports if r["scope"]["level"] == "division"
               for l in r["lines"] if l["needs_review"] and l["line"] in STD_LINES]
    assert sorted((x["division"], x["line"]) for x in items) == sorted(flagged)
    # Sign logic: cost overruns hurt EBITDA, revenue misses hurt EBITDA
    tampa_subs = next(x for x in items if x["division"] == "Tampa" and x["line"] == "subcontractors")
    assert tampa_subs["variance"] > 0 and tampa_subs["effect_on_ebitda"] == -tampa_subs["variance"]
    houston_rev = next(x for x in items if x["division"] == "Houston" and x["line"] == "revenue")
    assert houston_rev["variance"] < 0 and houston_rev["effect_on_ebitda"] == houston_rev["variance"]
    # Division EBITDA variance as context
    for x in items:
        rep = next(r for r in reports if r["scope"]["name"] == x["division"])
        assert x["division_ebitda_variance"] == next(l["variance"] for l in rep["lines"] if l["line"] == "ebitda")


# ---------- commentary ----------


def test_commentary_with_made_up_number_is_rejected(cm):
    cid = cm.start_close(PERIOD)["close_id"]
    cp = _to_commentary(cm, cid)["checkpoint"]
    with pytest.raises(ValueError, match=r"\$4\.25M"):
        cm.submit_commentary(cid, "EBITDA beat budget by $4.25M.")
    with pytest.raises(ValueError, match="37.5%"):
        cm.submit_commentary(cid, _good_commentary(cp) + " Margin expanded 37.5%.")
    assert cm.close_status(cid)["commentary_submitted"] is False
    assert any(e["result"] == "commentary rejected" for e in cm.get_close_log(cid))
    # The real figures pass, including the engine's own draft bullets
    cm.submit_commentary(cid, _good_commentary(cp))
    cm.submit_commentary(cid, "\n".join(cp["consolidated"]["draft_commentary"]))


def test_commentary_check_known_limits(cm):
    """Documents the README's known limit: figures are matched to the reports, not to
    the right scope or sign. A person still has to approve the commentary."""
    cid = cm.start_close(PERIOD)["close_id"]
    cp = _to_commentary(cm, cid)["checkpoint"]
    houston = next(m for m in cp["consolidated"]["ebitda_movers"] if m["division"] == "Houston")
    e = next(l for l in cp["consolidated"]["lines"] if l["line"] == "ebitda")
    assert e["variance"] < 0
    wrong = (f"Tampa EBITDA {_fmt_money(houston['ebitda_variance'])}. "
             f"Consolidated EBITDA {_fmt_money(abs(e['variance']))} favorable.")
    cm.submit_commentary(cid, wrong)  # accepted: right figures, wrong scope and sign
    assert cm.close_status(cid)["commentary_submitted"] and cm.close_status(cid)["approvals"][-1]["checkpoint"] == "mapping"


def test_unsupported_figures_rounding():
    reports = [{"lines": [{"actual": 2_010_685.94, "variance_pct": -0.0101}], "text": "rate $156.35/hr"}]
    assert unsupported_figures("EBITDA $2.01M, down 1.0%, at $156.35/hr, about $2,010,686", reports) == []
    assert unsupported_figures("EBITDA $2.02M", reports) == ["$2.02M"]
    assert unsupported_figures("down 1.2%", reports) == ["1.2%"]


def test_final_signoff_refused_before_commentary_approved(cm):
    cid = cm.start_close(PERIOD)["close_id"]
    cp = _to_commentary(cm, cid)["checkpoint"]
    with pytest.raises(ValueError, match="commentary hasn't been approved"):
        cm.approve_checkpoint(cid, "final", "Pat Reviewer")
    cm.submit_commentary(cid, _good_commentary(cp))
    with pytest.raises(ValueError, match="commentary hasn't been approved"):
        cm.approve_checkpoint(cid, "final", "Pat Reviewer")
    # Advancing doesn't skip the checkpoint either
    assert cm.advance_close(cid)["step"] == "COMMENTARY"
    assert cm.close_status(cid)["status"] == "IN_PROGRESS"


def test_approvals_need_a_named_person(cm):
    cid = cm.start_close(PERIOD)["close_id"]
    cp = _to_commentary(cm, cid)["checkpoint"]
    cm.submit_commentary(cid, _good_commentary(cp))
    for who in ["", "  ", "agent", "Claude"]:
        with pytest.raises(ValueError):
            cm.approve_checkpoint(cid, "commentary", who)
    with pytest.raises(ValueError):
        cm.approve_checkpoint(cid, "mapping", "Pat Reviewer")


# ---------- CLOSED and reopen ----------


def test_closed_run_cant_change_and_reopen_is_logged(cm):
    cid, _ = _closed(cm)
    with pytest.raises(ValueError, match="CLOSED"):
        cm.submit_commentary(cid, "late edit")
    with pytest.raises(ValueError, match="CLOSED"):
        cm.approve_checkpoint(cid, "final", "Pat Reviewer")
    with pytest.raises(ValueError, match="already CLOSED"):
        cm.start_close(PERIOD)
    assert cm.advance_close(cid)["status"] == "CLOSED"  # read-only, no change
    n = len(cm.get_close_log(cid))
    assert len(cm.get_close_log(cid)) == n

    with pytest.raises(ValueError, match="reason"):
        cm.reopen_close(cid, "Pat Reviewer", "  ")
    with pytest.raises(ValueError):
        cm.reopen_close(cid, "", "late accrual")
    out = cm.reopen_close(cid, "Pat Reviewer", "Late accrual for Tampa subcontractors")
    assert out["step"] == "REPORTS" and out["status"] == "IN_PROGRESS"
    last = cm.get_close_log(cid)[-1]
    assert (last["step"], last["actor"]) == ("REOPEN", "Pat Reviewer")
    assert last["details"]["reason"] == "Late accrual for Tampa subcontractors"
    # Back through reports to a fresh commentary checkpoint
    res = cm.advance_close(cid)
    assert res["step"] == "COMMENTARY" and res["checkpoint"]["submitted_commentary"] is None
    with pytest.raises(ValueError):
        cm.reopen_close(cid, "Pat Reviewer", "not closed now")


# ---------- pack ----------


def test_pack_tabs_and_figures_match_reports(cm):
    cid, out = _closed(cm)
    wb = load_workbook(out["summary"]["pack_path"])
    assert wb.sheetnames == ["Summary", "Variance Consolidated", "Variance Central", "Variance Southeast",
                             "Review Items", "Commentary", "Close Log"]
    for tab, level, name in [("Variance Consolidated", "consolidated", None),
                             ("Variance Central", "region", "Central"),
                             ("Variance Southeast", "region", "Southeast")]:
        rep = cm.data.variance_report(level, name, PERIOD)
        assert rep["report_id"] in cm.close_status(cid)["report_ids"].values()
        ws = wb[tab]
        by = {l["line"]: l for l in rep["lines"]}
        for i, line in enumerate(STD_LINES):  # inputs start on row 9
            assert ws[f"B{9 + i}"].value == pytest.approx(by[line]["actual"], abs=0.01)
            assert ws[f"C{9 + i}"].value == pytest.approx(by[line]["budget"], abs=0.01)
        assert ws["D9"].value == "=B9-C9"

    cons = cm.data.variance_report("consolidated", None, PERIOD)
    e = next(l for l in cons["lines"] if l["line"] == "ebitda")
    s = wb["Summary"]
    assert "CLOSED" in s["A2"].value
    assert s["B6"].value == pytest.approx(e["actual"]) and s["C6"].value == pytest.approx(e["budget"])
    approvals = [r for r in s.iter_rows(min_row=1, values_only=True) if r[0] in ("mapping", "commentary", "final")]
    assert [(r[0], r[1]) for r in approvals] == [("mapping", "Pat Reviewer"), ("commentary", "Pat Reviewer"),
                                                 ("final", "Pat Reviewer")]

    ri = wb["Review Items"]
    with cm._con() as con:
        items = review_items(cm._reports(con, cid))
    assert [c.value for c in ri[3]][:3] == ["Rank", "Division", "Line"]
    assert ri["H3"].value == "Effect on EBITDA ($)" and ri["J3"].value == "Division EBITDA var ($)"
    for i, x in enumerate(items, start=4):
        assert (ri[f"A{i}"].value, ri[f"B{i}"].value, ri[f"C{i}"].value) == (x["rank"], x["division"], x["label"])
        assert ri[f"H{i}"].value == x["effect_on_ebitda"] and ri[f"J{i}"].value == x["division_ebitda_variance"]
    assert ri.max_row == 3 + len(items)
    assert not {ri[f"C{i}"].value for i in range(4, ri.max_row + 1)} & {"Gross margin", "EBITDA"}
    assert "Approved by Pat Reviewer" in wb["Commentary"]["A2"].value
    log_rows = list(wb["Close Log"].iter_rows(min_row=4, values_only=True))
    assert "SIGNOFF" in [r[1] for r in log_rows] and "MAPPING" in [r[1] for r in log_rows]
    assert all(r[0].endswith(" UTC") for r in log_rows)


# ---------- MCP surface ----------


def test_server_close_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("FPA_DB_PATH", str(tmp_path / "srv.db"))
    monkeypatch.setenv("FPA_EXPORT_DIR", str(tmp_path / "out"))
    from fpa_variance_mcp import server

    monkeypatch.setattr(server, "_data", None)
    monkeypatch.setattr(server, "_close", None)

    def call(name, args):
        res = asyncio.run(server.mcp.call_tool(name, args))
        return json.loads(res.content[0].text)

    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"start_close", "advance_close", "close_status", "submit_commentary", "approve_checkpoint",
            "reopen_close", "get_close_log"} <= names
    prompts = {p.name for p in asyncio.run(server.mcp.list_prompts())}
    assert "run_month_end_close" in prompts

    cid = call("start_close", {"period": PERIOD})["close_id"]
    res = call("advance_close", {"close_id": cid})
    assert res["checkpoint"]["type"] == "mapping"
    assert res["checkpoint"]["proposals"][0]["proposed_line"] == "other_opex"
    assert call("close_status", {"close_id": cid})["waiting_on_person"] is True
    res = asyncio.run(server.mcp.call_tool("get_close_log", {"close_id": cid}))
    log = (getattr(res, "structured_content", None) or res.structuredContent)["result"]
    assert log[0]["step"] == "OPEN" and log[0]["actor"] == "agent"
    # The existing tools still answer as before
    assert call("run_checks", {"period": "2026-09"})["all_passed"] is True


def test_close_tools_survive_database_rebuild(cm, data):
    cm.start_close(PERIOD)
    build(data.db_path)  # like running scripts/generate_data.py under a running server
    assert cm.start_close(PERIOD)["close_id"] == 1
