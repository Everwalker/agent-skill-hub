import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

import model_gateway as gateway
import native_hermes_gateway as http
import native_hermes_review as native
import native_review_protocol as protocol
import runtime_dispatch

FIXTURE={"route":"not_reusable","reason":"one_off_fact","evidence_lines":[],"procedure":None}
class NativeGatewayTest(unittest.TestCase):
    def request(self):
        return {"action":"review_complete","snapshot":"stable",
                "messages":[{"role":"user","content":"Disposable fictional example"}],
                "tool_names":["skills_list","skill_view","skillhub_propose"],"tokens":800}
    def test_native_route_snapshot_and_real_tools(self):
        cfg=SimpleNamespace(provider="openai-codex",api_base="https://chatgpt.com/backend-api/codex",model="fixture-model")
        def resolve(_):return cfg,"stable"
        def complete(config,args):
            self.assertIs(config,cfg)
            self.assertEqual({t["function"]["name"] for t in args["tools"]},protocol.NAMES)
            self.assertEqual(args["messages"][0]["content"],"Disposable fictional example")
            return {"role":"assistant","content":"Synthetic result"}
        self.assertEqual(gateway.operation("a",gateway.ROUTES,self.request(),resolve,tool_completion=complete),
                         {"message":{"role":"assistant","content":"Synthetic result"}})
        with self.assertRaises(ValueError):
            gateway.operation("a",gateway.ROUTES,dict(self.request(),snapshot="old"),resolve,tool_completion=complete)
        with self.assertRaises(ValueError):
            gateway.operation("a",gateway.ROUTES,dict(self.request(),tool_names=["terminal"]),resolve,tool_completion=complete)
        with self.assertRaises(ValueError):
            gateway.operation("a",gateway.ROUTES,dict(self.request(),messages=[{"role":"user",
                "content":[{"type":"image_url","image_url":"https://example.com"}]}]),resolve,tool_completion=complete)
    def test_tool_response_rejects_unadvertised_tool(self):
        with self.assertRaises(ValueError):
            protocol.sdk_message({"tool_calls":[{"id":"call_safe1",
                       "function":{"name":"read_file","arguments":"{}"}}]},protocol.NAMES)
    def test_local_paths_not_propagated(self):
        rows=http.scrub_messages([{"role":"tool","tool_call_id":"call_review",
                       "content":"/private/tmp/scratch/file /Users/name/Documents/path"}])
        self.assertEqual(rows[0]["content"],"[review-scratch] [local-path]")
    def test_runtime_honors_explicit_opt_in_and_selected_gateway(self):
        cfg={"version":1,"workflow":"automatic","since":"2026-12-09T00:00:00Z",
             "model":{"type":"gateway","socket":"/some/socket"}}
        self.assertNotIn("--native-hermes-root",runtime_dispatch.command(Path("/repo"),cfg))
        cfg["native_hermes_root"]="/existing/hermes"
        self.assertIn("--native-hermes-root",runtime_dispatch.command(Path("/repo"),cfg))
        cfg["model"]={"type":"local","endpoint":"http://127.0.0.1:1","name":"other"}
        with self.assertRaises(ValueError):
            runtime_dispatch.command(Path("/repo"),cfg)
    def test_reuses_hermes_rubric_only_not_upstream_tool_writes(self):
        upstream="Signals to look for: "+"Check user corrections and proven run results. "*6+"Preference order: use skill_manage."
        self.assertIn("Check user corrections",native.review_prompt(upstream))
        self.assertNotIn("use skill_manage",native.review_prompt(upstream))

@unittest.skipUnless(os.environ.get("SKILLHUB_TEST_HERMES_ROOT"),"local installed Hermes required")
class NativeRealLoopFixtureTest(unittest.TestCase):
    def test_actual_hermes_fork_invokes_mocked_gateway(self):
        calls=[]
        class Fake:
            def __init__(self,unused):
                self.model="fixture-planner"
                self.route={"snapshot":"one"}
            def call(self,body):
                calls.append(body)
                self_test.assertEqual(set(body["tool_names"]),protocol.NAMES)
                if not any(m["role"]=="tool" for m in body["messages"]):
                    return {"message":{"role":"assistant","content":None,"tool_calls":[{"id":"call_test_one",
                        "type":"function","function":{"name":"skillhub_propose","arguments":json.dumps(dict(FIXTURE,action="skip"))}}]}}
                self_test.assertIn('"proposal_only"',body["messages"][-1]["content"])
                return {"message":{"role":"assistant","content":"Review complete."}}
        self_test=self
        actual=Path(os.environ["SKILLHUB_TEST_HERMES_ROOT"])
        h=SimpleNamespace(ROOT=Path("/not-needed"), scrub_check=lambda _:None)
        response=native.choose(h,None,actual,{"existing_private_skills":{},
                  "experience_lines":[{"line":1,"text":"One fictional, disposable example."}]},Fake)
        self.assertEqual(response,FIXTURE)
        self.assertEqual(len(calls),2)
        self.assertIn("Hermes upstream learning signals",calls[0]["messages"][-1]["content"])

if __name__=="__main__":
    unittest.main()
