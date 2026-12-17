import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tooling import mac_install as install


HANDLER = {"type": "command",
           "command": "/usr/bin/python3 /Users/dev/Library/Application Support/"
                      "AgentSkillHub/DailyAdapter/daily.py hook antigravity",
           "timeout": 25}
USER_HOOK = {"type": "command", "command": "printf user-hook", "timeout": 10}


class MacInstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.target = self.base / "DailyAdapter"
        self.target.mkdir()
        self.entry = self.target / "daily.py"
        self.original = b"# old adapter\n"
        self.entry.write_bytes(self.original)
        legacy = patch.object(install, "LEGACY_SHA256", install._digest(self.original))
        legacy.start()
        self.addCleanup(legacy.stop)
        self.source = self.base / "registry space" / "daily.py"
        self.source.parent.mkdir()
        self.source.write_text(
            'import sys, os, json\n'
            'print(json.dumps([__file__, sys.argv[1:], os.environ["SKILLHUB_HANDSFREE"], '
            'os.environ["SKILLHUB_CAPTURE_ROOTS"]]))\n')
        self.roots = ["/tmp/a b", "/tmp/c'd"]

    def test_launch_and_reconfigure(self):
        result = install.stage_daily(self.source.parent, self.target, self.roots)
        self.assertTrue(result["changed"])
        for path in (result["backup"], result["manifest"], self.entry):
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        for mode in ("hook", "mcp"):
            for host in ("codex", "antigravity"):
                out = subprocess.check_output(
                    [sys.executable, str(self.entry), mode, host],
                    env={"HOME": str(self.base), "SKILLHUB_HANDSFREE": "0",
                         "SKILLHUB_CAPTURE_ROOTS": "/wrong"})
                self.assertEqual(json.loads(out), [str(self.source.resolve()), [mode, host],
                                                   "1", os.pathsep.join(self.roots)])
        self.assertFalse(install.stage_daily(self.source, self.target, self.roots)["changed"])
        self.assertTrue(install.stage_daily(self.source, self.target, [])["changed"])
        self.assertEqual(Path(result["backup"]).read_bytes(), self.original)

    def test_refuse_unknown_and_edited(self):
        for content in (b"unknown", self.original):
            self.entry.write_bytes(content)
            if content == self.original:
                install.stage_daily(self.source, self.target, [])
                self.entry.write_bytes(self.entry.read_bytes() + b"# edited")
            before = self.entry.read_bytes()
            with self.assertRaises(ValueError):
                install.stage_daily(self.source, self.target, self.roots)
            self.assertEqual(self.entry.read_bytes(), before)

    def test_interrupted_switch_and_retry(self):
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            install.stage_daily(self.source, self.target, [])
        self.assertEqual(self.entry.read_bytes(), self.original)
        self.assertTrue(install.stage_daily(self.source, self.target, [])["changed"])


class MigrateAntigravityHooksTest(unittest.TestCase):
    def test_moves_only_matching_handlers(self):
        config = {"SessionStart": [dict(HANDLER), dict(USER_HOOK)],
                  "Stop": [dict(HANDLER)], "user_key": {"keep": 1}}
        before = json.loads(json.dumps(config))
        out = install.migrate_antigravity_hooks(config, HANDLER)
        self.assertEqual(config, before)
        self.assertEqual(out, {
            "user_key": {"keep": 1},
            "SessionStart": [USER_HOOK],
            "agent-skill-hub": {"SessionStart": [HANDLER], "Stop": [HANDLER]}})
        self.assertIsNot(out["agent-skill-hub"]["SessionStart"][0],
                         config["SessionStart"][0])
        out["user_key"]["keep"] = 2
        self.assertEqual(config["user_key"], {"keep": 1})

    def test_idempotent_and_partial_retry(self):
        config = {"SessionStart": [dict(HANDLER), dict(USER_HOOK)]}
        once = install.migrate_antigravity_hooks(config, HANDLER)
        twice = install.migrate_antigravity_hooks(once, HANDLER)
        self.assertEqual(once, twice)
        self.assertEqual(twice["agent-skill-hub"]["SessionStart"], [HANDLER])
        # A run interrupted before the top-level cleanup must not duplicate.
        partial = {"agent-skill-hub": {"SessionStart": [dict(HANDLER)]},
                   "SessionStart": [dict(HANDLER), dict(USER_HOOK)]}
        fixed = install.migrate_antigravity_hooks(partial, HANDLER)
        self.assertEqual(fixed, {"SessionStart": [USER_HOOK],
                                 "agent-skill-hub": {"SessionStart": [HANDLER]}})

    def test_without_skillhub_entries_config_is_unchanged(self):
        config = {"SessionStart": [dict(USER_HOOK)], "x": "y"}
        out = install.migrate_antigravity_hooks(config, HANDLER)
        self.assertEqual(out, config)
        self.assertNotIn("agent-skill-hub", out)

    def test_conflicts_and_bad_input_refused(self):
        cases = [
            {"agent-skill-hub": {"SessionStart": [dict(USER_HOOK)]},
             "Stop": [dict(HANDLER)]},
            {"agent-skill-hub": "not-a-group"},
            {"agent-skill-hub": {"SessionStart": {"not": "a list"}}},
        ]
        for config in cases:
            before = json.loads(json.dumps(config))
            with self.assertRaises(ValueError):
                install.migrate_antigravity_hooks(config, HANDLER)
            self.assertEqual(config, before)
        for args in (([], HANDLER), ({}, []), (None, HANDLER), ({}, {})):
            with self.assertRaises(ValueError):
                install.migrate_antigravity_hooks(*args)


class InstallerAntigravityLayoutTest(unittest.TestCase):
    def run_installer(self, home, apply):
        script = Path(install.__file__).resolve().parents[1] / "tooling" / "install_macos_daily.py"
        return subprocess.run([sys.executable, str(script), *(["--apply"] if apply else [])],
                              env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
                              capture_output=True, text=True)

    def test_new_install_writes_named_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            result = self.run_installer(home, True)
            self.assertEqual(result.returncode, 0, result.stderr)
            ah = json.loads((home / ".gemini/config/hooks.json").read_text())
            self.assertEqual(set(ah), {"agent-skill-hub"})
            self.assertEqual(set(ah["agent-skill-hub"]), {"SessionStart", "Stop"})
            for entries in ah["agent-skill-hub"].values():
                self.assertEqual(len(entries), 1)
                entry = entries[0]
                self.assertEqual(entry["type"], "command")
                self.assertEqual(entry["timeout"], 25)
                self.assertEqual(entry["command"], shlex.join(
                    [sys.executable,
                     str(home / "Library/Application Support/AgentSkillHub/DailyAdapter/daily.py"),
                     "hook", "antigravity"]))
            ch = json.loads((home / ".codex/hooks.json").read_text())
            self.assertEqual(set(ch), {"hooks"})
            self.assertEqual(set(ch["hooks"]), {"SessionStart", "Stop"})
            self.assertIn("skillhub_local",
                          json.loads((home / ".gemini/config/mcp_config.json").read_text())["mcpServers"])
            self.run_installer(home, True)  # re-install stays refused
            self.assertEqual(json.loads((home / ".gemini/config/hooks.json").read_text()), ah)

    def test_refuses_legacy_and_existing_group(self):
        for name, hooks in (
            ("legacy", {"SessionStart": [dict(HANDLER)], "Stop": [dict(HANDLER)]}),
            ("group", {"agent-skill-hub": {"SessionStart": [dict(HANDLER)]}}),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                ah_path = home / ".gemini/config/hooks.json"
                ah_path.parent.mkdir(parents=True)
                command = shlex.join(
                    [sys.executable,
                     str(home / "Library/Application Support/AgentSkillHub/DailyAdapter/daily.py"),
                     "hook", "antigravity"])
                legacy_handler = dict(HANDLER, command=command)
                migrated = {k: [dict(legacy_handler) for _ in v] for k, v in hooks.items()}
                ah_path.write_text(json.dumps(migrated))
                result = self.run_installer(home, True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(ah_path.read_text()), migrated)
                self.assertFalse((home / "Library/Application Support/AgentSkillHub/DailyAdapter").exists())
