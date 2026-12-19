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
        write([*valid[:-1],event({"type":"agent_message","text":"撤回此前答案"}),valid[-1]])
        self.assertFalse(checks.verify_codex_trace(self.root,trace.name,skill,expected)["passed"])
        write([valid[0],*valid[2:]])
        self.assertFalse(checks.verify_codex_trace(self.root,trace.name,skill,expected)["passed"])
        write(valid)
        self.assertFalse(checks.verify_codex_trace(self.root,trace.name,skill,dict(expected,ready="20"))["passed"])

    def test_hermes_exact_native_version_and_digest_step(self):
        self.root=self.root.resolve()
        skill=self.root/"native/learned-kite/SKILL.md"; skill.parent.mkdir(parents=True)
        skill.write_text("specific native release")
        document=self.root/"rows.csv"
        original=document.read_bytes()
        digest=hashlib.sha256(original).hexdigest()
        evidence=[{"kind":"sha256","file":"rows.csv","expected":digest}]
        oracle={"ready":20}
        view={"success":True,"name":"learned-kite","skill_dir":str(skill.parent),"content":skill.read_text()}
        def report(output,failed,read=False):
            rows=[
              {"type":"system","subtype":"init","session_id":"fixture"},
              {"type":"tool_use","name":"skill_view","input":{"name":"learned-kite"},"tool_call_id":"view"},
              {"type":"tool_result","name":"skill_view","output":json.dumps(view),"is_error":False,"tool_call_id":"view"},
              {"type":"tool_use","name":"terminal","input":{"command":f"cd {self.root} && shasum -a 256 rows.csv"},"tool_call_id":"check"},
              {"type":"tool_result","name":"terminal","output":json.dumps(output),"is_error":failed,"tool_call_id":"check"},
              {"type":"result","session_id":"fixture","exit_code":0,"text":json.dumps(oracle)}]
            if read:
                rows[3].update(name="read_file",input={"path":str(document)})
                rows[4].update(name="read_file")
            (self.root/"hermes.jsonl").write_text("\n".join(map(json.dumps,rows)))
            return checks.verify_hermes_trace(self.root,"hermes.jsonl","learned-kite",oracle,
                       installed=skill,artifact_checks=evidence)["passed"]
        digested={"output":f"{digest}  rows.csv","exit_code":0,"error":None}
        self.assertTrue(report(digested,False))
        self.assertFalse(report(digested,True))
        self.assertFalse(report(dict(digested,output="a count alone"),False))
        numbered="1|signature,state,quantity\n2|KITE,ready,7\n3|KITE,pause,50\n4|KITE,ready,13\n5|OTHER,ready,90"
        self.assertTrue(report(dict(content=numbered,truncated=False),False,True))
        for bad in (dict(success=False,content=numbered),dict(error="denied",content=numbered),
                    dict(content=numbered.replace("2|","3|")),dict(content="denied"),{}):
            with self.subTest(bad=bad):
                self.assertFalse(report(bad,False,True))
        document.write_text("changed")
        self.assertFalse(report(digested,False))
        self.assertFalse(report(dict(content="changed"),False,True))
        document.write_bytes(original)
        view["content"]="another release"
        self.assertFalse(report(digested,False))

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
