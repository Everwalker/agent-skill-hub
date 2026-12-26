import json
import unittest
from unittest.mock import Mock, patch
import sqlite3
import time
from contextlib import closing
import ov_roles

import auto_learn as learn
import hub_v3 as q
import mac_checks
import mac_service as service
import test_auto_learn as original
import trial_rollout as trial
import usage_tracker


class MacCycle(unittest.TestCase):
    def setUp(self):
        fixture=original.LearningRoute()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.h=fixture.h
        self.f=fixture
        self.homes=service.pilots(self.h)
        fixture.args.mac_since="2026-12-12T00:00:00Z"
        service.setup(self.h)

    def test_confirmed_missing_preserves_rows_and_reappearing_revision(self):
        from types import SimpleNamespace
        source=SimpleNamespace(identity="same",read=lambda _:None)
        uri=learn.ROOT_URI+"/missing.md"
        listing=lambda _:([(uri,1.0)],False)
        service.state.discover(self.h,"stream",listing,0,source=source.identity)
        with service.state.store(self.h) as c:
            c.execute("UPDATE auto_jobs SET status='dead-letter', attempts=3, error_code='invalid_input'")
        self.assertEqual(service.reconcile_sources(self.h,source),{"not_found":1})
        self.assertEqual(service.inspect_queue(self.h)["counts"],{"source_missing":1})
        service.state.discover(self.h,"stream",listing,0,source=source.identity)
        self.assertEqual(service.inspect_queue(self.h)["counts"],{"discovered":1})

    def test_known_results_are_private_before_three_receipts(self):
        def draft(_):
            obj=original.LearningRoute.draft(self.f,None)
            obj["steps"].append("Count repeated export IDs and detect missing receipts.")
            return obj
        self.f.draft=draft
        self.f.learned("verified_observations",lambda s:"Observed result" in s)
        name=self.f.name
        initial=usage_tracker.managed_meta(self.h)[name]
        self.assertEqual(initial["maturity"],"trial")
        self.assertTrue(initial["isolated_trial"])
        self.assertEqual(learn.publish_managed(self.h,None,approved={}),[])
        tag="skill-"+name+"-1.0.0"
        with q.db(self.h) as c:
            c.execute("INSERT INTO mac_checks VALUES(?,?,?,?,?,?)",
                      (tag,initial["package_sha256"],"reconcile",1,"{}",1))
        import os,sys
        import host_policy,mac_native,test_mac_native
        (q.state(self.h)/"mac.lock").touch()
        host_policy.configure(self.h,self.homes)
        base=self.h.ROOT.parent
        clients=base/".local/bin"
        clients.mkdir(parents=True)
        prompt,data,answer=mac_checks.fixture("reconcile")
        fake=(test_mac_native.FAKE.replace("demo",name)
              .replace(r"""b'{"n": 2}\n'""",repr(data.encode()))
              .replace('{"answer":4}',json.dumps(answer))
              .replace('startswith("Compute")','startswith("Audit")'))
        for home,host in self.homes:
            trial.stage(self.h,home,host)
            client=clients/mac_native._CLIENT[host]
            client.write_text("#!"+sys.executable+"\n"+fake)
            client.chmod(0o700)
        with trial.ledger(self.h) as c:
            c.execute("UPDATE native_trials SET outcome='verified'")
        self.assertEqual(service.promote(self.h,self.homes)["promoted"],0)
        self.assertFalse(trial.verified_current(self.h,initial,self.homes))
        self.assertEqual(host_policy.refresh(self.h,self.homes)["blocked"],3)
        with patch.dict(os.environ,HOME=str(base)):
            for idx,(home,host) in enumerate(self.homes):
                def reserve():
                    return host_policy.reserve(self.h,home,host,initial,"fixed")
                if not idx:
                    undo=reserve()
                    self.assertFalse(hasattr(undo,"ticket"))
                    forged=((undo.run_id,undo.started),prompt)
                    real_outcome=trial.outcome
                    def reserved_fixture(*args,**kwargs):
                        return real_outcome(*args,managed=forged)
                    with patch.object(trial,"outcome",side_effect=reserved_fixture):
                        with self.assertRaisesRegex(ValueError,"missing completed native execution"):
                            mac_native.run(self.h,home,host,name,tag,prompt,data,answer)
                    with self.assertRaisesRegex(ValueError,"managed pilot"):
                        mac_native.run(self.h,home,host,name,tag,prompt,data,answer)
                    self.assertNotEqual(host_policy.decision(self.h,host,initial)[0],"verified")
                    undo()
                    with self.assertRaisesRegex(ValueError,"registered bank"):
                        mac_native.run(self.h,home,host,name,tag,"Compute",'{"n":2}',{"answer":4},before_launch=reserve)
                mac_native.run(self.h,home,host,name,tag,prompt,data,answer,before_launch=reserve)
                self.assertEqual(host_policy.refresh(self.h,self.homes)["updated"],1)
                self.assertEqual(host_policy.decision(self.h,host,initial),("verified",False))
                if idx==2:
                    with trial.ledger(self.h) as c:
                        self.assertEqual(c.execute("SELECT count(DISTINCT run_id) FROM mac_native_receipts").fetchone()[0],3)
                        self.assertEqual(c.execute("SELECT count(*) FROM mac_native_executions WHERE pid>0 AND length(trace_sha256)=64").fetchone()[0],3)
                        c.execute("UPDATE mac_host_runs SET run_id='stale' WHERE target=?",
                                  (trial.key(trial.target(self.h,home,host),host),))
                        self.assertFalse(host_policy.accepted(c,trial.key(trial.target(self.h,home,host),host),
                                                              name,tag,initial["package_sha256"]))
                        c.rollback()
                    with patch.object(mac_checks,"fixture",return_value=(prompt,data,{"answer":4})):
                        self.assertEqual(service.promote(self.h,self.homes)["promoted"],0)
                self.assertEqual(service.promote(self.h,self.homes)["promoted"],int(idx==2))
        self.assertEqual(usage_tracker.managed_meta(self.h)[name]["maturity"],"verified")
        for home,host in self.homes:
            trial.reconcile(self.h,home,host)
        with trial.ledger(self.h) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM mac_verified").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM native_trials WHERE status='installed'").fetchone()[0],0)
        self.assertEqual(service.promote(self.h,self.homes)["promoted"],0)
        tag="skill-"+name+"-"+usage_tracker.managed_meta(self.h)[name]["version"]
        body=dict(target_uri=self.h.PRIVATE,wait=True,data=self.h.snapshot(tag,name)[1]["SKILL.md"].decode())
        with patch.object(learn,"registry",return_value=self.h):
            ov_roles.authorize_write(name,body)
            with self.assertRaises(ValueError):
                ov_roles.authorize_write(name,dict(body,data=body["data"]+"other"))
        (q.state(self.h)/"mac.lock").touch()
        meta=self.h.snapshot(tag,name)[0]
        self.h.check_distribution(meta,tag)
        from types import SimpleNamespace
        from pathlib import Path
        home=self.h.ROOT.parent/"client-home"
        options=SimpleNamespace(sync_native=["codex","antigravity"],sync_hermes_home=None)
        with patch.object(Path,"home",return_value=home):
            for agent in options.sync_native:
                self.h.sync(SimpleNamespace(tag=tag,name=name,project=None,agent=agent,
                                           hermes_home=None,replace=False,apply=True))
        custom=home/self.h.TARGETS["antigravity"]/name/"SKILL.md"
        custom.write_text("owner edit")
        with trial.ledger(self.h) as c:
            c.execute("UPDATE native_trials SET outcome='failed' WHERE skill=?",(name,))
        with self.assertRaisesRegex(ValueError,"suspended"):
            self.h.check_distribution(meta,tag)
        with patch.object(learn,"registry",return_value=self.h),self.assertRaises(ValueError):
            ov_roles.authorize_write(name,body)
        with patch.object(Path,"home",return_value=home):
            first=service.distribute(self.h,options,None)
            repeat=service.distribute(self.h,options,None)
        self.assertEqual((first["archived"],first["archive_conflicts"],repeat["archived"]),(1,1,0))
        self.assertFalse((home/self.h.TARGETS["codex"]/name).exists())
        self.assertEqual(custom.read_text(),"owner edit")

    def test_role_boundaries(self):
        api=Mock()
        uri=learn.ROOT_URI+"/demo.md"
        ov_roles.dispatch(api,"READER","GET","content/read",dict(uri=uri))
        ov_roles.dispatch(api,"PUBLISHER","GET","content/read",dict(uri=self.h.PRIVATE+"/learned-demo/SKILL.md"))
        with self.assertRaises(ValueError):
            ov_roles.dispatch(api,"PUBLISHER","GET","content/read",dict(uri=uri))
        with self.assertRaises(ValueError):
            ov_roles.dispatch(api,"READER","PUT","skills/learned-demo",body={})
        with self.assertRaises(ValueError):
            ov_roles.dispatch(api,"PUBLISHER","PUT","skills/learned-demo",body={})
        self.assertEqual(api.call.call_count,2)

    def test_unconfirmed_method_is_draft_even_if_curator_promotes(self):
        turn=service.turn_review
        ident="a"*64
        with q.db(self.h) as c:
            c.execute(turn.SCHEMA)
            c.execute(turn.INSERT,(ident,time.time(),"codex","host-method",self.f.EXPERIENCE))
        turn.discover(service.state,self.h,0)
        job,uri,stamp=service.state.due(self.h,0,source="native-turn")[0]
        def curator(req):
            num=next(r["line"] for r in req["experience_lines"] if "Observed result" in r["text"])
            return dict(route="candidate",reason="verified_observations",evidence_lines=[num],
                        procedure=self.f.draft(req))
        result=learn.process(self.h,turn.Reader(self.h,q),uri,stamp,curator,None,None,self.f.args,job)
        self.assertEqual(result["status"],"needs_evidence")
        self.assertEqual(service.private_drafts(self.h)["count"],1)
        self.assertFalse(learn.catalog(self.h))

    def test_missing_and_superseded_drafts_remain_in_history(self):
        uri=learn.ROOT_URI+"/receipts.md"
        reader=Mock(identity="fixture-source")
        reader.read.return_value=None
        self.f.learned("verified_observations",lambda s:"export batch" in s)
        with service.state.store(self.h) as c:
            job=c.execute("SELECT job_id FROM auto_draft").fetchone()[0]
            c.execute("INSERT INTO auto_jobs(id,uri,stamp,status,source) VALUES (?,?,1,'needs_evidence',?)",
                      (job,uri,reader.identity))
        self.assertEqual(service.private_drafts(self.h)["count"],1)
        draft,=(q.state(self.h)/"drafts").glob("*/*/SKILL.md")
        original=draft.read_bytes()
        service.reconcile_sources(self.h,reader,set())
        service.reconcile_sources(self.h,reader,set())
        self.assertEqual(reader.read.call_count,1)
        summary=service.private_drafts(self.h)
        self.assertEqual(summary["source_missing"],1)
        self.assertEqual(summary["archived"],1)
        self.assertFalse(draft.exists())
        archived,=(q.state(self.h)/"draft-archive").glob("*/*/SKILL.md")
        self.assertEqual(archived.read_bytes(),original)
        service.reconcile_sources(self.h,reader,{uri})
        self.assertEqual(service.private_drafts(self.h)["count"],1)
        self.assertEqual(draft.read_bytes(),original)
        self.assertFalse(archived.exists())
        with service.state.store(self.h) as c:
            c.execute("INSERT INTO auto_jobs(id,uri,stamp,status,source) VALUES ('later',?,2,'not_reusable',?)",
                      (uri,reader.identity))
        self.assertEqual(service.private_drafts(self.h)["superseded"],1)

    def test_warnings_require_a_config_defect_or_active_loss(self):
        root=self.h.ROOT.parent
        for agent,path in (("codex",".codex/hooks.json"),("antigravity",".gemini/config/hooks.json")):
            target=root/path
            target.parent.mkdir(parents=True,exist_ok=True)
            hook=dict(type="command",command="python DailyAdapter/daily.py hook "+agent)
            cfg={k:[hook] for k in ("SessionStart","Stop")}
            target.write_text(json.dumps({"hooks":{k:[{"hooks":v}] for k,v in cfg.items()}}
                                         if agent=="codex" else {"agent-skill-hub":cfg}))
        self.assertEqual(service.host_status(root,1000)[1],[])
        target.write_text(json.dumps(cfg))
        self.assertIn("antigravity_hooks",service.host_status(root,1000)[1])
        db=root/"Library/Application Support/AgentSkillHub/Daily/daily.sqlite3"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as c,c:
            c.execute("CREATE TABLE handoff_stats(day,agent,event,count,last_at)")
            c.execute("INSERT INTO handoff_stats VALUES(0,'codex','staged',1,100)")
        self.assertIn("codex_unconfirmed_handoff",service.host_status(root,1000)[1])

    def test_no_matching_oracle_cannot_publish(self):
        self.f.learned("verified_observations",lambda s:"Observed result" in s)
        meta=usage_tracker.managed_meta(self.h)[self.f.name]
        self.assertEqual(meta["maturity"],"auto-draft")
        self.assertEqual(learn.publish_managed(self.h,None,approved={}),[])

    def test_unknown_outcomes_remain_unregistered(self):
        self.f.learned("verified_observations",lambda s:"export batch" in s)
        self.assertEqual(service.private_drafts(self.h),{"count":1,"blocked":0,"archived":0})
        draft,=(q.state(self.h)/"drafts").glob("*/*/SKILL.md")
        self.assertEqual(self.h.skill_maturity(draft.read_bytes()),"auto-draft")
        self.assertEqual(learn.catalog(self.h),{})
        self.assertEqual(service.private_drafts(self.h)["count"],1)

    def test_machine_comparison_rejects_ties_and_selects_measurable_gain(self):
        for kind in ("balance","reconcile","regression"):
            correct={mac_checks.fixture(kind,i)[1]:mac_checks.fixture(kind,i)[2] for i in range(3)}
            def respond(req):
                return correct[json.dumps(req["input"],sort_keys=True)]
            self.assertFalse(mac_checks.assessment(kind,"new",None,respond)["passed"])
            self.assertTrue(mac_checks.assessment(kind,"new","old",lambda r:respond(r)
                            if r["reference"]=="new" else {"status":"unknown"})["passed"])

    def test_failure_visible_and_other_stages_continue(self):
        health=service.Health(self.h)
        def down():
            raise q.Offline("not logged")
        for _ in range(2):
            health.stage("learning",down)
        health.stage("usage",lambda:{"loads":0})
        self.assertEqual(health.data["learning"]["consecutive"],2)
        self.assertNotIn("not logged",health.path.read_text())
        self.assertIn("last_ok",health.data["usage"])
        health.stage("learning",lambda:{})
        self.assertEqual(health.data["learning"]["consecutive"],0)
