import argparse
import json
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
            ref=uri.replace("SKILL.md","references/check.md")
            remote={uri:"exact",ref:"verified"}
            api.read.side_effect=lambda u:remote.get(u)
            api.info.side_effect=lambda *_:({"root_uri":h.PRIVATE+"/learned-test",
                "files":[{"path":k.split("learned-test/")[1]} for k in remote]} if remote else None)
            def request(method,path,query):
                self.assertEqual((method,path,query["uri"]),("DELETE","fs",h.PRIVATE+"/learned-test"))
                remote.clear()
            api.call.side_effect=request
            a=argparse.Namespace(name="learned-test",tag="skill-learned-test-1.0.0",hermes_home=None,apply=False)
            with patch.object(ov,"package",return_value={"SKILL.md":"exact","references/check.md":"verified"}),patch.object(ov,"same",side_effect=lambda _,x,y:x==y):
                self.assertEqual(retire.retire(h,a,api)["status"],"withdraw preview")
                api.call.assert_not_called()
                remote[h.SHARED+"/learned-test/SKILL.md"]="other account copy"
                with self.assertRaises(ValueError): retire.retire(h,a,api)
                remote.pop(h.SHARED+"/learned-test/SKILL.md")
                a.apply=True
                remote[ref]+=" "
                with self.assertRaises(ValueError): retire.retire(h,a,api)
                remote[ref]="verified"
                remote[ref+".bak"]="other"
                with self.assertRaises(ValueError): retire.retire(h,a,api)
                del remote[ref+".bak"]
                api.call.assert_not_called()
                self.assertIn("withdrawn",retire.retire(h,a,api)["status"])
                api.call.assert_called_once()
                with self.assertRaisesRegex(ValueError,"withdrawn"):
                    ov.publish(h,argparse.Namespace(**dict(vars(a),scope="private",managed=True)),api)
                self.assertIsNone(api.read(uri))

    def test_explicit_native_archives_keep_sidecar_and_restore_path(self):
        import contextlib
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp).resolve()
            agents=["codex","antigravity","hermes"]
            files={"SKILL.md":b"exact","references/check.md":b"verified"}
            tag="skill-example-1.0.0"
            h=SimpleNamespace(ROOT=home,TARGETS={x:x+"/skills" for x in agents},
                snapshot=lambda *_:({"package_sha256":"ok"},files,None),
                lock=lambda *_:contextlib.nullcontext(),dump=json.dumps,
                collect_dir=lambda d:{k:(d/k).read_bytes() for k in files},
                digest=lambda actual:"ok" if actual==files else "changed")
            a=argparse.Namespace(name="example",apply=True,hermes_home=home/"hermes")
            with patch.object(Path,"home",return_value=home):
                for agent in agents:
                    root=home/h.TARGETS[agent]
                    target=root/a.name
                    (target/"references").mkdir(parents=True)
                    for rel,data in files.items():
                        (target/rel).write_bytes(data)
                    state=root/".hub-example.json"
                    state.write_text(json.dumps({"tag":tag,"package_sha256":"ok"}))
                    (target/"SKILL.md").write_text("edited")
                    with self.assertRaises(ValueError): retire.native_withdraw(h,a,tag,agent)
                    self.assertTrue(state.exists())
                    (target/"SKILL.md").write_bytes(files["SKILL.md"])
                    retire.native_withdraw(h,a,tag,agent)
                    self.assertFalse(target.exists() or state.exists())
                    entry,=(home/".skillhub-state/native-retired").glob(agent+"-*")
                    self.assertEqual(json.loads((entry/"restore.json").read_text())["root"],str(root))
                    self.assertTrue((entry/state.name).is_file())
                    self.assertEqual(h.collect_dir(entry/a.name),files)
