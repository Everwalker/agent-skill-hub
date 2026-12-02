import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

SRC=Path(__file__).resolve().parents[1]

class ReplayFixture(BaseHTTPRequestHandler):
    mode="good"
    def log_message(self,*args):
        pass
    def do_POST(self):
        obj=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        q=json.loads(obj["messages"][1]["content"])
        assert set(q)=={"task","optional_skill"} and "tools" not in obj
        task=q["task"]; skill=q["optional_skill"]
        if task=="negative":
            ans={"used_skill":self.mode=="misfire" and bool(skill),"result":"16"}
        elif self.mode=="tie":
            ans={"used_skill":bool(skill),"result":"ordinary"}
        else:
            output={"positive":"sealed-amber","boundary":"hold-indigo","extension":"queued-cyan"}[task]
            ans={"used_skill":bool(skill),"result":output if output in skill else "ordinary"}
        out=json.dumps({"choices":[{"message":{"content":json.dumps(ans)}}]}).encode()
        self.send_response(200); self.send_header("Content-Length",str(len(out)))
        self.end_headers(); self.wfile.write(out)

class WorkflowTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base=Path(t.name).resolve()
        self.hub=self.base/"hub"; self.hub.mkdir()
        self.project=self.base/"project"; self.project.mkdir()
        for x in ("skillctl","hub_v3.py","skill_governance.py",".gitignore"):
            shutil.copy(SRC/x,self.hub)
        self.hub.joinpath("skills").mkdir()
        self.hub.joinpath("catalog").mkdir()
        for p in ("skills/.gitkeep","catalog/.gitkeep"):
            self.hub.joinpath(p).touch()
        self.example=json.loads((SRC/"examples/pilot-experience.json").read_text())
        self.name=self.example["skill"]
        self.git("init","-b","main"); self.identity()
        self.suite()
        server=ThreadingHTTPServer(("127.0.0.1",0),ReplayFixture)
        self.endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        ReplayFixture.mode="good"
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)

    def run_cmd(self,*argv,stdin=None,ok=True,cwd=None):
        p=subprocess.run(argv,cwd=cwd or self.hub,input=stdin,text=True,capture_output=True)
        self.assertEqual(p.returncode==0,ok,(argv,p.stderr,p.stdout))
        return p.stdout.strip() if ok else p.stderr.strip()

    def git(self,*args):
        return self.run_cmd("git",*args)

    def identity(self):
        self.git("config","user.name","Fixture"); self.git("config","user.email","fixture@localhost")

    def cli(self,*args,stdin=None,ok=True):
        return self.run_cmd(str(self.hub/"skillctl"),*map(str,args),stdin=stdin,ok=ok)

    def suite(self,extension=False):
        cases=[{"id":i,"kind":k,"task":i,"expected":{"used_skill":k!="negative","result":value}}
            for i,k,value in [("positive","positive","sealed-amber"),("boundary","boundary","hold-indigo"),
                              ("negative","negative","16")]]
        if extension:
            cases.append({"id":"extension","task":"extension","kind":"boundary",
                          "expected":{"used_skill":True,"result":"queued-cyan"}})
        p=self.hub/"evaluations"/"heldout"/(self.name+".json")
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(json.dumps(cases))
        self.git("add","."); self.git("commit","-m","fixture suite")

    def stop(self,agent,rec):
        outbox=self.project/".skillhub-outbox"
        outbox.mkdir(exist_ok=True)
        p=outbox/(rec["id"]+".json"); p.write_text(json.dumps(rec))
        if agent=="codex":
            event={"cwd":str(self.project),"hook_event_name":"Stop"}
        else:
            event={"cwd":"/not-the-project","workspacePaths":[str(self.project)],
                   "hookEventName":"Stop","terminationReason":"NO_TOOL_CALL","fullyIdle":True}
        self.assertEqual(self.cli("hook","--project",self.project,"--agent",agent,stdin=json.dumps(event)),"{}")
        return p

    def drain(self,*args,endpoint=None):
        return json.loads(self.cli("drain","--model","fixture","--endpoint",endpoint or self.endpoint,"--repeats","1",*args))

    def test_two_host_queue_across_fresh_clone_and_rollback(self):
        p=self.stop("codex",self.example)
        self.assertFalse(p.exists())
        self.assertEqual(self.drain("--project",self.project)[0]["detail"],"replay passed (dry run)")
        r=self.drain("--apply","--project",self.project)[0]
        self.assertEqual(r["status"],"released")
        installed=self.project/".agents"/"skills"/self.name/"SKILL.md"
        first=installed.read_bytes()
        self.assertIn(b"sealed-amber",first)
        self.stop("codex",self.example)
        self.assertEqual(self.drain("--apply"),[])
        clone=self.base/"clone"
        self.run_cmd("git","clone","--no-local",str(self.hub),str(clone))
        self.hub=clone; self.identity()
        self.assertFalse((clone/".skillhub-state").exists())
        self.assertFalse((clone/"experience").exists())
        self.suite(extension=True)
        note={**self.example,"id":"pilot-02","agent":"antigravity","steps":["A queued receipt in the extension case uses queued-cyan."]}
        self.stop("antigravity",note)
        upgrade=self.drain("--apply","--project",self.project)[0]
        self.assertEqual(upgrade["status"],"released")
        self.assertTrue(upgrade["detail"].endswith("1.0.1"))
        self.assertIn(b"queued-cyan",installed.read_bytes())
        self.assertIn(b"sealed-amber",installed.read_bytes())
        self.cli("sync",self.name,"--agent","project","--project",self.project,"--tag",r["detail"],"--apply","--replace")
        self.assertEqual(installed.read_bytes(),first)

    def test_replay_wrong_trigger_and_tied_task_score_never_promote(self):
        for n,mode in enumerate(("misfire","tie")):
            ReplayFixture.mode=mode
            p=self.base/f"note{n}.json"
            p.write_text(json.dumps({**self.example,"id":f"note-{n}","verification":f"Trial {n} verified."}))
            self.cli("learn",p)
            self.assertEqual(self.drain("--apply")[0]["status"],"held")
        self.assertEqual(self.git("tag","--list"),"")

    def test_endpoint_failure_retries_and_no_result_is_published(self):
        self.stop("codex",self.example)
        self.assertEqual(self.drain("--apply",endpoint="http://127.0.0.1:1/v1/chat/completions")[0]["status"],"waiting")
        self.assertEqual(self.git("tag","--list"),"")
        self.assertEqual(self.drain("--apply")[0]["status"],"released")

    def test_sensitive_note_and_nonlocal_provider_rejected(self):
        p=self.base/"unsafe.json"
        p.write_text(json.dumps({**self.example,"steps":["Access 192.0.2.100 before reporting."]}))
        self.assertIn("possible address",self.cli("enqueue",p,ok=False))
        self.assertIn("loopback",self.cli("drain","--endpoint","https://example.com/v1/chat/completions",
                                         "--model","fake",ok=False))
        self.assertEqual(json.loads(self.cli("queue-status")),[])
