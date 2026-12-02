import argparse
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch

import ov_hub as ov
import skill_retire as retire

class WithdrawalTests(unittest.TestCase):
    def test_preview_and_exact_delete_never_touch_shared(self):
        with tempfile.TemporaryDirectory() as root:
            lock=Mock()
            lock.__enter__=Mock()
            lock.__exit__=Mock(return_value=False)
            h=SimpleNamespace(ROOT=Path(root),PRIVATE="viking://~/skills",SHARED="viking://agent/skills",
                              VERSION=__import__("re").compile(r"\d+\.\d+\.\d+"),skill_name=lambda n:n,
                              dump=lambda d:__import__("json").dumps(d),lock=lambda *_:lock)
            api=Mock(identity="testowner")
            uri=h.PRIVATE+"/learned-test/SKILL.md"
            remote={uri:"exact"}
            api.read.side_effect=lambda u:remote.get(u)
            api.info.return_value={"root_uri":h.PRIVATE+"/learned-test","files":[{"name":"SKILL.md"}]}
            def request(method,path,query):
                self.assertEqual((method,path,query["uri"]),("DELETE","fs",h.PRIVATE+"/learned-test"))
                remote.pop(uri,None)
            api.call.side_effect=request
            a=argparse.Namespace(name="learned-test",tag="skill-learned-test-1.0.0",hermes_home=None,apply=False)
            with patch.object(ov,"snapshot",return_value="exact"),patch.object(ov,"same",side_effect=lambda _,x,y:x==y):
                self.assertEqual(retire.retire(h,a,api)["status"],"withdraw preview")
                api.call.assert_not_called()
                remote[h.SHARED+"/learned-test/SKILL.md"]="other account copy"
                with self.assertRaises(ValueError): retire.retire(h,a,api)
                remote.pop(h.SHARED+"/learned-test/SKILL.md")
                a.apply=True
                self.assertIn("withdrawn",retire.retire(h,a,api)["status"])
                api.call.assert_called_once()
                with self.assertRaisesRegex(ValueError,"withdrawn"):
                    ov.publish(h,argparse.Namespace(**dict(vars(a),scope="private",managed=True)),api)
                self.assertIsNone(api.read(uri))
