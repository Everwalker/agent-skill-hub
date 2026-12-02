import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import evaluation_contracts as checks
import runtime_dispatch as run

class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        (self.root/"rows.csv").write_text("signature,state,quantity\nKITE,ready,7\nKITE,pause,50\nKITE,ready,13\nOTHER,ready,90\n")

    def test_real_filesystem_csv_check_and_reject_wrong_results(self):
        oracle={"kind":"csv-summary","file":"rows.csv","expected":{"signature":"KITE","ready_sum":20,"paused_count":1}}
        self.assertTrue(checks.verify_artifact(self.root,oracle)["passed"])
        oracle["expected"]["ready_sum"]=70
        with self.assertRaisesRegex(ValueError,"did not match"):
            checks.verify_artifact(self.root,oracle)

    def test_path_validation_blocks_fixture_escape(self):
        (self.root/"redirect").symlink_to("/etc")
        for path in ("../any","redirect/passwd","/etc/passwd"):
            with self.assertRaises(ValueError):
                checks.within(self.root,path)

    def test_native_trace_requires_observed_skill_read_tool_and_exact_answer(self):
        trace=self.root/"trace.jsonl"
        skill="learned-kite"
        def event(item):
            return {"type":"item.completed","item":item}
        valid=[
            {"type":"thread.started"},
            event({"type":"mcp_tool_call","tool":"viking_read","status":"completed",
                   "arguments":{"uri":"viking://~/skills/learned-kite/SKILL.md"}}),
            event({"type":"command_execution","exit_code":0}),
            event({"type":"agent_message","text":"{\"ready\":20,\"paused\":1}"}),
            {"type":"turn.completed"}]
        write=lambda events:trace.write_text("\n".join(map(json.dumps,events)))
        write(valid)
        expected={"ready":20,"paused":1}
        self.assertTrue(checks.verify_codex_trace(self.root,trace.name,skill,expected)["passed"])
        write([valid[0],*valid[2:]])
        self.assertFalse(checks.verify_codex_trace(self.root,trace.name,skill,expected)["passed"])
        write(valid)
        self.assertFalse(checks.verify_codex_trace(self.root,trace.name,skill,dict(expected,ready="20"))["passed"])

    def test_declarative_run_targets_require_private_release(self):
        cfg={"version":1,"workflow":"automatic","since":"2030-01-01T00:00:00Z",
             "model":{"type":"gateway","socket":"/tmp/test.sock"},
             "targets":[{"type":"hermes","home":"/tmp/profile"}]}
        with self.assertRaises(ValueError):
            run.command(self.root,cfg)
        cfg["targets"].append({"type":"openviking-private"})
        cmd=run.command(self.root,cfg)
        self.assertIn("--sync-hermes-home",cmd)
        self.assertIn("--publish-private",cmd)
        self.assertIn("--model-gateway-socket",cmd)
