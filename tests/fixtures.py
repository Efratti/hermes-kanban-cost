"""Synthetic fixtures: a fake Hermes home built in a temp dir. No real data."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SESSIONS_FULL = """CREATE TABLE sessions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT, parent_session_id TEXT,
    started_at REAL NOT NULL, ended_at REAL, end_reason TEXT,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0, cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0, billing_provider TEXT,
    estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT)"""

# An older release: no cache_write/reasoning, no cost columns, no parent link.
SESSIONS_OLD = """CREATE TABLE sessions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT, started_at REAL NOT NULL,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0)"""

BOARD_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
    profile TEXT, status TEXT, started_at INTEGER NOT NULL, ended_at INTEGER,
    outcome TEXT, summary TEXT, metadata TEXT, error TEXT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
    run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
"""

DAY = 1_700_000_000  # arbitrary epoch base, 2023-11-14 UTC
DAY2 = DAY + 2 * 86400


def make_state(path: Path, sessions: list[tuple], old: bool = False) -> None:
    con = sqlite3.connect(path)
    con.execute(SESSIONS_OLD if old else SESSIONS_FULL)
    if old:
        con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)", sessions)
    else:
        con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", sessions)
    con.commit()
    con.close()


def S(sid, source, model, parent, start, inp, out, cr, cw, rs, prov, est, status, end=None, reason=None):
    return (sid, source, model, parent, start, end, reason, inp, out, cr, cw, rs, prov, est, None, status)


def make_board(path: Path, tasks, runs, events=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(BOARD_SCHEMA)
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?)", tasks)
    for r in runs:  # (id, task, profile, started, ended, outcome, metadata-dict|None)
        con.execute("INSERT INTO task_runs (id,task_id,profile,status,started_at,ended_at,outcome,metadata)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (r[0], r[1], r[2], r[5] or "running", r[3], r[4], r[5],
                     json.dumps(r[6]) if r[6] is not None else None))
    for run_id, task, sid in events:
        con.execute("INSERT INTO task_events (task_id,run_id,kind,payload,created_at) VALUES (?,?,?,?,?)",
                    (task, run_id, "owner_admitted", json.dumps({"db": "x", "session_id": sid}), DAY))
    con.commit()
    con.close()


def build_home(root: Path) -> Path:
    """default profile + 'reviewer' profile, boards 'default', 'ops', 'empty'."""
    home = root / "hermes"
    (home / "profiles" / "reviewer").mkdir(parents=True)
    # Default-profile sessions: card c_tree (lead + compression continuation + 3 sub-agents),
    # card c_retry runs, card c_meta (metadata link), card c_win (window link).
    make_state(home / "state.db", [
        S("lead1", "kanban", "sonnet", None, DAY + 10, 100, 50, 900, 100, 20, "anthropic", 1.5, "estimated",
          end=DAY + 500, reason="compression"),
        S("lead1b", "kanban", "sonnet", "lead1", DAY + 500, 10, 5, 100, 0, 0, "anthropic", 0.25, "estimated"),
        S("sub_a", "subagent", "MiniMax-M3.1-Flash", "lead1", DAY + 100, 1000, 200, 8000, 0, 0, "minimax", 0.0, "unknown"),
        S("sub_b", "subagent", "MiniMax-M3.1-Flash", "lead1", DAY + 120, 500, 100, 1000, 0, 0, "minimax", None, None),
        S("sub_c", "subagent", "deepseek-flash", "sub_a", DAY + 130, 300, 30, 0, 0, 0, "deepseek", 0.01, "estimated"),
        S("retry_ok", "kanban", "sonnet", None, DAY2 + 500, 40, 10, 400, 0, 5, "anthropic", 0.4, "estimated"),
        S("meta1", "kanban", "sonnet", None, DAY + 5000, 20, 10, 0, 0, 0, "anthropic", 0.2, "estimated"),
        S("win1", "kanban", "sonnet", None, DAY + 9000, 7, 3, 0, 0, 0, "anthropic", 0.07, "estimated"),
    ])
    # Reviewer profile: the changes_requested round.
    make_state(home / "profiles" / "reviewer" / "state.db", [
        S("rev1", "kanban", "opus", None, DAY2 + 100, 5, 5, 95, 0, 0, "anthropic", 2.0, "estimated"),
    ])
    make_board(home / "kanban" / "boards" / "ops" / "kanban.db",
               [("c_tree", "Tree card", "default", "done"),
                ("c_retry", "Retry card", "default", "done"),
                ("c_meta", "Meta card", "default", "done"),
                ("c_win", "Window card", "default", "done"),
                ("c_gone", "Pruned card", "default", "done")],
               [(1, "c_tree", "default", DAY, DAY + 900, "completed", None),
                (2, "c_retry", "default", DAY2 - 4000, DAY2 - 3900, "rate_limited", None),
                (3, "c_retry", "reviewer", DAY2 + 90, DAY2 + 400, "changes_requested", {"review_outcome": "rejected"}),
                (4, "c_retry", "default", DAY2 + 450, DAY2 + 900, "review_requested", None),
                (5, "c_meta", "default", DAY + 4990, DAY + 5100, "completed", {"worker_session_id": "meta1"}),
                (6, "c_win", "default", DAY + 8990, DAY + 9100, "completed", None),
                (7, "c_gone", "default", DAY + 100, DAY + 200, "completed", {"worker_session_id": "deleted_session"})],
               events=[(1, "c_tree", "lead1"), (3, "c_retry", "rev1"), (4, "c_retry", "retry_ok")])
    make_board(home / "kanban" / "boards" / "empty" / "kanban.db", [], [])
    # Legacy default board with one card.
    make_board(home / "kanban.db", [("c_def", "Default board card", "default", "done")],
               [(1, "c_def", "default", DAY + 5000, DAY + 5100, "completed", {"worker_session_id": "meta1"})])
    return home
