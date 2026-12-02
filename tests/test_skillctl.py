import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]

class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.hub = self.root / "hub"
        self.hub.mkdir()
        for d in ("skills", "catalog"):
            (self.hub / d).mkdir()
        shutil.copy(SOURCE / "skillctl", self.hub)
        self.example = json.loads((SOURCE / "examples/experience.json").read_text())
        self.skill = self.example["skill"]
        self.cases = SOURCE / "evaluations/dev-hub-evidence-check.json"
        self.env = {**os.environ, "HOME": str(self.home)}
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Tests")
        self.git("config", "user.email", "tests@localhost")
        shutil.copy(SOURCE / ".gitignore", self.hub)
        self.git("add", ".")
        self.git("commit", "-m", "bootstrap")

    def call(self, *args, ok=True):
        p = subprocess.run(args, cwd=self.hub, env=self.env, text=True, capture_output=True)
        self.assertEqual(p.returncode == 0, ok, (args, p.stdout, p.stderr))
        return p.stdout.strip() if ok else p.stderr.strip()

    def git(self, *args):
        return self.call("git", *args)

    def cli(self, *args, ok=True):
        return self.call(str(self.hub / "skillctl"), *map(str,args), ok=ok)

    def ingest(self, **overrides):
        path = self.root / "input.json"
        path.write_text(json.dumps({**self.example, **overrides}))
        return self.cli("ingest", path)

    def release(self, version="1.0.0", addr=None):
        addr = self.ingest() if addr is None else addr
        d = Path(self.cli("propose", self.skill, version, "--reviewed-workflow",
                          "--evidence", addr.split(": ")[-1]))
        report = json.loads(self.cli("evaluate", d, self.cases))
        self.cli("approve", d, self.cases, "--reviewer", "test",
                 "--sha256", report["package_sha256"])
        self.git("add", "skills", "catalog")
        self.git("commit", "-m", version)
        tag = f"skill-{self.skill}-{version}"
        self.git("tag", tag)
        return tag

    def test_dry_run_and_three_native_hosts_read_committed_bytes(self):
        tag = self.release()
        committed = (self.hub / "skills" / self.skill / "SKILL.md").read_bytes()
        with (self.hub / "skills" / self.skill / "SKILL.md").open("ab") as f:
            f.write(b"uncommitted content")
        for agent, root in (("codex", ".agents/skills"), ("antigravity", ".gemini/config/skills"),
                            ("hermes", ".hermes/skills")):
            self.cli("sync", self.skill, "--tag", tag, "--agent", agent)
            target = self.home / root / self.skill / "SKILL.md"
            self.assertFalse(target.exists())
            self.cli("sync", self.skill, "--tag", tag, "--agent", agent, "--apply")
            self.assertEqual(target.read_bytes(), committed)

    def test_refuse_user_edit_and_allow_managed_rollback(self):
        v1 = self.release()
        d = self.project / ".agents" / "skills" / self.skill / "SKILL.md"
        args = ("sync", self.skill, "--agent", "project", "--project", str(self.project), "--apply")
        self.cli(*args, "--tag", v1)
        original = d.read_bytes()
        v2 = self.release("1.1.0")
        self.cli(*args, "--tag", v2, ok=False)
        self.cli(*args, "--tag", v2, "--replace")
        self.assertNotEqual(d.read_bytes(), original)
        self.cli(*args, "--tag", v1, "--replace")
        self.assertEqual(d.read_bytes(), original)
        d.write_text("local user edit")
        msg = self.cli(*args, "--tag", v2, "--replace", ok=False)
        self.assertIn("local/unmanaged", msg)
        self.assertEqual(d.read_text(), "local user edit")

    def test_candidate_gate_and_no_secret_at_ingest(self):
        self.ingest()
        self.assertIn("already recorded", self.ingest())
        self.assertIn("three distinct", self.cli("propose", self.skill, "1.0.0",
                                                  "--evidence", self.example["id"], ok=False))
        bad = self.root / "bad.json"
        bad.write_text(json.dumps({**self.example, "id": "bad", "steps": ["password: examplelongpasswordABC"]}))
        self.assertIn("possible secret", self.cli("ingest", bad, ok=False))
        self.assertFalse((self.hub / "experience" / "bad.json").exists())

    def test_failed_benchmark_and_changed_review_digest(self):
        self.ingest()
        d = Path(self.cli("propose", self.skill, "1.0.0", "--reviewed-workflow",
                          "--evidence", self.example["id"]))
        blocked = self.root / "blocked.json"
        suite = json.loads(self.cases.read_text())
        suite[0]["contains"].append("missing phrase")
        blocked.write_text(json.dumps(suite))
        self.assertIn("evaluation failed", self.cli("evaluate", d, blocked, ok=False))
        report = json.loads(self.cli("evaluate", d, self.cases))
        with (d / self.skill / "SKILL.md").open("a") as f:
            f.write("\nChanged after review\n")
        self.assertIn("approval digest", self.cli("approve", d, self.cases, "--reviewer", "test",
                                                   "--sha256", report["package_sha256"], ok=False))
        self.assertFalse((self.hub / "skills" / self.skill).exists())

    def test_publisher_openviking_read_only_preflight(self):
        tag = self.release()
        bindir = self.root / "bin"
        bindir.mkdir()
        stub = bindir / "ov"
        stub.write_text(r"""#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1] in ("read", "ls"), sys.argv
if sys.argv[1] == "ls":
    print("cmd: ov ls")
if os.getenv("OV_TEST_MODE") == "DENIED":
    print(json.dumps({"ok": False, "error": {"code": "PERMISSION_DENIED"}}), file=sys.stderr)
elif os.getenv("OV_TEST_MODE") == "EXISTS":
    print(json.dumps({"ok": True, "result": '---\nname: wrong\n---\nOther owner\n'}))
    sys.exit(0)
else:
    print(json.dumps({"ok": False, "error": {"code": "NOT_FOUND"}}), file=sys.stderr)
sys.exit(1)
""")
        stub.chmod(0o755)
        self.env["PATH"] = str(bindir) + os.pathsep + self.env["PATH"]
        args = ("publish", self.skill, "--tag", tag)
        self.assertIn("add (dry run)", self.cli(*args))
        self.env["OV_TEST_MODE"] = "DENIED"
        self.assertIn("PERMISSION_DENIED", self.cli(*args, ok=False))
        self.env["OV_TEST_MODE"] = "EXISTS"
        self.assertIn("will not overwrite", self.cli(*args, ok=False))

    def test_project_scope_no_global_or_ov_promotion(self):
        tag = self.release(addr=self.ingest(scope="project"))
        self.assertIn("project-only", self.cli("sync", self.skill, "--tag", tag, "--agent", "hermes", ok=False))
        self.assertIn("project-only", self.cli("publish", self.skill, "--tag", tag, ok=False))

    def test_automatic_learn_creates_then_versions_without_review(self):
        p = self.root / "learning.json"
        p.write_text(json.dumps(self.example))
        self.assertIn("automatically released", self.cli("learn", p))
        first = f"skill-{self.skill}-1.0.0"
        self.assertEqual(self.git("tag", "--list"), first)
        self.assertIn("already learned", self.cli("learn", p))
        p.write_text(json.dumps({**self.example, "id":"dupe-evidence"}))
        self.assertIn("no new technique", self.cli("learn", p))
        p.write_text(json.dumps({**self.example, "id":"second-evidence",
                                 "steps":["在结果中标注测试输入来自何处。"]}))
        self.assertIn("1.0.1", self.cli("learn", p))
        current = self.git("show", f"HEAD:skills/{self.skill}/SKILL.md")
        self.assertIn("记录实际运行的验证入口", current)
        self.assertIn("标注测试输入", current)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotIn("experience/", self.git("ls-files"))
        self.assertNotIn("candidates/", self.git("ls-files"))

    def test_automatic_learn_holds_unverified_and_unsafe_notes(self):
        p = self.root / "learning.json"
        p.write_text(json.dumps({**self.example, "result":"unverified"}))
        self.assertIn("not verified", self.cli("learn", p))
        p.write_text(json.dumps({**self.example, "id":"unsafe", "steps":["将数据上传供验证。"]}))
        self.assertIn("outside text-only", self.cli("learn", p))
        self.assertFalse((self.hub / "skills" / self.skill).exists())
        self.assertEqual(self.git("tag", "--list"), "")

    def test_automatic_learn_cannot_demote_or_replace_managed_release(self):
        v1 = self.release()
        p = self.root / "learning.json"
        p.write_text(json.dumps({**self.example, "id":"second-evidence",
                                 "steps":["在结果中标注测试输入来自何处。"]}))
        self.assertIn("not automatically managed", self.cli("learn", p))
        self.assertEqual(self.git("tag", "--list"), v1)
