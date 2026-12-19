import pathlib,tempfile,unittest
from types import SimpleNamespace
import trial_rollout as t

class TrialBoundaries(unittest.TestCase):
    def test_requires_marked_private_home(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d).resolve()
            h=SimpleNamespace(ROOT=home.parent/"different-registry",TARGETS={"codex":".agents/skills"},
                              read_json=lambda p: __import__("json").loads(p.read_text()))
            with self.assertRaises((ValueError,OSError)):
                t.target(h,home,"codex")
            marker=home/".skillhub-trial-home.json"
            marker.write_text('{"host":"codex","version":1}')
            marker.chmod(0o600)
            self.assertEqual(t.target(h,home,"codex"),home/".agents/skills")
            marker.chmod(0o644)
            with self.assertRaises(ValueError):
                t.target(h,home,"codex")
    def test_draft_cannot_be_staged_and_trial_tag_must_match(self):
        h=SimpleNamespace(snapshot=lambda *a: ({},None,None))
        meta=dict(isolated_trial=True,scope="private",maturity="auto-draft",evaluation={"passed":True},version="1.0.0")
        self.assertIsNone(t.eligible(h,"learned-demo",meta))
        with self.assertRaises(ValueError):
            t.eligible(h,"learned-demo",dict(meta,maturity="trial"))

    def test_pending_slots_and_missing_answer(self):
        import auto_learn,json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            base=pathlib.Path(d).resolve()
            h=auto_learn.registry()
            h.ROOT=base/"repo"
            catalog=h.ROOT/"catalog"
            catalog.mkdir(parents=True)
            home=base/"pilot"
            home.mkdir(mode=0o700)
            marker=home/".skillhub-trial-home.json"
            marker.write_text('{"host":"codex","version":1}')
            marker.chmod(0o600)
            root=t.target(h,home,"codex")
            ident=t.key(root,"codex")
            name="learned-demo"
            tag="skill-learned-demo-1.0.0"
            slot=root/name/"SKILL.md"
            slot.parent.mkdir(parents=True)
            slot.write_text("specific native release")
            digest=h.digest(h.collect_dir(slot.parent))
            (root/(".hub-"+name+".json")).write_text(h.dump(dict(tag=tag,package_sha256=digest)))
            (catalog/(name+".json")).write_text(h.dump(dict(package_sha256=digest)))
            with t.ledger(h) as db:
                db.execute("CREATE TABLE mac_host_runs(target,skill,tag,digest,basis,state,updated)")
                for i in range(3):
                    row=(ident,"peer"+str(i),"tag"+str(i),digest)
                    db.execute("INSERT INTO native_trials VALUES(?,?,?,?,'installed','verified',1)",row)
                    db.execute("INSERT INTO mac_host_runs VALUES(?,?,?,?,'test','verified',1)",row)
            with patch.object(t,"eligible",return_value=tag),patch.object(h,"sync",return_value="unchanged"):
                with t.ledger(h) as db:
                    db.execute("UPDATE native_trials SET outcome=NULL")
                self.assertEqual(t.stage(h,home,"codex",per_host=True,now=2),[])
                with t.ledger(h) as db:
                    db.execute("UPDATE native_trials SET outcome='verified'")
                self.assertEqual(t.stage(h,home,"codex",per_host=True)[0]["status"],"unchanged")
            (base/"result.json").write_text('{"rows":3}')
            contract=dict(skill=name,tag=tag,package_sha256=digest,trace="trace",expected={"rows":3},
                          checks=[dict(kind="json",file="result.json",expected={"rows":3})])
            (base/"contract").write_text(json.dumps(contract))
            def run(*answers):
                events=[dict(type="thread.started")]
                for cmd,out in (("cat "+str(slot),slot.read_text()),("wc -l audit.csv","3")):
                    events.append(dict(type="item.completed",item=dict(type="command_execution",
                        command=cmd,exit_code=0,aggregated_output=out)))
                events.extend(dict(type="item.completed",item=dict(type="agent_message",text=a)) for a in answers)
                events.append(dict(type="turn.completed"))
                (base/"trace").write_text("\n".join(map(json.dumps,events)))
                return t.outcome(h,home,"codex",name,tag,base,"contract")
            with patch.object(t,"withdraw") as archive:
                with self.assertRaisesRegex(ValueError,"complete"):
                    run()
                with self.assertRaisesRegex(ValueError,"complete"):
                    run('{"rows":3}',"   ")
                archive.assert_not_called()
                with t.ledger(h) as db:
                    self.assertEqual(db.execute("SELECT status,outcome FROM native_trials WHERE skill=?",(name,)).fetchone(),("installed",None))
                self.assertEqual(run('{"rows":3}','{"rows":4}')["status"],"withdrawn")
                archive.assert_called_once()

class OwnedTrial(unittest.TestCase):
    def setUp(self):
        import auto_learn
        self.h=auto_learn.registry()
        self.t=tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        self.root=pathlib.Path(self.t.name).resolve()
        self.h.ROOT=self.root/"repo"
        self.h.ROOT.mkdir()
        self.home=self.root/"pilot"
        self.home.mkdir(mode=0o700)
        marker=self.home/".skillhub-trial-home.json"; marker.write_text('{"host":"codex","version":1}'); marker.chmod(0o600)
        self.skill="learned-example"
        self.tag="skill-"+self.skill+"-1.0.0"
        for args in (("init","-b","main"),("config","user.email","fixture@example.invalid"),("config","user.name","Fixture")):
            self.h.git(*args)
        package=self.h.ROOT/"skills"/self.skill; package.mkdir(parents=True)
        doc=self.h.header(self.skill,"Read a signed audit receipt independently.", "1.0.0")+"\n# Audit record test\n"
        (package/"SKILL.md").write_text(doc)
        digest=self.h.digest(self.h.collect_dir(package))
        catalog=self.h.ROOT/"catalog"; catalog.mkdir()
        (catalog/(self.skill+".json")).write_text(self.h.dump({"name":self.skill,"version":"1.0.0",
            "description":"Read a signed audit receipt independently.","scope":"private","maturity":"trial","isolated_trial":True,
            "evaluation":{"passed":True},"reviewer":"automatic-quality-gate-v1","package_sha256":digest,"evidence":["auto-sample"]}))
        self.h.git("add","catalog","skills"); self.h.git("commit","-m","Isolated trial fixture")
        self.h.git("tag",self.tag)
        self.digest=digest
    def second_home(self,host):
        home=self.root/host
        home.mkdir(mode=0o700)
        marker=home/".skillhub-trial-home.json"
        marker.write_text(self.h.dump(dict(host=host,version=1)))
        marker.chmod(0o600)
        return home

    def test_promotion_releases_slot_on_next_stage(self):
        import usage_tracker as usage
        h=self.h
        (h.ROOT/".git/info/exclude").write_text(".skillhub-state/\n")
        other="learned-next"
        package=h.ROOT/"skills"/other
        package.mkdir()
        description="Read a signed audit receipt independently."
        (package/"SKILL.md").write_text(h.header(other,description,"1.0.0")+"\n# Next audit\n")
        meta=h.read_json(h.ROOT/"catalog"/(self.skill+".json"))
        (h.ROOT/"catalog"/(other+".json")).write_text(h.dump(dict(meta,name=other,
            package_sha256=h.digest(h.collect_dir(package)))))
        h.git("add","catalog","skills")
        h.git("commit","-m","Second fixture")
        h.git("tag","skill-"+other+"-1.0.0")
        root=t.target(h,self.home,"codex")
        self.assertEqual([r["skill"] for r in t.stage(h,self.home,"codex",1)],[self.skill])
        with t.ledger(h) as db:
            db.execute("UPDATE native_trials SET outcome='verified'")
        result=usage.apply_promotions(h,[dict(skill=self.skill,version="1.0.0")],apply=True)
        self.assertEqual(result["promotions"][0]["status"],"promoted to verified")
        rows=t.stage(h,self.home,"codex",1)
        self.assertEqual([(r["skill"],r["status"]) for r in rows],[(self.skill,"promoted"),(other,"install")])
        self.assertFalse((root/self.skill).exists())
        backup,=(root.parent/".skillhub-withdrawn").iterdir()
        t.verify_installed(h,backup,self.skill,self.tag,self.digest)
        self.assertEqual(t.reconcile(h,self.home,"codex"),[])

    def test_exact_targets_and_failure_veto(self):
        h=self.h
        targets=[(self.home,"codex"),(self.second_home("hermes"),"hermes"),
                 (self.second_home("antigravity"),"antigravity")]
        candidate=dict(skill=self.skill,version="1.0.0")
        for home,host in targets:
            t.stage(h,home,host)
            self.assertFalse(t.confirmed(h,[candidate],targets))
            with t.ledger(h) as db:
                db.execute("UPDATE native_trials SET outcome='verified'")
        self.assertEqual(t.confirmed(h,[candidate],targets),[candidate])
        self.assertFalse(t.confirmed(h,[candidate],[]))
        marker=self.home/".skillhub-trial-home.json"
        marker.write_text(h.dump(dict(host="antigravity",version=1)))
        self.assertFalse(t.confirmed(h,[candidate],[(self.home,"antigravity")]))
        with t.ledger(h) as db:
            db.execute("UPDATE native_trials SET outcome='failed' WHERE target=?",
                       (t.key(t.target(h,home,host),host),))
        self.assertFalse(t.confirmed(h,[candidate]))
        self.assertFalse(t.confirmed(h,[candidate],targets[1:2]))
        self.assertEqual(t.reconcile(h,home,host)[0]["status"],"withdrawn")
        self.assertTrue((t.target(h,*targets[1])/self.skill).exists())

    def test_expiry_preserves_edits_and_does_not_restart(self):
        args=self.h,self.home,"codex"
        t.stage(*args,now=100,ttl_seconds=10)
        t.stage(*args,now=109,ttl_seconds=10)
        slot=t.target(*args)/self.skill/"SKILL.md"
        old=slot.read_bytes()
        slot.write_text("edited")
        self.assertIn("blocked",t.reconcile(*args,now=110,ttl_seconds=10)[0]["status"])
        self.assertEqual(slot.read_text(),"edited")
        slot.write_bytes(old)
        self.assertEqual(t.stage(*args,now=111,ttl_seconds=10)[0]["status"],"expired")
        self.assertEqual(t.stage(*args,now=112,ttl_seconds=10),[])
        self.assertFalse(slot.exists())

    def test_stage_retry_and_refuse_hand_edited_copy(self):
        from unittest.mock import patch
        with patch.object(self.h,"sync",side_effect=OSError("transient")):
            self.assertIn("retry",t.stage(self.h,self.home,"codex")[0]["status"])
        self.assertEqual(t.stage(self.h,self.home,"codex")[0]["status"],"install")
        self.assertEqual(t.stage(self.h,self.home,"codex")[0]["status"],"unchanged")
        slot=t.target(self.h,self.home,"codex")/self.skill/"SKILL.md"
        slot.write_text("owner edit")
        with self.assertRaises(ValueError):
            t.withdraw(self.h,slot.parent.parent,self.skill,self.tag,self.digest)
        self.assertEqual(slot.read_text(),"owner edit")
    def test_blocked_failure_stays_failed(self):
        from unittest.mock import patch
        with patch.object(t,"withdraw",side_effect=OSError("busy")):
            with self.assertRaisesRegex(OSError,"busy"):
                self.run_outcomes()
        self.assertEqual(t.confirmed(self.h,[dict(skill=self.skill,version="1.0.0")]),[])
        self.assertEqual(t.reconcile(self.h,self.home,"codex")[0]["status"],"withdrawn")
        self.assertEqual(t.stage(self.h,self.home,"codex"),[])

    def test_read_alone_cannot_promote_and_failed_outcome_withdraws(self):
        self.run_outcomes()

    def run_outcomes(self):
        import json
        self.assertEqual(t.stage(self.h,self.home,"codex")[0]["status"],"install")
        candidate=dict(skill=self.skill,version="1.0.0")
        self.assertEqual(t.confirmed(self.h,[candidate]),[])
        import usage_tracker as usage
        usage.record(self.h,"codex","old-host-run",self.skill,100)
        usage.record(self.h,"hermes","old-host-run",self.skill,101)
        self.assertEqual(usage.apply_promotions(self.h,[candidate])["promotions"][0]["status"],
                         "no verified outcome for this trial version")
        slot=t.target(self.h,self.home,"codex")/self.skill/"SKILL.md"
        scope=self.root
        def event(kind,**fields):
            return {"type":"item.completed","item":{"type":kind,**fields}}
        trace=[{"type":"thread.started"},
               event("command_execution",exit_code=0,command=f"/bin/zsh -lc 'cat {slot}'",aggregated_output=slot.read_text()),
               event("command_execution",exit_code=0,command="wc -l audit.csv",aggregated_output="3"),
               event("agent_message",text='{"rows":3}'),{"type":"turn.completed"}]
        (scope/"native.jsonl").write_text("\n".join(map(json.dumps,trace)))
        (scope/"result.json").write_text('{"rows":3}')
        c=dict(skill=self.skill,tag=self.tag,package_sha256=self.digest,trace="native.jsonl",
               expected={"rows":3},checks=[dict(kind="json",file="result.json",expected={"rows":3})])
        (scope/"contract.json").write_text(json.dumps(c))
        # A matching answer and read assembled from two runs is not an acceptance receipt.
        (scope/"native.jsonl").write_text("\n".join(map(json.dumps,trace+trace)))
        with self.assertRaisesRegex(ValueError,"complete"):
            t.outcome(self.h,self.home,"codex",self.skill,self.tag,scope,"contract.json")
        (scope/"native.jsonl").write_text("\n".join(map(json.dumps,trace)))
        ok=t.outcome(self.h,self.home,"codex",self.skill,self.tag,scope,"contract.json")
        self.assertTrue(ok["task_verified"]); self.assertEqual(t.confirmed(self.h,[candidate]),[candidate])
        self.assertEqual(t.confirmed(self.h,[dict(candidate,version="1.0.1")]),[])
        (scope/"result.json").write_text('{"rows":4}')
        fail=t.outcome(self.h,self.home,"codex",self.skill,self.tag,scope,"contract.json")
        self.assertEqual(fail["status"],"withdrawn")
        self.assertFalse(slot.exists()); self.assertEqual(t.stage(self.h,self.home,"codex"),[])
        self.assertEqual(t.confirmed(self.h,[candidate]),[])
