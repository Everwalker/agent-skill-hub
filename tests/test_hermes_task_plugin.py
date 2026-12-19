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
        self.route = dict(HERMES_SESSION_PLATFORM="local", HERMES_SESSION_USER_ID="owner",
                          HERMES_SESSION_ACTOR_ID="owner")
        self.ctx.session_source = lambda: "cli"
        self.ctx.in_delegated_child = lambda **kw: False
        self.ctx.fork_origin = lambda: ""
        self.ctx.turn_origin = lambda: None
        host = patch.dict("sys.modules", {
            "gateway.owner_identity": SimpleNamespace(host_owner_subject=lambda: "owner"),
            "gateway.session_context": SimpleNamespace(bound_session_env=self.route.get),
        }, hermes_constants=SimpleNamespace(get_hermes_home=lambda: self.home))
        host.start()
        self.addCleanup(host.stop)
        self.register = runpy.run_path("tooling/hermes-skillhub/__init__.py")["register"]
        self.success = dict(platform="cli", completed=True, failed=False, interrupted=False,
                            turn_exit_reason="text_response(finish_reason=stop)")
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
        self.assertIsNone(hook(**self.ids, platform="cli", sender_id="owner", parent_session_id="parent"))
        find(self.args, **self.ids)
        prompt = hook(**self.ids, platform="cli", sender_id="owner", parent_session_id="", user_message="PRIVATE", conversation_history=["PRIVATE"])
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
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        self.hooks["on_session_end"](**self.ids, **self.success)
        other = dict(session_id="second", turn_id="turn")
        hook(**other, platform="cli", sender_id="owner", parent_session_id="")
        find(self.args, **other)
        start, end, second = map(json.loads, self.log.read_text().splitlines())
        sid = start[0][4]
        self.assertNotEqual(sid, second[0][4])
        self.assertNotIn("private-session", self.log.read_text())
        common = ["--agent", "hermes", "--session", sid, "--task-id", "t1"]
        self.assertEqual(start, [["task-find", *common, "--category", "export-check",
                                  "--memory-conflict", "--missing-tools"], "核对重复项"])
        self.assertEqual(end, [["task-outcome", *common, "--reminded", "unknown", "--outcome", "success"], ""])

    def test_platform_and_turn_binding(self):
        self.enable()
        start = self.hooks["pre_llm_call"]
        end = self.hooks["on_session_end"]
        report = self.tools["skillhub_task_outcome"]["handler"]
        args = dict(task_id="t1", reminded="unknown", outcome="success", used=True)
        for platform in (None, "", "local", "gateway", "telegram", "cron", "api", "api_server"):
            start(**self.ids, platform="cli", sender_id="owner", parent_session_id="")
            self.assertIsNone(start(**self.ids, platform=platform, sender_id="owner", parent_session_id=""))
            self.assertIn("error", report(args, **self.ids))
            self.assertIn("error", self.tools["skillhub_task_find"]["handler"](self.args, **self.ids))
        start(**self.ids, platform="cli", sender_id="owner", parent_session_id="")
        self.assertIn("pending", report(args, **self.ids))
        newer = dict(self.ids, turn_id="next")
        start(**newer, platform="cli", sender_id="owner", parent_session_id="")
        end(**self.ids, **self.success)
        end(**newer, **self.success)
        self.assertFalse(self.log.exists())

    def test_local_sources(self):
        self.enable()
        self.assertEqual(len(self.tools), 3)
        for tool in self.tools.values():
            self.assertEqual(tool["default_platforms"], ("cli",))
        start = self.hooks["pre_llm_call"]
        kw = dict(self.ids, platform="cli", parent_session_id="", sender_id="owner")
        for source in ("cli", "oneshot", "tool", "", "cron"):
            self.ctx.session_source = lambda: source
            self.assertEqual(bool(start(**kw)), source in ("cli", "oneshot"))
        self.ctx.session_source = lambda: "oneshot"
        self.assertTrue(start(**dict(kw, sender_id="")))
        self.assertIsNone(start(**dict(kw, sender_id="external")))
        for key in self.route:
            with patch.dict(self.route, {key: "external"}):
                self.assertIsNone(start(**kw))
        for key in ("turn_origin", "fork_origin", "in_delegated_child"):
            with patch.object(self.ctx, key, return_value=True):
                self.assertIsNone(start(**kw))

    def test_optional_fields(self):
        self.enable()
        self.hooks["pre_llm_call"](**self.ids, platform="cli", sender_id="owner", parent_session_id="")
        find = self.tools["skillhub_task_find"]["handler"]
        finish = self.tools["skillhub_task_outcome"]["handler"]
        report = dict(task_id="t1", reminded="unknown", outcome="success")
        for bad in (dict(selection="other"), dict(excluded=1)):
            find(dict(self.args, **bad), **self.ids)
        finish(dict(report, used="no"), **self.ids)
        self.assertFalse(self.log.exists())
        find(dict(self.args, excluded=True, selection="synthetic"), **self.ids)
        for used in (False, True):
            self.hooks["pre_llm_call"](**self.ids, platform="cli", sender_id="owner", parent_session_id="")
            finish(dict(report, used=used), **self.ids)
            self.hooks["on_session_end"](**self.ids, **self.success)
        start, no, yes = map(json.loads, self.log.read_text().splitlines())
        self.assertIn("--excluded", start[0])
        self.assertEqual(start[0][-2:], ["--selection", "synthetic"])
        self.assertEqual(no[0][-2:], ["--used", "no"])
        self.assertEqual(yes[0][-2:], ["--used", "yes"])

    def test_default_install_and_disable(self):
        registry = self.root / "Library/Application Support/AgentSkillHub/OpenViking/registry"
        registry.mkdir(parents=True)
        (registry / "skillctl").touch()
        path = self.home / "plugins/hermes-skillhub"
        path.mkdir(parents=True)
        self.ctx.manifest = SimpleNamespace(source="project", name=path.name, path=str(path))
        self.register(self.ctx)
        self.assertFalse(self.tools)
        self.ctx.manifest.source = "user"
        for flag in ("SKILLHUB_NATIVE_REVIEW", "SKILLHUB_HERMES_DISABLED"):
            with patch.dict("os.environ", {flag: "1"}):
                self.register(self.ctx)
                self.assertFalse(self.tools)
        self.register(self.ctx)
        self.assertEqual(len(self.tools), 3)

    def test_save_on_success_only(self):
        from hashlib import sha256
        self.enable()
        start = self.hooks["pre_llm_call"]
        finish = self.hooks["on_session_end"]
        save = self.tools["skillhub_task_save"]["handler"]
        note = dict(name="check-export", description="Check exported rows for duplicates",
                    goal="Check totals", verification="Counts match the original totals",
                    steps=["Count rows", "Compare totals"], applies_when=["Table"],
                    does_not_apply=["Image"])
        success = self.success
        report = self.tools["skillhub_task_outcome"]["handler"]
        outcome = dict(task_id="t1", reminded="unknown", outcome="success", used=True)
        for status in ({}, dict(success, platform=None), dict(success, platform="telegram"),
                       dict(success, turn_exit_reason=""), dict(success, failed=True), dict(success, interrupted=True),
                       dict(success, completed=False), dict(success, turn_exit_reason="pending_tool_result")):
            start(**self.ids, platform="cli", sender_id="owner", parent_session_id="")
            self.assertIn("pending", save(note, **self.ids))
            self.assertIn("pending", report(outcome, **self.ids))
            finish(**self.ids, **status)
            finish(**self.ids, **success)
        start(**self.ids, platform="cli", sender_id="owner", parent_session_id="parent")
        self.assertIn("error", save(note, **self.ids))
        self.assertIn("skillhub_task_save", start(**self.ids, platform="cli", sender_id="owner", parent_session_id="")["context"])
        for invalid in (dict(note, steps=["one"]), dict(note, goal="/private/path"),
                        dict(note, extra="x"), dict(note, applies_when=[False]), {}):
            self.assertIn("error", save(invalid, **self.ids))
        self.assertIn("error", save(note, **self.ids, turn_origin="plugin_fork:test"))
        context = SimpleNamespace(_approval_session_id=SimpleNamespace(get=lambda: "private-session"),
                                  _approval_turn_id=SimpleNamespace(get=lambda: "turn"))
        with patch.dict("sys.modules", {"approval.context": context}):
            self.assertIn("pending", save(note, session_id="private-session"))
        self.assertIn("error", save(note, **self.ids))
        finish(session_id="private-session", turn_id="other", **success)
        self.assertFalse(self.log.exists())
        finish(**self.ids, **success)
        finish(**self.ids, **success)
        argv, payload = json.loads(self.log.read_text())
        self.assertEqual(argv, ["task-save", "--agent", "hermes", "--session",
                                sha256(b"hermes:private-session").hexdigest(), "--turn",
                                sha256(b"turn").hexdigest()])
        self.assertEqual(json.loads(payload), note)
