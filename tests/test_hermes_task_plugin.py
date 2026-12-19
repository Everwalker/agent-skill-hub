import json
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class HermesTaskPlugin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / ".hermes"
        self.home.mkdir()
        self.log = self.root / "calls"
        (self.root / "skillctl").write_text("""
import json, sys
with open('calls', 'a') as f:
    print(json.dumps([sys.argv[1:], sys.stdin.read()]), file=f)
print('{"ok":true,"title":"核对重复项"}')
""")
        self.tools = {}
        self.hooks = {}
        self.ctx = SimpleNamespace(register_hook=self.hooks.__setitem__,
                                   register_tool=lambda **kw: self.tools.update({kw['name']: kw}))
        env = patch.dict("os.environ", {"HOME": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        host = patch.dict("sys.modules", hermes_constants=SimpleNamespace(get_hermes_home=lambda: self.home))
        host.start()
        self.addCleanup(host.stop)
        self.register = runpy.run_path("tooling/hermes-skillhub/__init__.py")["register"]
        self.ids = dict(session_id="private-session", turn_id="turn")
        self.args = dict(task_id="t1", category="export-check", summary="核对重复项")

    def enable(self):
        with patch.dict("os.environ", SKILLHUB_HERMES_REGISTRY=str(self.root)):
            self.register(self.ctx)

    def test_disabled(self):
        self.register(self.ctx)
        self.assertFalse(self.tools or self.hooks)
        self.home /= "profiles/skillhub-pilot"
        self.enable()
        self.assertFalse(self.tools or self.hooks)

    def test_contract(self):
        self.enable()
        hook = self.hooks["pre_llm_call"]
        find = self.tools["skillhub_task_find"]["handler"]
        finish = self.tools["skillhub_task_outcome"]["handler"]
        self.assertIsNone(hook(**self.ids, parent_session_id="parent"))
        find(self.args, **self.ids)
        prompt = hook(**self.ids, parent_session_id="", user_message="PRIVATE", conversation_history=["PRIVATE"])
        self.assertIn("skillhub_task_find", prompt["context"])
        self.assertNotIn("PRIVATE", str(prompt))
        for bad in [dict(category="/private/path"), dict(summary="a@b.com"), dict(registry="override"),
                    dict(summary="x\nPRIVATE"), dict(memory_conflict="false")]:
            find({**self.args, **bad}, **self.ids)
        find(self.args, session_id="private-session", turn_id="other")
        self.assertFalse(self.log.exists())
        result = find(dict(self.args, memory_conflict=True, missing_tools=True), **self.ids)
        self.assertEqual(json.loads(result)["title"], "核对重复项")
        finish(dict(task_id="t1", reminded="unknown", outcome="success"), **self.ids)
        other = dict(session_id="second", turn_id="turn")
        hook(**other, parent_session_id="")
        find(self.args, **other)
        start, end, second = map(json.loads, self.log.read_text().splitlines())
        sid = start[0][4]
        self.assertNotEqual(sid, second[0][4])
        self.assertNotIn("private-session", self.log.read_text())
        common = ["--agent", "hermes", "--session", sid, "--task-id", "t1"]
        self.assertEqual(start, [["task-find", *common, "--category", "export-check",
                                  "--memory-conflict", "--missing-tools"], "核对重复项"])
        self.assertEqual(end, [["task-outcome", *common, "--reminded", "unknown", "--outcome", "success"], ""])

    def test_optional_fields(self):
        self.enable()
        self.hooks["pre_llm_call"](**self.ids, parent_session_id="")
        find = self.tools["skillhub_task_find"]["handler"]
        finish = self.tools["skillhub_task_outcome"]["handler"]
        report = dict(task_id="t1", reminded="unknown", outcome="success")
        for bad in (dict(selection="other"), dict(excluded=1)):
            find(dict(self.args, **bad), **self.ids)
        finish(dict(report, used="no"), **self.ids)
        self.assertFalse(self.log.exists())
        find(dict(self.args, excluded=True, selection="synthetic"), **self.ids)
        for used in (False, True):
            finish(dict(report, used=used), **self.ids)
        start, no, yes = map(json.loads, self.log.read_text().splitlines())
        self.assertIn("--excluded", start[0])
        self.assertEqual(start[0][-2:], ["--selection", "synthetic"])
        self.assertEqual(no[0][-2:], ["--used", "no"])
        self.assertEqual(yes[0][-2:], ["--used", "yes"])
