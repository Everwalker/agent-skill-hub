import json,os
from pathlib import Path
import re,subprocess,tempfile,unittest
SRC=Path(__file__).resolve().parents[1]
NOTE={
 "name":"disk-space-diagnostics",
 "description":"Explain disk size differences using read-only size, hard-link and allocation comparisons.",
 "goal":"Diagnose apparent versus allocated disk size.",
 "steps":["Compare apparent file sizes with allocated block usage.",
          "Count matching filesystem and inode pairs once for the same physical bytes.",
          "Distinguish files relocated to Trash from storage actually recovered."],
 "applies_when":["The task asks to explain unexpected disk usage."],
 "does_not_apply":["An unrelated question or any operation that modifies filesystem contents."],
 "verification":"Confirmed the difference using a read-only synthetic hard-link sample."
}
class DailyTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()
        self.env={**os.environ,"HOME":str(self.home),
                  "SKILLHUB_DAILY_HOME":str(self.home/"daily")}
        self.session="synthetic-session-a"
    def run_cli(self,*args,data=None):
        p=subprocess.run([os.sys.executable,str(SRC/"daily.py"),*args],
            text=True,input=data,capture_output=True,env=self.env)
        self.assertEqual(p.returncode,0,p.stderr)
        return p.stdout.strip()
    def hook(self,agent,event,project=False,failed=False,**extra):
        if agent=="codex":
            d={"hook_event_name":event,"session_id":self.session,
               "cwd":str(self.home/("project" if project else ""))}
            if failed: d["stop_hook_active"]=True
        else:
            d={"hookEventName":event,"conversationId":self.session,"cwd":str(self.home),
               "workspacePaths":[str(self.home/"project")] if project else []}
            if failed: d["terminationReason"]="error"
        d.update(extra)
        return json.loads(self.run_cli("hook",agent,data=json.dumps(d)))
    def start(self,agent):
        raw=json.dumps(self.hook(agent,"SessionStart"))
        return re.search(r"grant argument: ([\w-]{32})",raw)[1]
    def submit(self,agent,grant,note=NOTE):
        req={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"skillhub_save",
              "arguments":{"grant":grant,"note":note}}}
        return json.loads(self.run_cli("mcp",agent,data=json.dumps(req)+"\n"))["result"]
    def files(self):
        tail="learned-disk-space-diagnostics/SKILL.md"
        return [self.home/".agents/skills"/tail,self.home/".gemini/config/skills"/tail]
    def test_both_standalone_hosts_share_same_versioned_result(self):
        grant=self.start("codex")
        self.assertFalse(self.submit("codex",grant)["isError"])
        self.assertFalse(any(p.exists() for p in self.files()))
        self.hook("codex","Stop",failed=True)
        self.assertFalse(any(p.exists() for p in self.files()))
        self.hook("codex","Stop")
        installed=[p.read_bytes() for p in self.files()]
        self.assertEqual(installed[0],installed[1])
        self.assertIn(b"1.0.0",installed[0])
        self.session="synthetic-session-b"
        other=self.start("antigravity")
        self.assertFalse(self.submit("antigravity",other)["isError"])
        self.hook("antigravity","Stop")
        self.assertEqual(len(json.loads(self.run_cli("status"))),1)
        related={**NOTE,"steps":[*NOTE["steps"],"Record the observed storage delta after a separate check."]}
        self.assertFalse(self.submit("antigravity",other,related)["isError"])
        self.hook("antigravity","Stop")
        self.assertIn(b"1.0.1",self.files()[0].read_bytes())
        self.assertEqual(self.files()[0].read_bytes(),self.files()[1].read_bytes())
    def test_project_unknown_and_wrong_host_fail_closed(self):
        self.assertEqual(self.hook("codex","SessionStart",project=True),{})
        self.assertEqual(self.hook("antigravity","SessionStart",project=True),{})
        grant=self.start("codex")
        self.assertTrue(self.submit("antigravity",grant)["isError"])
        self.assertTrue(self.submit("codex",grant,{**NOTE,"steps":["Read the API password: 192.0.2.10.","Repeat."]})["isError"])
        self.assertEqual(json.loads(self.run_cli("status")),[])
    def test_local_edit_not_overwritten(self):
        grant=self.start("codex")
        p=self.files()[0]; p.parent.mkdir(parents=True); p.write_text("user preference")
        self.submit("codex",grant); self.hook("codex","Stop")
        self.assertEqual(p.read_text(),"user preference")
        self.assertFalse(self.files()[1].exists())
        self.assertEqual(json.loads(self.run_cli("status"))[0]["state"],"held")


    def test_antigravity_official_standalone_empty_cwd_and_idle_stop(self):
        raw=json.dumps(self.hook("antigravity","SessionStart",cwd=""))
        g=re.search(r"grant argument: ([\w-]{32})",raw)[1]
        self.assertFalse(self.submit("antigravity",g)["isError"])
        for event in ({"fullyIdle":False}, {"fullyIdle":True,"continuationActive":True},
                      {"fullyIdle":True,"error":"example interruption"},
                      {"fullyIdle":True,"terminationReason":"ERROR"}):
            self.hook("antigravity","Stop",**{"cwd":"","terminationReason":"NO_TOOL_CALL",**event})
            self.assertFalse(any(p.exists() for p in self.files()))
        self.hook("antigravity","Stop",cwd="",terminationReason="NO_TOOL_CALL",fullyIdle=True)
        self.assertTrue(all(p.exists() for p in self.files()))
        self.hook("antigravity","Stop",cwd="",terminationReason="NO_TOOL_CALL",fullyIdle=True)
        self.assertEqual(len(json.loads(self.run_cli("status"))),1)
