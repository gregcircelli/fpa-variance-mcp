"""Month-end close agent: runs the first pass of close in a fixed order and stops
wherever a person has to decide something.

A close run is a state machine stored in SQLite, with a step log that is the
audit trail. `advance_close` runs the automatic steps until it reaches a
checkpoint, then returns what is needed from a person. The order of the steps and
the stops are enforced here, not in the prompt:

    OPEN -> PULL -> CHECKS -> MAPPING* -> REPORTS -> COMMENTARY* -> PACK -> SIGNOFF* -> CLOSED
    (* = human checkpoint; MAPPING only when there are unmapped accounts)

The agent never approves anything. Approvals need a named person and come in
through `approve_checkpoint` (commentary, final sign-off) or the existing
`add_account_mapping` tool (mappings).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment

from .export import DEFAULT_EXPORT_DIR, MONEY, PCT, _f, _header_row, _variance_sheet, _widths
from .variance import COST_LINES, LABELS, STD_LINES, FPAData, Thresholds

STEPS = ["OPEN", "PULL", "CHECKS", "MAPPING", "REPORTS", "COMMENTARY", "PACK", "SIGNOFF", "CLOSED"]
CHECKPOINTS = {"MAPPING", "COMMENTARY", "SIGNOFF"}
IN_PROGRESS, CLOSED, BLOCKED = "IN_PROGRESS", "CLOSED", "BLOCKED"

# Names that would mean the agent approving its own work
_NOT_A_PERSON = {"agent", "ai", "claude", "assistant", "system", "auto", "automatic", "bot"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS close_runs (
    close_id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,
    status TEXT NOT NULL,
    step TEXT NOT NULL,
    pending_mappings TEXT,
    commentary TEXT,
    commentary_approved_by TEXT,
    commentary_notes TEXT,
    commentary_approved_at TEXT,
    final_approved_by TEXT,
    final_notes TEXT,
    final_approved_at TEXT,
    pack_path TEXT,
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS close_reports (
    close_id INTEGER, report_id TEXT, level TEXT, name TEXT, report TEXT
);
CREATE TABLE IF NOT EXISTS close_log (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    close_id INTEGER, logged_at TEXT, step TEXT, actor TEXT, result TEXT, details TEXT
);
"""


def _now() -> str:
    """Close timestamps are UTC and say so, wherever they're shown."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _person(name: str, what: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError(f"{what} needs a named person: who is approving it?")
    if name.lower() in _NOT_A_PERSON:
        raise ValueError(f"{name!r} isn't a person. Approvals have to come from a named reviewer.")
    return name


class CloseManager:
    """Close runs over an FPAData database. Exports go to export_dir, else
    FPA_EXPORT_DIR, else the repo's exports/ folder."""

    def __init__(self, data: FPAData, export_dir: str | Path | None = None):
        self.data = data
        self.export_dir = export_dir

    def _con(self) -> sqlite3.Connection:
        # Create the close tables on every connection (cheap, idempotent), so the tools
        # keep working after the database is rebuilt under a running server.
        con = self.data._con()
        con.executescript(_SCHEMA)
        return con

    # ---------- state helpers ----------

    def _run(self, con, close_id: int) -> sqlite3.Row:
        row = con.execute("SELECT * FROM close_runs WHERE close_id = ?", (close_id,)).fetchone()
        if not row:
            raise ValueError(f"No close run {close_id}")
        return row

    def _log(self, con, close_id: int, step: str, result: str, details: dict | None = None,
             actor: str = "agent") -> dict:
        entry = {"logged_at": _now(), "step": step, "actor": actor, "result": result, "details": details or {}}
        con.execute(
            "INSERT INTO close_log (close_id, logged_at, step, actor, result, details) VALUES (?,?,?,?,?,?)",
            (close_id, entry["logged_at"], step, actor, result, json.dumps(entry["details"], default=str)),
        )
        return entry

    def _set(self, con, close_id: int, **fields) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        con.execute(f"UPDATE close_runs SET {cols} WHERE close_id = ?", [*fields.values(), close_id])

    def _not_closed(self, run) -> None:
        if run["status"] == CLOSED:
            raise ValueError(
                f"Close {run['close_id']} for {run['period']} is CLOSED and can't be changed. "
                "Use reopen_close with a name and a reason."
            )

    def _reports(self, con, close_id: int) -> list[dict]:
        rows = con.execute("SELECT report FROM close_reports WHERE close_id = ? ORDER BY rowid", (close_id,))
        return [json.loads(r[0]) for r in rows]

    # ---------- OPEN ----------

    def start_close(self, period: str) -> dict:
        """Create a close run for the period (step OPEN)."""
        if period not in self.data.entities()["actual_periods"]:
            raise ValueError(f"No actuals loaded for {period}, so there is nothing to close.")
        with self._con() as con:
            closed = con.execute(
                "SELECT close_id FROM close_runs WHERE period = ? AND status = ?", (period, CLOSED)
            ).fetchone()
            if closed:
                raise ValueError(
                    f"{period} is already CLOSED (close {closed[0]}). Reopen it with reopen_close to change it."
                )
            active = con.execute(
                "SELECT close_id FROM close_runs WHERE period = ? AND status != ?", (period, CLOSED)
            ).fetchone()
            if active:
                raise ValueError(f"Close {active[0]} for {period} is already in progress. Continue it with advance_close.")
            cur = con.execute(
                "INSERT INTO close_runs (period, status, step, created_at) VALUES (?,?,?,?)",
                (period, IN_PROGRESS, "OPEN", _now()),
            )
            close_id = cur.lastrowid
            self._log(con, close_id, "OPEN", "close run created", {"period": period})
        return {"close_id": close_id, "period": period, "status": IN_PROGRESS, "step": "OPEN",
                "next": "Call advance_close to run the automatic steps."}

    # ---------- the state machine ----------

    def advance_close(self, close_id: int) -> dict:
        """Run automatic steps until a checkpoint (or the end). Returns what was done
        this call and, at a checkpoint, what is needed from a person."""
        done: list[dict] = []
        with self._con() as con:
            for _ in range(len(STEPS) * 2):
                con.commit()  # each step is durable before the next one runs
                run = self._run(con, close_id)
                step, period = run["step"], run["period"]
                if run["status"] == CLOSED:
                    return self._response(con, run, done, None)

                if step == "OPEN":
                    self._set(con, close_id, step="PULL")

                elif step == "PULL":
                    done.append(self._log(con, close_id, "PULL", "actuals loaded", self._pull(con, period)))
                    self._set(con, close_id, step="CHECKS")

                elif step == "CHECKS":
                    checks = self.data.run_checks(period)
                    done.append(self._log(con, close_id, "CHECKS",
                                          "all checks passed" if checks["all_passed"] else "checks failed", checks))
                    if checks["all_passed"]:
                        self._set(con, close_id, status=IN_PROGRESS, step="REPORTS")
                    elif self.data.unmapped_accounts(period)["unmapped"]:
                        self._set(con, close_id, status=IN_PROGRESS, step="MAPPING")
                    else:
                        self._set(con, close_id, status=BLOCKED)
                        return self._response(con, self._run(con, close_id), done, {
                            "type": "blocked",
                            "needed": "Fix the failed data checks, then call advance_close again.",
                            "why": "A check other than account mapping failed, so nothing can be reported yet.",
                            "failed_checks": [c for c in checks["checks"] if not c["passed"]],
                        }, rewind_to="CHECKS")

                elif step == "MAPPING":
                    unmapped = self.data.unmapped_accounts(period)["unmapped"]
                    if unmapped:
                        proposals = [self._propose(con, u) for u in unmapped]
                        pending = {tuple(k) for k in json.loads(run["pending_mappings"] or "[]")}
                        new = {(p["source_erp"], p["native_account"]) for p in proposals} - pending
                        if new:  # log each account once, however often advance_close is called
                            self._set(con, close_id,
                                      pending_mappings=json.dumps([list(k) for k in sorted(pending | new)]))
                            done.append(self._log(con, close_id, "MAPPING", "waiting for mapping approval",
                                                  {"proposals": proposals}))
                        return self._response(con, self._run(con, close_id), done, {
                            "type": "mapping",
                            "needed": "Approve where each unmapped account belongs. Map each one with "
                                      "add_account_mapping (the person approving and a reason are required), "
                                      "then call advance_close.",
                            "why": "Actuals in unmapped accounts are left out of every report, so the "
                                   "divisions, regions and consolidated view won't tie until they are mapped. "
                                   "Where an account belongs is a judgment call for a person.",
                            "proposals": proposals,
                        })
                    for erp, acct in json.loads(run["pending_mappings"] or "[]"):
                        m = con.execute(
                            "SELECT std_line, approved_by, reason, logged_at FROM mapping_log "
                            "WHERE source_erp = ? AND native_account = ? ORDER BY logged_at DESC LIMIT 1",
                            (erp, acct),
                        ).fetchone() if _has_table(con, "mapping_log") else None
                        details = {"source_erp": erp, "native_account": acct}
                        if m:
                            details.update(dict(m))
                        done.append(self._log(con, close_id, "MAPPING", "account mapped", details,
                                              actor=m["approved_by"] if m else "unknown"))
                    checks = self.data.run_checks(period)
                    done.append(self._log(con, close_id, "CHECKS",
                                          "all checks passed" if checks["all_passed"] else "checks failed", checks))
                    if not checks["all_passed"]:
                        return self._response(con, self._run(con, close_id), done, {
                            "type": "blocked",
                            "needed": "Checks still fail after mapping. Fix them, then call advance_close.",
                            "why": "Nothing can be reported until every check passes.",
                            "failed_checks": [c for c in checks["checks"] if not c["passed"]],
                        })
                    self._set(con, close_id, step="REPORTS", pending_mappings=None)

                elif step == "REPORTS":
                    done.append(self._log(con, close_id, "REPORTS", "variance reports generated",
                                          self._generate_reports(con, close_id, period)))
                    self._set(con, close_id, step="COMMENTARY")

                elif step == "COMMENTARY":
                    if run["commentary_approved_by"]:
                        self._set(con, close_id, step="PACK")
                        continue
                    return self._response(con, run, done, self._commentary_checkpoint(con, run))

                elif step == "PACK":
                    path = self._export_pack(con, close_id)
                    self._set(con, close_id, step="SIGNOFF", pack_path=path)
                    done.append(self._log(con, close_id, "PACK", "close pack exported", {"path": path}))

                elif step == "SIGNOFF":
                    return self._response(con, run, done, {
                        "type": "final",
                        "needed": "Final sign-off: a named person reviews the close pack and approves with "
                                  "approve_checkpoint(close_id, 'final', approved_by, notes).",
                        "why": "Closing locks the period. Only a person can decide the numbers are final.",
                        "pack_path": run["pack_path"],
                    })
            raise RuntimeError("close run did not settle")  # pragma: no cover

    def _response(self, con, run, done, checkpoint, rewind_to: str | None = None) -> dict:
        if rewind_to:  # blocked: retry the step on the next advance
            self._set(con, run["close_id"], step=rewind_to)
            run = self._run(con, run["close_id"])
        out = {
            "close_id": run["close_id"], "period": run["period"], "status": run["status"], "step": run["step"],
            "steps_run": done,
            "checkpoint": checkpoint,
        }
        if run["status"] == CLOSED:
            out["summary"] = self._summary(con, run)
        return out

    # ---------- PULL ----------

    def _pull(self, con, period: str) -> dict:
        rows = con.execute(
            "SELECT source_erp, division, COUNT(*) AS n, SUM(amount) AS total FROM gl_actuals "
            "WHERE period = ? GROUP BY 1, 2 ORDER BY 1, 2",
            (period,),
        ).fetchall()
        by_erp: dict[str, dict] = {}
        for r in rows:
            e = by_erp.setdefault(r["source_erp"], {"rows": 0, "total": 0.0, "divisions": {}})
            e["rows"] += r["n"]
            e["total"] = round(e["total"] + r["total"], 2)
            e["divisions"][r["division"]] = {"rows": r["n"], "total": round(r["total"], 2)}
        return {"period": period, "rows": sum(e["rows"] for e in by_erp.values()),
                "total": round(sum(e["total"] for e in by_erp.values()), 2), "by_erp": by_erp}

    # ---------- MAPPING ----------

    def _propose(self, con, u: dict) -> dict:
        existing = con.execute(
            "SELECT native_account, std_line FROM account_map WHERE source_erp = ?", (u["source_erp"],)
        ).fetchall()
        prop = suggest_mapping(u["native_account"], [(r[0], r[1]) for r in existing])
        return {"source_erp": u["source_erp"], "native_account": u["native_account"], "division": u["division"],
                "amount": u["amount"], **prop}

    # ---------- REPORTS ----------

    def _generate_reports(self, con, close_id: int, period: str) -> dict:
        ents = self.data.entities()
        scopes = [("consolidated", None)] + [("region", r) for r in ents["regions"]] + \
                 [("division", d) for d in ents["divisions"]]
        con.execute("DELETE FROM close_reports WHERE close_id = ?", (close_id,))
        ids = {}
        for level, name in scopes:
            rep = self.data.variance_report(level, name, period)
            con.execute("INSERT INTO close_reports VALUES (?,?,?,?,?)",
                        (close_id, rep["report_id"], level, name, json.dumps(rep)))
            ids[rep["scope"]["name"]] = rep["report_id"]
        items = review_items(self._reports(con, close_id))
        return {"report_ids": ids, "review_item_count": len(items), "top_review_items": items[:5]}

    # ---------- COMMENTARY ----------

    def _commentary_checkpoint(self, con, run) -> dict:
        reps = self._reports(con, run["close_id"])
        cons = reps[0]
        if run["commentary"]:
            needed = ("Commentary is submitted. A named person approves it with "
                      "approve_checkpoint(close_id, 'commentary', approved_by, notes), or submit a revision.")
        else:
            needed = ("Draft management commentary from the stored reports and submit it with "
                      "submit_commentary(close_id, text). Use only figures from the reports.")
        return {
            "type": "commentary",
            "needed": needed,
            "why": "Commentary goes to management, so the explanation of what drove the numbers needs a "
                   "person's sign-off. Every figure in it is checked against the reports.",
            "submitted_commentary": run["commentary"],
            "consolidated": {
                "report_id": cons["report_id"],
                "lines": cons["lines"],
                "revenue_bridge": cons["revenue_bridge"],
                "ebitda_movers": cons["ebitda_movers"],
                "draft_commentary": cons["draft_commentary"],
            },
            "regions": {r["scope"]["name"]: {"draft_commentary": r["draft_commentary"]}
                        for r in reps if r["scope"]["level"] == "region"},
            "review_items": review_items(reps)[:10],
        }

    def submit_commentary(self, close_id: int, text: str) -> dict:
        """Store draft commentary after checking every $ and % figure against the reports."""
        with self._con() as con:
            run = self._run(con, close_id)
            self._not_closed(run)
            if run["step"] != "COMMENTARY":
                raise ValueError(f"Close {close_id} is at {run['step']}, not COMMENTARY. Call advance_close first.")
            if not text.strip():
                raise ValueError("Commentary is empty.")
            bad = unsupported_figures(text, self._reports(con, close_id))
            if bad:
                self._log(con, close_id, "COMMENTARY", "commentary rejected", {"unsupported_figures": bad})
                con.commit()  # keep the rejection in the log; the error below would roll it back
                raise ValueError(
                    "Commentary rejected: these figures don't match any value in the variance reports: "
                    + ", ".join(bad) + ". Use the numbers from the reports."
                )
            self._set(con, close_id, commentary=text.strip(), commentary_approved_by=None,
                      commentary_notes=None, commentary_approved_at=None)
            self._log(con, close_id, "COMMENTARY", "commentary submitted, awaiting approval",
                      {"characters": len(text.strip())})
        return {"close_id": close_id, "accepted": True,
                "next": "A named person approves it with approve_checkpoint(close_id, 'commentary', approved_by, notes)."}

    # ---------- approvals ----------

    def approve_checkpoint(self, close_id: int, checkpoint: str, approved_by: str, notes: str = "") -> dict:
        """Record a person's approval of the commentary or the final sign-off."""
        checkpoint = checkpoint.lower().strip()
        if checkpoint not in {"commentary", "final"}:
            raise ValueError("checkpoint must be 'commentary' or 'final'. Mappings are approved with add_account_mapping.")
        who = _person(approved_by, f"The {checkpoint} approval")
        with self._con() as con:
            run = self._run(con, close_id)
            self._not_closed(run)
            if checkpoint == "commentary":
                if run["step"] != "COMMENTARY" or not run["commentary"]:
                    raise ValueError("There is no submitted commentary waiting for approval.")
                self._set(con, close_id, commentary_approved_by=who, commentary_notes=notes,
                          commentary_approved_at=_now())
                self._log(con, close_id, "COMMENTARY", "commentary approved", {"notes": notes}, actor=who)
                return {"close_id": close_id, "approved": "commentary", "approved_by": who,
                        "next": "Call advance_close to export the close pack."}
            if not run["commentary_approved_by"]:
                raise ValueError("Final sign-off is refused: the commentary hasn't been approved yet.")
            if run["step"] != "SIGNOFF" or not run["pack_path"]:
                raise ValueError(f"Final sign-off is refused: the close is at {run['step']}, "
                                 "and the close pack hasn't been exported. Call advance_close first.")
            ts = _now()
            self._set(con, close_id, final_approved_by=who, final_notes=notes, final_approved_at=ts,
                      status=CLOSED, step="CLOSED", closed_at=ts)
            self._log(con, close_id, "SIGNOFF", "final sign-off, period closed", {"notes": notes}, actor=who)
            path = self._export_pack(con, close_id)  # rewrite so the pack shows the sign-off
            self._log(con, close_id, "PACK", "close pack updated with sign-off", {"path": path})
            run = self._run(con, close_id)
            return {"close_id": close_id, "approved": "final", "approved_by": who, "status": CLOSED,
                    "summary": self._summary(con, run)}

    def reopen_close(self, close_id: int, reopened_by: str, reason: str) -> dict:
        """Reopen a CLOSED run. Logs who and why, and returns it to REPORTS, so the reports
        are regenerated and the commentary and sign-off have to be done again."""
        who = _person(reopened_by, "Reopening a close")
        if not (reason or "").strip():
            raise ValueError("Reopening a close needs a reason.")
        with self._con() as con:
            run = self._run(con, close_id)
            if run["status"] != CLOSED:
                raise ValueError(f"Close {close_id} isn't CLOSED (it's at {run['step']}), so there's nothing to reopen.")
            self._set(con, close_id, status=IN_PROGRESS, step="REPORTS", commentary=None,
                      commentary_approved_by=None, commentary_notes=None, commentary_approved_at=None,
                      final_approved_by=None, final_notes=None, final_approved_at=None, closed_at=None)
            self._log(con, close_id, "REOPEN", "close reopened, back to REPORTS", {"reason": reason.strip()}, actor=who)
        return {"close_id": close_id, "status": IN_PROGRESS, "step": "REPORTS", "reopened_by": who,
                "next": "Call advance_close to regenerate the reports."}

    # ---------- reads ----------

    def close_status(self, close_id: int) -> dict:
        with self._con() as con:
            run = self._run(con, close_id)
            reps = self._reports(con, close_id)
            log_count = con.execute("SELECT COUNT(*) FROM close_log WHERE close_id = ?", (close_id,)).fetchone()[0]
            out = {
                "close_id": close_id, "period": run["period"], "status": run["status"], "step": run["step"],
                "waiting_on_person": run["step"] in CHECKPOINTS and run["status"] != CLOSED,
                "report_ids": {r["scope"]["name"]: r["report_id"] for r in reps},
                "approvals": self._approvals(con, run),
                "commentary_submitted": bool(run["commentary"]),
                "pack_path": run["pack_path"],
                "log_entries": log_count,
                "created_at": run["created_at"], "closed_at": run["closed_at"],
            }
            if reps:
                out["summary"] = self._summary(con, run)
        return out

    def get_close_log(self, close_id: int) -> list[dict]:
        with self._con() as con:
            self._run(con, close_id)
            rows = con.execute(
                "SELECT logged_at, step, actor, result, details FROM close_log WHERE close_id = ? ORDER BY log_id",
                (close_id,),
            ).fetchall()
        return [{**dict(r), "details": json.loads(r["details"])} for r in rows]

    def _approvals(self, con, run) -> list[dict]:
        out = [{"checkpoint": "mapping", "approved_by": r["actor"], "at": r["logged_at"],
                "detail": f"{json.loads(r['details']).get('source_erp')} {json.loads(r['details']).get('native_account')}"
                          f" -> {json.loads(r['details']).get('std_line')}"}
               for r in con.execute(
                   "SELECT actor, logged_at, details FROM close_log WHERE close_id = ? AND step = 'MAPPING' "
                   "AND result = 'account mapped' ORDER BY log_id", (run["close_id"],))]
        if run["commentary_approved_by"]:
            out.append({"checkpoint": "commentary", "approved_by": run["commentary_approved_by"],
                        "at": run["commentary_approved_at"], "detail": run["commentary_notes"] or ""})
        if run["final_approved_by"]:
            out.append({"checkpoint": "final", "approved_by": run["final_approved_by"],
                        "at": run["final_approved_at"], "detail": run["final_notes"] or ""})
        return out

    def _summary(self, con, run) -> dict:
        reps = self._reports(con, run["close_id"])
        if not reps:
            return {}
        cons = reps[0]
        by = {l["line"]: l for l in cons["lines"]}
        items = review_items(reps)
        e = by["ebitda"]
        return {
            "status": run["status"],
            "ebitda": {"actual": e["actual"], "budget": e["budget"], "variance": e["variance"],
                       "variance_pct": e["variance_pct"], "favorable": e["favorable"]},
            "revenue": {k: by["revenue"][k] for k in ("actual", "budget", "variance", "variance_pct")},
            "top_drivers": cons["ebitda_movers"],
            "open_items": [] if run["status"] == CLOSED else _open_items(run),
            "review_item_count": len(items),
            "pack_path": run["pack_path"],
        }

    # ---------- PACK ----------

    def _export_pack(self, con, close_id: int) -> str:
        run = self._run(con, close_id)
        reps = self._reports(con, close_id)
        wb = Workbook()
        _summary_sheet(wb.active, run, self._summary(con, run), self._approvals(con, run))
        for r in reps:
            if r["scope"]["level"] in ("consolidated", "region"):
                rc = dict(r)
                t = Thresholds(r["thresholds"]["pct"], r["thresholds"]["abs_dollars"])
                _variance_sheet(wb.create_sheet(), rc, t, title=f"Variance {r['scope']['name']}"[:31])
        _review_sheet(wb.create_sheet("Review Items"), review_items(reps))
        _commentary_pack_sheet(wb.create_sheet("Commentary"), run)
        log = [dict(r) for r in con.execute(
            "SELECT logged_at, step, actor, result, details FROM close_log WHERE close_id = ? ORDER BY log_id",
            (close_id,))]
        _log_sheet(wb.create_sheet("Close Log"), log)
        for ws in wb.worksheets:
            ws.page_setup.orientation = "landscape"
            ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
            ws.sheet_properties.pageSetUpPr.fitToPage = True
        out_dir = Path(self.export_dir or os.environ.get("FPA_EXPORT_DIR") or DEFAULT_EXPORT_DIR).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"close_{run['period']}.xlsx"
        wb.save(path)
        return str(path)


# ---------- pure helpers (tested directly) ----------

def _has_table(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _open_items(run) -> list[str]:
    step = run["step"]
    if step == "MAPPING":
        return ["Unmapped accounts need a mapping approval"]
    if step == "COMMENTARY":
        return ["Commentary needs approval" if run["commentary"] else "Commentary needs to be drafted and approved"]
    if step == "SIGNOFF":
        return ["Final sign-off"]
    if run["status"] == BLOCKED:
        return ["Failed data checks"]
    return [f"Close is at {step}"]


def suggest_mapping(account: str, existing: list[tuple[str, str]]) -> dict:
    """Rule-based suggestion: same ERP, nearest existing account number, and the
    line it maps to. Falls back to the longest shared prefix for non-numeric codes."""
    if not existing:
        return {"proposed_line": None, "based_on": None, "rationale": "No existing mappings in this ERP to compare to."}

    def num(a: str) -> int | None:
        m = re.match(r"\d+", a)
        return int(m.group()) if m else None

    n = num(account)
    numeric = [(a, line, num(a)) for a, line in existing if num(a) is not None]
    if n is not None and numeric:
        a, line, an = min(numeric, key=lambda x: (abs(x[2] - n), x[2]))
        why = f"Nearest existing account in this ERP is {a}, which maps to {line}."
    else:
        def shared(x: str) -> int:
            k = 0
            while k < min(len(x), len(account)) and x[k] == account[k]:
                k += 1
            return k
        a, line = max(existing, key=lambda x: shared(x[0]))
        why = f"Closest existing account code in this ERP is {a}, which maps to {line}."
    return {"proposed_line": line, "based_on": a, "rationale": why + " Proposed only: a person must approve it."}


def review_items(reports: list[dict]) -> list[dict]:
    """Flagged P&L lines from the division reports, ranked by the size of their effect on
    EBITDA. Only the five standard lines count: gross margin and EBITDA are subtotals of
    them, and region/consolidated reports would count the same division twice. Cost
    lines move EBITDA the opposite way to their variance. Each item carries its
    division's EBITDA variance as context."""
    out = []
    for r in reports:
        if r["scope"]["level"] != "division":
            continue
        by = {l["line"]: l for l in r["lines"]}
        for line in STD_LINES:
            l = by[line]
            if not l["needs_review"]:
                continue
            effect = -l["variance"] if line in COST_LINES else l["variance"]
            out.append({
                "division": r["scope"]["name"], "report_id": r["report_id"],
                "line": line, "label": l["label"], "actual": l["actual"], "budget": l["budget"],
                "variance": l["variance"], "variance_pct": l["variance_pct"], "favorable": l["favorable"],
                "effect_on_ebitda": round(effect, 2),
                "division_ebitda_variance": by["ebitda"]["variance"],
            })
    out.sort(key=lambda x: (-abs(x["effect_on_ebitda"]), x["division"], x["line"]))
    for i, x in enumerate(out, 1):
        x["rank"] = i
    return out


_MONEY_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(million|thousand|billion|mm|[mkb])?\b", re.I)
_PCT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s?%")
_UNITS = {None: 1, "k": 1e3, "thousand": 1e3, "m": 1e6, "mm": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9}


def _numbers(obj) -> list[float]:
    if isinstance(obj, bool):
        return []
    if isinstance(obj, (int, float)):
        return [float(obj)]
    if isinstance(obj, dict):
        return [x for v in obj.values() for x in _numbers(v)]
    if isinstance(obj, list):
        return [x for v in obj for x in _numbers(v)]
    return []


def _texts(obj) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [t for v in obj.values() for t in _texts(v)]
    if isinstance(obj, list):
        return [t for v in obj for t in _texts(v)]
    return []


def _figures(text: str) -> tuple[list[tuple[str, float, float]], list[tuple[str, float, float]]]:
    """($ figures, % figures) as (as written, value, rounding tolerance)."""
    money, pct = [], []
    for m in _MONEY_RE.finditer(text):
        raw, unit = m.group(1).replace(",", ""), (m.group(2) or "").lower() or None
        dec = len(raw.split(".")[1]) if "." in raw else 0
        mult = _UNITS[unit]
        money.append((m.group(0).strip(), float(raw) * mult, 0.5 * 10 ** -dec * mult))
    for m in _PCT_RE.finditer(text):
        raw = m.group(1).replace(",", "")
        dec = len(raw.split(".")[1]) if "." in raw else 0
        pct.append((m.group(0), float(raw), 0.5 * 10 ** -dec))
    return money, pct


def unsupported_figures(text: str, reports: list[dict]) -> list[str]:
    """Dollar and percent figures in text that don't match a report value within rounding.
    Signs are ignored (commentary says 'unfavorable' rather than '-$48K')."""
    values = [abs(v) for v in _numbers(reports)]
    money_ok, pct_ok = list(values), [abs(v) * 100 for v in values if abs(v) <= 10]
    for t in _texts(reports):  # figures the engine itself wrote (e.g. cost as % of revenue)
        m, p = _figures(t)
        money_ok += [v for _, v, _ in m]
        pct_ok += [v for _, v, _ in p]
    money, pct = _figures(text)
    bad = [s for s, v, tol in money if not any(abs(v - x) <= tol + 0.01 for x in money_ok)]
    bad += [s for s, v, tol in pct if not any(abs(v - x) <= tol + 1e-9 for x in pct_ok)]
    return bad


# ---------- pack sheets ----------

def _summary_sheet(ws, run, summary: dict, approvals: list[dict]):
    ws.title = "Summary"
    ws["A1"] = f"Month-end close | {run['period']}"
    ws["A1"].font = _f(bold=True, size=14)
    ws["A2"] = f"Close {run['close_id']} | status: {run['status']} | step: {run['step']} | synthetic data"
    ws["A2"].font = _f(bold=True, color="008000" if run["status"] == CLOSED else "C00000")
    _header_row(ws, 4, ["Consolidated", "Actual ($)", "Budget ($)", "Variance ($)", "Variance %"])
    for i, key in enumerate(["revenue", "ebitda"], start=5):
        s = summary.get(key, {})
        ws.cell(row=i, column=1, value=LABELS[key]).font = _f(bold=key == "ebitda")
        for col, k in ((2, "actual"), (3, "budget")):
            c = ws.cell(row=i, column=col, value=s.get(k))
            c.number_format, c.font = MONEY, _f(color="0000FF")
        c = ws.cell(row=i, column=4, value=f"=B{i}-C{i}")
        c.number_format, c.font = MONEY, _f()
        c = ws.cell(row=i, column=5, value=f'=IF(C{i}=0,"",D{i}/C{i})')
        c.number_format, c.font = PCT, _f()
    ws["A8"] = "Biggest EBITDA movers"
    ws["A8"].font = _f(bold=True)
    r = 9
    for m in summary.get("top_drivers", []):
        ws.cell(row=r, column=1, value=m["division"]).font = _f()
        c = ws.cell(row=r, column=2, value=m["ebitda_variance"])
        c.number_format, c.font = MONEY, _f(color="0000FF")
        r += 1
    r += 1
    ws.cell(row=r, column=1, value="Review items (flagged lines)").font = _f(bold=True)
    ws.cell(row=r, column=2, value=summary.get("review_item_count", 0)).font = _f()
    r += 1
    ws.cell(row=r, column=1, value="Open items").font = _f(bold=True)
    ws.cell(row=r, column=2, value="; ".join(summary.get("open_items", [])) or "None").font = _f()
    r += 2
    _header_row(ws, r, ["Approval", "Approved by", "When", "Detail"])
    for a in approvals or [{"checkpoint": "none yet", "approved_by": "", "at": "", "detail": ""}]:
        r += 1
        for col, k in enumerate(["checkpoint", "approved_by", "at", "detail"], start=1):
            ws.cell(row=r, column=col, value=a[k]).font = _f()
    _widths(ws, [30, 18, 24, 40, 12])


def _review_sheet(ws, items: list[dict]):
    ws["A1"] = "Review items: flagged division lines ranked by effect on EBITDA"
    ws["A1"].font = _f(bold=True, size=14)
    ws["A2"] = ("P&L lines only (subtotals excluded), division level only, so nothing is counted twice. "
                "Division EBITDA variance is shown for context.")
    ws["A2"].font = _f(italic=True, color="595959", size=9)
    _header_row(ws, 3, ["Rank", "Division", "Line", "Actual ($)", "Budget ($)", "Variance ($)", "Variance %",
                        "Effect on EBITDA ($)", "Fav / Unfav", "Division EBITDA var ($)", "Report ID"])
    for i, x in enumerate(items, start=4):
        vals = [x["rank"], x["division"], x["label"], x["actual"], x["budget"], x["variance"], x["variance_pct"],
                x["effect_on_ebitda"], "Fav" if x["favorable"] else "Unfav", x["division_ebitda_variance"],
                x["report_id"]]
        for col, v in enumerate(vals, start=1):
            c = ws.cell(row=i, column=col, value=v)
            c.font = _f()
            c.number_format = PCT if col == 7 else MONEY if 4 <= col <= 8 or col == 10 else "General"
    if not items:
        ws["A4"] = "No lines over the review threshold."
    ws.freeze_panes = "A4"
    _widths(ws, [6, 14, 18, 14, 14, 14, 11, 18, 11, 20, 12])


def _commentary_pack_sheet(ws, run):
    ws["A1"] = "Management commentary"
    ws["A1"].font = _f(bold=True, size=14)
    if run["commentary_approved_by"]:
        ws["A2"] = f"Approved by {run['commentary_approved_by']} at {run['commentary_approved_at']}"
    else:
        ws["A2"] = "Not approved"
    ws["A2"].font = _f(italic=True, color="595959", size=9)
    ws["A4"] = run["commentary"] or "(no commentary submitted)"
    ws["A4"].font = _f()
    ws["A4"].alignment = Alignment(wrap_text=True, vertical="top")
    if run["commentary_notes"]:
        ws["A6"] = f"Approval notes: {run['commentary_notes']}"
        ws["A6"].font = _f(italic=True)
    _widths(ws, [120])


def _log_sheet(ws, log: list[dict]):
    ws["A1"] = "Close log (audit trail)"
    ws["A1"].font = _f(bold=True, size=14)
    _header_row(ws, 3, ["When", "Step", "Actor", "Result", "Details"])
    for i, e in enumerate(log, start=4):
        details = e["details"] if isinstance(e["details"], str) else json.dumps(e["details"], default=str)
        for col, v in enumerate([e["logged_at"], e["step"], e["actor"], e["result"], details[:2000]], start=1):
            c = ws.cell(row=i, column=col, value=v)
            c.font = _f()
            c.alignment = Alignment(vertical="top", wrap_text=col == 5)
    ws.freeze_panes = "A4"
    _widths(ws, [24, 12, 16, 36, 100])
