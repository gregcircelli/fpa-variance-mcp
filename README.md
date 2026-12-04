# fpa-variance-mcp

An MCP server that lets an AI assistant pull actuals and budget from a multi-ERP finance database and draft the first pass of monthly variance analysis at the division, region or consolidated level. It also runs the data checks first and won't call anything final without a human sign-off.

It also includes a **month-end close agent**: one request ("close October") runs the first pass of close in a fixed order (pull, checks, mapping, variance reports, commentary, close pack, sign-off), does the mechanical work itself, and stops at each point where a person has to decide something. See [Month-end close agent](#month-end-close-agent).

This is a clean-room rebuild of a tool I built in my FP&A role against our planning system (OneStream), where actuals from several ERPs are consolidated and divisions roll up into regions. That version saved me 5–10 hours a week on monthly reporting. Everything here (code, data, chart of accounts) is new and synthetic. No employer code or data is included.

## The problem

Month-end variance work is mostly mechanical: pull actuals, line them up against budget, find what moved, and write it up for each division, each region and the consolidated view. The slow part isn't the math. It's the pulls and the first draft of the commentary, repeated across every entity.

There's also a trust problem. If one ERP books to a new account that hasn't been mapped, the dashboard, the management package and the board deck stop tying out, and you find out when someone asks why two numbers don't match.

## What it does

- **Pulls on a standard P&L.** Each division books in its own ERP with its own account names. A mapping table translates them to one management P&L (revenue, direct labor, subs, indirect labor, other opex, gross margin, EBITDA).
- **Variance by line**, month or YTD, at any level, with the right sign convention (lower cost = favorable).
- **Revenue bridge.** Splits the revenue variance into volume (hours at budget rate) and rate. Above division level the rate piece includes mix.
- **Flags what needs a look.** A line is flagged when the variance clears both a % and a $ threshold, so small divisions don't flag on noise and big ones can't hide a real miss.
- **Drafts commentary.** Plain first-pass bullets with the numbers, the biggest movers, and whether a cost variance just tracks volume or is something else. Anything it can't know (the "why") is left as a placeholder for the business to fill in.
- **Checks before anything goes out.** Every report runs a checks page: all GL accounts mapped, mapped actuals tie to the raw GL, divisions and regions roll up to consolidated. If a check fails, the report status is `BLOCKED`.
- **Fixing what the checks find.** `list_unmapped_accounts` shows what's blocking a report, along with how that ERP's other accounts are mapped. `add_account_mapping` maps an account only with a named approver and a reason, logs both, and reruns the checks for every period the account touches. Existing mappings can't be changed through the tool, because remapping rewrites history.
- **Review gate.** Reports are always `DRAFT` until a reviewer signs off with `log_review`, which records who approved what against a report ID.
- **Excel export.** `export_to_excel` writes the report to a formatted workbook: variances, subtotals, margins and review flags are live formulas, the review thresholds are editable inputs, the revenue bridge ties back to the variance tab, and region/consolidated exports add a by-division tab that ties to the total. A blocked report says so on the first tab.

The AI client does the writing on top of the tool output. The tools do the numbers, so the numbers come from the data and not from the model.

## Tools

| Tool | What it does |
|---|---|
| `list_entities` | Regions, divisions, source ERP, periods with actuals |
| `get_actuals` / `get_budget` | Standard P&L for a division, region or consolidated, month or YTD |
| `variance_report` | Variances, revenue bridge, flags, draft commentary, checks, status |
| `run_checks` | The checks page on its own |
| `list_unmapped_accounts` | GL accounts with no mapping, the amounts in them, and the ERP's existing mappings for reference |
| `add_account_mapping` | Map an account to a P&L line with an approver and a reason, then rerun the checks |
| `get_mapping_log` | Who approved each mapping, why, and when |
| `export_to_excel` | Same report as a formatted .xlsx (Variance, Revenue Bridge, By Division, Commentary, Checks) |
| `log_review` | Record an approval or a request for changes against a report |
| `start_close` | Start a month-end close run for a period |
| `advance_close` | Run the close's automatic steps up to the next human checkpoint |
| `close_status` | Where a close stands: step, approvals, key numbers, pack location |
| `submit_commentary` | Submit close commentary; rejected if it has a figure that isn't in the reports |
| `approve_checkpoint` | A named person approves the commentary or the final sign-off |
| `reopen_close` | Reopen a closed period, with a name and a reason |
| `get_close_log` | The close run's audit trail |

There's also a `monthly_variance_commentary` prompt that tells the client how to write the commentary from the report, and a `run_month_end_close` prompt that drives the close agent.

## Month-end close agent

One request ("close October") runs the first pass of month-end close in a fixed order. The agent does the mechanical work itself and stops wherever a person has to decide something. The order and the stops are enforced in code (`close.py`), not just in the prompt, so the client can't skip a step or approve its own work.

A close run is a state machine stored in SQLite. The client calls `advance_close` repeatedly; each call runs the automatic steps until it reaches a checkpoint, then returns what's needed from a person.

```
1. OPEN        start_close(period): refuses if there are no actuals or the period is already CLOSED
2. PULL        row counts and totals by ERP and division, so the log shows what was loaded
3. CHECKS      run_checks for the whole company
4. MAPPING  *  only if accounts are unmapped: a proposed line for each, approved via add_account_mapping
5. REPORTS     variance reports for consolidated, each region and each division; flagged division P&L lines ranked by effect on EBITDA
6. COMMENTARY* the client drafts commentary from the reports; a person approves it
7. PACK        exports/close_<period>.xlsx: Summary, Variance tabs, Review Items, Commentary, Close Log
8. SIGN-OFF *  a person gives final approval; the period is CLOSED and locked
               reopen_close(close_id, reopened_by, reason) logs why and returns the run to REPORTS
   * = human checkpoint
```

**Why the checkpoints are where they are**

- **Mapping:** where a new GL account belongs is a judgment call, and it changes what every report says. The agent proposes a line with a simple rule (same ERP, nearest existing account number: 69250 sits next to 69000, so other opex) and explains why, but a named person has to approve it through `add_account_mapping`. The run can't move past MAPPING until every account is mapped and the checks pass.
- **Commentary:** this is what management reads. The client writes it, but `submit_commentary` rejects any dollar or percent figure that doesn't match a report value within rounding, and a person still has to approve it.
- **Final sign-off:** closing locks the period, so only a person can do it, and only after the commentary is approved and the pack is exported. A closed run can't be changed; reopening needs a name and a reason.

The agent never approves anything. Approvals need a named person, they come only through `add_account_mapping` or `approve_checkpoint` after the user says so in chat, and names like "agent" or "Claude" are refused. Every step writes to the close log (UTC timestamp, step, actor, result, details), which is the audit trail and goes in the pack.

**Example conversation** (synthetic)

```
You:     Close October.
Claude:  Close 1 is stopped at MAPPING. Account 69250 in erp_c (Charlotte, $18K) isn't mapped, so
         October won't tie out. I'd propose other opex: the nearest account, 69000, is other opex.
         Who's approving, and is other opex right?
You:     Yes, other opex. Approved by me, Pat Reviewer. It's the new office supplies account.
Claude:  Mapped and logged. Checks pass and the reports are generated. EBITDA is $2.01M vs a $2.03M
         budget, $20K unfavorable; Houston (-$101K) and Dallas ($89K) drive it. Draft commentary below.
You:     Looks good. Approved, Pat Reviewer.
Claude:  The pack is at exports/close_2026-10.xlsx. Ready for final sign-off when you are.
You:     Signed off. Pat Reviewer.
Claude:  October is CLOSED. EBITDA $2.01M vs $2.03M budget (-1.0%). No open items.
```

To see the whole flow without an AI client, run `python scripts/close_demo.py 2026-10`. It works on a fresh copy of the synthetic database (so it can be rerun and never touches `data/fpa.db`), approves every checkpoint as "Demo User", tries a made-up figure and an early sign-off to show they're refused, and writes the pack to `exports/close_2026-10.xlsx`.

**Review list.** Only the five P&L lines are ranked (revenue, direct labor, subcontractors, indirect labor, other opex), and only from the division reports. Gross margin and EBITDA are subtotals of those lines, and region and consolidated reports re-add the same divisions, so including them would count one miss several times. Each item shows its effect on EBITDA (a cost overrun is negative) next to its division's total EBITDA variance for context.

**Known limits.** The commentary check confirms that every dollar and percent figure in the text appears somewhere in the close's reports, within rounding. It doesn't check that a figure is attributed to the right scope or carries the right sign: "Tampa EBITDA -$101K" passes because -$101K is Houston's EBITDA variance, and "$20K favorable" passes when the variance is $20K unfavorable. It's a guard against invented numbers, not a full fact-check, which is why the commentary checkpoint still needs a person's approval.

## Sample data

`sample_data.py` builds a SQLite database for a made-up ~$100M services business: six divisions in two regions, on three ERPs with different charts of accounts, a full-year 2026 budget, and actuals through October. October has a few planted stories so there's something to find:

- Houston: a project start slipped, so hours and revenue came in short (volume miss)
- Atlanta: a new rate card, so bill rate is up (rate upside)
- Tampa: subcontractor spend well over budget
- Dallas: indirect labor under budget from open reqs
- Charlotte: a new GL account in one ERP with no mapping yet, which blocks the consolidated report until someone maps it (try "What's blocking October?", then "Map 69250 to other opex, approved by me, it's the new office supplies account")

To reset everything, including mappings you've added, run `python scripts/generate_data.py`.

See [`examples/sample_output.md`](examples/sample_output.md) for what the reports look like.

## Setup

Requires Python 3.10+.

```bash
git clone https://github.com/<your-username>/fpa-variance-mcp.git
cd fpa-variance-mcp
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

python scripts/generate_data.py  # builds data/fpa.db (the server also does this on first run)
python scripts/demo.py division 2026-10 Tampa
pytest
```

### Connect it to Claude Desktop

Add this to `claude_desktop_config.json` (Settings → Developer → Edit Config), using the full path to the Python in your virtual environment:

```json
{
  "mcpServers": {
    "fpa-variance": {
      "command": "/full/path/to/fpa-variance-mcp/.venv/bin/python",
      "args": ["-m", "fpa_variance_mcp.server"]
    }
  }
}
```

Restart Claude Desktop, then ask something like "Write the October variance commentary for the Southeast region", "Why is consolidated EBITDA flat when Houston missed?" or "Export the Southeast October report to Excel."

Exports go to the repo's `exports/` folder (git-ignored) unless you pass `output_dir` or set `FPA_EXPORT_DIR`.

With Claude Code: `claude mcp add fpa-variance -- /full/path/to/.venv/bin/python -m fpa_variance_mcp.server`

## Project layout

```
src/fpa_variance_mcp/
  variance.py      # the engine: pulls, variances, bridge, flags, commentary, checks, review log
  close.py         # month-end close agent: state machine, checkpoints, close log, close pack
  export.py        # Excel export with live formulas
  server.py        # MCP tools over the engine
  sample_data.py   # synthetic multi-ERP dataset
scripts/           # generate_data.py, demo.py, close_demo.py
tests/             # pytest
examples/          # sample output
```

## How this was built

Designed by me, built with Claude Code. I set the steps, the controls and the checkpoints of the month-end close agent (what runs automatically, where it has to stop for a person, and what it's never allowed to do), and checked the numbers it produces against the variance reports.

## What I'd add next

- A forecast scenario next to budget (latest estimate vs budget vs prior year)
- Pulling the "why" from project-level data (which projects drove the hours miss)
- Writing the approved commentary straight into the management package template
- A mid-month flash estimate from partial-month hours
