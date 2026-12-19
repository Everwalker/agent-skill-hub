import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import hub_v3
import task_metrics as metrics


class TaskMetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = SimpleNamespace(ROOT=Path(tmp.name))
        self.key = (self.h, "codex", "session-digest", "private task #1")

    def test_old_queue_and_missing_vs_zero(self):
        with hub_v3.db(self.h) as c:
            c.execute("INSERT INTO q(id,hash,note) VALUES ('old','hash','note')")
        empty = metrics.summary(self.h)
        self.assertEqual(empty["tasks"], 0)
        self.assertIsNone(empty["coverage"])
        metrics.begin(*self.key, "checks", mode="none")
        pending = metrics.summary(self.h)
        self.assertEqual(pending["coverage"], 0)
        self.assertIsNone(pending["reminder_rate"])
        metrics.finish(*self.key, "no", "failure")
        done = metrics.summary(self.h)
        self.assertEqual(done["reminder_rate"], 0)
        self.assertEqual(done["by_mode"]["none"]["failure"], 1)
        with hub_v3.db(self.h) as c:
            self.assertEqual(c.execute("SELECT id FROM q").fetchall(), [("old",)])

    def test_replay_conflicts_and_privacy(self):
        args = (*self.key, "internal-category", "internal-skill", "1.2.3", "trial")
        with self.assertRaises(ValueError):
            metrics.finish(*self.key, "yes", "success")
        self.assertFalse(metrics.begin(*args)["replayed"])
        self.assertFalse(metrics.finish(*self.key, "yes", "success")["replayed"])
        before = metrics.summary(self.h)
        self.assertTrue(metrics.begin(*args)["replayed"])
        self.assertTrue(metrics.finish(*self.key, "yes", "success")["replayed"])
        with self.assertRaises(ValueError):
            metrics.begin(*args[:-1], "verified")
        with self.assertRaises(ValueError):
            metrics.finish(*self.key, "yes", "failure")
        self.assertEqual(before, metrics.summary(self.h))
        self.assertFalse(before["independent_evidence"])
        self.assertEqual(before["by_version"][0]["version"], "1.2.3")
        data = json.dumps(before).encode() + (hub_v3.state(self.h) / "queue.sqlite3").read_bytes()
        for raw in args[2:6]:
            self.assertNotIn(raw.encode(), data)

    def test_task_scope_and_denominators(self):
        for agent, sid, task, report in [
            ("codex", "s", "1", ("yes", "success")),
            ("codex", "s", "2", ("no", "failure")),
            ("codex", "s", "3", None),
            ("codex", "t", "1", ("unknown", "unknown")),
            ("hermes", "s", "1", ("not_applicable", "skipped")),
        ]:
            key = (self.h, agent, sid, task)
            metrics.begin(*key, "checks")
            if report:
                metrics.finish(*key, *report)
        data = metrics.summary(self.h)
        for name, value in dict(tasks=5, finished=4, reminded=1, eligible=2, unknown=2,
                                reminder_rate=.5, coverage=.5, outcome_unknown=1).items():
            self.assertEqual(data[name], value)
        self.assertIsNone(data["by_agent"]["hermes"]["coverage"])
        self.assertEqual(list(data["by_category"].values())[0]["tasks"], 5)

    def test_invalid_metadata(self):
        for field in ("mode", "version", "selection"):
            with self.assertRaises(ValueError):
                metrics.begin(*self.key, "checks", **{field: "private text"})
        metrics.begin(*self.key, "checks")
        with self.assertRaises(ValueError):
            metrics.finish(*self.key, "no", "success", 1)
        for report in (("maybe", "success"), ("yes", "verified")):
            with self.assertRaises(ValueError):
                metrics.finish(*self.key, *report)
        self.assertEqual(metrics.summary(self.h)["finished"], 0)

    def test_unmatched_success_is_not_reuse(self):
        metrics.begin(*self.key,"audit",mode="none")
        metrics.finish(*self.key,"no","success",True)
        summary=metrics.summary(self.h)
        self.assertEqual((summary["success"],summary["used"],summary["usage_inconsistent"]),(1,0,1))
        self.assertIsNone(summary["usage_rate"])
        self.assertEqual(summary["by_version"][0]["success"],0)
        self.assertEqual(summary["by_agent"]["codex"]["usage_unknown"],1)

    def test_selection_and_version_attribution(self):
        for i, (selection, used) in enumerate([
            ("automatic", True), ("named", False), ("named", None), ("synthetic", True)
        ]):
            key = (*self.key[:-1], str(i))
            metrics.begin(*key, "checks", "skill", "1.0.0", "trial", selection)
            metrics.finish(*key, "yes" if i == 3 else "no", "success", used)
        data = metrics.summary(self.h)
        self.assertEqual((data["tasks"], data["success"], data["reminder_rate"]), (3, 3, 0))
        self.assertEqual(data["by_selection"]["synthetic"]["reminder_rate"], 1)
        self.assertEqual(data["by_selection"]["named"]["usage_rate"], 0)
        version, = data["by_version"]
        for field, value in dict(success=1, used=1, unused=1, usage_unknown=1,
                                 usage_rate=.5).items():
            self.assertEqual(version[field], value)
        with self.assertRaises(ValueError):
            metrics.finish(*key, "yes", "success", False)

    def test_lookup_upgrade_only_while_open_in_same_category(self):
        for mode in ("blocked", "none", "hint", "conflict"):
            key = (*self.key[:-1], mode)
            metrics.begin(*key, "checks", mode=mode)
            args = ("skill", "1.0.0", "verified", "named")
            with self.assertRaises(ValueError):
                metrics.begin(*key, "other", *args)
            self.assertFalse(metrics.begin(*key, "checks", *args)["replayed"])
            self.assertTrue(metrics.begin(*key, "checks", *args)["replayed"])
        self.assertEqual(metrics.summary(self.h)["by_selection"]["named"]["tasks"], 4)
        metrics.begin(*self.key, "checks", mode="none")
        metrics.finish(*self.key, "no", "success")
        with self.assertRaises(ValueError):
            metrics.begin(*self.key, "checks", *args)

    def test_concurrent_legacy_migration(self):
        from concurrent.futures import ThreadPoolExecutor
        with hub_v3.db(self.h) as c:
            c.execute("""CREATE TABLE task_metrics (task_key TEXT PRIMARY KEY, agent TEXT,
                category_hash TEXT, skill_hash TEXT, version TEXT, mode TEXT, started_at TEXT,
                reminded TEXT, outcome TEXT, finished_at TEXT)""")
            c.execute("""INSERT INTO task_metrics VALUES
                ('k','codex','c','s','1.0.0','trial','a','yes','success','b')""")
        with ThreadPoolExecutor(2) as pool:
            for data in pool.map(metrics.summary, [self.h] * 2):
                self.assertEqual(data["by_selection"]["unknown"]["success"], 1)
                self.assertIsNone(data["usage_rate"])
                self.assertEqual(data["by_version"][0]["success"], 0)
