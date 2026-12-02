import unittest
from datetime import datetime,timezone
from types import SimpleNamespace
from unittest.mock import Mock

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

if __name__=="__main__":
    unittest.main()
