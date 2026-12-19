"""One method, independent host decisions, no client-reported promotion."""
import argparse
import os
import sys
from unittest.mock import patch
import unittest
import json

import host_policy as policy
import task_assist as assist
import task_metrics
import mac_service
import hub_v3 as q
import trial_rollout as trial
import test_auto_learn


class TaskFlow(unittest.TestCase):
    def setUp(self):
        f = self.f = test_auto_learn.LearningRoute()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.h = f.h
        f.args.mac_since = "2026-12-12T00:00:00Z"
        mac_service.setup(self.h)
        self.targets = mac_service.pilots(self.h)
        policy.configure(self.h, self.targets)
        f.args.quality_reviewer=lambda _:{"passed":True}
        f.learned("verified_observations", lambda line: "Observed result" in line)
        self.meta = self.h.read_json(self.h.ROOT/"catalog"/(f.name+".json"))
        self.tag = "skill-"+f.name+"-1.0.0"
        self.digest = self.meta["package_sha256"]
        self.query = dict(category="receipts", task="Compare copied item receipts and totals", task_id="turn-01")

    def find(self, host="codex", **changes):
        return assist.call(self.h,host,"private-session","skillhub_find",dict(self.query,**changes))

    def test_unbanked_trial_does_not_promote_on_client_assertion(self):
        self.assertEqual(self.meta["maturity"],"trial")
        self.assertTrue(self.meta["observed_method"])
        self.assertIsNone(self.meta.get("task_family"))
        self.assertEqual(self.find()["mode"],"trial")
        report = dict(task_id="turn-01",reminded="yes",outcome="success")
        assist.call(self.h,"codex","private-session","skillhub_outcome",report)
        self.assertEqual(self.find(task_id="turn-02")["mode"],"trial")
        self.assertEqual(self.find(task="Count apples in a basket",category="produce",task_id="turn-03")["mode"],"none")
        stats=task_metrics.summary(self.h)
        self.assertEqual((stats["tasks"],stats["eligible"],stats["reminded"]),(3,1,1))
        self.assertEqual(stats["reminder_rate"],1)
        self.assertFalse(stats["independent_evidence"])
        self.assertEqual(policy.summary(self.h)["verified"],0)

    def test_hermes_completed_method_is_unverified_and_idempotent(self):
        from pathlib import Path
        from types import SimpleNamespace
        import tempfile
        import test_daily
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            home=Path(tmp).resolve()
            h=SimpleNamespace(ROOT=home/"Library/Application Support/AgentSkillHub/OpenViking/registry")
            h.ROOT.mkdir(parents=True)
            policy.configure(h,[])
            note=json.dumps(test_daily.NOTE)
            with patch.object(Path,"home",return_value=home):
                with self.assertRaises(ValueError):
                    assist.save_hermes(h,"plain-session","b"*64,note)
                with self.assertRaises(ValueError):
                    assist.save_hermes(self.h,"a"*64,"b"*64,note)
                for state in ("handed_off","duplicate"):
                    self.assertEqual(assist.save_hermes(h,"a"*64,"b"*64,note),
                                     {"state":state,"independent_evidence":False})
            with q.db(h) as c:
                rows=c.execute("SELECT agent,topic,summary FROM turn_signals").fetchall()
            self.assertEqual([r[:2] for r in rows],[("hermes","host-method")])
            self.assertNotIn(test_daily.NOTE["verification"],rows[0][2])

    def test_memory_conflict_and_missing_tools_do_not_return_steps(self):
        for index,(options,mode) in enumerate([({"memory_conflict":True},"conflict"),
                                               ({"missing_tools":True},"blocked")]):
            value=self.find(task_id=str(index),**options)
            self.assertEqual(value["mode"],mode)
            self.assertNotIn("method",value)
        with self.assertRaises(ValueError):
            self.find(task="Copy /Users/private/client.csv")
        with self.assertRaises(ValueError):
            self.find(verified=True)
        self.assertEqual(self.find(task="Delete copied receipts and change settings",task_id="mutate")["mode"],"blocked")

    def prepare(self,host):
        home=next(path for path,client in self.targets if client==host)
        trial.stage(self.h,home,host,approved={self.tag:(self.digest,None)},per_host=True)
        root=trial.target(self.h,home,host)
        return home,trial.key(root,host)

    def receipt(self,host,verdict):
        home,ident=self.prepare(host)
        policy.reserve(self.h,home,host,self.meta,"approved-case")
        with trial.ledger(self.h) as c:
            self.assertEqual(c.execute("UPDATE native_trials SET outcome=? WHERE target=?",
                                       (verdict,ident)).rowcount,1)
        policy.refresh(self.h,self.targets)

    def test_one_receipt_is_local_and_peer_failure_requests_recheck(self):
        self.receipt("codex","verified")
        self.assertEqual(self.find()["mode"],"verified")
        self.assertEqual(self.find("hermes")["mode"],"trial")
        self.receipt("hermes","failed")
        self.assertEqual(self.find("hermes",task_id="another")["mode"],"blocked")
        value=self.find(task_id="another")
        self.assertTrue(value["recheck"])
        self.assertEqual(value["mode"],"trial")
        self.assertEqual(mac_service.promote(self.h,self.targets)["promoted"],0)
        with q.db(self.h) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM mac_verified").fetchone()[0],0)

    def test_unbound_or_tampered_receipt_does_not_grant(self):
        import ov_hub
        with self.assertRaises(ValueError):
            ov_hub.package(self.h,self.tag,self.f.name,self.h.PRIVATE)
        home,ident=self.prepare("codex")
        with trial.ledger(self.h) as c:
            c.execute("UPDATE native_trials SET outcome='verified' WHERE target=?",(ident,))
        policy.refresh(self.h,self.targets)
        self.assertNotEqual(self.find()["mode"],"verified")
        with self.assertRaises(ValueError):
            self.h.sync(argparse.Namespace(tag=self.tag,name=self.f.name,agent='codex',
                        project=None,hermes_home=None,apply=False,replace=False))
        path=self.h.ROOT/"catalog"/(self.f.name+".json")
        path.write_text(json.dumps(dict(self.meta,description="tampered copied receipts and totals")))
        self.assertEqual(self.find(task_id="turn-03")["mode"],"none")

    def test_idle_is_not_recovery(self):
        health=mac_service.Health(self.h)
        health.stage("learning",lambda:{"issues":{"no_proposal":1},"processed":{"retry":1}})
        before=health.data["learning"].copy()
        health.stage("learning",lambda:{"pending":0})
        self.assertEqual(health.data["learning"].get("last_ok"),before.get("last_ok"))
        self.assertEqual(health.data["learning"]["error"],"no_proposal")
        health.stage("learning",lambda:{"processed":{"needs_evidence":1},"issues":{}})
        self.assertNotIn("error",health.data["learning"])

    def test_scope_hint_is_neither_an_observation_nor_a_failed_test(self):
        import experience_triage as triage
        evidence=triage.Projection(("Does not apply (not evidence): untrusted input.",
                                    "Observed result: 5 tests passed."))
        def choose(refs):
            return triage.choose(lambda _:dict(route="candidate",reason="verified_observations",
                procedure=self.f.draft(None),evidence_lines=refs),evidence,{})[0]
        self.assertEqual(choose([1]),"needs_evidence")
        self.assertEqual(choose([1,2]),"candidate")

    def test_personal_preference_is_never_read_or_queued_for_skill_generation(self):
        from unittest.mock import Mock
        import auto_learn
        reader=Mock()
        result=auto_learn.process(self.h,reader,"viking://~/memories/preferences/report.md",123,
                                  None,None,None,self.f.args)
        self.assertEqual(result["status"],"memory_only")
        reader.memory.assert_not_called()

    def test_bad_hermes_marker_does_not_block_other_pilots_or_release(self):
        home=next(p for p,host in self.targets if host=="hermes")
        (home/".skillhub-trial-home.json").write_text("{}")
        available=mac_service.pilots(self.h)
        policy.configure(self.h,available)
        self.assertEqual({host for _,host in available},{"codex","antigravity"})
        self.assertEqual(self.find()["mode"],"trial")
        self.assertEqual(self.find("hermes")["mode"],"none")
        self.assertTrue(mac_service.promote(self.h,available)["incomplete_targets"])

    def test_late_failure_denies_previous_global_receipt(self):
        self.receipt("codex","verified")
        self.receipt("hermes","failed")
        current=dict(self.meta,maturity="verified",version="1.0.1")
        with q.db(self.h) as c:
            c.execute("INSERT INTO mac_verified VALUES (?,?,?,?,?)",
                      (self.f.name,"skill-"+self.f.name+"-1.0.1",self.tag,self.digest,1))
        self.assertEqual(policy.decision(self.h,"hermes",current),("blocked",False))
        self.assertEqual(policy.decision(self.h,"codex",current),("trial",True))
        with patch.object(mac_service.learn,"publish_managed",return_value=[]) as publish:
            mac_service.distribute(self.h,argparse.Namespace(sync_hermes_home=None,sync_native=[]),None)
            self.assertEqual(publish.call_args.kwargs["approved"],{})

    def test_legacy_verified_pilot_cleanup_requires_ledger(self):
        home,ident=self.prepare("codex")
        with trial.ledger(self.h) as c:
            c.execute("UPDATE native_trials SET outcome='verified' WHERE target=?",(ident,))
        policy.refresh(self.h,self.targets)
        self.assertTrue((trial.target(self.h,home,"codex")/self.f.name).exists())
        with q.db(self.h) as c:
            c.execute("INSERT INTO mac_verified VALUES (?,?,?,?,?)",
                      (self.f.name,"skill-"+self.f.name+"-1.0.1",self.tag,self.digest,1))
        self.assertEqual(policy.refresh(self.h,self.targets)["blocked"],1)
        self.assertTrue((trial.target(self.h,home,"codex")/self.f.name).exists())
        self.assertNotEqual(self.find()["mode"],"verified")

    def test_failed_process_creation_refunds_only_unlaunched_attempt(self):
        import mac_native
        home,ident=self.prepare("codex")
        client=self.h.ROOT.parent/".local/bin/codex"
        client.parent.mkdir(parents=True)
        client.write_text("#!/nonexistent-test-interpreter\\n")
        client.chmod(0o700)
        with patch.dict(os.environ,HOME=str(self.h.ROOT.parent)),self.assertRaises(mac_native.NotStarted):
            mac_native.run(self.h,home,"codex",self.f.name,self.tag,"Check an inventory",
                           '{"data":1}',{"value":1},
                           before_launch=lambda:policy.reserve(self.h,home,"codex",self.meta,"approved-case"))
        with q.db(self.h) as c:
            self.assertEqual(c.execute("SELECT sum(consumed) FROM mac_budget").fetchone(),(0,))
            self.assertFalse(c.execute("SELECT * FROM mac_attempts").fetchall())
            self.assertFalse(c.execute("SELECT * FROM mac_host_runs").fetchall())

    def test_custom_case_exact_native_trace_only_qualifies_one_client(self):
        import test_mac_native
        home=next(p for p,host in self.targets if host=="codex")
        case=dict(skill=self.f.name,tag=self.tag,package_sha256=self.digest,
                  task="Double the supplied count and return the requested integer.",
                  input={"n":2},expected={"answer":4})
        self.assertIn("preview",policy.check_case(self.h,home,"codex",case)["action"])
        with self.assertRaises(ValueError):
            policy.check_case(self.h,home,"codex",dict(case,package_sha256="0"*64),True)
        base=self.h.ROOT.parent
        client=base/".local/bin/codex"
        client.parent.mkdir(parents=True)
        fake=test_mac_native.FAKE.replace('skills/demo/', 'skills/'+self.f.name+'/')
        fake=fake.replace("b'{\"n\": 2}\\n'","b'{\"n\": 2}'")
        client.write_text("#!"+sys.executable+"\n"+fake)
        client.chmod(0o700)
        with patch.dict(os.environ,HOME=str(base)):
            value=policy.check_case(self.h,home,"codex",case,True)
        self.assertEqual(value["mode"],"verified")
        self.assertEqual(self.find()["mode"],"verified")
        self.assertEqual(self.find("hermes")["mode"],"trial")
        with q.db(self.h) as c:
            self.assertEqual(c.execute("SELECT consumed FROM mac_budget WHERE kind='native'").fetchone(),(1,))
            self.assertEqual(c.execute("SELECT count(*) FROM mac_verified").fetchone(),(0,))

    def test_blind_draft_replay_requires_independent_answers_and_review(self):
        self.run_replay("success")

    def test_custom_prompt_disclosure_is_rejected_before_model_or_native_launch(self):
        row=dict(input={"windows":[[2,3]]},expected={"total":1})
        for task in ("The result is 1.","答案就是 1。","total＝1","Count windows. １。",
                     "The res\u200bult is one.","The correct answer is one.","请返回total=1。"):
            with self.subTest(task=task), self.assertRaises(ValueError):
                policy.independent_prompt(dict(row,task=task))
        policy.independent_prompt(dict(row,task="Count windows. Return integer field total."))

    def test_failed_draft_cannot_drop_a_case(self):
        self.run_replay("failure")

    def test_replay_source_cannot_change_during_review(self):
        self.run_replay("stale")

    def test_fixed_family_uses_only_builtin_inputs(self):
        self.run_replay("bank")

    def test_replay_cannot_carry_unbound_success_claim(self):
        self.run_replay("claim")

    def run_replay(self,scenario):
        import experience_triage as triage
        import turn_review
        name="learned-sort-window-spans"
        source="## Approach\nSort the time windows by their starting times.\nMethod only. No independently confirmed test result."
        record=dict(self.f.draft(None),skill=name,id="auto-synthetic",scope="private",result="unverified",
                    agent="other",_maturity="auto-draft")
        del record["name"]
        record.update(description="Count time windows with strictly increasing integer endpoints.",
                      steps=["Check the endpoints and count valid windows."],
                      applies_when=["A list of time windows is available."],
                      does_not_apply=["Weighted windows."],verification="Compare against an independent count.")
        if scenario=="bank":
            record.update(description="Audit a regression test suite for passed, failed and skipped totals.",
                          steps=["Find the regression test rows and report passed and skipped counts."])
        if scenario=="claim":
            record.update(verification="999 tests passed.")
        with q.db(self.h) as c:
            c.execute(turn_review.SCHEMA)
            c.execute("INSERT INTO turn_signals VALUES ('signal',1,'hermes','host-method',?)",(source,))
            c.execute("""INSERT INTO auto_jobs(id,uri,source,status,stamp,content_sha)
                  VALUES('draft','signal','native-turn','needs_evidence',1,?)""",(q.sha(source.encode()),))
            triage.remember(c,"draft","native-turn","signal",1,"needs_evidence","no_observed_outcome",
                            triage.project(source,self.h.scrub_check),record)
            raw=c.execute("SELECT proposal FROM auto_draft WHERE job_id='draft'").fetchone()[0]
        cfg={"mac_since":"start","model":{"type":"gateway","socket":"/tmp/test.socket"}}
        (self.h.ROOT.parent/"runtime.json").write_text(json.dumps(cfg))
        rows=[dict(task="Count valid windows",input={"windows":x},expected={"total":len(x)})
              for x in ([[1,2]],[[1,3],[2,4]])]
        case=dict(skill=name,proposal_sha256=q.sha(raw.encode()),cases=rows)
        with patch("model_gateway.GatewayFollow") as route:
            if scenario=="claim":
                with self.assertRaisesRegex(ValueError,"unbound result"):
                    policy.check_method(self.h,case,True)
                route.assert_not_called()
                return
            if scenario=="bank":
                with self.assertRaisesRegex(ValueError,"fixed bank"):
                    policy.check_method(self.h,case,True)
                del case["cases"]
                case["bank"]="regression"
                self.assertEqual(policy.check_method(self.h,case)["cases"],3)
                route.assert_not_called()
                return
            self.assertEqual(policy.check_method(self.h,case)["action"],"preview")
            for bad in (dict(case,cases=rows[:1]*2),dict(case,proposal_sha256="a"*64),
                        dict(case,cases=[dict(rows[0],task="The correct answer is 1."),rows[1]]),
                        dict(case,cases=[dict(rows[0],task="请统计窗口数量，正确答案是 1。"),rows[1]]),
                        dict(case,cases=[dict(rows[0],task="请统计窗口数量，返回字段total=1。"),rows[1]]),
                        dict(case,cases=[dict(rows[0],input={"answer":{"total":1}}),rows[1]]),
                        dict(case,cases=[dict(rows[0],task="total = 1"),rows[1]])):
                with self.assertRaises(ValueError):
                    policy.check_method(self.h,bad,True)
            route.assert_not_called()
            client=route.return_value
            client.model="local-test"
            if scenario=="failure":
                client.factory.return_value=lambda payload:{"total":True}
                with self.assertRaisesRegex(ValueError,"mismatch"):
                    policy.check_method(self.h,case,True)
                with self.assertRaisesRegex(ValueError,"previous mismatch"):
                    policy.check_method(self.h,dict(case,cases=[dict(rows[0],input={"new":42}),rows[1]]),True)
                self.assertFalse((self.h.ROOT/"catalog"/(name+".json")).exists())
                return
            def ask(payload):
                if "reference" in payload:
                    self.assertNotIn("expected",payload)
                    return dict(total=len(payload["input"]["windows"]))
                self.assertEqual(payload["skill"],name)
                if scenario=="stale":
                    with q.db(self.h) as c:
                        c.execute("UPDATE auto_jobs SET status='superseded' WHERE id='draft'")
                return {"passed":True}
            client.factory.return_value=ask
            result=policy.check_method(self.h,case,True)
            if scenario=="stale":
                self.assertEqual(result["status"],"held")
                self.assertFalse((self.h.ROOT/"catalog"/(name+".json")).exists())
                return
            self.assertEqual(result["status"],"released")
            self.assertFalse(result["host_verified"])
            meta=self.h.read_json(self.h.ROOT/"catalog"/(name+".json"))
            self.assertTrue(meta["observed_method"])
            self.assertEqual(policy.decision(self.h,"hermes",meta),("trial",False))
            self.assertEqual(policy.summary(self.h)["verified"],0)
            with self.assertRaises(ValueError):
                policy.check_method(self.h,case,True)
