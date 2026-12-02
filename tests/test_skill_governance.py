import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import auto_learn
import hub_v3 as q
import skill_governance as g


class Governance(unittest.TestCase):
    def setUp(self):
        self.h=auto_learn.registry()
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h.ROOT=Path(tmp.name)
        self.h.git("init","-b","main")
        self.h.git("config","user.email","fixture@example.test")
        self.h.git("config","user.name","Fixture")
        self.h.git("config","commit.gpgsign","false")
        (self.h.ROOT/".gitignore").write_text("/.skillhub-state/\n")
        for part in ("catalog","skills"):
            (self.h.ROOT/part).mkdir()
        self.name="learned-sample"
        self.rec=dict(id="sample1",agent="other",skill=self.name,description="Classify sample blocks",
                      goal="Classify a sample",steps=["Label sample violet-a on condition A"],
                      applies_when=["Condition A"],does_not_apply=["Condition B"],
                      verification="Output violet-a",scope="private",result="verified")
        raw=self.h.render(self.name,self.rec["description"],"1.0.0",[self.rec]).encode()
        path=self.h.ROOT/"skills"/self.name/"SKILL.md"
        path.parent.mkdir()
        path.write_bytes(raw)
        m=dict(name=self.name,version="1.0.0",scope="private",description=self.rec["description"],
               reviewer="automatic-heldout-v1",package_sha256=self.h.digest({"SKILL.md":raw}),
               evaluation={"passed":True},evidence=[],evidence_hashes=[])
        (self.h.ROOT/"catalog"/(self.name+".json")).write_text(self.h.dump(m))
        self.h.git("add",".")
        self.h.git("commit","-m","Base fixture")
        self.h.git("tag","skill-learned-sample-1.0.0")

    def test_alias_is_local_and_safe(self):
        self.assertEqual(g.merge_alias(self.h,"learned-other",self.name)["canonical"],self.name)
        self.assertEqual(g.resolve(self.h,"learned-other"),self.name)
        self.assertEqual(g.resolve(self.h,"learned-unseen"),"learned-unseen")
        with self.assertRaises(ValueError):
            q.enqueue(self.h,dict(self.rec,skill="learned-other"))
        with self.assertRaises(ValueError):
            g.merge_alias(self.h,self.name,"learned-unseen")
        with self.assertRaises(ValueError):
            g.merge_alias(self.h,"learned-third","learned-other")

    def test_private_search_and_duplicate_require_exact_procedure(self):
        api=Mock(user="fixture")
        root="viking://user/fixture/skills"
        entry=dict(name=self.name,uri=root+"/"+self.name,
                   skill_md_uri=root+"/"+self.name+"/SKILL.md")
        api.search.return_value=dict(root_uri=root,skills=[entry])
        proposal=dict(self.rec,skill="learned-other",description="Sample classification")
        review=Mock(return_value={"exact_duplicate":self.name})
        self.assertEqual(g.duplicate(self.h,api,proposal,{self.name:"desc"},review),self.name)
        api.search.assert_called_with("viking://~/skills","Sample classification")
        self.assertIsNone(g.duplicate(self.h,api,dict(proposal,does_not_apply=["Condition C"]),{self.name:"desc"},review))
        self.assertIsNone(g.duplicate(self.h,api,dict(proposal,steps=["Label sample violet-b on condition A"]),{self.name:"desc"},review))
        review.assert_called_once()
        api.search.return_value=dict(root_uri="viking://agent/skills",skills=[entry])
        self.assertIsNone(g.duplicate(self.h,api,proposal,{self.name:"desc"},review))

    def test_correction_removes_stale_rule_only_after_replay(self):
        p=self.h.ROOT/"evaluations"/"heldout"/(self.name+".json")
        p.parent.mkdir(parents=True)
        cases=[dict(id=k,kind=k,task=k,expected=dict(used_skill=k!="negative",result=value))
               for k,value in (("positive","violet-b"),("boundary","violet-b"),("negative","12"))]
        p.write_text(json.dumps(cases))
        self.h.git("add",".")
        self.h.git("commit","-m","Freeze fixture suite")
        correction=dict(self.rec,id="sample2",steps=["Label sample violet-b on condition A"],verification="Output violet-b")
        with self.assertRaises(ValueError):
            g.queue_correction(self.h,correction,"0.0.9")
        with self.assertRaises(ValueError):
            g.queue_correction(self.h,dict(correction,scope="shared"),"1.0.0")
        self.assertEqual(g.queue_correction(self.h,correction,"1.0.0")["status"],"queued")
        with q.db(self.h) as c:
            row=c.execute("SELECT id,hash,note,project FROM q").fetchone()
        args=argparse.Namespace(apply=True,repeats=2,model="fixture")
        self.assertEqual(q.process(self.h,row,args,lambda *_:None)[0],"held")
        self.assertEqual(g.managed(self.h,self.name)["version"],"1.0.0")
        def run(case,skill):
            if case["kind"]=="negative":
                return {"used_skill":False,"result":"12"}
            return {"used_skill":bool(skill),"result":"violet-b" if skill and "violet-b" in skill else "unknown"}
        self.assertEqual(q.process(self.h,row,args,run)[0],"released")
        _,files,_=self.h.snapshot("skill-learned-sample-1.0.1",self.name)
        self.assertIn(b"violet-b",files["SKILL.md"])
        self.assertNotIn(b"violet-a",files["SKILL.md"])
        self.assertEqual(q.process(self.h,row,args,run)[0],"duplicate")
