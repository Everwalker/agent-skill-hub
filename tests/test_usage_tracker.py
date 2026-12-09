import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import usage_tracker as u

SRC=Path(__file__).resolve().parents[1]
MODULES=("skillctl","hub_v3.py","skill_governance.py","learner_state.py","ov_hub.py",
         "experience_triage.py","feedback_board.py","turn_review.py","auto_learn.py","usage_tracker.py")
AUDIT="learned-audit-coverage"
BATCH="learned-batch-scheduling"
STALE="learned-stale-review"
MANAGED={AUDIT,BATCH,STALE}
BODY="""---
name: SKILL
description: "Enumerate the whole population before reporting an audit."
metadata:
  version: "1.0.0"
---
# SKILL

## 适用条件

- The owner asks for a complete audit of a named population.

## 操作步骤

- Enumerate every item once and record each result.

## 验收

- The reported count equals the enumerated count.
"""

def codex_read(tool,skill,status="completed",error=None):
    item=dict(type="mcp_tool_call",tool=tool,status=status,
              arguments={"uri":"viking://~/skills/"+skill+"/SKILL.md","level":"full"})
    if error is not None:
        item["error"]=error
    return json.dumps({"type":"item.completed","item":item})

def hermes_pair(call_id,tool,args,failed=False):
    call=json.dumps({"type":"tool_use","tool_call_id":call_id,"name":tool,"input":args})
    result=json.dumps({"type":"tool_result","tool_call_id":call_id,"name":tool,
                       "is_error":failed,"output":"observed"})
    return call+"\n"+result

class ScanTests(unittest.TestCase):
    """Log shapes and read bounds, without any Git state."""
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        self.logs=self.base/"logs"; self.logs.mkdir()
    def write(self,host,name,text):
        folder=self.logs/host
        folder.mkdir(parents=True,exist_ok=True)
        (folder/name).write_text(text,encoding="utf-8")
    def test_codex_credits_reads_and_ignores_failed_calls(self):
        self.write("codex","rollout-2030-01-01T00-00-00-synthetic.jsonl","\n".join((
            codex_read("mcp.openviking.read",AUDIT),
            codex_read("mcp.openviking.read",BATCH,status="failed",error={"message":"denied"}),
            "this line is not json",
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","name":"exec",
                "input":"sed -n 1,40p /root/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":1,
                "command":"cat /root/.agents/skills/"+STALE+"/SKILL.md"}})))+"\n")
        found=u.scan_codex_logs(self.logs/"codex",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH})
        self.assertEqual({x["session_id"] for x in found},
                         {"rollout-2030-01-01T00-00-00-synthetic"})
        self.assertTrue(all(x["host"]=="codex" and x["observed_at"]>0 for x in found))
    def test_hermes_matches_results_and_whole_session_documents(self):
        self.write("hermes","session.jsonl","\n".join((
            hermes_pair("c1","skill_view",{"name":AUDIT}),
            hermes_pair("c2","skill_view",{"name":BATCH},failed=True),
            json.dumps({"type":"tool_use","tool_call_id":"c3","name":"viking_read",
                        "input":{"uri":"viking://~/skills/"+STALE+"/SKILL.md","level":"full"}}),
            json.dumps({"type":"tool_result","tool_call_id":"c3","name":"viking_read",
                        "is_error":False,"output":"text"}),
            json.dumps({"type":"tool_use","tool_call_id":"c4","name":"skill_view",
                        "input":{"name":AUDIT,"file_path":"references/extra.md"}})))+"\n")
        self.write("hermes","document.json",json.dumps({"events":[
            {"type":"tool_use","tool_call_id":"c5","name":"skill_view","input":{"name":BATCH}},
            {"type":"tool_result","tool_call_id":"c5","name":"skill_view","is_error":False}]}))
        found=u.scan_hermes_logs(self.logs/"hermes",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH,STALE})
        self.assertEqual({x["session_id"] for x in found},{"session","document"})
    def test_antigravity_reads_native_and_openviking_paths(self):
        self.write("antigravity","turns.jsonl","\n".join((
            json.dumps({"type":"tool_call","tool":"read_file",
                        "args":{"path":"/home/dev/.gemini/config/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"tool_call","tool_call_id":"r1","tool":"mcp.openviking.read",
                        "arguments":{"uri":"viking://~/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"r1","is_error":False,"text":"ok"}),
            json.dumps({"type":"tool_call","tool_call_id":"r2","tool":"mcp.openviking.read",
                        "arguments":{"uri":"viking://~/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"r2","is_error":True,"error":"denied"}),
            "{ not json"))+"\n")
        found=u.scan_antigravity_logs(self.logs/"antigravity",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH})
    def test_symlinked_directories_are_never_scanned(self):
        outside=self.base/"outside.jsonl"
        outside.write_text(codex_read("mcp.openviking.read",AUDIT)+"\n",encoding="utf-8")
        folder=self.logs/"codex"; folder.mkdir()
        (folder/"linked.jsonl").symlink_to(outside)
        (folder/"linked-dir").symlink_to(self.base,target_is_directory=True)
        self.assertEqual(list(u.log_files(folder,(".jsonl",))),[])
        self.assertEqual(u.scan_codex_logs(folder,MANAGED),[])
    def test_oversized_lines_are_skipped(self):
        folder=self.logs/"codex"; folder.mkdir()
        (folder/"long-line.jsonl").write_text(json.dumps({"type":"response_item","payload":
            {"type":"custom_tool_call","name":"exec","pad":"x"*4096,
             "input":"cat .agents/skills/"+AUDIT+"/SKILL.md"}})+"\n",encoding="utf-8")
        self.assertEqual([p.name for p in u.log_files(folder,(".jsonl",))],["long-line.jsonl"])
        self.assertEqual([x["skill"] for x in u.scan_codex_logs(folder,MANAGED)],[AUDIT])
        with patch.object(u,"MAX_LINE_BYTES",200):
            self.assertEqual(u.scan_codex_logs(folder,MANAGED),[])
    def test_missing_log_directory_is_not_an_error(self):
        self.assertEqual(u.scan_hermes_logs(self.logs/"absent",MANAGED),[])

class TelemetryTests(unittest.TestCase):
    """End to end against a real hub checkout, including the promotion commit."""
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        self.hub=self.base/"hub"; self.hub.mkdir()
        self.home=self.base/"home"; self.home.mkdir()
        self.logs=self.base/"logs"
        for name in MODULES:
            shutil.copy(SRC/name,self.hub)
        shutil.copy(SRC/".gitignore",self.hub)
        for folder in ("skills","catalog"):
            (self.hub/folder).mkdir()
        self.env={**os.environ,"HOME":str(self.home),"PATH":"/usr/bin:/bin"}
        self.git("init","-b","main")
        self.git("config","user.name","Fixture"); self.git("config","user.email","fixture@localhost")
        self.git("add","."); self.git("commit","-m","fixture hub")
    def call(self,*args,ok=True,env=None):
        p=subprocess.run(list(map(str,args)),cwd=self.hub,env=env or self.env,text=True,
                         capture_output=True)
        self.assertEqual(p.returncode==0,ok,(args,p.stdout,p.stderr))
        return (p.stdout if ok else p.stderr).strip()
    def git(self,*args,when=None):
        env=dict(self.env)
        if when is not None:
            env.update({"GIT_AUTHOR_DATE":when,"GIT_COMMITTER_DATE":when})
        return self.call("git",*args,env=env)
    def release(self,name,maturity="trial",when=None):
        skill=self.hub/"skills"/name/"SKILL.md"
        skill.parent.mkdir(parents=True,exist_ok=True)
        skill.write_text(BODY.replace("SKILL",name),encoding="utf-8")
        # The digest comes from hub code, so the later validate pass checks the same bytes.
        script=("import importlib.machinery as m,importlib.util as u;"
                "l=m.SourceFileLoader('fixture_hub',%(ctl)r);s=u.spec_from_loader('fixture_hub',l);"
                "k=u.module_from_spec(s);l.exec_module(k);"
                "files=k.collect_dir(k.ROOT/'skills'/%(name)r);"
                "meta={'name':%(name)r,'version':'1.0.0','scope':'private',"
                "'description':'Enumerate the whole population before reporting an audit.',"
                "'reviewer':'automatic-heldout-v1','evaluation':{'passed':True},"
                "'package_sha256':k.digest(files),'evidence':['evidence-01'],'maturity':%(maturity)r};"
                "(k.ROOT/'catalog'/(%(name)r+'.json')).write_text(k.dump(meta))")%{
                    "ctl":str(self.hub/"skillctl"),"name":name,"maturity":maturity}
        self.call(sys.executable,"-c",script)
        self.git("add","--","skills/"+name,"catalog/"+name+".json")
        self.git("commit","--no-gpg-sign","-m","Register "+name,when=when)
    def cli(self,*args,ok=True):
        return self.call(sys.executable,"usage_tracker.py","scan","--codex-dir",self.logs/"codex",
                        "--hermes-dir",self.logs/"hermes","--antigravity-dir",self.logs/"antigravity",
                        *args,ok=ok)
    def write_logs(self):
        (self.logs/"codex").mkdir(parents=True)
        (self.logs/"codex"/"rollout-2030-01-01T00-00-00-synthetic.jsonl").write_text("\n".join((
            codex_read("mcp.openviking.read",AUDIT),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /root/.agents/skills/"+BATCH+"/SKILL.md"}})))+"\n",encoding="utf-8")
        (self.logs/"hermes").mkdir(parents=True)
        (self.logs/"hermes"/"session.jsonl").write_text(
            hermes_pair("c1","skill_view",{"name":AUDIT})+"\n",encoding="utf-8")
        (self.logs/"antigravity").mkdir(parents=True)
        (self.logs/"antigravity"/"turns.jsonl").write_text("\n".join((
            json.dumps({"type":"tool_call","tool":"read_file","args":{"path":"/home/dev/.gemini/"
                "config/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"tool_call","tool_call_id":"r1","tool":"mcp.openviking.read",
                        "arguments":{"uri":"viking://~/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"r1","is_error":False})))+"\n",
            encoding="utf-8")
    def test_observed_loads_promote_once_and_registry_still_validates(self):
        self.release(AUDIT); self.release(BATCH)
        self.write_logs()
        first=json.loads(self.cli())
        self.assertEqual((first["observations"],first["new_events"]),(5,5))
        totals={x["skill"]:x for x in first["usage"]}
        self.assertEqual((totals[AUDIT]["total_loads"],totals[AUDIT]["codex_loads"],
                          totals[AUDIT]["hermes_loads"],totals[AUDIT]["antigravity_loads"]),(3,1,1,1))
        self.assertEqual((totals[BATCH]["total_loads"],totals[BATCH]["codex_loads"],
                          totals[BATCH]["hermes_loads"],totals[BATCH]["antigravity_loads"]),(2,1,0,1))
        self.assertEqual([x["skill"] for x in first["lifecycle"]["promote_candidates"]],[AUDIT,BATCH])
        head=self.git("rev-parse","HEAD")
        preview=json.loads(self.cli("--promote"))
        self.assertEqual([x["status"] for x in preview["promotions"]],["promote preview"]*2)
        self.assertEqual(self.git("rev-parse","HEAD"),head)
        self.assertEqual(self.git("status","--porcelain"),"")
        applied=json.loads(self.cli("--promote","--apply"))
        self.assertEqual([x["status"] for x in applied["promotions"]],["promoted to verified"]*2)
        for name,loads in ((AUDIT,3),(BATCH,2)):
            meta=json.loads((self.hub/"catalog"/(name+".json")).read_text())
            self.assertEqual((meta["maturity"],meta["promoted_by"],meta["usage_loads"]),
                             ("verified","usage-tracker-v1",loads))
            self.assertEqual((self.hub/"skills"/name/"SKILL.md").read_text(),BODY.replace("SKILL",name))
        self.assertEqual(self.git("status","--porcelain"),"")
        touched=set()
        for commit in self.git("log","--format=%H","--grep=Promote").splitlines():
            files=self.git("diff-tree","--no-commit-id","--name-only","-r",commit).splitlines()
            self.assertEqual(len(files),1)
            touched.update(files)
        self.assertEqual(touched,{f"catalog/{name}.json" for name in (AUDIT,BATCH)})
        self.assertIn("registry validated",self.call(sys.executable,self.hub/"skillctl","validate"))
        again=json.loads(self.cli("--promote","--apply"))
        self.assertEqual(again["new_events"],0)
        # A verified skill is no longer a promotion candidate, so nothing is committed twice.
        self.assertEqual((again["promotions"],again["lifecycle"]["promote_candidates"]),([],[]))
        self.assertEqual({x["total_loads"] for x in again["usage"]},{2,3})
        self.assertEqual(len(self.git("log","--format=%H","--grep=Promote").splitlines()),2)
    def test_promotion_requires_a_clean_main_checkout(self):
        self.release(AUDIT); self.write_logs()
        self.cli()
        (self.hub/"draft-note.md").write_text("uncommitted\n")
        self.assertIn("clean main checkout",self.cli("--promote","--apply",ok=False))
        self.assertEqual(json.loads((self.hub/"catalog"/(AUDIT+".json")).read_text())["maturity"],"trial")
        (self.hub/"draft-note.md").unlink()
    def test_stale_skills_are_reported_and_never_deleted(self):
        self.release(STALE,"trial",when="2020-01-01T00:00:00+00:00")
        self.release(AUDIT)
        report=json.loads(self.cli("--stale-days","30"))
        stale=report["lifecycle"]["stale_candidates"]
        self.assertEqual([x["skill"] for x in stale],[STALE])
        self.assertIn("ov-retire",stale[0]["reason"])
        self.assertEqual(report["lifecycle"]["promote_candidates"],[])
        self.assertEqual(report["new_events"],0)
        self.assertEqual(report["scanned"]["codex"],"not readable")
        for name in (STALE,AUDIT):
            self.assertTrue((self.hub/"catalog"/(name+".json")).is_file())
            self.assertTrue((self.hub/"skills"/name/"SKILL.md").is_file())
        self.assertEqual(self.git("status","--porcelain"),"")
    def test_report_prints_stored_totals_without_scanning(self):
        self.release(AUDIT); self.write_logs()
        self.cli()
        report=json.loads(self.call(sys.executable,"usage_tracker.py","report","--min-loads","4"))
        self.assertEqual([x["skill"] for x in report["usage"]],[AUDIT])
        self.assertEqual(report["usage"][0]["total_loads"],3)
        self.assertEqual(report["promote_candidates"],[])

if __name__=="__main__":
    unittest.main()
