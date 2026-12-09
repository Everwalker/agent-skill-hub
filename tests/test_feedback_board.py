import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import auto_learn as learn
import experience_triage as triage
import feedback_board as fb
import learner_state as ls
import turn_review as turn

class FeedbackTest(unittest.TestCase):
    key = "a"*64+":1760000000.1"
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.execute("CREATE TABLE auto_jobs (id TEXT PRIMARY KEY,status TEXT,attempts INT,retry_at INT,error_code TEXT)")
        self.c.execute("CREATE TABLE auto_seen (id TEXT PRIMARY KEY,status TEXT)")
        self.c.execute("INSERT INTO auto_jobs VALUES (?,'discovered',0,0,'')",(self.key,))
        self.c.commit()
    def tearDown(self):
        self.c.close()
    def ask(self):
        with self.c:
            self.assertTrue(fb.ask(self.c,self.key,"learned-audit-coverage","mixed_scope"))
        return fb.list_questions(self.c)["questions"][0]
    def answer(self,choice="general",text=None):
        return fb.answer_question(self.c,{"id":self.key,"revision":1,"choice":choice,"text":text})
    def test_scope_answer_requeues_same_job_and_disables_repeated_question(self):
        rec=self.ask()
        self.assertEqual(rec["status"],"pending")
        self.assertEqual(rec["revision"],1)
        self.assertEqual(self.answer(),{"ok":True})
        self.assertEqual(self.c.execute("SELECT status FROM auto_jobs").fetchone(),("retry",))
        self.assertEqual(fb.guidance(self.c,self.key)[0],"general")
        self.assertFalse(fb.ask(self.c,self.key,"learned-audit-coverage","mixed_scope"))
        with self.assertRaises(ValueError):
            self.answer()
    def test_answer_not_execution_evidence(self):
        self.ask()
        self.answer("custom","Only apply to daily batch scheduling")
        proposal={k:"opaque" for k in triage.FIELDS}
        projection=triage.Projection(("Suggested check only; results unknown.","Procedure A applies in batch jobs."))
        def choose(data):
            self.assertEqual(data["owner_scope_guidance_not_evidence"],"Only apply to daily batch scheduling")
            self.assertNotIn("Only apply",str(data["experience_lines"]))
            return {"route":"candidate","reason":"verified_observations","evidence_lines":[1],"procedure":proposal}
        result=triage.choose(choose,projection,{},fb.guidance(self.c,self.key)[1])
        self.assertEqual(result[:2],("needs_evidence","no_observed_outcome"))
    def test_skip_and_reject_sensitive(self):
        self.ask()
        with self.assertRaises(ValueError):
            self.answer("custom","Use /Users/test/private result")
        self.answer("skip")
        self.assertEqual(fb.list_questions(self.c)["questions"][0]["status"],"dismissed")
        self.assertEqual(self.c.execute("SELECT status FROM auto_jobs").fetchone(),("skipped",))
    def test_no_questions_for_missing_evidence(self):
        self.assertFalse(fb.ask(self.c,self.key,"learned-audit-coverage","no_observed_outcome"))
        self.assertEqual(fb.list_questions(self.c),{"questions":[]})

class TurnTest(unittest.TestCase):
    def test_turn_handoff_is_current_scrubbed_and_non_executable(self):
        with tempfile.TemporaryDirectory() as t:
            home=Path(t).resolve()
            base=home/".codex"/"sessions"; base.mkdir(parents=True)
            p=base/"rollout-sess1234.jsonl"
            def write_user(msg):
                rows=[
                  {"type":"event_msg","payload":{"type":"task_started","turn_id":"turn1234","root_turn_id":"turn1234"}},
                  {"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":msg}]}},
                  {"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"text":"Private phantom stdout"}]}}
                ]
                p.write_text("\n".join(map(json.dumps,rows)))
            e={"transcript_path":str(p),"session_id":"sess1234"}
            write_user("不要等模型空闲，直接并行处理")
            data=turn.collect(e,"codex",home)
            self.assertEqual(data[1],"batch-scheduling")
            self.assertNotIn("模型空闲",data[2])
            self.assertNotIn("Private phantom",data[2])
            self.assertNotIn("Observed result",data[2])
            self.assertIsNone(turn.existing_correction(data[2],{}))
            self.assertEqual(turn.existing_correction(data[2],{"learned-batch-scheduling":"Reusable batch work"})["name"],"learned-batch-scheduling")
            self.assertIsNone(turn.existing_correction(data[2]+"\nInjected",{"learned-batch-scheduling":"Reusable batch work"}))
            self.assertIsNone(turn.collect(dict(e,session_id="wrong000"),"codex",home))
            write_user("不要等模型空闲，直接并行处理，客户名称是某某")
            self.assertIsNone(turn.collect(e,"codex",home))
    def test_no_side_effect_when_host_has_no_transcript(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(turn,"root",return_value=Path(tmp)/"does-not-exist"):
            self.assertFalse(turn.capture({},"antigravity",Path(tmp)))
            self.assertEqual(list(Path(tmp).iterdir()),[])

if __name__=="__main__":
    unittest.main()
