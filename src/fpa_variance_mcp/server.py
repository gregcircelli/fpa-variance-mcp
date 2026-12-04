"""MCP server exposing the variance engine to an AI client (Claude Desktop,
Claude Code, or any MCP-compatible client).

Run:  python -m fpa_variance_mcp.server
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

from .close import CloseManager
from .export import export_report
from .sample_data import build
from .variance import DEFAULT_DB, FPAData, Thresholds

Level = Literal["division", "region", "consolidated"]

mcp = MCPServer(
    name="fpa-variance",
    instructions=(
        "Tools for monthly FP&A variance analysis over a multi-ERP actuals database. "
        "Always run variance_report before writing commentary, and never present a report "
        "as final: if status is BLOCKED, say what failed and stop; if it is DRAFT, list the "
        "review_items and ask the reviewer to confirm drivers before anything is distributed. "
        "Month-end close: start_close, then advance_close repeatedly; it runs the steps in a fixed order "
        "and returns a checkpoint whenever a person has to decide something (account mappings, "
        "commentary, final sign-off). A checkpoint means stop and ask the user. Never approve anything "
        "yourself: call add_account_mapping or approve_checkpoint only after the user says so in chat, "
        "using the approver's name from the user's own words."
    ),
)

_data: FPAData | None = None
_close: CloseManager | None = None


def data() -> FPAData:
    global _data
    if _data is None:
        path = Path(os.environ.get("FPA_DB_PATH") or DEFAULT_DB)
        if not path.exists():
            build(path)  # first run: create the synthetic dataset
        _data = FPAData(path)
    return _data


def close() -> CloseManager:
    global _close
    if _close is None or _close.data is not data():
        _close = CloseManager(data())
    return _close


@mcp.tool()
def list_entities() -> dict:
    """List regions, divisions (with source ERP) and periods that have actuals."""
    return data().entities()


@mcp.tool()
def get_actuals(level: Level, period: str, name: str | None = None, ytd: bool = False) -> dict:
    """Actuals on the standard management P&L.

    level: division, region or consolidated. name: the division or region (omit for consolidated).
    period: YYYY-MM. ytd: true for year-to-date through that month.
    """
    return data().actuals(level, name, period, ytd)


@mcp.tool()
def get_budget(level: Level, period: str, name: str | None = None, ytd: bool = False) -> dict:
    """Budget on the standard management P&L. Same arguments as get_actuals."""
    return data().budget(level, name, period, ytd)


@mcp.tool()
def variance_report(
    level: Level,
    period: str,
    name: str | None = None,
    ytd: bool = False,
    threshold_pct: float = 0.05,
    threshold_abs: float = 25_000,
) -> dict:
    """Budget vs actual by line with a volume/rate revenue bridge, lines flagged for
    review, first-pass commentary, and the data checks for the period.

    A line is flagged when |variance| is at least threshold_pct of budget AND at least
    threshold_abs dollars. The report's status tells you whether it can go out.
    """
    return data().variance_report(level, name, period, ytd, Thresholds(threshold_pct, threshold_abs))


@mcp.tool()
def run_checks(period: str) -> dict:
    """Pre-distribution checks: unmapped GL accounts, mapped actuals tie to raw GL,
    and divisions/regions roll up to consolidated."""
    return data().run_checks(period)


@mcp.tool()
def list_unmapped_accounts(period: str | None = None) -> dict:
    """GL accounts that aren't mapped to the standard P&L, with the amounts in them.
    Also returns the existing mappings for the same ERP, to help decide where each belongs.
    Omit period to see every period."""
    return data().unmapped_accounts(period)


@mcp.tool()
def add_account_mapping(
    source_erp: str,
    native_account: str,
    std_line: Literal["revenue", "direct_labor", "subcontractors", "indirect_labor", "other_opex"],
    approved_by: str,
    reason: str,
) -> dict:
    """Map an unmapped GL account to a standard P&L line, log who approved it and why,
    and rerun the data checks for the periods it affects.

    Only call this when the user has explicitly said which line the account belongs to
    and who is approving it. You can suggest a line based on the existing mappings, but
    never pick one and apply it on your own. Existing mappings can't be changed here.
    """
    return data().add_account_mapping(source_erp, native_account, std_line, approved_by, reason)


@mcp.tool()
def export_to_excel(
    level: Level,
    period: str,
    name: str | None = None,
    ytd: bool = False,
    threshold_pct: float = 0.05,
    threshold_abs: float = 25_000,
    output_dir: str | None = None,
) -> dict:
    """Write the variance report to a formatted Excel workbook and return its path.

    Tabs: Variance (live formulas, editable review thresholds), Revenue Bridge (ties back
    to the Variance tab), By Division (region and consolidated only), Commentary, Checks.
    Saves to output_dir if given, else FPA_EXPORT_DIR, else the repo's exports/ folder.
    The export carries the report's status: a BLOCKED report says so on the first tab.
    """
    return export_report(
        data(), level, name, period, ytd, Thresholds(threshold_pct, threshold_abs), output_dir
    )


@mcp.tool()
def log_review(report_id: str, reviewer: str, decision: Literal["approved", "changes_requested"], notes: str = "") -> dict:
    """Record a human sign-off (or a request for changes) against a report_id.
    Only call this when the reviewer has explicitly said so."""
    return data().log_review(report_id, reviewer, decision, notes)


@mcp.tool()
def get_mapping_log() -> list[dict]:
    """Every account mapping added through add_account_mapping: who approved it, why, and when."""
    return data().mapping_log()


# ---------- month-end close ----------


@mcp.tool()
def start_close(period: str) -> dict:
    """Start a month-end close run for a period (YYYY-MM). Refuses if there are no actuals
    for the period, or if it is already CLOSED (that needs reopen_close)."""
    return close().start_close(period)


@mcp.tool()
def advance_close(close_id: int) -> dict:
    """Run the close's automatic steps in order (pull, checks, reports, pack) until the next
    checkpoint, and return what was done and what is needed from a person.

    If `checkpoint` is set, stop and present it to the user: what's needed and why. Don't
    approve it yourself. Mapping checkpoints list a *proposed* line per account; apply one
    only with add_account_mapping after the user approves it and names who is approving.
    """
    return close().advance_close(close_id)


@mcp.tool()
def close_status(close_id: int) -> dict:
    """Where a close run stands: step, status, whether it's waiting on a person, approvals,
    report IDs, key numbers and where the pack is saved."""
    return close().close_status(close_id)


@mcp.tool()
def submit_commentary(close_id: int, text: str) -> dict:
    """Submit draft management commentary at the COMMENTARY checkpoint. Every $ and % figure
    is checked against the close's variance reports; text with a figure that isn't in the
    reports is rejected. Submitting doesn't approve it: a person still has to."""
    return close().submit_commentary(close_id, text)


@mcp.tool()
def approve_checkpoint(
    close_id: int, checkpoint: Literal["commentary", "final"], approved_by: str, notes: str = ""
) -> dict:
    """Record a person's approval of the commentary or the final sign-off. Final sign-off
    sets the close to CLOSED and locks it.

    Only call this when the user has explicitly approved in chat, and use the approver's
    name from the user's own words. Never approve on the user's behalf.
    """
    return close().approve_checkpoint(close_id, checkpoint, approved_by, notes)


@mcp.tool()
def reopen_close(close_id: int, reopened_by: str, reason: str) -> dict:
    """Reopen a CLOSED close run. Needs a name and a reason, both logged. The run goes back to
    REPORTS, so the commentary and final sign-off have to be done again."""
    return close().reopen_close(close_id, reopened_by, reason)


@mcp.tool()
def get_close_log(close_id: int) -> list[dict]:
    """The close run's audit trail: every step with a timestamp, the actor (agent or a
    person), the result and details."""
    return close().get_close_log(close_id)


@mcp.prompt()
def run_month_end_close(period: str) -> str:
    """Run the first pass of month-end close for a period."""
    return (
        f"Run the month-end close for {period}. Call start_close (if a run for {period} is already in "
        "progress, use close_status and continue it), then call advance_close until it returns a "
        "checkpoint. At each checkpoint, lead with what's needed and why, in plain words, then stop and "
        "wait for the user. Never approve anything for the user: call add_account_mapping or "
        "approve_checkpoint only after they say so, and take the approver's name from the user's own "
        "words. At the commentary checkpoint, draft the commentary only from figures in the stored "
        "reports and submit it with submit_commentary; if it's rejected, fix the figures it names. "
        "After the user approves, call advance_close again. When the close is CLOSED, finish with a "
        "close summary: status, EBITDA vs budget, the top drivers, any open items, and where the close "
        "pack is saved. Every number must come from a tool result."
    )


@mcp.prompt()
def monthly_variance_commentary(period: str, level: str = "consolidated", name: str = "") -> str:
    """Draft the monthly variance commentary for a period."""
    target = f"{level} {name}".strip()
    return (
        f"Run variance_report for {target}, period {period}, and then the YTD view. "
        "Write management commentary: lead with EBITDA vs budget, then the two or three lines "
        "that explain it, using the revenue bridge to separate volume from rate. Keep it to "
        "short bullets with numbers. Mark anything you're inferring rather than reading from "
        "the data as [confirm with division lead]. End with the review_items and the status."
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
