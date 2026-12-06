#!/usr/bin/env python3
"""hermes-kanban-cost: read-only per-card cost report for Hermes Kanban.

Joins each kanban board DB (task_runs, task_events) with the state.db of the
profile that ran the card, walks the worker session and all of its descendant
sessions (sub-agents, compression continuations) and totals tokens and cost per
card. Standard library only, Python 3.10+. Every database is opened with
``mode=ro``; nothing is ever written.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

__version__ = "0.1.0"

TOKEN_COLS = ("input_tokens", "output_tokens", "cache_read_tokens",
              "cache_write_tokens", "reasoning_tokens")
SESSION_COLS = (("source", "model", "parent_session_id", "billing_provider",
                 "estimated_cost_usd", "actual_cost_usd", "cost_status")
                + TOKEN_COLS)
# cost_status values that mean "a dollar figure is known".
PRICED_STATUSES = {"estimated", "actual", "included"}


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only (never creates or writes)."""
    uri = "file:%s?mode=ro" % path.resolve().as_posix().replace("?", "%3f").replace("#", "%23")
    con = sqlite3.connect(uri, uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute('PRAGMA table_info("%s")' % table)}
    except sqlite3.Error:
        return set()


class Report:
    """Collects warnings so they print once, on stderr."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)


def discover_boards(home: Path) -> list[tuple[str, Path]]:
    """Return (slug, kanban.db path) for the default board and named boards."""
    found: list[tuple[str, Path]] = []
    legacy = home / "kanban.db"
    if legacy.is_file():
        found.append(("default", legacy))
    root = home / "kanban" / "boards"
    if root.is_dir():
        for d in sorted(root.iterdir()):
            db = d / "kanban.db"
            if db.is_file():
                if d.name == "default" and found and found[0][0] == "default":
                    continue  # the legacy file already is the default board
                found.append((d.name, db))
    return found


def state_db_path(home: Path, profile: str | None) -> Path:
    if not profile or profile == "default":
        return home / "state.db"
    return home / "profiles" / profile / "state.db"


class StateDbs:
    """Lazy, cached read-only connections to per-profile state.db files."""

    def __init__(self, home: Path, rep: Report) -> None:
        self.home, self.rep = home, rep
        self._cache: dict[str, tuple[sqlite3.Connection, set[str]] | None] = {}

    def get(self, profile: str | None):
        key = profile or "default"
        if key not in self._cache:
            path = state_db_path(self.home, profile)
            entry = None
            if path.is_file():
                try:
                    con = connect_ro(path)
                    cols = table_columns(con, "sessions")
                    if cols:
                        entry = (con, cols)
                        missing = [c for c in SESSION_COLS if c not in cols]
                        if missing:
                            self.rep.warn("state.db of profile '%s' lacks columns: %s "
                                          "(treated as 0/unknown)" % (key, ", ".join(missing)))
                    else:
                        self.rep.warn("state.db of profile '%s' has no sessions table" % key)
                except sqlite3.Error as exc:
                    self.rep.warn("cannot open state.db of profile '%s': %s" % (key, exc))
            else:
                self.rep.warn("no state.db for profile '%s' (sessions unavailable)" % key)
            self._cache[key] = entry
        return self._cache[key]

    def close(self) -> None:
        for e in self._cache.values():
            if e:
                e[0].close()


def load_session(con: sqlite3.Connection, cols: set[str], sid: str):
    sel = ["id"] + [c if c in cols else "NULL AS %s" % c for c in SESSION_COLS]
    if "started_at" in cols:
        sel.append("started_at")
    else:
        sel.append("NULL AS started_at")
    return con.execute("SELECT %s FROM sessions WHERE id=?" % ", ".join(sel), (sid,)).fetchone()


def descendants(con: sqlite3.Connection, cols: set[str], roots: list[str]) -> list[str]:
    """All session ids reachable from roots via parent_session_id (roots included)."""
    if "parent_session_id" not in cols:
        return list(roots)
    seen = list(dict.fromkeys(roots))
    for root in roots:
        rows = con.execute(
            "WITH RECURSIVE d(id) AS (SELECT ? UNION SELECT s.id FROM sessions s "
            "JOIN d ON s.parent_session_id = d.id) SELECT id FROM d", (root,)).fetchall()
        for r in rows:
            if r[0] not in seen:
                seen.append(r[0])
    return seen


def parse_json(text):
    if not text:
        return {}
    try:
        val = json.loads(text)
        return val if isinstance(val, dict) else {}
    except (ValueError, TypeError):
        return {}


def link_sessions(board_con, run, events_ok, state, claimed):
    """Find the worker session id(s) of one run. Returns (ids, method).

    Order of trust: 1. ``owner_admitted`` task_event for the run,
    2. ``task_runs.metadata.worker_session_id`` (written on complete/review),
    3. time window: kanban sessions of the run's profile that started inside it.
    """
    ids: list[str] = []
    if events_ok:
        for ev in board_con.execute(
                "SELECT payload FROM task_events WHERE run_id=? AND kind='owner_admitted' "
                "ORDER BY id", (run["id"],)):
            sid = parse_json(ev["payload"]).get("session_id")
            if sid and sid not in ids:
                ids.append(sid)
    if ids:
        return ids, "event"
    sid = parse_json(run["metadata"]).get("worker_session_id")
    if sid:
        return [sid], "metadata"
    entry = state.get(run["profile"])
    if not entry:
        return [], "none"
    con, cols = entry
    if "source" not in cols or "started_at" not in cols or run["started_at"] is None:
        return [], "none"
    lo = run["started_at"] - 30
    hi = (run["ended_at"] if run["ended_at"] is not None else 10 ** 12) + 5
    rows = con.execute("SELECT id FROM sessions WHERE source='kanban' AND started_at>=? "
                       "AND started_at<=? ORDER BY started_at", (lo, hi)).fetchall()
    ids = [r[0] for r in rows if r[0] not in claimed]
    return ids, ("window" if ids else "none")


def empty_totals() -> dict:
    return {"sessions": 0, "input": 0, "output": 0, "cache_read": 0,
            "cache_write": 0, "reasoning": 0, "cost_usd": 0.0, "unpriced_tokens": 0}


def add_session(tot: dict, row) -> None:
    def n(k):
        v = row[k]
        return int(v) if isinstance(v, (int, float)) else 0
    tot["sessions"] += 1
    tot["input"] += n("input_tokens")
    tot["output"] += n("output_tokens")
    tot["cache_read"] += n("cache_read_tokens")
    tot["cache_write"] += n("cache_write_tokens")
    tot["reasoning"] += n("reasoning_tokens")
    cost = row["actual_cost_usd"] if isinstance(row["actual_cost_usd"], (int, float)) else row["estimated_cost_usd"]
    status = row["cost_status"]
    # Priced = a numeric cost with a pricing status; rows without any status
    # (older schema) count as priced only when the cost is positive.
    priced = isinstance(cost, (int, float)) and (
        status in PRICED_STATUSES or (status is None and cost > 0))
    if priced:
        tot["cost_usd"] += float(cost)
    else:
        tot["unpriced_tokens"] += (n("input_tokens") + n("output_tokens")
                                   + n("cache_read_tokens") + n("cache_write_tokens"))


def merge(a: dict, b: dict) -> None:
    for k, v in b.items():
        a[k] += v


def collect_card(board_slug, board_con, task, runs, events_ok, state, rep) -> dict:
    outcomes: Counter = Counter()
    links: Counter = Counter()
    roots: dict[str | None, list[str]] = defaultdict(list)  # profile -> worker sessions
    claimed: set[str] = set()
    missing = 0
    for run in runs:
        outcomes[run["outcome"] or "running"] += 1
        ids, method = link_sessions(board_con, run, events_ok, state, claimed)
        links[method] += 1 if ids else 0
        for sid in ids:
            claimed.add(sid)
            if sid not in roots[run["profile"]]:
                roots[run["profile"]].append(sid)
    lead = empty_totals()
    kids: dict[str, dict] = defaultdict(empty_totals)
    seen: set[tuple] = set()
    for profile, rids in roots.items():
        entry = state.get(profile)
        if not entry:
            missing += len(rids)
            continue
        con, cols = entry
        present = [r for r in rids if con.execute("SELECT 1 FROM sessions WHERE id=?", (r,)).fetchone()]
        missing += len(rids) - len(present)
        for sid in descendants(con, cols, present):
            if (profile, sid) in seen:
                continue
            seen.add((profile, sid))
            row = load_session(con, cols, sid)
            if row is None:
                continue
            if row["source"] == "subagent":
                add_session(kids[row["model"] or "unknown"], row)
            else:
                add_session(lead, row)
    total = empty_totals()
    merge(total, lead)
    for t in kids.values():
        merge(total, t)
    prompt_side = total["input"] + total["cache_read"] + total["cache_write"]
    share = round(total["cache_read"] / prompt_side, 4) if prompt_side else None
    return {
        "card": task["id"], "board": board_slug, "assignee": task["assignee"],
        "title": task["title"],
        "runs": len(runs), "outcomes": dict(sorted(outcomes.items())),
        "review_rounds": outcomes.get("review_requested", 0),
        "changes_requested": outcomes.get("changes_requested", 0),
        "lead_sessions": lead["sessions"],
        "child_sessions": sum(t["sessions"] for t in kids.values()),
        "child_sessions_by_model": {m: {"sessions": t["sessions"],
                                        "tokens": t["input"] + t["output"] + t["cache_read"] + t["cache_write"]}
                                    for m, t in sorted(kids.items())},
        "input_tokens": total["input"], "output_tokens": total["output"],
        "cache_read_tokens": total["cache_read"], "cache_write_tokens": total["cache_write"],
        "reasoning_tokens": total["reasoning"], "cache_read_share": share,
        "cost_usd_known": round(total["cost_usd"], 6),
        "unpriced_tokens": total["unpriced_tokens"],
        "sessions_not_found": missing,
        "link_methods": dict(links),
    }


def report(home: Path, board=None, profile=None, card=None, since_ts=None, rep=None) -> list[dict]:
    rep = rep or Report()
    state = StateDbs(home, rep)
    out: list[dict] = []
    boards = discover_boards(home)
    if not boards:
        rep.warn("no kanban boards found under %s" % home)
    for slug, path in boards:
        if board and slug != board:
            continue
        try:
            con = connect_ro(path)
        except sqlite3.Error as exc:
            rep.warn("cannot open board '%s': %s" % (slug, exc))
            continue
        try:
            rcols = table_columns(con, "task_runs")
            tcols = table_columns(con, "tasks")
            if not rcols or not tcols:
                rep.warn("board '%s' has no tasks/task_runs table; skipped" % slug)
                continue
            events_ok = {"run_id", "kind", "payload"} <= table_columns(con, "task_events")
            if not events_ok:
                rep.warn("board '%s' has no usable task_events; links fall back to metadata/time window" % slug)
            for need in ("profile", "outcome", "metadata", "started_at", "ended_at"):
                if need not in rcols:
                    rep.warn("board '%s' task_runs lacks column '%s'" % (slug, need))
            rsel = ", ".join(c if c in rcols else "NULL AS %s" % c
                             for c in ("id", "task_id", "profile", "outcome", "metadata",
                                       "started_at", "ended_at"))
            tsel = ", ".join(c if c in tcols else "NULL AS %s" % c
                             for c in ("id", "title", "assignee"))
            by_task: dict[str, list] = defaultdict(list)
            for run in con.execute("SELECT %s FROM task_runs ORDER BY id" % rsel):
                if card and run["task_id"] != card:
                    continue
                if profile and run["profile"] != profile:
                    continue
                if since_ts is not None and (run["started_at"] or 0) < since_ts:
                    continue
                by_task[run["task_id"]].append(run)
            for task_id, runs in by_task.items():
                task = con.execute("SELECT %s FROM tasks WHERE id=?" % tsel, (task_id,)).fetchone()
                if task is None:
                    task = {"id": task_id, "title": None, "assignee": runs[0]["profile"]}
                out.append(collect_card(slug, con, task, runs, events_ok, state, rep))
        finally:
            con.close()
    state.close()
    out.sort(key=lambda r: (r["board"], r["card"]))
    return out


TABLE_COLS = [
    ("card", "card"), ("board", "board"), ("assignee", "assignee"), ("runs", "runs"),
    ("outcomes", "outcomes"), ("review_rounds", "rev"), ("lead_sessions", "lead"),
    ("child_sessions_by_model", "child sessions"), ("input_tokens", "input"),
    ("output_tokens", "output"), ("cache_read_tokens", "cache_r"),
    ("cache_write_tokens", "cache_w"), ("reasoning_tokens", "reason"),
    ("cache_read_share", "cache%"), ("cost_usd_known", "cost_usd"),
    ("unpriced_tokens", "unpriced_tokens"),
]


def cell(rec: dict, key: str) -> str:
    v = rec[key]
    if key == "outcomes":
        return ",".join("%s:%d" % kv for kv in v.items()) or "-"
    if key == "child_sessions_by_model":
        return ",".join("%s:%d" % (m, d["sessions"]) for m, d in v.items()) or "-"
    if key == "cache_read_share":
        return "-" if v is None else "%.1f%%" % (v * 100)
    if key == "cost_usd_known":
        return "%.4f" % v
    return "" if v is None else str(v)


def render(records: list[dict], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(records, indent=2, sort_keys=True)
    if fmt == "csv":
        buf = io.StringIO()
        keys = ["card", "board", "assignee", "title", "runs", "outcomes", "review_rounds",
                "changes_requested", "lead_sessions", "child_sessions", "child_sessions_by_model",
                "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                "reasoning_tokens", "cache_read_share", "cost_usd_known", "unpriced_tokens",
                "sessions_not_found", "link_methods"]
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(keys)
        for r in records:
            w.writerow([json.dumps(r[k], sort_keys=True) if isinstance(r[k], dict)
                        else ("" if r[k] is None else r[k]) for k in keys])
        return buf.getvalue().rstrip("\n")
    rows = [[h for _, h in TABLE_COLS]] + [[cell(r, k) for k, _ in TABLE_COLS] for r in records]
    widths = [max(len(row[i]) for row in rows) for i in range(len(TABLE_COLS))]
    lines = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip() for row in rows]
    if not records:
        lines.append("(no cards matched)")
    else:
        tot_cost = sum(r["cost_usd_known"] for r in records)
        tot_unp = sum(r["unpriced_tokens"] for r in records)
        lines.append("%d cards, known cost $%.4f, unpriced tokens %d" % (len(records), tot_cost, tot_unp))
    return "\n".join(lines)


def parse_since(text: str) -> float:
    try:
        d = dt.datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD, got %r" % text)
    return d.timestamp()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="hermes_kanban_cost",
        description="Read-only per-card cost report for Hermes Kanban (tokens, cost, runs, review rounds).")
    p.add_argument("--home", default=os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes"),
                   help="Hermes home (default: $HERMES_HOME or ~/.hermes)")
    p.add_argument("--board", help="only this board slug (default board is 'default')")
    p.add_argument("--profile", help="only runs executed by this profile")
    p.add_argument("--card", help="only this card id")
    p.add_argument("--since", type=parse_since, metavar="YYYY-MM-DD",
                   help="only runs started on or after this UTC date")
    p.add_argument("--format", choices=("table", "json", "csv"), default="table")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    args = p.parse_args(argv)
    home = Path(args.home).expanduser()
    if not home.is_dir():
        print("error: Hermes home not found: %s" % home, file=sys.stderr)
        return 2
    rep = Report()
    if home.parent.name == "profiles" and not discover_boards(home):
        root = home.parent.parent  # HERMES_HOME of a profile session -> the Hermes root
        rep.warn("%s is a profile home; using the Hermes root %s" % (home, root))
        home = root
    records = report(home, args.board, args.profile, args.card, args.since, rep)
    try:
        print(render(records, args.format))
    except BrokenPipeError:  # e.g. piped into head
        try:
            sys.stdout.close()
        except Exception:
            pass
    for w in rep.warnings:
        print("warning: " + w, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
