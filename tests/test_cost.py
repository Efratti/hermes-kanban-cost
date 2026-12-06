from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures as fx  # noqa: E402
import hermes_kanban_cost as hkc  # noqa: E402


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = hkc.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class CostReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = fx.build_home(Path(cls.tmp.name))
        cls.rep = hkc.Report()
        cls.recs = hkc.report(cls.home, rep=cls.rep)
        cls.by = {(r["board"], r["card"]): r for r in cls.recs}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def card(self, board, card):
        return self.by[(board, card)]

    def test_boards_discovered_including_legacy_default_and_empty(self):
        boards = {r["board"] for r in self.recs}
        self.assertEqual(boards, {"default", "ops"})  # 'empty' board yields no cards
        self.assertEqual(len(self.recs), 6)

    def test_subagent_tree_and_compression_continuation(self):
        r = self.card("ops", "c_tree")
        self.assertEqual(r["lead_sessions"], 2)  # root + compression continuation
        self.assertEqual(r["child_sessions"], 3)  # includes a grandchild
        self.assertEqual(r["child_sessions_by_model"]["MiniMax-M3.1-Flash"]["sessions"], 2)
        self.assertEqual(r["child_sessions_by_model"]["deepseek-flash"]["sessions"], 1)
        self.assertEqual(r["input_tokens"], 1910)
        self.assertEqual(r["output_tokens"], 385)
        self.assertEqual(r["cache_read_tokens"], 10000)
        self.assertEqual(r["cache_write_tokens"], 100)
        self.assertEqual(r["reasoning_tokens"], 20)
        self.assertEqual(r["link_methods"], {"event": 1})

    def test_plan_billed_children_are_unpriced_not_zero_cost(self):
        r = self.card("ops", "c_tree")
        self.assertAlmostEqual(r["cost_usd_known"], 1.76, places=6)
        self.assertEqual(r["unpriced_tokens"], 9200 + 1600)  # NULL-cost child counts too

    def test_cache_read_share(self):
        r = self.card("ops", "c_tree")
        self.assertAlmostEqual(r["cache_read_share"], 10000 / (1910 + 10000 + 100), places=4)

    def test_rate_limited_requeue_and_changes_requested_round(self):
        r = self.card("ops", "c_retry")
        self.assertEqual(r["runs"], 3)
        self.assertEqual(r["outcomes"], {"changes_requested": 1, "rate_limited": 1, "review_requested": 1})
        self.assertEqual(r["review_rounds"], 1)
        self.assertEqual(r["changes_requested"], 1)
        self.assertEqual(r["lead_sessions"], 2)  # reviewer profile session + implementer session
        self.assertAlmostEqual(r["cost_usd_known"], 2.4, places=6)

    def test_reviewer_session_read_from_its_own_profile_db(self):
        r = self.card("ops", "c_retry")
        self.assertEqual(r["input_tokens"], 45)  # 5 (reviewer db) + 40 (default db)

    def test_link_by_metadata_and_by_time_window(self):
        self.assertEqual(self.card("ops", "c_meta")["link_methods"], {"metadata": 1})
        win = self.card("ops", "c_win")
        self.assertEqual(win["link_methods"], {"window": 1})
        self.assertEqual(win["input_tokens"], 7)

    def test_card_with_no_sessions(self):
        r = self.card("ops", "c_gone")
        self.assertEqual(r["lead_sessions"], 0)
        self.assertEqual(r["sessions_not_found"], 1)
        self.assertIsNone(r["cache_read_share"])
        self.assertEqual(r["cost_usd_known"], 0)

    def test_filters(self):
        self.assertEqual([r["card"] for r in hkc.report(self.home, card="c_meta")], ["c_meta"])
        self.assertEqual({r["board"] for r in hkc.report(self.home, board="default")}, {"default"})
        reviewer_only = hkc.report(self.home, profile="reviewer")
        self.assertEqual([r["card"] for r in reviewer_only], ["c_retry"])
        self.assertEqual(reviewer_only[0]["runs"], 1)
        late = hkc.report(self.home, since_ts=fx.DAY2 - 100)
        self.assertEqual({r["card"] for r in late}, {"c_retry"})

    def test_empty_board_alone_prints_no_cards(self):
        code, out, _ = run_cli("--home", str(self.home), "--board", "empty")
        self.assertEqual(code, 0)
        self.assertIn("(no cards matched)", out)

    def test_formats(self):
        _, js, _ = run_cli("--home", str(self.home), "--format", "json", "--card", "c_tree")
        data = json.loads(js)
        self.assertEqual(data[0]["card"], "c_tree")
        _, cs, _ = run_cli("--home", str(self.home), "--format", "csv")
        lines = cs.splitlines()
        self.assertTrue(lines[0].startswith("card,board,assignee"))
        self.assertEqual(len(lines), 7)
        _, tb, _ = run_cli("--home", str(self.home))
        self.assertIn("unpriced_tokens", tb.splitlines()[0])
        self.assertIn("MiniMax-M3.1-Flash:2", tb)

    def test_databases_are_never_modified(self):
        def digest():
            return {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(self.home.rglob("*.db"))}
        before = digest()
        run_cli("--home", str(self.home), "--format", "json")
        self.assertEqual(before, digest())
        self.assertFalse(list(self.home.rglob("*-journal")) + list(self.home.rglob("*-wal")))

    def test_connection_is_read_only(self):
        con = hkc.connect_ro(self.home / "state.db")
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM sessions")
        con.close()

    def test_missing_home_exits_2(self):
        code, _, err = run_cli("--home", str(Path(self.tmp.name) / "nope"))
        self.assertEqual(code, 2)
        self.assertIn("not found", err)

    def test_profile_home_resolves_to_root(self):
        code, out, err = run_cli("--home", str(self.home / "profiles" / "reviewer"), "--card", "c_tree")
        self.assertEqual(code, 0)
        self.assertIn("c_tree", out)
        self.assertIn("profile home", err)

    def test_bad_since_rejected(self):
        with self.assertRaises(SystemExit):
            run_cli("--home", str(self.home), "--since", "05/12/2026")


class OlderSchemaTests(unittest.TestCase):
    def test_missing_columns_degrade_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "h"
            home.mkdir()
            fx.make_state(home / "state.db", [("old1", "kanban", "m", fx.DAY + 5, 10, 20, 30)], old=True)
            fx.make_board(home / "kanban.db", [("c_old", "Old", "default", "done")],
                          [(1, "c_old", "default", fx.DAY, fx.DAY + 50, "completed", {"worker_session_id": "old1"})])
            rep = hkc.Report()
            recs = hkc.report(home, rep=rep)
            self.assertEqual(len(recs), 1)
            r = recs[0]
            self.assertEqual((r["input_tokens"], r["output_tokens"], r["cache_read_tokens"]), (10, 20, 30))
            self.assertEqual(r["cache_write_tokens"], 0)
            self.assertEqual(r["cost_usd_known"], 0)
            self.assertEqual(r["unpriced_tokens"], 60)  # no cost columns: nothing is priced
            self.assertTrue(any("lacks columns" in w and "cache_write_tokens" in w for w in rep.warnings))

    def test_board_without_task_events_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "h"
            home.mkdir()
            fx.make_state(home / "state.db", [fx.S("s1", "kanban", "m", None, fx.DAY + 5, 1, 1, 0, 0, 0, "p", 0.5, "estimated")])
            fx.make_board(home / "kanban.db", [("c1", "T", "default", "done")],
                          [(1, "c1", "default", fx.DAY, fx.DAY + 50, "completed", None)])
            con = sqlite3.connect(home / "kanban.db")
            con.execute("DROP TABLE task_events")
            con.commit()
            con.close()
            rep = hkc.Report()
            recs = hkc.report(home, rep=rep)
            self.assertEqual(recs[0]["link_methods"], {"window": 1})
            self.assertTrue(any("task_events" in w for w in rep.warnings))

    def test_state_db_missing_for_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "h"
            home.mkdir()
            fx.make_board(home / "kanban.db", [("c1", "T", "ghost", "done")],
                          [(1, "c1", "ghost", fx.DAY, fx.DAY + 50, "crashed", None)])
            rep = hkc.Report()
            recs = hkc.report(home, rep=rep)
            self.assertEqual(recs[0]["lead_sessions"], 0)
            self.assertTrue(any("no state.db for profile 'ghost'" in w for w in rep.warnings))


if __name__ == "__main__":
    unittest.main()
