import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tooling import mac_install as install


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
