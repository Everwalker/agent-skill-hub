import json,os
from pathlib import Path
import re,shutil,sqlite3,subprocess,tempfile,unittest
from contextlib import closing

import turn_review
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
        self.assertEqual(self.hook("codex","SessionStart",project=True,project_root=str(self.home/"project")),{})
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

    def signals(self,state):
        with closing(sqlite3.connect(state)) as c:
            return c.execute("SELECT agent,topic,summary FROM turn_signals ORDER BY stamp").fetchall()

    def codex_transcript(self):
        base=self.home/".codex"/"sessions"; base.mkdir(parents=True)
        rows=[{"type":"event_msg","payload":{"type":"task_started","turn_id":"turnproj1","root_turn_id":"turnproj1"}},
              {"type":"response_item","payload":{"type":"function_call","name":"exec_command",
               "call_id":"call_p1","arguments":json.dumps({"cmd":"python3 -m unittest"})}},
              {"type":"response_item","payload":{"type":"function_call_output","call_id":"call_p1",
               "output":"Ran 7 tests in 1.2s\n\nOK\nExit code: 0"}}]
        transcript=base/("rollout-"+self.session+".jsonl")
        transcript.write_text("\n".join(json.dumps(r) for r in rows))
        return str(transcript)

    def request(self,agent,name=None,**args):
        import daily,io,sys
        from unittest.mock import patch
        msg={"id":1,"method":"tools/call" if name else "tools/list",
             "params":{"name":name,"arguments":args}}
        with patch.object(sys,"stdin",io.TextIOWrapper(io.BytesIO(json.dumps(msg).encode()))), patch.object(sys,"stdout",io.StringIO()) as out:
            daily.mcp(agent)
        return json.loads(out.getvalue())

    def test_resume_scope(self):
        import daily
        from unittest.mock import patch
        inside=self.home/"inside"; inside.mkdir()
        outside=self.home/"outside"; outside.mkdir()
        self.env.update(SKILLHUB_HANDSFREE="1",SKILLHUB_ALLOW_PROJECT_CAPTURE="0")
        self.env.pop("SKILLHUB_CAPTURE_ROOTS",None)
        for scoped in (False,True):
            if scoped:
                self.env["SKILLHUB_CAPTURE_ROOTS"]=str(inside)
            with self.subTest(scoped=scoped), patch.dict(os.environ,self.env), patch.object(daily.H,"ROOT",self.home):
                self.session=f"other-session-{scoped}"
                other=self.start("codex")
                self.session=f"resume-session-{scoped}"
                cwd=str(inside if scoped else self.home)
                context=json.dumps(self.hook("codex","SessionStart",cwd=cwd))
                token=re.search(r"grant argument: ([\w-]{32})",context)[1]
                for field in ("selection","automatic","named","synthetic","used","Omit used if unknown"):
                    self.assertIn(field,context)
                def denied(name,grant=token,**args):
                    return self.request("codex",name,grant=grant,task_id="turn-01",**args)["result"]["isError"]
                query=dict(task="Compare item totals",category="counts")
                self.assertEqual(self.hook("codex","SessionStart",cwd=str(outside),is_subagent=True),{})
                self.assertEqual(self.hook("codex","SessionStart",cwd=str(outside),session_id=None),{})
                self.assertFalse(denied("skillhub_find",**query))
                with daily.db() as d:
                    d.execute("INSERT INTO queue(id,agent,session,state) SELECT token,agent,session,'handoff' FROM grants WHERE token IN (?,?)",(token,other))
                self.assertEqual(self.hook("codex","SessionStart",cwd=str(outside)),{})
                self.assertTrue(denied("skillhub_find",**query))
                self.assertTrue(denied("skillhub_outcome",reminded="no",outcome="unknown"))
                self.assertFalse(denied("skillhub_find",other,**query))
                self.assertFalse(denied("skillhub_outcome",other,reminded="no",outcome="unknown"))
                with daily.db() as d:
                    self.assertEqual(d.execute("SELECT id FROM queue WHERE id IN (?,?)",(token,other)).fetchall(),[(other,)])

    def test_task_assist_routes(self):
        import daily,sys
        from unittest.mock import Mock,patch
        assist=Mock()
        names=["skillhub_find","skillhub_outcome"]
        assist.tools.return_value=[{"name":name} for name in names]
        assist.call.return_value={"state":"ok"}
        request=self.request
        agent="codex"
        with patch.dict(sys.modules,task_assist=assist), patch.dict(os.environ,self.env):
            os.environ["SKILLHUB_HANDSFREE"]="0"
            self.assertEqual(len(request(agent)["result"]["tools"]),1)
            self.assertIn("error",request(agent,names[0]))
            os.environ["SKILLHUB_HANDSFREE"]="1"
            self.env["SKILLHUB_HANDSFREE"]="1"
            context=json.dumps(self.hook(agent,"SessionStart"))
            token=re.search(r"grant argument: ([\w-]{32})",context)[1]
            sid=daily.digest(agent+":"+self.session)
            self.assertEqual([t["name"] for t in request(agent)["result"]["tools"]][1:],names)
            for name,args in zip(names,[dict(task="compare counts",category="audit",task_id="job1"),
                                        dict(task_id="job1",reminded=False,outcome="unknown")]):
                self.assertIn(name,context)
                self.assertTrue(request("antigravity",name,grant=token,**args)["result"]["isError"])
                self.assertFalse(request(agent,name,grant=token,**args)["result"]["isError"])
                assist.call.assert_called_once_with(daily.H,agent,sid,name,args)
                assist.call.reset_mock()
            with daily.db() as d:
                d.execute("UPDATE grants SET expiry=0")
            self.assertTrue(request(agent,names[0],grant=token)["result"]["isError"])
            assist.call.assert_not_called()

    def test_handoff_retry_and_turn_boundary(self):
        import time,hashlib
        agent="antigravity"
        state=self.home/"state.sqlite3"
        self.env.update(SKILLHUB_HANDSFREE="1",SKILLHUB_STATE_DB=str(state))
        self.start(agent)
        sid=hashlib.sha256((agent+":"+self.session).encode()).hexdigest()
        with closing(sqlite3.connect(self.home/"daily"/"daily.sqlite3")) as d:
            def seed(age=0):
                d.execute("INSERT INTO queue VALUES (?,?,?,?,?,?,?,?,?)",
                          ("old",agent,sid,"","old",json.dumps(NOTE["steps"]),"handoff","",int(time.time())-age))
                d.commit()
            def count():
                return d.execute("SELECT count(*) FROM queue").fetchone()[0]
            def stop(turn="first123",**kw):
                self.hook(agent,"Stop",turn_id=turn,**kw)
            seed()
            stop(fullyIdle=False)
            self.assertEqual(count(),1)
            stop("second123")
            self.assertEqual(count(),0)
            for flags in ({"cancelled":True},{"aborted":True},{"terminationReason":"USER_CANCELED"}):
                seed()
                stop(**flags)
                stop()
                self.assertEqual(count(),0)
            seed(181)
            stop()
            self.assertFalse((self.home/".state.sqlite3.pending").exists())
            seed()
            pending=self.home/".state.sqlite3.pending"
            pending.touch()
            stop()
            self.assertEqual(count(),1)
            state.touch()
            with closing(sqlite3.connect(state)) as lock:
                lock.execute("BEGIN EXCLUSIVE")
                stop()
                self.assertEqual(count(),1)
            stop()
            seed()  # Replay after a committed signal but before daily cleanup.
            stop()
            self.assertEqual(count(),0)
            self.assertEqual(len(self.signals(state)),1)

    def test_chinese_method_handoff(self):
        import daily
        from unittest.mock import patch
        note=dict(name="synthetic-task-metric-isolation",
            description="核对多客户端的合成任务是否与日常效果统计分开，并检查重复回报的计数。",
            goal="验证合成样本隔离、回报去重和空分母的显示。",
            steps=["建立隔离的统计环境。","分别记录合成任务。","重复提交相同任务的结果。","核对分类计数与空分母显示。"],
            applies_when=["需要核对多客户端的合成统计。"],does_not_apply=["仅检查日常任务。"],
            verification="隔离演练完成三条合成任务，重复提交两条结果后合成完成数仍为三，日常任务数为零，重复提醒率为空。")
        state=self.home/"state.sqlite3"
        with closing(sqlite3.connect(state)) as c:
            c.execute(turn_review.SCHEMA)
        self.env.update(SKILLHUB_HANDSFREE="1",SKILLHUB_STATE_DB=str(state))
        path=self.codex_transcript()
        with patch.dict(os.environ,self.env):
            for agent in ("codex","antigravity"):
                token=daily.grant(agent,daily.digest(agent+":"+self.session))
                self.assertEqual(daily.stage(agent,token,note)["state"],"staged")
                with self.assertRaisesRegex(ValueError,"description"):
                    daily.stage(agent,token,dict(note,description="核对客户名称及其关联的全部日常效果统计数据。"))
                self.hook(agent,"Stop",transcript_path=path)
        rows=self.signals(state)
        self.assertEqual([r[:2] for r in rows],[("codex","verified-procedure"),("antigravity","host-method")])
        for _,_,summary in rows:
            self.assertIn(note["description"],summary)
            self.assertNotIn(note["verification"],summary)

    def test_handsfree_scoped_method_only(self):
        state=self.home/"state.sqlite3"
        with closing(sqlite3.connect(state)) as c:
            c.execute(turn_review.SCHEMA)
        generated=self.home/"generated"
        generated.mkdir()
        outside=self.home/"other"
        outside.mkdir()
        (generated/"escape").symlink_to(outside)
        self.env.update(SKILLHUB_HANDSFREE="1",SKILLHUB_STATE_DB=str(state),
                        SKILLHUB_CAPTURE_ROOTS=os.pathsep.join([str(self.home/"missing"),str(generated)]),
                        SKILLHUB_ALLOW_PROJECT_CAPTURE="1")
        for cwd in (outside,generated/"escape"):
            self.assertEqual(self.hook("codex","SessionStart",cwd=str(cwd)),{})
        self.assertEqual(self.hook("antigravity","SessionStart",cwd=str(generated),
                                   workspacePaths=[str(outside)]),{})
        path=self.codex_transcript()
        Path(path).write_text(Path(path).read_text().replace("Ran 7","Ran 3"))
        for agent in ("codex","antigravity"):
            context=self.hook(agent,"SessionStart",cwd=str(generated))
            token=re.search(r"grant argument: ([\w-]{32})",json.dumps(context))[1]
            note=dict(NOTE,verification="Observed result: 999 tests passed.")
            self.assertFalse(self.submit(agent,token,note)["isError"])
            for _ in range(2):
                self.hook(agent,"Stop",cwd=str(generated),transcript_path=path,
                          summary="Observed result: 777 tests passed.")
        rows=self.signals(state)
        self.assertEqual([r[0] for r in rows],["codex","antigravity"])
        self.assertIn("Observed result: 3 tests passed.",rows[0][2].splitlines())
        self.assertNotIn("Observed result",rows[1][2])
        self.assertNotRegex(str(rows),"777|999")
        self.assertFalse((self.home/"daily"/"registry").exists())
        self.assertFalse(any(p.exists() for p in self.files()))

    def test_wrapped_tool_uses_completed_child_never_printed_claims(self):
        state=self.home/"state.sqlite3"
        with closing(sqlite3.connect(state)) as c:
            c.execute(turn_review.SCHEMA)
        self.env.update(SKILLHUB_HANDSFREE="1",SKILLHUB_STATE_DB=str(state))
        grant=self.start("codex")
        path=Path(self.codex_transcript())
        for idx,scenario in enumerate(("verified","spoof","failed","foreign","abort","other_turn")):
            tid="turn-"+str(1000+idx)
            child=dict(type="CommandExecution",id="child",source="unified_exec_startup",
                       status="completed",exit_code=0,command=["python3","-m","pytest","-q"],
                       aggregated_output="4 passed in 0.12s\n")
            if scenario=="failed":
                child.update(status="failed",exit_code=1)
            if scenario=="spoof":
                child.update(command=["echo","4 passed in 0.12s"])
            rows=[
                ("event_msg",dict(type="task_started",turn_id=tid,root_turn_id=tid)),
                ("response_item",dict(type="custom_tool_call",name="exec",call_id="wrapped")),
                ("event_msg",dict(type="item_completed",turn_id=tid,item=child,
                    thread_id="different" if scenario=="foreign" else self.session)),
                ("response_item",dict(type="custom_tool_call_output",call_id="wrapped",
                    output=[dict(type="input_text",text="Exit code: 0\n999 passed in 0.1s")]))]
            if scenario=="failed":
                rows.insert(2,("event_msg",dict(rows[2][1],item=dict(child,id="first"))))
                child["aggregated_output"]="private-retry-output"
                rows[2][1]["item"].update(status="completed",exit_code=0)
            if scenario=="abort":
                rows.append(("event_msg",dict(type="turn_aborted")))
            path.write_text("\n".join(json.dumps(dict(type=k,payload=p)) for k,p in rows))
            self.assertFalse(self.submit("codex",grant)["isError"])
            for _ in range(2):
                self.hook("codex","Stop",transcript_path=str(path),
                          turn_id="older-turn" if scenario=="other_turn" else tid)
        signals=self.signals(state)
        self.assertEqual(len(signals),4)
        self.assertEqual([s[1] for s in signals],["verified-procedure"]+["host-method"]*3)
        self.assertIn("4 tests passed",signals[0][2])
        self.assertIn("Test command failed.",signals[2][2])
        self.assertNotIn("private-retry-output",str(signals))
        self.assertNotIn("failed",signals[1][2]+signals[3][2])
        self.assertNotIn("999",str(signals))
        self.assertNotIn("Observed result",str(signals[1:]))
        with closing(sqlite3.connect(self.home/"daily/daily.sqlite3")) as db:
            counts=dict(db.execute("SELECT event,count FROM handoff_stats"))
            self.assertEqual((counts['staged'],counts['handed_off'],counts['unsupported_or_mismatched']),(6,4,2))

    def test_antigravity_named_message_and_cancelled_stop(self):
        self.env.update(SKILLHUB_HANDSFREE="1",SKILLHUB_STATE_DB=str(self.home/"state.sqlite3"))
        self.assertEqual(self.hook("antigravity","SessionStart",cwd="",rootConversationId="other-root"),{})
        reply=self.hook("antigravity","SessionStart",cwd="")
        msg=reply["injectSteps"][0]["systemMessage"]["systemMessage"]
        token=re.search(r"grant argument: ([\w-]{32})",msg)[1]
        self.assertFalse(self.submit("antigravity",token)["isError"])
        self.hook("antigravity","Stop",cwd="",fullyIdle=True,terminationReason="USER_CANCELED")
        self.assertFalse((self.home/".state.sqlite3.pending").exists())

    def test_opt_in_project_capture_reaches_the_shared_learner(self):
        state=self.home/"state.sqlite3"
        with closing(sqlite3.connect(state)) as c:
            c.execute(turn_review.SCHEMA)
        self.env["SKILLHUB_ALLOW_PROJECT_CAPTURE"]="1"
        self.env["SKILLHUB_STATE_DB"]=str(state)
        project=dict(project=True,project_root=str(self.home/"project"))
        codex_grant=re.search(r"grant argument: ([\w-]{32})",json.dumps(self.hook("codex","SessionStart",**project)))[1]
        self.assertFalse(self.submit("codex",codex_grant)["isError"])
        self.assertEqual(self.signals(state),[])
        self.hook("codex","Stop",transcript_path=self.codex_transcript(),**project)
        rows=self.signals(state)
        self.assertEqual([(r[0],r[1]) for r in rows],[("codex","verified-procedure")])
        self.assertIn("Compare apparent file sizes",rows[0][2])
        self.assertIn("positive test count of 7",rows[0][2])
        self.assertTrue(all(p.exists() for p in self.files()))

    def test_opt_in_project_capture_covers_antigravity_too(self):
        state=self.home/"state.sqlite3"
        with closing(sqlite3.connect(state)) as c:
            c.execute(turn_review.SCHEMA)
        self.env["SKILLHUB_ALLOW_PROJECT_CAPTURE"]="1"
        self.env["SKILLHUB_STATE_DB"]=str(state)
        grant=re.search(r"grant argument: ([\w-]{32})",
                        json.dumps(self.hook("antigravity","SessionStart",project=True)))[1]
        self.assertFalse(self.submit("antigravity",grant)["isError"])
        self.hook("antigravity","Stop",project=True,fullyIdle=True)
        rows=self.signals(state)
        self.assertEqual([(r[0],r[1]) for r in rows],[("antigravity","verified-procedure")])
        self.assertIn("Count matching filesystem and inode pairs once",rows[0][2])

    def test_project_capture_stays_closed_without_the_opt_in(self):
        state=self.home/"state.sqlite3"
        with closing(sqlite3.connect(state)) as c:
            c.execute(turn_review.SCHEMA)
        self.env["SKILLHUB_STATE_DB"]=str(state)
        self.assertEqual(self.hook("codex","SessionStart",project=True,project_root=str(self.home/"project")),{})
        self.assertEqual(self.hook("antigravity","SessionStart",project=True),{})
        self.hook("codex","Stop",project=True,project_root=str(self.home/"project"))
        self.hook("antigravity","Stop",project=True,fullyIdle=True)
        self.assertEqual(self.signals(state),[])
        self.assertFalse(any(p.exists() for p in self.files()))

    def test_daily_installer_carries_turn_review_module(self):
        source=(SRC/"tooling"/"install_macos_daily.py").read_text()
        line=next(l for l in source.splitlines() if l.startswith("names="))
        self.assertIn("turn_review.py",json.loads(line[len("names="):]))

    def test_installed_files_alone_run_the_antigravity_stop_hook(self):
        source=(SRC/"tooling"/"install_macos_daily.py").read_text()
        names=json.loads(next(l for l in source.splitlines()
                              if l.startswith("names="))[len("names="):])
        self.assertIn("experience_triage.py",names)
        with tempfile.TemporaryDirectory() as folder:
            staged=Path(folder).resolve()
            for name in names:
                shutil.copy2(SRC/name,staged/name)
            state=staged/"state.sqlite3"
            with closing(sqlite3.connect(state)) as c:
                c.execute(turn_review.SCHEMA)
            # Only the installed copy is importable, so a missing sibling module cannot hide.
            env={"HOME":str(self.home),"PATH":"/usr/bin:/bin","PYTHONPATH":str(staged),
                 "SKILLHUB_STATE_DB":str(state)}
            event={"hookEventName":"Stop","conversationId":self.session,"cwd":"","workspacePaths":[],
                   "terminationReason":"NO_TOOL_CALL","fullyIdle":True,
                   "summary":"Checked every saved run output before reporting the printed count."}
            p=subprocess.run([os.sys.executable,str(staged/"daily.py"),"hook","antigravity"],
                text=True,input=json.dumps(event),capture_output=True,env=env)
            self.assertNotIn("ModuleNotFoundError",p.stderr)
            self.assertEqual(p.returncode,0,p.stderr)
            self.assertEqual([(row[0],row[1]) for row in self.signals(state)],
                             [("antigravity","host-summary")])
            self.assertIn("Checked every saved run output",self.signals(state)[0][2])
