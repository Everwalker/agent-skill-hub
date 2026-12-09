import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime,timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import hub_v3 as q

import auto_learn as a

class Selection(unittest.TestCase):
    def test_forward_watermark_and_identity(self):
        api=Mock(user="owner")
        def e(name,stamp,owner="owner"):
            return dict(uri=f"viking://user/{owner}/memories/experiences/{name}",rel_path=name,
                        size=10,isDir=False,modTime=stamp)
        api.call.return_value=[
            e("valid.md","2030-01-01T00:00:01Z"),e("old.md","2029-01-01T00:00:00Z"),
            e("outside.md","2030-01-01T00:00:01Z","unrelated"),
            e(".overview.md","2030-01-01T00:00:01Z")]
        t=a.epoch("2030-01-01T00:00:00Z")
        self.assertEqual(a.fresh(api,t,t+5),[(a.ROOT_URI+"/valid.md",t+1)])

    def test_safe_missing_prefix_is_normalized(self):
        h=a.registry()
        self.assertEqual(a.private_name(h,"quartz-audit"),"learned-quartz-audit")
        self.assertEqual(a.private_name(h,"learned-quartz-audit"),"learned-quartz-audit")
        with self.assertRaises(ValueError):
            a.private_name(h,"../other")

    def test_hermes_sync_requires_exact_private_readback(self):
        h=Mock(PRIVATE="viking://~/skills")
        h.sync.return_value="install: /fixture"
        release=SimpleNamespace(scope="private",name="learned-example",tag="skill-learned-example-1.0.0")
        home="/fixture/default-hermes"
        result={"status":"verified","tag":release.tag,"uri":"viking://~/skills/learned-example/SKILL.md"}
        self.assertEqual(a.sync_verified_hermes(h,release,result,home),"install")
        call=h.sync.call_args.args[0]
        self.assertEqual((call.agent,call.hermes_home,call.apply,call.replace),("hermes",home,True,True))
        for wrong in (dict(result,tag="unknown"),dict(result,status="blocked"),dict(result,uri="viking://agent/skills/learned-example/SKILL.md")):
            with self.assertRaises(ValueError):
                a.sync_verified_hermes(h,release,wrong,home)
        self.assertEqual(h.sync.call_count,1)

    def test_reject_incomplete_or_nonobjective_suite(self):
        h=a.registry()
        def sample():
            return [dict(id=k,kind=k,task=k+" test",expected={"used_skill":k!="negative","result":"ok"})
                    for k in ("positive","boundary","negative")]
        self.assertEqual(len(a.replay_suite(h,sample())),3)
        bad=sample(); bad[-1]["expected"]["result"]=[]
        with self.assertRaises(ValueError):
            a.replay_suite(h,bad)
        bad=sample(); bad[-1]["task"]=bad[0]["task"]
        with self.assertRaises(ValueError):
            a.replay_suite(h,bad)

class LearningRoute(unittest.TestCase):
    """The learner accepts any local model route and carries Experience maturity into the release."""

    EXPERIENCE = """# Imported notes

## Situation
The export batch wrote one receipt per copied item list under /Users/owner/exports.

## Approach
Compared the copied item count with the durable receipt total for each archived batch.
Observed result: 12 receipts matched the copied lists.

## Steps
1. Read the copied item list and the receipt total with wc -l.
2. Compare the two counts and report one disposition.

## Reflect
The two counts agreed for every archived batch in the run.
"""

    FROZEN = """# Imported notes

## Situation
A frozen export batch kept its receipts under /Users/owner/frozen.

## Approach
Compared only the receipts written after the freeze with the copied item list.

## Steps
1. List the receipts written after the freeze and keep their order.
2. Compare only those receipts with the copied item list.

## Reflect
The frozen totals agreed for every batch written after the freeze.
"""

    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.hub=Path(temp.name).resolve()
        self.h=a.registry()
        self.h.ROOT=self.hub
        for part in ("skills","catalog"):
            (self.hub/part).mkdir()
        (self.hub/".gitignore").write_text("/.skillhub-state/"+chr(10))
        def git(*args):
            p=subprocess.run(["git","-C",str(self.hub),*args],capture_output=True,text=True)
            if p.returncode:
                raise AssertionError((args,p.stderr))
            return p.stdout
        self.git=git
        git("init","-b","main")
        git("config","user.name","Fixture")
        git("config","user.email","fixture@localhost")
        git("config","commit.gpgsign","false")
        (self.hub/"README.md").write_text("governed fixture hub")
        git("add","--",".gitignore","README.md")
        git("commit","--no-gpg-sign","-m","Register the fixture hub")
        self.args=SimpleNamespace(endpoint="http://127.0.0.1:4321/v1/chat/completions",
            model="omlx/Any-Model",gate_mode="quality",update_mode="rewrite",
            model_factory=lambda *_:lambda payload:None,quality_reviewer=None,duplicate_reviewer=None)
        self.name="learned-receipt-count-check"

    def draft(self,request):
        return {"name":"receipt-count-check",
            "description":"Reconcile a copied item list against the durable receipt total.",
            "goal":"Report one disposition that the receipts support.",
            "steps":["Read the copied item list and the receipt total with wc -l.",
                     "Compare the two counts and report one disposition."],
            "verification":"The reported disposition matches the durable receipt total.",
            "applies_when":["The task supplies a copied export list and its receipts."],
            "does_not_apply":["Not for tasks that alter a source or operating state."]}

    def learned(self,reason,cite):
        def curator(request):
            lines=[item["line"] for item in request["experience_lines"] if cite(item["text"])]
            return {"route":"candidate","reason":reason,"evidence_lines":lines,
                    "procedure":self.draft(request)}
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=self.EXPERIENCE
        return a.process(self.h,api,a.ROOT_URI+"/receipts.md",1_800_000_000,
                         curator,None,None,self.args)

    def skill_text(self):
        return (self.hub/"skills"/self.name/"SKILL.md").read_text()

    def test_structured_experience_releases_a_draft_with_maturity(self):
        result=self.learned("structured_experience",lambda text:"durable receipt total" in text)
        self.assertEqual(result["status"],"released")
        meta=self.h.read_json(self.hub/"catalog"/(self.name+".json"))
        self.assertEqual((meta["reviewer"],meta["maturity"],meta["evaluation"]["type"]),
                         ("automatic-quality-gate-v1","auto-draft","quality-gate-v1"))
        self.assertIn('  maturity: "auto-draft"',self.skill_text())
        self.assertEqual(self.h.skill_maturity(self.skill_text().encode()),"auto-draft")
        self.assertIn("wc -l",self.skill_text())

    def test_observed_measurement_releases_a_verified_skill(self):
        result=self.learned("verified_observations",lambda text:"Observed result" in text)
        self.assertEqual(result["status"],"released")
        meta=self.h.read_json(self.hub/"catalog"/(self.name+".json"))
        self.assertEqual((meta["reviewer"],meta["maturity"]),("automatic-quality-gate-v1","verified"))
        self.assertNotIn("  maturity:",self.skill_text())
        self.assertIsNone(self.h.skill_maturity(self.skill_text().encode()))

    def test_semantic_merge_patches_the_canonical_skill(self):
        """A near-duplicate proposal folds into the released skill instead of opening a second one."""
        self.learned("structured_experience",lambda text:"durable receipt total" in text)
        self.args.duplicate_reviewer=lambda payload:{"merge_into":self.name}
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=self.FROZEN
        api.search.return_value={"root_uri":self.h.PRIVATE,
            "skills":[{"name":self.name,"uri":self.h.PRIVATE+"/"+self.name,
                       "skill_md_uri":self.h.PRIVATE+"/"+self.name+"/SKILL.md"}]}
        def curator(request):
            lines=[item["line"] for item in request["experience_lines"]
                   if "written after the freeze" in item["text"]]
            return {"route":"candidate","reason":"structured_experience","evidence_lines":lines,
                    "procedure":{"name":"frozen-receipt-check",
                        "description":"Compare only the receipts written after the freeze with the copied list.",
                        "goal":"Report one disposition for the frozen batch.",
                        "steps":["List the receipts written after the freeze and keep their order.",
                                 "Compare only those receipts with the copied item list."],
                        "verification":"The disposition equals the frozen receipt total.",
                        "applies_when":["A frozen export batch has receipts written after the freeze."],
                        "does_not_apply":["Not for tasks that alter a source or operating state."]}}
        result=a.process(self.h,api,a.ROOT_URI+"/frozen.md",1_800_000_001,curator,None,None,self.args)
        self.assertEqual((result["skill"],result["status"]),(self.name,"released"))
        meta=self.h.read_json(self.hub/"catalog"/(self.name+".json"))
        self.assertEqual((meta["version"],len(meta["evidence"])),("1.0.1",2))
        text=self.skill_text()
        self.assertIn("List the receipts written after the freeze",text)
        self.assertNotIn("wc -l",text)

    def test_hypothetical_steps_are_downgraded_and_never_released(self):
        """A purely hypothetical citation cannot reach publication, even with a full draft."""
        def curator(request):
            lines=[item["line"] for item in request["experience_lines"] if "not run" in item["text"]]
            return {"route":"candidate","reason":"structured_experience","evidence_lines":lines,
                    "procedure":self.draft(request)}
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value="""## Situation
The export batch may need a receipt check.

## Approach
The comparison was not run and its outcome is unverified.
"""
        result=a.process(self.h,api,a.ROOT_URI+"/maybe.md",1_800_000_000,curator,None,None,self.args)
        self.assertEqual((result["status"],result["reason"]),("needs_evidence","no_observed_outcome"))
        self.assertFalse((self.hub/"catalog"/(self.name+".json")).exists())

    def test_quality_gate_wires_one_extra_model_reviewer(self):
        asked=[]
        def factory(endpoint,model,timeout,system,max_tokens):
            asked.append(system)
            return lambda payload:{"passed":True,"reason":"clear"}
        quality=SimpleNamespace(endpoint=self.args.endpoint,model=self.args.model,gate_mode="quality")
        self.assertEqual(len(a.model_prompts(quality,factory)),3)
        self.assertIsNotNone(quality.quality_reviewer)
        self.assertEqual(len(asked),5)
        replay=SimpleNamespace(endpoint=self.args.endpoint,model=self.args.model,gate_mode="replay")
        asked.clear()
        a.model_prompts(replay,factory)
        self.assertIsNone(replay.quality_reviewer)
        self.assertEqual(len(asked),4)

    def test_catalog_lists_quality_gated_private_releases(self):
        def write(name,reviewer):
            (self.hub/"catalog"/(name+".json")).write_text(json.dumps(
                {"name":name,"version":"1.0.0","scope":"private","reviewer":reviewer,
                 "description":"Reconcile a copied item list against the durable receipt total."}))
        write("learned-draft-sample","automatic-quality-gate-v1")
        write("learned-externally","Native Hermes review")
        self.assertEqual(list(a.catalog(self.h)),["learned-draft-sample"])

    def test_direct_route_accepts_any_loopback_endpoint(self):
        self.assertTrue(callable(q.json_oracle("http://127.0.0.1:4321/v1/chat/completions",
                                               "omlx/Any-Model",5,"policy",8)))
        for endpoint,model in (("https://127.0.0.1:4321/v1/chat/completions","omlx/Any-Model"),
                ("http://model.example.invalid/v1/chat/completions","omlx/Any-Model"),
                ("http://127.0.0.1:4321/v1/completions","omlx/Any-Model"),
                ("http://127.0.0.1:4321/v1/chat/completions?profile=1","omlx/Any-Model"),
                ("http://127.0.0.1:4321/v1/chat/completions","omlx/Any Model")):
            with self.assertRaises(ValueError):
                q.json_oracle(endpoint,model,5,"policy",8)

    def test_main_checks_the_model_route_before_openviking(self):
        def run(*extra):
            argv=["auto_learn.py","--since","2030-01-01T00:00:00Z"]+list(extra)
            env={"SKILLHUB_OV_URL":"","SKILLHUB_OV_READER_KEY":"","SKILLHUB_OV_PUBLISHER_KEY":""}
            with patch.object(sys,"argv",argv), patch.dict(os.environ,env):
                a.main()
        with self.assertRaises(ValueError) as caught:
            run("--endpoint","https://model.example.invalid/v1/chat/completions","--model","omlx/Any-Model")
        self.assertIn("loopback",str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            run("--endpoint","http://127.0.0.1:4321/v1/chat/completions","--model","omlx/Any-Model")
        self.assertIn("OpenViking",str(caught.exception))

    def test_v2_runtime_dispatch_and_skillctl_wiring(self):
        import provision_runtime, runtime_dispatch
        for mod in ("skill_reviewer.py","hermes_bridge.py","usage_tracker.py","backlog_seed.py"):
            self.assertIn(mod,provision_runtime.PROGRAMS)
        cfg={"version":1,"workflow":"automatic","since":"2030-01-01T00:00:00Z",
             "model":{"type":"local","endpoint":"http://127.0.0.1:8000/v1/chat/completions","name":"omlx/Qwen3.8"},
             "gate_mode":"quality","reviewer":"standalone","update_mode":"rewrite",
             "ingest_hermes_home":"/tmp/hermes","scan_usage":True,"promote_by_usage":True,
             "targets":[{"type":"openviking-private"},{"type":"codex"}]}
        argv=runtime_dispatch.command(self.hub,cfg)
        for flag in ("--gate-mode","--reviewer","--update-mode","--ingest-hermes-home","--scan-usage","--promote-by-usage"):
            self.assertIn(flag,argv)
        for subcmd in ("hermes-ingest","usage-report","ov-seed"):
            p=subprocess.run([sys.executable,str(self.hub/"skillctl"),subcmd,"--help"],capture_output=True,text=True)
            if not (self.hub/"skillctl").exists():
                p=subprocess.run([sys.executable,str(Path(a.__file__).resolve().with_name("skillctl")),subcmd,"--help"],capture_output=True,text=True)
            self.assertEqual(p.returncode,0,p.stderr)

if __name__=="__main__":
    unittest.main()
