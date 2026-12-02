import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ov_hub as ov

src=Path(__file__).resolve().parents[1]/"skillctl"
spec=importlib.util.spec_from_loader("registry_test",importlib.machinery.SourceFileLoader("registry_test",str(src)))
h=importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)
name="dev-export-run-report"
uri="viking://~/memories/experiences/verified-report.md"
suite=(src.parent/"evaluations"/"heldout"/(name+".json")).read_bytes()
note={k:v for k,v in json.loads((src.parent/"examples"/"pilot-experience.json").read_text()).items() if k in ov.FIELDS}

class Store:
    def __init__(self):
        self.files={}
        self.calls=[]
        self.fail=False
        self.identity="fixture"
        self.user="fixture-user"

    def read(self,uri):
        return self.files.get(uri)

    def experience(self,uri):
        return ov.API.experience(self,uri)

    def info(self,root,name):
        key=f"{root}/{name}/SKILL.md"
        if key in self.files:
            return {"root_uri":root+"/"+name,"files":[{"name":"SKILL.md"}]}

    def install(self,root,name,raw,replace):
        self.calls.append(("put" if replace else "post",root,name))
        if not self.fail:
            self.files[f"{root}/{name}/SKILL.md"]=raw

def snapshot(tag,name):
    ver=tag.rsplit("-",1)[1]
    raw=(h.header(name,"A verified operational method.",ver)+"\nVersion content "+ver+"\n").encode()
    return {"scope":"shared"},{"SKILL.md":raw},None

class Integration(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(h,"ROOT",Path(temp.name)).start()
        patch.object(h,"snapshot",snapshot).start()
        patch.object(h,"git",return_value=argparse.Namespace(returncode=0,stdout=suite)).start()
        self.store=Store()
        self.store.files[uri]="A confirmed operational report used a stable label."

    def args(self,**kw):
        return argparse.Namespace(**dict(dict(name=name,uri=uri,scope="shared",tag=f"skill-{name}-1.0.0",
                                                expect_previous=None,apply=True),**kw))
    def test_curator_ingests_and_deduplicates_without_retaining_source(self):
        self.assertEqual(ov.curate(h,self.args(apply=False),self.store,lambda *_:note)["status"],"valid preview")
        self.assertFalse((h.ROOT/".skillhub-state").exists())
        ans=ov.curate(h,self.args(),self.store,lambda *_:note)
        self.assertEqual(ans["status"],"queued")
        self.assertTrue(ans["id"].startswith("ov-"))
        self.assertEqual(ov.curate(h,self.args(),self.store,lambda *_:self.fail("repeated model call"))["status"],"already processed")
        with ov.hub.db(h) as c:
            record=c.execute("select note from q").fetchone()[0]
        self.assertNotIn("A confirmed operational report",record)
        self.assertNotIn(uri,record)

    def test_scope_and_unsafe_note(self):
        for candidate in ("viking://~/memories/preferences/work.md","viking://~/memories/experiences/../work.md",
                          "viking://~/memories/experiences/.overview.md","viking://agent/memories/experiences/abc.md"):
            with self.assertRaisesRegex(ValueError,"exact private Experience"):
                ov.curate(h,self.args(uri=candidate),self.store,lambda *_:self.fail("read denied"))
        with self.assertRaisesRegex(ValueError,"outside text-only"):
            ov.curate(h,self.args(),self.store,lambda *_:dict(note,steps=["upload the record"]))

    def test_publish_create_update_and_tagged_rollback(self):
        a=self.args()
        self.assertEqual(ov.publish(h,self.args(apply=False),self.store)["status"],"create preview")
        self.assertFalse(self.store.calls)
        self.assertEqual(ov.publish(h,a,self.store)["status"],"published and verified")
        self.assertEqual(ov.publish(h,a,self.store)["status"],"verified")
        b=self.args(tag=f"skill-{name}-1.0.1")
        with self.assertRaisesRegex(ValueError,"exact verified previous"):
            ov.publish(h,b,self.store)
        b.expect_previous=a.tag
        ov.publish(h,b,self.store)
        a.expect_previous=b.tag
        ov.publish(h,a,self.store)
        self.assertEqual([x[0] for x in self.store.calls],["post","put","put"])

    def test_publication_drift_shadow_and_uncertain_write(self):
        a=self.args()
        self.store.files[f"{h.PRIVATE}/{name}/SKILL.md"]="unmanaged"
        with self.assertRaisesRegex(ValueError,"shadows"):
            ov.publish(h,a,self.store)
        self.store.files.pop(f"{h.PRIVATE}/{name}/SKILL.md")
        with self.assertRaisesRegex(ValueError,"scope"):
            ov.publish(h,self.args(scope="private"),self.store)
        self.store.fail=True
        with self.assertRaisesRegex(ValueError,"not verified"):
            ov.publish(h,a,self.store)

    def test_worker_receipt_allows_only_managed_successor(self):
        a=self.args(managed=True)
        ov.publish(h,a,self.store)
        b=self.args(managed=True,tag=f"skill-{name}-1.0.1")
        ov.publish(h,b,self.store)
        self.assertEqual([c[0] for c in self.store.calls],["post","put"])

    def test_bounded_discovery_and_policy(self):
        data={"memories":[{"uri":u} for u in [
            "viking://user/other/memories/experiences/not-mine.md",
            "viking://user/fixture-user/memories/experiences/recent.md",
            "viking://~/memories/experiences/.overview.md",
            "viking://~/memories/experiences/recent.md",
        ]]}
        with patch.object(self.store,"call",return_value=data,create=True):
            self.assertEqual(ov.discovered_experiences(self.store,"verified report"),
                             ["viking://~/memories/experiences/recent.md"])
        policy=h.ROOT/"policy.json"
        row=dict(query="verified report",name=name,scope="private",distribute=True,expect_previous=None)
        def write():
            policy.write_text(json.dumps({"schema":1,"routes":[row]}))
        write()
        self.assertEqual(ov.routes(h,policy),[row])
        row["scope"]="shared"
        write()
        with self.assertRaisesRegex(ValueError,"cannot distribute to the account"):
            ov.routes(h,policy)

    def test_yaml_normalization_and_hard_bounds(self):
        raw=snapshot("skill-"+name+"-1.0.0",name)[1]["SKILL.md"].decode()
        self.assertTrue(ov.same(h,raw.replace('"A verified operational method."',"A verified operational method."),raw))
        self.assertFalse(ov.same(h,raw.replace("1.0.0","1.0.1"),raw))
        for url in ("http://openviking.example","https://foo/path","https://user:pass@foo","https://foo?x=2"):
            with self.assertRaises(ValueError):
                ov.API(url,"fixture")

if __name__=="__main__":
    unittest.main()
