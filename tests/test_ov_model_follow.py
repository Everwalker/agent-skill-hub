import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from hub_v3 import Offline
from ov_model_follow import Follow
from ov_vlm_bridge import obj

class FollowTests(unittest.TestCase):
    def test_resolves_new_model_on_next_cycle_and_pins_all_calls(self):
        sent=[]
        effective={"model":"first","snapshot":"rev1"}
        def invoke(argv,**kw):
            request=json.loads(kw["input"])
            sent.append(request)
            envelope=effective if request["action"]=="resolve" else {"value":{"ok":True}}
            return subprocess.CompletedProcess(argv,0,json.dumps(envelope))
        with patch("ov_model_follow.subprocess.run",side_effect=invoke):
            a=Follow(sys.executable,"owner")
            call=a.factory(None,a.model,30,"test",100)
            self.assertEqual(call({}),{"ok":True})
            effective={"model":"second","snapshot":"rev2"}
            b=Follow(sys.executable,"owner")
            self.assertEqual(b.model,"second")
            b.factory(None,b.model,30,"test",100)({})
        self.assertEqual([x.get("snapshot") for x in sent],[None,"rev1",None,"rev2"])

    def test_unavailable_does_not_fallback(self):
        with patch("ov_model_follow.subprocess.run",side_effect=subprocess.TimeoutExpired("test",1)):
            with self.assertRaises(Offline):
                Follow(sys.executable,"owner")

    def test_json_object_only(self):
        self.assertEqual(obj('{"ok":true}'),{"ok":True})
        with self.assertRaises(ValueError):
            obj('[1]')

if __name__=="__main__":
    unittest.main()
