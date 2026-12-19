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
    def test_observation_provenance_is_revision_local(self):
        for enabled,reviewed,reason,family in (
                                        (False,True,"verified_observations","reconcile"),
                                        (True,True,"verified_observations",None),
                                        (False,True,"verified_observations",None),
                                        (True,False,"verified_observations",None),
                                        (True,True,"structured_experience",None)):
            with self.subTest(enabled=enabled,reviewed=reviewed,reason=reason), tempfile.TemporaryDirectory() as root:
                fixture=LearningRoute()
                if family:
                    fixture.draft=lambda req:dict(LearningRoute.draft(fixture,req),steps=[
                        "Identify missing receipts.", "Compare export identifiers to receipt identifiers."])
                fixture.h=h=a.registry()
                fixture.hub=h.ROOT=Path(root)
                (h.ROOT/"catalog").mkdir()
                (h.ROOT/"skills").mkdir()
                h.git=Mock(side_effect=lambda cmd,*args,**kwargs: {
                    "symbolic-ref":"main","status":""}.get(cmd,SimpleNamespace(returncode=1)))
                h.snapshot=Mock()
                fixture.args=SimpleNamespace(mac_since=1,model="fixture",endpoint="http://127.0.0.1:9",
                    model_factory=lambda *_:lambda payload:None,
                    quality_reviewer=(lambda _:{"passed":True}) if reviewed else None)
                with patch.dict(sys.modules,host_policy=SimpleNamespace(enabled=lambda _:enabled)):
                    result=fixture.learned(reason,lambda text:"Observed result" in text)
                self.assertEqual(result["status"],"released")
                meta=h.read_json(next((h.ROOT/"catalog").glob("*.json")))
                verified=reason=="verified_observations"
                self.assertEqual(meta.get("observed_method",False),verified and reviewed)
                trial=verified and (enabled or bool(family))
                self.assertEqual(meta.get("isolated_trial",False),trial)
                self.assertEqual(meta["maturity"],"trial" if trial else "auto-draft")
                self.assertEqual(meta.get("task_family"),family)
                with q.db(h) as c:
                    note=json.loads(c.execute("SELECT note FROM q").fetchone()[0])
                for key in ("observed_method","task_family"):
                    with self.assertRaises(ValueError):
                        q.normalize(h,dict(note,**{key:True}))
                if family:
                    h.snapshot.return_value=(meta,{"SKILL.md":(h.ROOT/"skills"/note["skill"]/"SKILL.md").read_bytes()},"v1")
                    q.enqueue(h,dict(note,id="new-note",steps=["Compare the receipts in original order."]))
                    with q.db(h) as c:
                        row=c.execute("SELECT id,hash,note,project FROM q WHERE id='new-note'").fetchone()
                    fixture.args.apply=True
                    fixture.args.gate_mode="quality"
                    self.assertEqual(q.process(h,row,fixture.args,None)[0],"released")
                    updated=h.read_json(next((h.ROOT/"catalog").glob("*.json")))
                    self.assertTrue({"observed_method","task_family"}.isdisjoint(updated))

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
        root=Path(temp.name).resolve()
        self.hub=root/"hub"
        self.hub.mkdir()
        # One disposable Hermes profile outside the hub, so no real agent home is ever read.
        self.hermes=root/"hermes-profile"
        (self.hermes/"skills").mkdir(parents=True)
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
            model_factory=lambda *_:lambda payload:None,quality_reviewer=lambda _:{"passed":True},duplicate_reviewer=None)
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
        api.experience.return_value=api.memory.return_value=self.EXPERIENCE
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
        """A near-duplicate proposal folds into the released skill instead of opening a second one.

        merge_into names one more condition for the same procedure, so the canonical steps that the
        reviewer still judged applicable stay in the released text and the new step is added."""
        self.learned("structured_experience",lambda text:"durable receipt total" in text)
        self.args.duplicate_reviewer=lambda payload:{"merge_into":self.name}
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=api.memory.return_value=self.FROZEN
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
        for kept in ("Read the copied item list and the receipt total with wc -l.",
                     "Compare the two counts and report one disposition.",
                     "Reconcile a copied item list against the durable receipt total."):
            self.assertIn(kept,text)
        for added in ("List the receipts written after the freeze and keep their order.",
                      "Compare only those receipts with the copied item list."):
            self.assertIn(added,text)
        # The same canonical skill is patched in place, so no second learned package appears.
        self.assertEqual([p.stem for p in (self.hub/"catalog").glob("learned-*.json")],[self.name])

    RELEASED_STEPS=("Read the copied item list and the receipt total with wc -l.",
                    "Compare the two counts and report one disposition.")

    def frozen_curator(self,request):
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

    def frozen_reader(self,search=None):
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=api.memory.return_value=self.FROZEN
        if search is not None:
            api.search.return_value=search
        return api

    def candidate(self,name):
        return {"root_uri":self.h.PRIVATE,
            "skills":[{"name":name,"uri":self.h.PRIVATE+"/"+name,
                       "skill_md_uri":self.h.PRIVATE+"/"+name+"/SKILL.md"}]}

    def cycle(self,event,uri,ts,api):
        """One learner cycle, including the retry bookkeeping main() keeps around process()."""
        result=a.process(self.h,api,uri,ts,self.frozen_curator,None,None,self.args,event)
        state=(result or {}).get("status","done")
        if state=="waiting":
            state=a.ls.retry(self.h,event,"inference_unavailable")
        elif state!="awaiting_feedback":
            a.ls.mark(self.h,event,state)
        return result,state

    def run_main(self,*extra):
        argv=["auto_learn.py","--since","2030-01-01T00:00:00Z",
              "--endpoint","http://127.0.0.1:4321/v1/chat/completions",
              "--model","omlx/Any-Model"]+list(extra)
        env={"SKILLHUB_OV_URL":"","SKILLHUB_OV_READER_KEY":"","SKILLHUB_OV_PUBLISHER_KEY":""}
        with patch.object(sys,"argv",argv), patch.dict(os.environ,env):
            a.main()

    def test_an_alias_cannot_rewrite_the_canonical_release_it_stands_for(self):
        """A learned name reserved as an alias resolves to its release and may only grow it."""
        import skill_governance as sg
        self.learned("structured_experience",lambda text:"durable receipt total" in text)
        sg.merge_alias(self.h,"learned-frozen-receipt-check",self.name)
        result=a.process(self.h,self.frozen_reader(),a.ROOT_URI+"/frozen.md",1_800_000_001,
                         self.frozen_curator,None,None,self.args)
        self.assertEqual((result["skill"],result["status"]),(self.name,"released"))
        text=self.skill_text()
        for kept in (*self.RELEASED_STEPS,
                     "Reconcile a copied item list against the durable receipt total."):
            self.assertIn(kept,text)
        self.assertIn("List the receipts written after the freeze and keep their order.",text)
        self.assertEqual([p.stem for p in (self.hub/"catalog").glob("learned-*.json")],[self.name])

    def test_a_waiting_merge_keeps_its_append_decision_in_the_next_cycle(self):
        """The merge mode belongs to the queued evidence, so an outage retry cannot rewrite steps."""
        self.learned("structured_experience",lambda text:"durable receipt total" in text)
        self.args.duplicate_reviewer=lambda payload:{"merge_into":self.name}
        def outage(payload):
            raise q.Offline("model gateway down")
        self.args.quality_reviewer=outage
        uri,ts=a.ROOT_URI+"/frozen.md",1_800_000_001
        event=a.ls.key(uri,ts,"fixture-source")
        with a.ls.store(self.h) as c:
            c.execute("INSERT OR IGNORE INTO auto_jobs(id,uri,stamp,source) VALUES (?,?,?,?)",
                      (event,uri,ts,"fixture-source"))
        api=self.frozen_reader(self.candidate(self.name))
        first,first_job=self.cycle(event,uri,ts,api)
        self.assertEqual((first["skill"],first["status"],first_job),(self.name,"waiting","retry"))
        with q.db(self.h) as c:
            waiting=[json.loads(note) for status,note in
                     c.execute("SELECT status,note FROM q WHERE status='waiting'").fetchall()]
        self.assertTrue(waiting and all(note.get("_update_mode")=="append" for note in waiting))
        self.args.quality_reviewer=lambda _:{"passed":True}
        second,second_job=self.cycle(event,uri,ts,api)
        self.assertEqual((second["skill"],second["status"],second_job),
                         (self.name,"released","released"))
        text=self.skill_text()
        for kept in (*self.RELEASED_STEPS,
                     "Reconcile a copied item list against the durable receipt total."):
            self.assertIn(kept,text)
        self.assertIn("List the receipts written after the freeze and keep their order.",text)
        self.assertEqual(self.h.read_json(self.hub/"catalog"/(self.name+".json"))["version"],"1.0.1")

    def test_hermes_ingest_receives_the_draft_publishing_choice(self):
        """--publish-drafts must reach the Hermes bridge, not only the managed publisher."""
        import hermes_bridge
        asked=[]
        def ingest(h,home,publisher,sync_clients,apply,include_drafts):
            asked.append({"home":str(home),"publisher":publisher,"sync_clients":sync_clients,
                          "apply":apply,"include_drafts":include_drafts})
            return []
        with patch.object(hermes_bridge,"ingest_cycle",ingest), \
             patch.object(a.ov,"api_from_env",lambda kind:SimpleNamespace(identity="fixture-reader")), \
             patch.object(a.ls,"discover",lambda *args,**kwargs:None), \
             patch.object(a.ls,"due",lambda *args,**kwargs:[]), \
             patch.object(a.turn_review,"discover",lambda *args:None), \
             patch.object(a.turn_review,"Reader",lambda *args:SimpleNamespace(identity="native-turn")):
            self.run_main("--ingest-hermes-home",str(self.hermes))
            self.run_main("--ingest-hermes-home",str(self.hermes),"--publish-drafts")
        self.assertEqual([row["include_drafts"] for row in asked],[False,True])
        self.assertEqual({row["home"] for row in asked},{str(self.hermes)})
        self.assertTrue(all(row["apply"] and row["publisher"] is None and row["sync_clients"]==()
                            for row in asked))

    def test_hypothetical_steps_are_downgraded_and_never_released(self):
        """A purely hypothetical citation cannot reach publication, even with a full draft."""
        def curator(request):
            lines=[item["line"] for item in request["experience_lines"] if "not run" in item["text"]]
            return {"route":"candidate","reason":"structured_experience","evidence_lines":lines,
                    "procedure":self.draft(request)}
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=api.memory.return_value="""## Situation
The export batch may need a receipt check.

## Approach
The comparison was not run and its outcome is unverified.
"""
        result=a.process(self.h,api,a.ROOT_URI+"/maybe.md",1_800_000_000,curator,None,None,self.args)
        self.assertEqual((result["status"],result["reason"]),("needs_evidence","no_observed_outcome"))
        self.assertFalse((self.hub/"catalog"/(self.name+".json")).exists())

    def test_seeded_memory_is_read_through_the_memory_route(self):
        """A backlog job may name a preference memory, so the learner asks for a memory read."""
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=api.memory.return_value=self.EXPERIENCE
        def curator(request):
            lines=[item["line"] for item in request["experience_lines"]
                   if "durable receipt total" in item["text"]]
            return {"route":"candidate","reason":"structured_experience","evidence_lines":lines,
                    "procedure":self.draft(request)}
        result=a.process(self.h,api,a.ROOT_URI+"/receipts.md",1_800_000_000,
                         curator,None,None,self.args)
        self.assertEqual(result["status"],"released")
        api.memory.assert_called_once_with(a.ROOT_URI+"/receipts.md")
        self.assertFalse(api.experience.called)

    def test_a_reader_without_the_memory_route_still_reads_experience(self):
        """The native turn reader only exposes experience(); it keeps working unchanged."""
        reader=SimpleNamespace(user="owner",identity="fixture-source",
                               experience=lambda uri:self.EXPERIENCE)
        def curator(request):
            lines=[item["line"] for item in request["experience_lines"]
                   if "durable receipt total" in item["text"]]
            return {"route":"candidate","reason":"structured_experience","evidence_lines":lines,
                    "procedure":self.draft(request)}
        result=a.process(self.h,reader,a.ROOT_URI+"/receipts.md",1_800_000_000,
                         curator,None,None,self.args)
        self.assertEqual(result["status"],"released")
        self.assertIn("wc -l",self.skill_text())

    def test_quality_gated_skill_switches_to_replay_without_a_prior_suite(self):
        """A draft released by the quality gate has no committed suite, so replay starts one."""
        self.learned("structured_experience",lambda text:"durable receipt total" in text)
        self.assertFalse((self.hub/"evaluations"/"heldout"/(self.name+".json")).exists())
        self.args.gate_mode="replay"
        self.args.duplicate_reviewer=lambda payload:{"merge_into":self.name}
        api=Mock(user="owner",identity="fixture-source")
        api.experience.return_value=api.memory.return_value=self.FROZEN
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
        def bench(evidence):
            self.assertIn("experience",evidence)
            return {"cases":[{"id":"positive-frozen","kind":"positive",
                              "task":"Which receipts support the disposition for the frozen batch?",
                              "expected":{"used_skill":True,"result":"12"}},
                             {"id":"boundary-frozen","kind":"boundary",
                              "task":"Which count is compared with the copied list?",
                              "expected":{"used_skill":True,"result":"12"}}]}
        result=a.process(self.h,api,a.ROOT_URI+"/frozen.md",1_800_000_001,curator,bench,
                         lambda payload:{"sound":True},self.args)
        suite=json.loads((self.hub/"evaluations"/"heldout"/(self.name+".json")).read_text())
        self.assertEqual([c["kind"] for c in suite],["positive","boundary","negative"])
        self.assertIn("Freeze blinded synthetic benchmark for "+self.name,
                      self.git("log","-1","--format=%s"))
        # The oracle answers nothing, so the release is held on score rather than on a missing base.
        self.assertEqual(result["status"],"held")
        self.assertEqual(self.h.read_json(self.hub/"catalog"/(self.name+".json"))["version"],"1.0.0")

    def test_publish_managed_holds_auto_drafts_until_they_are_opted_in(self):
        rows={"learned-draft-sample":"auto-draft","learned-verified-sample":"verified",
              "learned-marker-free-sample":None}
        for name,maturity in rows.items():
            row={"name":name,"version":"1.0.0","scope":"private",
                 "reviewer":"automatic-quality-gate-v1",
                 "description":"Reconcile a copied item list against the durable receipt total."}
            if maturity is not None:row["maturity"]=maturity
            (self.hub/"catalog"/(name+".json")).write_text(json.dumps(row))
        def published(h,run,publisher,distribute=None):
            asked.append(run.name)
            return {"status":"verified","tag":run.tag}
        asked=[]
        with patch.object(a.ov,"publish",published):
            held=a.publish_managed(self.h,Mock())
        self.assertEqual(sorted(asked),["learned-marker-free-sample","learned-verified-sample"])
        self.assertEqual(sorted(row["skill"] for row in held),sorted(asked))
        asked.clear()
        with patch.object(a.ov,"publish",published):
            a.publish_managed(self.h,Mock(),include_drafts=True)
        self.assertEqual(sorted(asked),sorted(rows))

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

    def test_follow_openviking_never_silently_becomes_a_standalone_review(self):
        def run(*extra):
            argv=["auto_learn.py","--since","2030-01-01T00:00:00Z","--follow-openviking",
                  "--ov-python",sys.executable,"--ov-account","owner"]+list(extra)
            env={"SKILLHUB_OV_URL":"","SKILLHUB_OV_READER_KEY":"","SKILLHUB_OV_PUBLISHER_KEY":""}
            with patch.object(sys,"argv",argv), patch.dict(os.environ,env):
                a.main()
        for extra in ((),("--reviewer","standalone")):
            with self.assertRaisesRegex(ValueError,"standalone reviewer requires"):
                run(*extra)
        # Only the single-shot pairing continues, and it then stops on the missing credential.
        with self.assertRaisesRegex(ValueError,"OpenViking"):
            run("--reviewer","single-shot")

    def test_runtime_dispatch_publish_drafts_and_reviewer_pairing(self):
        import runtime_dispatch
        base={"version":1,"workflow":"automatic","since":"2030-01-01T00:00:00Z",
              "model":{"type":"follow-openviking","python":"/usr/bin/python3","account":"owner"}}
        self.assertIn("--publish-drafts",runtime_dispatch.command(
            self.hub,dict(base,reviewer="single-shot",publish_drafts=True)))
        self.assertNotIn("--publish-drafts",runtime_dispatch.command(
            self.hub,dict(base,reviewer="single-shot")))
        with self.assertRaisesRegex(ValueError,"publish_drafts must be a boolean"):
            runtime_dispatch.command(self.hub,dict(base,reviewer="single-shot",publish_drafts="yes"))
        # A follow-openviking route is refused with the default or an explicit standalone reviewer.
        for cfg in (base,dict(base,reviewer="standalone")):
            with self.assertRaisesRegex(ValueError,"needs reviewer single-shot"):
                runtime_dispatch.command(self.hub,cfg)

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
