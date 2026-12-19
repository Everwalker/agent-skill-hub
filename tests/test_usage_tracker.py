import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import hashlib
import importlib.machinery
import importlib.util

import usage_tracker as u

SRC=Path(__file__).resolve().parents[1]
MODULES=("skillctl","hub_v3.py","skill_governance.py","learner_state.py","ov_hub.py",
         "experience_triage.py","feedback_board.py","turn_review.py","auto_learn.py","usage_tracker.py",
         "hermes_bridge.py")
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

def codex_exec(command,exit_code=0):
    return json.dumps({"type":"response_item","payload":{"type":"command_execution",
                        "exit_code":exit_code,"command":command}})

class IncrementalTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.h=SimpleNamespace(ROOT=self.root,read_json=lambda p:json.loads(p.read_text()))
        env=patch.dict(os.environ,{"HOME":str(self.root)},clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.meta=self.root/"catalog"/(AUDIT+".json")
        self.meta.parent.mkdir()
        self.release("1.0.0")
        self.log=self.root/".codex/sessions/rollout.jsonl"
        self.log.parent.mkdir(parents=True)
        self.read=codex_read("mcp.openviking.read",AUDIT)+"\n"

    def release(self,version):
        self.meta.write_text(json.dumps(dict(name=AUDIT,scope="private",version=version)))

    def scan(self,limit=32):
        return u.scan_incremental(self.h,since=1000,limit=limit)

    def test_watermark_append_repeat_truncate_rotate(self):
        self.log.write_text(self.read)
        os.utime(self.log,(500,500))
        self.assertEqual(self.scan()["files_scanned"],0)
        with self.log.open("a") as f:
            f.write(self.read[:-1])
        self.assertEqual(self.scan()["new_events"],0)
        with self.log.open("a") as f:
            f.write("\n")
        self.assertEqual(self.scan()["new_events"],1)
        with patch.object(u,"_read_delta",side_effect=AssertionError):
            self.assertEqual(self.scan()["files_scanned"],0)
        self.log.write_text("")
        self.assertEqual(self.scan()["new_events"],0)
        self.log.write_text(self.read)
        self.assertEqual(self.scan()["new_events"],1)
        self.log.rename(self.log.with_name("old.jsonl"))
        self.log.write_text(self.read)
        result=self.scan()
        self.assertEqual((result["files_scanned"],result["new_events"]),(1,1))
        self.assertEqual(result["usage"][0]["total_loads"],3)

    def test_mac_skips_unscoped_hermes_logs(self):
        path=self.root/".hermes/sessions/session.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(hermes_pair("call","skill_view",{"name":AUDIT},False)+"\n")
        with patch.dict(os.environ,SKILLHUB_HANDSFREE="1"):
            result=self.scan()
            self.assertEqual(result["scanned"]["hermes"],"scoped SQLite only")
            self.assertEqual(result["files_scanned_by_host"]["hermes"],0)
            self.assertEqual(result["new_events"],0)

    def test_split_call_failure_and_version_change(self):
        path=self.root/".hermes/sessions/session.jsonl"
        path.parent.mkdir(parents=True)
        for ident in ("failed","changed","ok"):
            call,result=hermes_pair(ident,"skill_view",{"name":AUDIT},ident=="failed").splitlines()
            with path.open("a") as f:
                f.write(call+"\n")
            self.assertEqual(self.scan()["new_events"],0)
            if ident=="changed":
                self.release("1.0.1")
            with path.open("a") as f:
                f.write(result+"\n")
            self.assertEqual(self.scan()["new_events"],int(ident=="ok"))

    def test_mixed_timestamps_and_file_budget(self):
        old=dict(json.loads(self.read),timestamp=500)
        self.log.write_text(json.dumps(old)+"\n")
        path=self.root/".gemini/antigravity/brain/a/turns.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(tool="read_file",status="completed",
                        path="~/.gemini/config/skills/"+AUDIT+"/SKILL.md"))+"\n")
        with patch.object(u,"apply_promotions",side_effect=AssertionError):
            first=self.scan(1)
            second=self.scan(1)
        self.assertEqual(first["files_scanned"]+second["files_scanned"],2)
        self.assertEqual(second["usage"][0]["antigravity_loads"],1)
        self.assertEqual(second["usage"][0]["total_loads"],1)

    def test_antigravity_daemon_walk_skips_working_copy_subtrees(self):
        # Only the native logs chain feeds the incremental scan; a working-copy log with the
        # same read never reaches a scanner, gets no cursor row, and records no event.
        ag=self.root/".gemini/antigravity/brain/conv9"
        native=ag/".system_generated/logs/transcript.jsonl"
        native.parent.mkdir(parents=True)
        scratch=ag/"scratch/run/transcript.jsonl"
        scratch.parent.mkdir(parents=True)
        line=json.dumps(dict(tool="read_file",status="completed",
                             path="~/.gemini/config/skills/"+AUDIT+"/SKILL.md"))+"\n"
        native.write_text(line,encoding="utf-8")
        scratch.write_text(line,encoding="utf-8")
        first=self.scan()
        self.assertEqual((first["files_scanned"],first["new_events"]),(1,1))
        self.assertEqual(first["files_scanned_by_host"],{"codex":0,"hermes":0,"antigravity":1})
        self.assertEqual(first["usage"][0]["total_loads"],1)
        self.assertEqual(self.scan()["files_scanned"],0)
        cursors=sqlite3.connect(self.root/".skillhub-state/queue.sqlite3")
        self.addCleanup(cursors.close)
        with cursors:
            origins=[row[0] for row in cursors.execute("SELECT origin FROM usage_cursors")]
        self.assertEqual([o.split(":",1)[0] for o in origins],["antigravity"])

    def test_hermes_document_append_preserves_release(self):
        path=self.root/".hermes/sessions/session.json"
        path.parent.mkdir(parents=True)
        rows=[json.loads(x) for x in hermes_pair("a","skill_view",{"name":AUDIT}).splitlines()]
        path.write_text(json.dumps({"messages":rows[:1]}))
        self.assertEqual(self.scan()["new_events"],0)
        self.release("1.0.1")
        path.write_text(json.dumps({"messages":rows}))
        self.assertEqual(self.scan()["new_events"],0)
        rows.extend(json.loads(x) for x in hermes_pair("b","skill_view",{"name":AUDIT}).splitlines())
        path.write_text(json.dumps({"messages":rows}))
        self.assertEqual(self.scan()["new_events"],1)

    def test_no_registration_no_walk(self):
        self.meta.unlink()
        with patch.object(u,"log_files",side_effect=AssertionError):
            self.assertEqual(self.scan()["files_scanned"],0)
            self.assertEqual(u.scan_all(self.h)["new_events"],0)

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
                "input":"sed -n 1,40p /root/.agents/skills/"+BATCH+"/SKILL.md","call_id":"c7"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"c7","output":"---\nname: fixture\n"}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"c6",
                "name":"exec","input":"cat /root/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"c6","is_error":True,"output":"error: no such file"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"c8",
                "name":"exec","input":"sed -n 1,40p /root/.agents/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":1,
                "command":"cat /root/.agents/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /root/.agents/skills/"+BATCH+"/SKILL.md"}})))+"\n")
        found=u.scan_codex_logs(self.logs/"codex",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH})
        self.assertEqual({x["session_id"] for x in found},
                         {hashlib.sha256("rollout-2030-01-01T00-00-00-synthetic.jsonl".encode())
                          .hexdigest()[:24]})
        self.assertTrue(all(x["host"]=="codex" and x["observed_at"]>0 for x in found))
    def test_hermes_matches_results_and_whole_session_documents(self):
        self.write("hermes","session.jsonl","\n".join((
            hermes_pair("c1","skill_view",{"name":AUDIT}),
            hermes_pair("c2","skill_view",{"name":BATCH},failed=True),
            json.dumps({"type":"tool_use","tool_call_id":"c3","name":"viking_read",
                        "input":{"uri":"viking://~/skills/"+STALE+"/SKILL.md","level":"full"}}),
            json.dumps({"type":"tool_result","tool_call_id":"c3","name":"viking_read",
                        "is_error":True,"error":"denied"}),
            json.dumps({"type":"tool_use","tool_call_id":"c6","name":"skill_view",
                        "input":{"name":STALE}}),
            json.dumps({"type":"tool_use","tool_call_id":"c7","name":"file_read",
                        "input":{"path":"/Users/dev/.hermes/skills/learned-group/"
                            +STALE+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"c7","name":"file_read",
                        "is_error":False,"output":"---\n"}),
            json.dumps({"type":"tool_use","tool_call_id":"c4","name":"skill_view",
                        "input":{"name":AUDIT,"file_path":"references/extra.md"}})))+"\n")
        self.write("hermes","document.json",json.dumps({"events":[
            {"type":"tool_use","tool_call_id":"c5","name":"skill_view","input":{"name":BATCH}},
            {"type":"tool_result","tool_call_id":"c5","name":"skill_view","is_error":False}]}))
        found=u.scan_hermes_logs(self.logs/"hermes",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH,STALE})
        self.assertEqual({x["session_id"] for x in found},
                         {hashlib.sha256("session.jsonl".encode()).hexdigest()[:24],
                          hashlib.sha256("document.json".encode()).hexdigest()[:24]})
    def test_antigravity_reads_native_and_openviking_paths(self):
        self.write("antigravity","turns.jsonl","\n".join((
            json.dumps({"type":"tool_call","status":"completed","tool":"read_file",
                        "args":{"path":"/home/dev/.gemini/config/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"tool_call","status":"completed","tool":"read_file",
                        "args":{"path":"/tmp/other/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"tool_call","tool":"read_file",
                        "args":{"path":"/home/dev/.gemini/config/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"tool_call","tool_call_id":"r1","tool":"mcp.openviking.read",
                        "arguments":{"uri":"viking://~/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"r1","is_error":False,"text":"ok"}),
            json.dumps({"type":"tool_call","tool_call_id":"r2","tool":"mcp.openviking.read",
                        "arguments":{"uri":"viking://~/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"r2","is_error":True,"error":"denied"}),
            "{ not json"))+"\n")
        found=u.scan_antigravity_logs(self.logs/"antigravity",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH})
    def ag_event(self,skill):
        return json.dumps({"type":"tool_call","status":"completed","tool":"read_file",
                           "args":{"path":"/home/dev/.gemini/config/skills/"+skill+"/SKILL.md"}})
    def write_ag(self,name,text):
        path=self.logs/"antigravity"/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(text+"\n",encoding="utf-8")
    def test_antigravity_scan_is_limited_to_native_log_locations(self):
        # Confirmed log locations are the <conversation>/.system_generated/logs subtree (its
        # rotation subdirectories included) and the shallow pre-native levels. Scratch,
        # upload and working-copy subtrees, and linked conversation directories, are never
        # walked, while a root shaped like one conversation keeps its own logs chain.
        self.write_ag("conv1/.system_generated/logs/transcript.jsonl",self.ag_event(AUDIT))
        self.write_ag("conv1/.system_generated/logs/chunks/transcript/00000001.jsonl",
                      self.ag_event(BATCH))
        self.write_ag("conv2/turns.jsonl",self.ag_event(AUDIT))
        self.write_ag("conv1/scratch/work/windows/transcript.jsonl",self.ag_event(STALE))
        self.write_ag("conv1/.user_uploaded/imported.jsonl",self.ag_event(STALE))
        outside=self.base/"ag-outside/conv3/.system_generated/logs"
        outside.mkdir(parents=True)
        (outside/"transcript.jsonl").write_text(self.ag_event(STALE)+"\n",encoding="utf-8")
        (self.logs/"antigravity"/"conv-link").symlink_to(self.base/"ag-outside/conv3")
        found=u.scan_antigravity_logs(self.logs/"antigravity",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH})
        self.assertEqual(len({x["session_id"] for x in found}),3)
        names={p.relative_to(self.logs/"antigravity"/"conv1").as_posix()
               for p in u.antigravity_log_files(self.logs/"antigravity"/"conv1")}
        self.assertEqual(names,{".system_generated/logs/transcript.jsonl",
                                ".system_generated/logs/chunks/transcript/00000001.jsonl"})
        self.assertEqual([p.name for p in u.antigravity_log_files(self.logs/"absent")],[])
    def test_symlinked_directories_are_never_scanned(self):
        outside=self.base/"outside.jsonl"
        outside.write_text(codex_read("mcp.openviking.read",AUDIT)+"\n",encoding="utf-8")
        folder=self.logs/"codex"; folder.mkdir()
        (folder/"linked.jsonl").symlink_to(outside)
        (folder/"linked-dir").symlink_to(self.base,target_is_directory=True)
        self.assertEqual(list(u.log_files(folder,(".jsonl",))),[])
        self.assertEqual(u.scan_codex_logs(folder,MANAGED),[])
    def test_identically_named_logs_in_different_folders_are_distinct_sessions(self):
        for folder in ("roll-1","roll-2"):
            (self.logs/"codex"/folder).mkdir(parents=True,exist_ok=True)
            self.write("codex",folder+"/rollout-dup.jsonl",codex_read("mcp.openviking.read",AUDIT))
        self.write("codex","rollout-dup.jsonl",codex_read("mcp.openviking.read",BATCH))
        found=u.scan_codex_logs(self.logs/"codex",MANAGED)
        self.assertEqual(len(found),3)
        self.assertEqual(len({x["session_id"] for x in found}),3)
    def test_oversized_lines_are_skipped(self):
        folder=self.logs/"codex"; folder.mkdir()
        (folder/"long-line.jsonl").write_text("\n".join((
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call",
                "call_id":"c9","name":"exec","pad":"x"*4096,
                "input":"cat /root/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"c9","output":"---\nname: fixture\n"}})))
            +"\n",encoding="utf-8")
        self.assertEqual([p.name for p in u.log_files(folder,(".jsonl",))],["long-line.jsonl"])
        self.assertEqual([x["skill"] for x in u.scan_codex_logs(folder,MANAGED)],[AUDIT])
        with patch.object(u,"MAX_LINE_BYTES",200):
            self.assertEqual(u.scan_codex_logs(folder,MANAGED),[])
    def test_scratch_copies_printed_paths_and_failed_bodies_are_not_credited(self):
        self.write("codex","rollout-2030-01-02T00-00-00-synthetic.jsonl","\n".join((
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /tmp/copy/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"echo /root/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"ls -l /root/.agents/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"d1",
                "name":"exec","input":"cat /root/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"d1","output":{"ok":False,"error":"permission denied"}}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"d2",
                "name":"exec","input":"sed -n 1,40p /root/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"d2","output":json.dumps({"success":False,"exit_code":0})}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"d3",
                "name":"read_file","arguments":{"path":"/root/.agents/skills/"+STALE+"/SKILL.md"}}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"d3","output":"Exit code: 1"}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"d4",
                "name":"exec_command","arguments":{"command":"/root/.agents/skills/"+AUDIT+"/SKILL.md"}}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"d4","output":"---\nname: fixture\n"}})))+"\n")
        self.assertEqual(u.scan_codex_logs(self.logs/"codex",MANAGED),[])
    def test_file_reading_loads_with_successful_bodies_are_credited(self):
        self.write("codex","rollout-2030-01-03T00-00-00-synthetic.jsonl","\n".join((
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"e1",
                "name":"exec_command","input":"head -40 /root/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"e1","output":json.dumps({"ok":True,"exit_code":0,"stdout":"---"})}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"e2",
                "name":"read_file","arguments":{"file_path":"/root/.agents/skills/"+BATCH+"/SKILL.md"}}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"e2","output":{"ok":True,"status":"ok","content":"---"}}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"rg -n verification /home/dev/.agents/skills/"+STALE+"/SKILL.md"}})))+"\n")
        found=u.scan_codex_logs(self.logs/"codex",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH,STALE})
    def test_nested_failures_and_exit_wording_cancel_the_load(self):
        # The failure may sit at any nesting depth of the body, as a field or as wording.
        self.write("codex","rollout-2030-01-04T00-00-00-synthetic.jsonl","\n".join((
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"n1",
                "name":"exec","arguments":{"cmd":"cat /root/.agents/skills/"+AUDIT+"/SKILL.md"}}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"n1","output":{"result":{"ok":False},"stdout":""}}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"n2",
                "name":"exec","input":"head -20 /root/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"n2","output":"Process exited with code 2"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"n3",
                "name":"exec","input":"tail -5 /root/.agents/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"n3","output":json.dumps({"result":{"returncode":2}})}})))+"\n")
        self.assertEqual(u.scan_codex_logs(self.logs/"codex",MANAGED),[])
    def test_printed_paths_and_noncanonical_paths_are_not_credited(self):
        # echo only prints the path, and every near-miss path (missing user segment, .bak
        # suffix, ../ traversal, /tmp scratch copy) is refused by the exact canonical match.
        self.write("codex","rollout-2030-01-05T00-00-00-synthetic.jsonl","\n".join((
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"echo 'cat /root/.agents/skills/"+AUDIT+"/SKILL.md'"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /Users/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /Users/alice/.agents/skills/"+BATCH+"/SKILL.md.bak"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /Users/alice/.hermes/skills/../"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /tmp/fake/Users/alice/.agents/skills/"+STALE+"/SKILL.md"}})))+"\n")
        self.assertEqual(u.scan_codex_logs(self.logs/"codex",MANAGED),[])
    def test_traversal_and_scratch_copies_are_not_credited_in_hermes_logs(self):
        base="/Users/alice/.hermes/skills/"
        self.write("hermes","paths.jsonl","\n".join((
            hermes_pair("t1","file_read",{"path":base+"../"+STALE+"/SKILL.md"}),
            json.dumps({"type":"tool_use","tool_call_id":"t2","name":"file_read",
                        "input":{"path":"/tmp/fake"+base+STALE+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"t2","name":"file_read",
                        "is_error":False,"output":"---"}),
            hermes_pair("t3","file_read",{"path":base+"learned-group/"+STALE+"/SKILL.md.bak"}),
            json.dumps({"type":"tool_use","tool_call_id":"t4","name":"file_read",
                        "input":{"path":"/Users/.hermes/skills/"+STALE+"/SKILL.md"}}),
            json.dumps({"type":"tool_result","tool_call_id":"t4","name":"file_read",
                        "is_error":False,"output":"---"})))+"\n")
        self.assertEqual(u.scan_hermes_logs(self.logs/"hermes",MANAGED),[])
    def test_canonical_shell_cat_and_read_file_still_credit_loads(self):
        self.write("codex","rollout-2030-01-06T00-00-00-synthetic.jsonl","\n".join((
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"g1",
                "name":"read_file",
                "arguments":{"path":"/Users/alice/.agents/skills/"+BATCH+"/SKILL.md"}}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"g1","output":"---\nname: fixture\n"}})))+"\n")
        found=u.scan_codex_logs(self.logs/"codex",MANAGED)
        self.assertEqual({x["skill"] for x in found},{AUDIT,BATCH})
    def test_masked_shell_commands_are_never_credited(self):
        # Each command exits 0 in a real shell while the read binary never ran or never
        # succeeded, so a short-circuit, a trailing true, a background &, a ! or a # comment
        # can never turn into a load.
        path="/Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"
        self.write("codex","rollout-2030-01-08T00-00-00-synthetic.jsonl","\n".join((
            codex_exec("true || cat "+path),
            codex_exec("false && cat "+path+" || true"),
            codex_exec("false && cat "+path+"; true"),
            codex_exec("! cat "+path),
            codex_exec("cat /dev/null # "+path),
            codex_exec("cat /dev/null # don't read "+path),
            codex_exec("cat "+path+" | true"),
            codex_exec("cat "+path+" | :"),
            codex_exec("cat "+path+" & true")))+"\n")
        self.assertEqual(u.scan_codex_logs(self.logs/"codex",MANAGED),[])
    def test_and_chains_and_filtered_pipelines_still_credit_loads(self):
        self.write("codex","rollout-2030-01-09T00-00-00-synthetic.jsonl","\n".join((
            codex_exec("cat /Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"),
            codex_exec("cd /work && cat /Users/alice/.agents/skills/"+BATCH+"/SKILL.md"),
            codex_exec("cat /Users/alice/.agents/skills/"+STALE+"/SKILL.md | head -40")))+"\n")
        self.assertEqual({x["skill"] for x in u.scan_codex_logs(self.logs/"codex",MANAGED)},
                         {AUDIT,BATCH,STALE})
    def test_missing_log_directory_is_not_an_error(self):
        self.assertEqual(u.scan_hermes_logs(self.logs/"absent",MANAGED),[])

class ShellParseTests(unittest.TestCase):
    """The shell parser on its own, with no log and no hub."""
    BACKTICK="\x60"
    PATH="/Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"
    def hits(self,command):
        return u.shell_read_hits(command,MANAGED,u.AGENTS_SKILL,u.VIKING_SKILL)
    def test_masked_or_never_run_reads_yield_no_hits(self):
        # A real shell exits every one of these 0 while cat either never ran or never opened
        # the file, so none of them may credit a load.
        for command in ("true || cat "+self.PATH,
                        "false && cat "+self.PATH+" || true",
                        "false && cat "+self.PATH+"; true",
                        "! cat "+self.PATH,
                        "cat /dev/null # "+self.PATH,
                        "cat /dev/null # don't read "+self.PATH,
                        "cat "+self.PATH+" | true",
                        "cat "+self.PATH+" | :",
                        "cat "+self.PATH+" | wc -l | sh",
                        "cat "+self.PATH+" | sh",
                        "cat "+self.PATH+" & true",
                        "( cat "+self.PATH+" )",
                        "echo $(cat "+self.PATH+")",
                        "echo "+self.BACKTICK+"cat "+self.PATH+self.BACKTICK):
            self.assertEqual(self.hits(command),set(),command)
    def test_open_quotes_and_newline_lists_are_refused(self):
        for command in ("cat '"+self.PATH,
                        "printf '%s' \""+self.PATH,
                        "cat "+self.PATH+"\ntrue"):
            self.assertEqual(u._shell_segments(command),None,command)
            self.assertEqual(self.hits(command),set(),command)
    def test_genuine_reads_and_filtered_pipelines_still_yield_hits(self):
        for command in ("cat "+self.PATH,
                        "cd /work && cat "+self.PATH,
                        "cat "+self.PATH+" | head -40",
                        "cat "+self.PATH+" | grep -c audit | wc -l",
                        "sed -n 1,40p "+self.PATH,
                        "grep -c audit "+self.PATH+" | head -5",
                        "command cat "+self.PATH):
            self.assertEqual(self.hits(command),{AUDIT},command)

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
    def release(self,name,maturity="trial",when=None,reviewer="automatic-heldout-v1"):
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
                "'reviewer':%(reviewer)r,'evaluation':{'passed':True},"
                "'package_sha256':k.digest(files),'evidence':['evidence-01'],'maturity':%(maturity)r};"
                "(k.ROOT/'catalog'/(%(name)r+'.json')).write_text(k.dump(meta))")%{
                    "ctl":str(self.hub/"skillctl"),"name":name,"maturity":maturity,
                    "reviewer":reviewer}
        self.call(sys.executable,"-c",script)
        self.git("add","--","skills/"+name,"catalog/"+name+".json")
        self.git("commit","--no-gpg-sign","-m","Register "+name,when=when)
        # A real hub always tags its release; promotion promotes from that tag.
        self.git("tag","skill-"+name+"-1.0.0")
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
            json.dumps({"type":"tool_call","status":"completed","tool":"read_file",
                "args":{"path":"/home/dev/.gemini/"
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
        self.assertEqual([x["version"] for x in preview["promotions"]],["1.0.1","1.0.1"])
        self.assertEqual(self.git("rev-parse","HEAD"),head)
        self.assertEqual(self.git("status","--porcelain"),"")
        applied=json.loads(self.cli("--promote","--apply"))
        self.assertEqual([x["status"] for x in applied["promotions"]],["promoted to verified"]*2)
        self.assertEqual([x["version"] for x in applied["promotions"]],["1.0.1","1.0.1"])
        for name,loads in ((AUDIT,3),(BATCH,2)):
            meta=json.loads((self.hub/"catalog"/(name+".json")).read_text())
            self.assertEqual((meta["maturity"],meta["promoted_by"],meta["usage_loads"]),
                             ("verified","usage-tracker-v1",loads))
            self.assertEqual(meta["version"],"1.0.1")
            # Promotion rewrites SKILL.md with the canonical four-line header at the new version.
            promoted=(self.hub/"skills"/name/"SKILL.md").read_text()
            self.assertIn("  version: \"1.0.1\"",promoted)
            self.assertNotIn("maturity",promoted)
            self.assertIn("## 适用条件",promoted)
            tags=self.git("tag","--list").split()
            self.assertIn("skill-"+name+"-1.0.0",tags)
            self.assertIn("skill-"+name+"-1.0.1",tags)
        self.assertEqual(self.git("status","--porcelain"),"")
        for name in (AUDIT,BATCH):
            commits=self.git("log","--format=%H","--grep",f"Promote {name} to verified").splitlines()
            self.assertEqual(len(commits),1)
            files=self.git("diff-tree","--no-commit-id","--name-only","-r",commits[0]).splitlines()
            self.assertEqual(set(files),{f"catalog/{name}.json",f"skills/{name}/SKILL.md"})
        self.assertIn("registry validated",self.call(sys.executable,self.hub/"skillctl","validate"))
        again=json.loads(self.cli("--promote","--apply"))
        self.assertEqual(again["new_events"],0)
        # A verified skill is no longer a promotion candidate, so nothing is committed twice.
        self.assertEqual((again["promotions"],again["lifecycle"]["promote_candidates"]),([],[]))
        self.assertEqual({x["total_loads"] for x in again["usage"]},{2,3})
        self.assertEqual(len(self.git("log","--format=%H","--grep=Promote").splitlines()),2)
    def test_antigravity_working_copy_logs_are_outside_the_cli_scan(self):
        # The daemon-shaped brain layout is only trusted inside the native logs chain;
        # a working-copy transcript under <conversation>/scratch is never observed.
        self.release(AUDIT); self.release(BATCH)
        ag=self.logs/"antigravity"
        def ag_read(skill):
            return json.dumps({"type":"tool_call","status":"completed","tool":"read_file",
                               "args":{"path":"/home/dev/.gemini/config/skills/"+skill+"/SKILL.md"}})
        native=ag/"conv-a/.system_generated/logs/transcript.jsonl"
        native.parent.mkdir(parents=True)
        native.write_text(ag_read(AUDIT)+"\n",encoding="utf-8")
        draft=ag/"conv-a/scratch/copy/transcript.jsonl"
        draft.parent.mkdir(parents=True)
        draft.write_text(ag_read(BATCH)+"\n",encoding="utf-8")
        first=json.loads(self.cli())
        self.assertEqual((first["observations"],first["new_events"]),(1,1))
        self.assertEqual(first["observations_by_host"],{"codex":0,"hermes":0,"antigravity":1})
        totals={x["skill"]:x for x in first["usage"]}
        self.assertEqual(set(totals),{AUDIT})
        self.assertEqual(totals[AUDIT]["antigravity_loads"],1)
    def test_hermes_bridge_auto_draft_promotes_by_usage_with_a_fresh_tag(self):
        # The bridge releases honest auto-drafts; usage promotion turns one into a canonical
        # verified patch release that validate and tagged governance accept cleanly.
        loader=importlib.machinery.SourceFileLoader("fixture_registry",str(SRC/"skillctl"))
        spec=importlib.util.spec_from_loader(loader.name,loader)
        reg=importlib.util.module_from_spec(spec)
        loader.exec_module(reg)
        import hermes_bridge as bridge
        hermes=self.base/"hermes-src"
        (hermes/"skills"/"inspect-flow").mkdir(parents=True)
        (hermes/"skills"/"inspect-flow"/"SKILL.md").write_text(
            "---\nname: inspect-flow\ndescription: Compare the sample against its baseline.\n---\n"
            "\n# inspect-flow\n\nCompare the sample against its baseline.\n",encoding="utf-8")
        class Publisher:
            def __init__(self): self.files={}
            identity="fixture"
            user="fixture-user"
            def read(self,uri): return self.files.get(uri)
            def info(self,root,name):
                prefix=f"{root}/{name}/"
                found=[{"name":k[len(prefix):]} for k in sorted(self.files) if k.startswith(prefix)]
                if found: return {"root_uri":root+"/"+name,"files":found}
            def install(self,root,name,raw,replace):
                files=raw if isinstance(raw,dict) else {"SKILL.md":raw}
                for rel,text in files.items(): self.files[f"{root}/{name}/{rel}"]=text
        with patch.object(reg,"ROOT",self.hub),patch.object(Path,"home",return_value=self.home):
            actions=bridge.ingest_cycle(reg,hermes,publisher=Publisher(),apply=True)
        self.assertEqual([a["status"] for a in actions],["released"])
        draft=json.loads((self.hub/"catalog"/"inspect-flow.json").read_text())
        self.assertEqual((draft["maturity"],draft["version"]),("auto-draft","1.0.0"))
        self.assertEqual(draft["evaluation"],{"type":"hermes-native-ingest-v1","passed":True,
                                              "evidence_kind":"static-sanitized-ingest"})
        self.assertIn("  maturity: \"auto-draft\"",
                      (self.hub/"skills"/"inspect-flow"/"SKILL.md").read_text())
        (self.logs/"hermes").mkdir(parents=True)
        (self.logs/"hermes"/"session.jsonl").write_text(
            hermes_pair("c1","skill_view",{"name":"inspect-flow"})+"\n",encoding="utf-8")
        (self.logs/"codex").mkdir(parents=True)
        (self.logs/"codex"/"rollout.jsonl").write_text(json.dumps({"type":"response_item","payload":
            {"type":"command_execution","exit_code":0,
             "command":"cat /root/.agents/skills/inspect-flow/SKILL.md"}})+"\n",encoding="utf-8")
        applied=json.loads(self.cli("--promote","--apply"))
        self.assertEqual([(x["status"],x["version"]) for x in applied["promotions"]],
                         [("promoted to verified","1.0.1")])
        promoted=json.loads((self.hub/"catalog"/"inspect-flow.json").read_text())
        self.assertEqual((promoted["maturity"],promoted["version"]),("verified","1.0.1"))
        skill=(self.hub/"skills"/"inspect-flow"/"SKILL.md").read_text()
        self.assertNotIn("maturity",skill)
        self.assertIn("  version: \"1.0.1\"",skill)
        with patch.object(reg,"ROOT",self.hub):
            manifest,_,_=reg.snapshot("skill-inspect-flow-1.0.1","inspect-flow")
        self.assertEqual(manifest,promoted)
        self.assertIn("registry validated",self.call(sys.executable,self.hub/"skillctl","validate"))

    def test_legitimate_loads_promote_while_bad_rows_never_do(self):
        # A real cat, a read_file whose canonical path is an argument value, and a Hermes
        # skill_view promote the skill; a printed path, a scratch copy, a nested failure body
        # and exit-code wording leave the other skill untouched at auto-draft.
        self.release(AUDIT,"auto-draft"); self.release(BATCH,"auto-draft")
        (self.logs/"codex").mkdir(parents=True)
        (self.logs/"codex"/"rollout-2030-01-07T00-00-00-synthetic.jsonl").write_text("\n".join((
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call","call_id":"g1",
                "name":"read_file",
                "arguments":{"path":"/Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"}}}),
            json.dumps({"type":"response_item","payload":{"type":"function_call_output",
                "call_id":"g1","output":"---\nname: fixture\n"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"echo 'cat /Users/alice/.agents/skills/"+BATCH+"/SKILL.md'"}}),
            json.dumps({"type":"response_item","payload":{"type":"command_execution","exit_code":0,
                "command":"cat /tmp/fake/Users/alice/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"p1",
                "name":"exec","input":"cat /Users/alice/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"p1","output":json.dumps({"result":{"ok":False,"returncode":2}})}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call","call_id":"p2",
                "name":"exec","input":"cat /Users/alice/.agents/skills/"+BATCH+"/SKILL.md"}}),
            json.dumps({"type":"response_item","payload":{"type":"custom_tool_call_output",
                "call_id":"p2","output":"Process exited with code 2"}})))+"\n",encoding="utf-8")
        (self.logs/"hermes").mkdir(parents=True)
        (self.logs/"hermes"/"session.jsonl").write_text(
            hermes_pair("c1","skill_view",{"name":AUDIT})+"\n",encoding="utf-8")
        first=json.loads(self.cli())
        # One observation per (file, skill): the codex cat and the read_file share a session,
        # so AUDIT lands as one codex plus one hermes observation, and BATCH never at all.
        self.assertEqual((first["observations"],first["new_events"]),(2,2))
        totals={x["skill"]:x for x in first["usage"]}
        self.assertEqual(set(totals),{AUDIT})
        self.assertEqual(totals[AUDIT]["total_loads"],2)
        self.assertEqual([x["skill"] for x in first["lifecycle"]["promote_candidates"]],[AUDIT])
        applied=json.loads(self.cli("--promote","--apply"))
        self.assertEqual([(x["skill"],x["status"],x["version"]) for x in applied["promotions"]],
                         [(AUDIT,"promoted to verified","1.0.1")])
        self.assertIn("registry validated",self.call(sys.executable,self.hub/"skillctl","validate"))
        self.assertEqual(self.git("status","--porcelain"),"")
        self.assertEqual(len(self.git("log","--format=%H","--grep=Promote").splitlines()),1)

    def test_masked_shell_commands_never_promote_an_auto_draft(self):
        # Two sessions of exit-0 commands that never really read the file leave the auto-draft
        # untouched, while the genuine reads in the same logs still promote.
        self.release(AUDIT,"auto-draft"); self.release(BATCH,"auto-draft")
        draft="/Users/alice/.agents/skills/"+AUDIT+"/SKILL.md"
        real="/Users/alice/.agents/skills/"+BATCH+"/SKILL.md"
        (self.logs/"codex").mkdir(parents=True)
        (self.logs/"codex"/"rollout-a.jsonl").write_text("\n".join((
            codex_exec("true || cat "+draft),
            codex_exec("false && cat "+draft+" || true"),
            codex_exec("false && cat "+draft+"; true"),
            codex_exec("! cat "+draft),
            codex_exec("cd /work && cat "+real)))+
            "\n",encoding="utf-8")
        (self.logs/"codex"/"rollout-b.jsonl").write_text("\n".join((
            codex_exec("cat /dev/null # "+draft),
            codex_exec("cat "+draft+" | true"),
            codex_exec("cat "+draft+" & true"),
            codex_exec("cat "+real+" | head -40")))+
            "\n",encoding="utf-8")
        first=json.loads(self.cli())
        self.assertEqual((first["observations"],first["new_events"]),(2,2))
        self.assertEqual({x["skill"]:x["total_loads"] for x in first["usage"]},{BATCH:2})
        self.assertEqual([x["skill"] for x in first["lifecycle"]["promote_candidates"]],[BATCH])
        applied=json.loads(self.cli("--promote","--apply"))
        self.assertEqual([(x["skill"],x["status"],x["version"]) for x in applied["promotions"]],
                         [(BATCH,"promoted to verified","1.0.1")])
        meta=json.loads((self.hub/"catalog"/(AUDIT+".json")).read_text())
        self.assertEqual((meta["maturity"],meta["version"]),("auto-draft","1.0.0"))
        self.assertEqual(len(self.git("log","--format=%H","--grep=Promote").splitlines()),1)
    def test_promotion_requires_a_clean_main_checkout(self):
        self.release(AUDIT); self.write_logs()
        self.cli()
        (self.hub/"draft-note.md").write_text("uncommitted\n")
        self.assertIn("clean main checkout",self.cli("--promote","--apply",ok=False))
        self.assertEqual(json.loads((self.hub/"catalog"/(AUDIT+".json")).read_text())["maturity"],"trial")
        (self.hub/"draft-note.md").unlink()
    def test_quality_gated_release_is_tracked_and_promoted(self):
        # A quality-gated release carries no learned- name, so only its reviewer label marks it as
        # hub-owned, and the tracker has to count its loads and promote it like any other release.
        gated="gate-checked-triage"
        self.release(gated,"auto-draft",reviewer="automatic-quality-gate-v1")
        (self.logs/"codex").mkdir(parents=True)
        for session in ("rollout-a.jsonl","rollout-b.jsonl"):
            (self.logs/"codex"/session).write_text(json.dumps({"type":"response_item","payload":
                {"type":"command_execution","exit_code":0,
                 "command":"cat /root/.agents/skills/"+gated+"/SKILL.md"}})+"\n",encoding="utf-8")
        first=json.loads(self.cli())
        self.assertEqual((first["managed_skills"],first["observations"],first["new_events"]),(1,2,2))
        self.assertEqual([x["skill"] for x in first["lifecycle"]["promote_candidates"]],[gated])
        applied=json.loads(self.cli("--promote","--apply"))
        self.assertEqual([(x["status"],x["version"]) for x in applied["promotions"]],
                         [("promoted to verified","1.0.1")])
        meta=json.loads((self.hub/"catalog"/(gated+".json")).read_text())
        self.assertEqual((meta["maturity"],meta["version"],meta["usage_loads"]),("verified","1.0.1",2))
        self.assertIn("registry validated",self.call(sys.executable,self.hub/"skillctl","validate"))
        self.assertEqual(self.git("status","--porcelain"),"")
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
