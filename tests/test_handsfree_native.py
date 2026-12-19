import argparse,json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import auto_learn as auto
from evaluation_contracts import verify_hermes_trace
import ov_hub as ov
import runtime_dispatch as dispatch
from test_ov_hub import h, Store

class HandsFree(unittest.TestCase):
    def test_declarative_targets(self):
        cfg=dict(version=1,workflow="automatic",since="2026-12-08T00:00:00Z",
                 interval=300, model=dict(type="gateway",socket="/tmp/gateway"),
                 targets=[dict(type="openviking-private"), dict(type="codex"),
                          dict(type="antigravity"),dict(type="hermes",home="/tmp/hermes")])
        argv=dispatch.command(Path("/tmp/registry"),cfg)
        self.assertEqual(argv.count("--sync-native"),2)
        self.assertIn("--publish-private",argv)
        cfg["targets"]=cfg["targets"][1:]
        with self.assertRaisesRegex(ValueError,"verified private"):
            dispatch.command(Path("/tmp/registry"),cfg)

    def test_mac_preview_matches_service(self):
        cfg=dict(version=1,workflow="automatic",since="2020-01-01T00:00:00Z",
                 mac_since="2021-01-01T00:00:00Z",model=dict(type="gateway",socket="/tmp/g"),
                 targets=[dict(type="openviking-private"),dict(type="codex"),
                          dict(type="antigravity"),dict(type="hermes",home="/tmp/h")])
        root=Path("/tmp/registry")
        self.assertIn("--mac-since",dispatch.command(root,cfg))
        for change in (dict(targets=cfg["targets"][:-1]),dict(reviewer="single-shot"),
                       dict(gate_mode="replay"),dict(mac_since="2019-01-01T00:00:00Z"),
                       dict(mac_since="2999-01-01T00:00:00Z"),dict(mac_since="2021-01-01")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                dispatch.command(root,cfg|change)

    def test_verified_readback_distributes_real_files_and_isolates_collision(self):
        name="learned-test-inspection"
        tag=f"skill-{name}-1.0.0"
        raw=(h.header(name,"Review a bounded inspection.", "1.0.0")+"\nCompare the sample against its baseline.\n").encode()
        def snap(t,n):
            self.assertEqual((t,n),(tag,name))
            return {"scope":"private", "package_sha256":h.digest({"SKILL.md":raw})},{"SKILL.md":raw},None
        a=argparse.Namespace(name=name,scope="private",tag=tag,apply=True,expect_previous=None,managed=True)
        store=Store()
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            hermes=root/"hermes"
            hermes.mkdir()
            target=root/".gemini/config/skills"/name
            target.mkdir(parents=True)
            (target/"SKILL.md").write_text("Unmanaged copy")
            targets=[("hermes",hermes),("antigravity",None),("codex",None)]
            def callback(release,result):
                return auto.sync_verified_targets(h,release,result,targets)
            with patch.object(Path,"home",return_value=root),patch.object(h,"ROOT",root),patch.object(h,"snapshot",snap):
                bad=dict(status="verified",tag="wrong",uri=f"{h.PRIVATE}/{name}/SKILL.md")
                self.assertTrue(all(str(v).startswith("blocked") for v in callback(a,bad).values()))
                self.assertFalse((root/".agents/skills"/name).exists())
                first=ov.publish(h,a,store,distribute=callback)
                self.assertEqual(first["status"],"published and verified")
                self.assertEqual(first["distribution"]["hermes"],"install")
                self.assertEqual(first["distribution"]["codex"],"install")
                self.assertTrue(first["distribution"]["antigravity"].startswith("blocked"))
                self.assertEqual((target/"SKILL.md").read_text(),"Unmanaged copy")
                self.assertEqual((hermes/"skills"/name/"SKILL.md").read_bytes(),raw)
                self.assertEqual((root/".agents/skills"/name/"SKILL.md").read_bytes(),raw)
                (target/"SKILL.md").unlink()
                target.rmdir()
                later=ov.publish(h,a,store,distribute=callback)
                self.assertEqual(later["distribution"],{"codex":"unchanged","hermes":"unchanged","antigravity":"install"})
                self.assertEqual((target/"SKILL.md").read_bytes(),raw)
                self.assertEqual(len(store.calls),1)

    def test_native_acceptance_requires_observed_matching_skill_then_fixture(self):
        name="learned-inventory"
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            skill=root/"profile"/"skills"/name
            skill.mkdir(parents=True)
            body="Count the inventory at the requested scope."
            (skill/"SKILL.md").write_text(body)
            fixture=root/"input.txt"
            fixture.write_text("fixture")
            answer={"outcome":"match"}
            def tool(t,c,**details):
                return dict(type=t,tool_call_id=c,**details)
            view=[tool("tool_use","1",name="skill_view",input={"name":name}),
                  tool("tool_result","1",name="skill_view",is_error=False,
                       output=json.dumps(dict(success=True,name=name,skill_dir=str(skill),content=body)))]
            read=[tool("tool_use","2",name="read_file",input={"path":str(fixture)}),
                  tool("tool_result","2",name="read_file",is_error=False,output=fixture.read_text())]
            result=dict(type="result",exit_code=0,text=json.dumps(answer))
            def run(records):
                (root/"trace.jsonl").write_text("\n".join(map(json.dumps,[*records,result])))
                return verify_hermes_trace(root,"trace.jsonl",name,answer)["passed"]
            self.assertTrue(run(view+read))
            self.assertFalse(run(view+[read[0],tool("tool_result","2",name="read_file",is_error=False)]))
            self.assertFalse(run(read+view))
            self.assertFalse(run([view[0],dict(view[1],output="truncated")]+read))
            self.assertFalse(run(read))

if __name__=="__main__":
    unittest.main()
