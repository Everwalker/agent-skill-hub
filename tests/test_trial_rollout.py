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
            "scope":"private","maturity":"trial","isolated_trial":True,
            "evaluation":{"passed":True},"reviewer":"automatic-quality-gate-v1","package_sha256":digest,"evidence":["auto-sample"]}))
        self.h.git("add","catalog","skills"); self.h.git("commit","-m","Isolated trial fixture")
        self.h.git("tag",self.tag)
        self.digest=digest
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
    def test_read_alone_cannot_promote_and_failed_outcome_withdraws(self):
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
