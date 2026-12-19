import importlib.machinery
import importlib.util
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import socketserver
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import urllib.error
import urllib.request
import unittest
from unittest.mock import patch

import hub_v3
from hub_v3 import Offline
from learner_state import offline_reason
import model_gateway as gateway
from model_gateway import GatewayFollow
import native_review_protocol as proto
import skill_reviewer as reviewer

SRC = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("skillhub_reviewer_hub", str(SRC / "skillctl"))
spec = importlib.util.spec_from_loader(loader.name, loader)
CTL = importlib.util.module_from_spec(spec)
loader.exec_module(CTL)


def skill_text(name, body="## Approach\nInspect the complete population once.\n"):
    return CTL.header(name, "Inspect the full population.", "1.0.0") + body


PROPOSAL = {"name": "learned-report-counting",
            "description": "Report a test count only from the saved run output of that run.",
            "goal": "State a verified test count for a completed run.",
            "steps": ["Read the saved run output for the completed run once.",
                      "Quote only the count that run actually printed."],
            "verification": "The quoted count matches the saved run output of that run.",
            "applies_when": ["A completed run must be reported."],
            "does_not_apply": ["A plan with no run output."]}
CANDIDATE = {"route": "candidate", "reason": "verified_observations", "evidence_lines": [1], "procedure": PROPOSAL}
PROJECTED = {"experience_lines": [{"line": 1, "text": "Ran 41 tests in 3.1s OK for the disposable fixture."}],
             "existing_private_skills": {"learned-audit-coverage": "Inspect the full population."}}


class HubStub:
    def __init__(self, root):
        self.ROOT = root
        self.scrub_check = CTL.scrub_check
        self.profile = CTL.profile


def scripted(*messages):
    """Return one canned assistant message per model call, recording what it was shown."""
    seen = []
    def complete(model_messages, tools):
        # Copy the transcript: the loop grows one shared list across iterations.
        seen.append(list(model_messages))
        return messages[len(seen) - 1] if len(seen) <= len(messages) else {"role": "assistant", "content": "Stop."}
    complete.seen = seen
    return complete


def call(ident, name, arguments):
    return {"id": ident, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


class ToolLoopTest(unittest.TestCase):
    def setUp(self):
        self.reader = reviewer.Catalog({"learned-audit-coverage": "Inspect the full population."},
                                       {"learned-audit-coverage": skill_text("learned-audit-coverage")},
                                       CTL.scrub_check)

    def test_lists_then_views_then_proposes(self):
        complete = scripted(
            {"role": "assistant", "content": None, "tool_calls": [call("call_one", "skills_list", {})]},
            {"role": "assistant", "content": None, "tool_calls": [call("call_two", "skill_view",
                                                                       {"name": "learned-audit-coverage"})]},
            {"role": "assistant", "content": None, "tool_calls": [call("call_three", "skillhub_propose", CANDIDATE)]})
        verdict = reviewer.run_tool_loop(complete, PROJECTED, self.reader)
        self.assertEqual(verdict, CANDIDATE)
        self.assertEqual(len(complete.seen), 3)
        listed = json.loads(complete.seen[1][-1]["content"])
        self.assertEqual(listed["skills"][0]["name"], "learned-audit-coverage")
        viewed = json.loads(complete.seen[2][-1]["content"])
        self.assertIn("Inspect the complete population once.", viewed["content"])

    def test_existing_skill_must_be_read_before_it_is_patched(self):
        patch_proposal = dict(CANDIDATE, action="patch",
                              procedure={**PROPOSAL, "name": "learned-audit-coverage"})
        complete = scripted(
            {"role": "assistant", "content": None, "tool_calls": [call("call_one", "skillhub_propose", patch_proposal)]},
            {"role": "assistant", "content": None, "tool_calls": [call("call_two", "skill_view",
                                                                       {"name": "learned-audit-coverage"})]},
            {"role": "assistant", "content": None, "tool_calls": [call("call_three", "skillhub_propose", patch_proposal)]})
        verdict = reviewer.run_tool_loop(complete, PROJECTED, self.reader)
        self.assertEqual(verdict["procedure"]["name"], "learned-audit-coverage")
        self.assertEqual(set(verdict), {"route", "reason", "evidence_lines", "procedure"})
        rejected = json.loads(complete.seen[1][-1]["content"])
        self.assertTrue(rejected["ok"] is False)
        self.assertIn("read the existing skill", rejected["error"])
        # The accepted proposal is only reachable from a transcript that already read the skill.
        self.assertIn("Inspect the complete population once.",
                      json.loads(complete.seen[2][-1]["content"])["content"])
        self.assertEqual(len(complete.seen), 3)

    def test_call_limit_and_numbered_outcome(self):
        calls = [call(str(i), "skills_list", {}) for i in range(4)]
        self.assertEqual(len(proto.calls(calls[:3], proto.NAMES)), 3)
        with self.assertRaises(ValueError):
            proto.sdk_message({"tool_calls": calls}, proto.NAMES)
        lines = ("Read the saved output and quote the test count.", "Observed result: 41 tests passed.")
        for ids, expected in [([2], "candidate"), ([1], "needs_evidence")]:
            complete = scripted({"tool_calls": [call("proposal", "skillhub_propose",
                                                    dict(CANDIDATE, evidence_lines=ids))]})
            route, _, procedure = reviewer.triage.choose(
                lambda data: reviewer.run_tool_loop(complete, data, self.reader),
                reviewer.triage.Projection(lines), {})
            self.assertEqual((route, procedure), (expected, PROPOSAL))
            self.assertIn("never more than 3", complete.seen[0][0]["content"])

    def test_method_without_outcome_keeps_draft(self):
        draft = dict(CANDIDATE, route="needs_evidence", reason="no_observed_outcome", evidence_lines=[])
        complete = scripted({"tool_calls": [call("draft", "skillhub_propose", draft)]})
        data = {"experience_lines": [{"line": 1, "text": "Read saved output and quote its test count."}]}
        self.assertEqual(reviewer.run_tool_loop(complete, data, self.reader), draft)
        self.assertIn("needs_evidence / no_observed_outcome", complete.seen[0][0]["content"])

    def test_rejects_unadvertised_tool_names(self):
        complete = scripted({"role": "assistant", "content": None,
                             "tool_calls": [call("call_one", "read_file", {"path": "SKILL.md"})]})
        with self.assertRaises(ValueError):
            reviewer.run_tool_loop(complete, PROJECTED, self.reader)

    def test_rejects_secret_and_policy_violating_proposals(self):
        leaked = dict(CANDIDATE, procedure={**PROPOSAL, "verification": "Re-run with sk-" + "a" * 24 + " shown."})
        complete = scripted({"role": "assistant", "content": None,
                             "tool_calls": [call("call_one", "skillhub_propose", leaked)]})
        self.assertIsNone(reviewer.run_tool_loop(complete, PROJECTED, self.reader))
        rejected = json.loads(complete.seen[1][-1]["content"])
        self.assertTrue(rejected["ok"] is False)
        bad = dict(CANDIDATE, route="candidate", reason="mixed_scope")
        second = scripted({"role": "assistant", "content": None,
                           "tool_calls": [call("call_one", "skillhub_propose", bad)]})
        self.assertIsNone(reviewer.run_tool_loop(second, PROJECTED, self.reader))
        self.assertIn("outside policy", json.loads(second.seen[1][-1]["content"])["error"])

    def test_action_must_match_route_and_catalog(self):
        attempts = (dict(CANDIDATE, action="patch"), dict(CANDIDATE, action="skip"),
                    dict(CANDIDATE, action="ask_scope"), dict(CANDIDATE, action="instruct"),
                    {"route": "not_reusable", "reason": "one_off_fact", "evidence_lines": [],
                     "procedure": None, "action": "create"})
        errors = []
        for args in attempts:
            complete = scripted({"role": "assistant", "content": None,
                                 "tool_calls": [call("call_one", "skillhub_propose", args)]})
            self.assertIsNone(reviewer.run_tool_loop(complete, PROJECTED, self.reader))
            errors.append(json.loads(complete.seen[1][-1]["content"])["error"])
        self.assertEqual(len(errors), len(attempts))
        self.assertTrue(all(error for error in errors))

    def test_view_and_propose_in_one_response_cannot_satisfy_the_read_gate(self):
        patch_proposal = dict(CANDIDATE, action="patch",
                              procedure={**PROPOSAL, "name": "learned-audit-coverage"})
        same_turn = {"role": "assistant", "content": None, "tool_calls": [
            call("call_view", "skill_view", {"name": "learned-audit-coverage"}),
            call("call_propose", "skillhub_propose", patch_proposal)]}
        eager = scripted(same_turn)
        self.assertIsNone(reviewer.run_tool_loop(eager, PROJECTED, self.reader))
        read_result, rejected = (json.loads(row["content"]) for row in eager.seen[1][-2:])
        self.assertIn("Inspect the complete population once.", read_result["content"])
        self.assertTrue(rejected["ok"] is False)
        self.assertIn("read the existing skill", rejected["error"])
        # The same proposal is only accepted once the read result has reached the model.
        retry = scripted(same_turn,
                         {"role": "assistant", "content": None,
                          "tool_calls": [call("call_again", "skillhub_propose", patch_proposal)]})
        verdict = reviewer.run_tool_loop(retry, PROJECTED, self.reader)
        self.assertEqual(verdict["procedure"]["name"], "learned-audit-coverage")

    def test_a_skill_omitted_from_the_catalog_stays_protected(self):
        reader = reviewer.Catalog({"learned-audit-coverage": "Inspect the full population."},
                                  {"learned-audit-coverage": skill_text("learned-audit-coverage")},
                                  CTL.scrub_check,
                                  {"learned-audit-coverage", "learned-omitted-notes"})
        # An omitted skill never has a page to read, so both actions fail closed.
        for action in ("create", "patch"):
            proposal = dict(CANDIDATE, action=action,
                            procedure={**PROPOSAL, "name": "learned-omitted-notes"})
            complete = scripted(
                {"role": "assistant", "content": None, "tool_calls": [call("call_list", "skills_list", {})]},
                {"role": "assistant", "content": None, "tool_calls": [call("call_view", "skill_view",
                                                                           {"name": "learned-omitted-notes"})]},
                {"role": "assistant", "content": None,
                 "tool_calls": [call("call_propose", "skillhub_propose", proposal)]})
            self.assertIsNone(reviewer.run_tool_loop(complete, PROJECTED, reader))
            listed = json.loads(complete.seen[1][-1]["content"])
            self.assertEqual([skill["name"] for skill in listed["skills"]], ["learned-audit-coverage"])
            self.assertIn("unknown isolated skill", json.loads(complete.seen[2][-1]["content"])["error"])
            rejected = json.loads(complete.seen[3][-1]["content"])
            self.assertTrue(rejected["ok"] is False)
            self.assertIn("read the existing skill before proposing a change", rejected["error"])
        # Even after the read gate is satisfied, a managed name cannot be recreated.
        recreate = dict(CANDIDATE, action="create",
                        procedure={**PROPOSAL, "name": "learned-audit-coverage"})
        complete = scripted(
            {"role": "assistant", "content": None, "tool_calls": [call("call_view", "skill_view",
                                                                       {"name": "learned-audit-coverage"})]},
            {"role": "assistant", "content": None,
             "tool_calls": [call("call_propose", "skillhub_propose", recreate)]})
        self.assertIsNone(reviewer.run_tool_loop(complete, PROJECTED, reader))
        self.assertIn("create needs a name outside the catalog",
                      json.loads(complete.seen[2][-1]["content"])["error"])


class CatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = HubStub(Path(tmp.name).resolve())
        skills = self.h.ROOT / "skills"
        (skills / "learned-audit-coverage").mkdir(parents=True)
        (skills / "learned-audit-coverage" / "SKILL.md").write_text(skill_text("learned-audit-coverage"))
        (skills / "learned-private-notes").mkdir()
        (skills / "learned-private-notes" / "SKILL.md").write_text(
            skill_text("learned-private-notes", "Read /Users/example/ledger before answering.\n"))
        (skills / "learned-too-large").mkdir()
        (skills / "learned-too-large" / "SKILL.md").write_text(
            skill_text("learned-too-large") + "x" * 20000)
        outside = self.h.ROOT / "elsewhere"
        outside.mkdir()
        (outside / "SKILL.md").write_text(skill_text("learned-redirected"))
        (skills / "learned-redirected").symlink_to(outside)

    def test_only_bounded_scrubbed_regular_skill_text_is_shared(self):
        existing = {"learned-audit-coverage": "Inspect the full population.",
                    "learned-private-notes": "Private notes.",
                    "learned-too-large": "Too large.",
                    "learned-redirected": "Symlinked.",
                    "not-a-skill-name": "Never read."}
        catalog = reviewer.read_catalog(self.h, existing)
        self.assertEqual(catalog.names(), {"learned-audit-coverage": "Inspect the full population."})
        self.assertIn("Inspect the complete population once.", catalog.read("learned-audit-coverage"))
        self.assertIsNone(catalog.read("learned-private-notes"))

    def test_listed_description_text_is_never_forwarded(self):
        listed = {"learned-audit-coverage": "Mail the owner at owner.internal@example.com first.",
                  "learned-omitted-notes": "Nothing was copied for this skill."}
        catalog = reviewer.read_catalog(self.h, listed)
        # The catalog value comes from the scrubbed frontmatter, never from the caller's entry.
        self.assertEqual(catalog.names(), {"learned-audit-coverage": "Inspect the full population."})
        self.assertNotIn("owner.internal", json.dumps(catalog.names()))
        self.assertNotIn("learned-omitted-notes", catalog.names())
        self.assertEqual(catalog.all_existing, set(listed))

    def test_a_frontmatter_description_with_a_private_path_fails_closed(self):
        stored = self.h.ROOT / "skills" / "learned-private-summary"
        stored.mkdir()
        (stored / "SKILL.md").write_text(
            CTL.header("learned-private-summary", "Read /Users/example/ledger first.", "1.0.0")
            + "## Approach\nInspect the complete population once.\n")
        catalog = reviewer.read_catalog(self.h, {"learned-private-summary": "Reusable summary method."})
        self.assertEqual(catalog.names(), {})
        self.assertIsNone(catalog.read("learned-private-summary"))
        self.assertEqual(catalog.all_existing, {"learned-private-summary"})

    def reserve_alias(self, alias, canonical):
        """Write one reserved alias the way skill_governance does, through the queue database."""
        state = self.h.ROOT / ".skillhub-state"
        state.mkdir(exist_ok=True)
        with closing(sqlite3.connect(state / "queue.sqlite3")) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS skill_alias (
                      alias TEXT PRIMARY KEY, canonical TEXT NOT NULL)""")
            if alias is not None:
                c.execute("INSERT INTO skill_alias VALUES (?,?)", (alias, canonical))
            c.commit()

    def test_aliases_are_read_without_writing_to_the_queue(self):
        self.reserve_alias(None, None)
        existing = {"learned-audit-coverage": "Inspect the full population."}
        # A queue database that predates the alias table still supplies a catalog.
        self.assertEqual(reviewer.read_catalog(self.h, existing).aliases, {})
        self.reserve_alias("learned-alias-notes", "learned-audit-coverage")
        self.assertEqual(reviewer.read_catalog(self.h, existing).aliases,
                         {"learned-alias-notes": "learned-audit-coverage"})

    def test_a_reserved_alias_cannot_recreate_or_rewrite_an_unread_skill(self):
        """An alias names its canonical release, so the read gate and create boundary follow it."""
        self.reserve_alias("learned-alias-notes", "learned-audit-coverage")
        reader = reviewer.read_catalog(self.h,
                                       {"learned-audit-coverage": "Inspect the full population."})
        alias_proposal = dict(CANDIDATE, action="create",
                              procedure={**PROPOSAL, "name": "learned-alias-notes"})
        unread = scripted(
            {"role": "assistant", "content": None, "tool_calls": [call("call_list", "skills_list", {})]},
            {"role": "assistant", "content": None,
             "tool_calls": [call("call_propose", "skillhub_propose", alias_proposal)]})
        self.assertIsNone(reviewer.run_tool_loop(unread, PROJECTED, reader))
        self.assertIn("read the existing skill before proposing a change",
                      json.loads(unread.seen[2][-1]["content"])["error"])
        # Reading the canonical skill releases the read gate, but the alias still names a released
        # name, so it cannot be used to create a second package under that identity.
        read_first = scripted(
            {"role": "assistant", "content": None, "tool_calls": [call("call_view", "skill_view",
                                                                       {"name": "learned-audit-coverage"})]},
            {"role": "assistant", "content": None,
             "tool_calls": [call("call_propose", "skillhub_propose", alias_proposal)]})
        self.assertIsNone(reviewer.run_tool_loop(read_first, PROJECTED, reader))
        self.assertIn("create needs a name outside the catalog",
                      json.loads(read_first.seen[2][-1]["content"])["error"])
        # A patch under the alias only lands once its canonical text has been read, and the
        # learner then grows that release instead of replacing it.
        patch = dict(CANDIDATE, action="patch", procedure={**PROPOSAL, "name": "learned-alias-notes"})
        blind = scripted({"role": "assistant", "content": None,
                          "tool_calls": [call("call_propose", "skillhub_propose", patch)]})
        self.assertIsNone(reviewer.run_tool_loop(blind, PROJECTED, reader))
        self.assertIn("read the existing skill before proposing a change",
                      json.loads(blind.seen[1][-1]["content"])["error"])
        informed = scripted(
            {"role": "assistant", "content": None, "tool_calls": [call("call_view", "skill_view",
                                                                       {"name": "learned-audit-coverage"})]},
            {"role": "assistant", "content": None,
             "tool_calls": [call("call_propose", "skillhub_propose", patch)]})
        verdict = reviewer.run_tool_loop(informed, PROJECTED, reader)
        self.assertEqual(verdict["procedure"]["name"], "learned-alias-notes")

    def test_a_locked_alias_table_fails_closed_instead_of_reading_no_aliases(self):
        """An alias table that cannot be read is never an absent alias."""
        self.reserve_alias("learned-alias-notes", "learned-audit-coverage")
        # A waiting writer is the ordinary case, and the reviewer must not rewrite the canonical
        # skill whose reserved alias it failed to read.
        lock = sqlite3.connect(self.h.ROOT / ".skillhub-state" / "queue.sqlite3", isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        try:
            attempts = (lambda: reviewer.read_aliases(self.h),
                        lambda: reviewer.choose(self.h, PROJECTED,
                                                endpoint="http://127.0.0.1:9/v1", model="local-planner"))
            for attempt in attempts:
                with self.assertRaises(Offline) as refused:
                    attempt()
                self.assertIn("skill alias table unavailable", str(refused.exception))
        finally:
            lock.close()


class GatewayBackendTest(unittest.TestCase):
    def test_choose_uses_gateway_review_complete_round_trip(self):
        cfg = SimpleNamespace(provider="openai-codex", api_base="https://chatgpt.com/backend-api/codex",
                              model="fixture-planner")
        turns = []

        def tool_completion(config, args):
            turns.append(args)
            self.assertIs(config, cfg)
            self.assertEqual({t["function"]["name"] for t in args["tools"]}, proto.NAMES)
            if not any(m["role"] == "tool" for m in args["messages"]):
                return {"role": "assistant", "content": None,
                        "tool_calls": [call("call_gateway_list", "skills_list", {})]}
            return {"role": "assistant", "content": None,
                    "tool_calls": [call("call_gateway_propose", "skillhub_propose", CANDIDATE)]}

        resolver = lambda account: (cfg, "stable")
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            stored = root / "skills" / "learned-audit-coverage"
            stored.mkdir(parents=True)
            (stored / "SKILL.md").write_text(skill_text("learned-audit-coverage"))
            path = os.path.join(folder, "review.sock")
            with socketserver.UnixStreamServer(path, gateway.Handler) as server:
                server.perform = lambda request: gateway.operation("owner", gateway.ROUTES, request,
                                                                   resolver, None, tool_completion)
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    verdict = reviewer.choose(HubStub(root), PROJECTED, gateway_client=GatewayFollow(path))
                finally:
                    server.shutdown()
                    thread.join()
        self.assertEqual(verdict, CANDIDATE)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["messages"][-1]["role"], "tool")
        self.assertIn("learned-audit-coverage", turns[1]["messages"][-1]["content"])

    def test_review_failure_codes(self):
        with tempfile.TemporaryDirectory() as folder:
            for answer, reason in (({"message": {"role": "assistant", "content": "stop"}}, "no_proposal"),
                                   ({"message": "private"}, "review_contract"),
                                   ({"unavailable": True}, "gateway_unavailable")):
                client = SimpleNamespace(route={"snapshot": "stable"}, call=lambda body: answer)
                with self.assertRaises(Offline) as caught:
                    reviewer.choose(HubStub(Path(folder)), PROJECTED, gateway_client=client)
                self.assertEqual(offline_reason(caught.exception), reason)
                self.assertNotIn("private", str(caught.exception))

    def test_completed_but_empty_review_gets_one_bounded_retry(self):
        calls=[]
        def empty(body):
            calls.append(body)
            raise reviewer.offline("no_proposal")
        client=SimpleNamespace(route={"snapshot":"original"},call=empty)
        with tempfile.TemporaryDirectory() as folder,self.assertRaises(Offline):
            reviewer.choose(HubStub(Path(folder)),PROJECTED,gateway_client=client)
        self.assertEqual([c["snapshot"] for c in calls],["original","original"])
        self.assertEqual(calls[0]["messages"],calls[1]["messages"][:-1])

    def test_offline_reply_does_not_fall_back(self):
        client = SimpleNamespace(model="fixture-planner", route={"snapshot": "stable"},
                                 call=lambda body: {"unavailable": True})
        complete = reviewer.gateway_backend(client)
        with self.assertRaises(Offline):
            complete([{"role": "user", "content": "Disposable fictional example."}],
                     [proto.TOOLS["skills_list"]])


class DirectHTTPEndpointTest(unittest.TestCase):
    def test_choose_uses_loopback_openai_compatible_endpoint(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers.get("Authorization"), body))
                done = any(m["role"] == "tool" for m in body["messages"])
                calls = [] if done else [call("call_http_list", "skills_list", {})]
                if done and not any("proposal_only" in (m.get("content") or "") for m in body["messages"]):
                    calls = [call("call_http_propose", "skillhub_propose", CANDIDATE)]
                message = ({"role": "assistant", "content": None, "tool_calls": calls} if calls
                           else {"role": "assistant", "content": "Review complete."})
                data = json.dumps({"id": "chatcmpl-http", "object": "chat.completion", "choices":
                                   [{"index": 0, "message": message,
                                     "finish_reason": "tool_calls" if calls else "stop"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            endpoint = "http://127.0.0.1:%d/v1/chat/completions" % server.server_address[1]
            with patch.dict(os.environ, {"SKILLHUB_REPLAY_API_KEY": "fixture-replay-key"}):
                verdict = reviewer.choose(HubStub(Path("/not-needed")), PROJECTED,
                                          endpoint=endpoint, model="local-planner")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(2)
        self.assertEqual(verdict, CANDIDATE)
        self.assertEqual(len(seen), 2)
        for path, authorization, body in seen:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(authorization, "Bearer fixture-replay-key")
            self.assertEqual(body["model"], "local-planner")
            self.assertEqual({t["function"]["name"] for t in body["tools"]}, proto.NAMES)

    def test_plain_http_endpoint_must_be_loopback_and_versioned(self):
        for endpoint in ("http://model.example/v1", "https://model.example/chat", "ftp://127.0.0.1/v1"):
            with self.assertRaises(ValueError):
                reviewer.http_backend(endpoint, "local-planner")

    def test_plain_http_endpoint_needs_a_clean_loopback_v1_route(self):
        for endpoint in ("http://[::1]:8000/v1/chat/completions", "http://localhost:8000/v1",
                         "http://127.0.0.2:8000/v1/responses", "https://model.example/v1"):
            self.assertTrue(reviewer.http_backend(endpoint, "local-planner"))
        for endpoint in ("http://127.0.0.1:8000/v1?token=1", "http://127.0.0.1:8000/v1#next",
                         "http://owner:secret@127.0.0.1:8000/v1", "http://198.168.1.5:8000/v1",
                         "http://10.0.0.5:8000/v1"):
            with self.assertRaises(ValueError):
                reviewer.http_backend(endpoint, "local-planner")

    def test_review_transport_refuses_proxies_and_redirects(self):
        refusal = urllib.error.HTTPError("http://localhost/", 401, "Unauthorized", {}, None)
        self.addCleanup(refusal.close)
        with patch("urllib.request.build_opener") as build, patch("urllib.request.urlopen") as urlopen:
            build.return_value.open.side_effect = refusal
            complete = reviewer.http_backend("http://127.0.0.1:8000/v1/chat/completions", "local-planner")
            with self.assertRaises(Offline):
                complete([{"role": "user", "content": "Disposable fictional example."}],
                         [proto.TOOLS["skills_list"]])
        build.assert_called_once()
        self.assertTrue(refusal.closed)
        proxy_handler, redirect_handler = build.call_args.args
        self.assertIs(type(proxy_handler), urllib.request.ProxyHandler)
        self.assertEqual(proxy_handler.proxies, {})
        self.assertIs(type(redirect_handler), hub_v3.NoRedirect)
        # Only the opener built above may carry the bearer header.
        urlopen.assert_not_called()
        attempted = urllib.request.Request("http://127.0.0.1:8000/v1/chat/completions")
        try:
            redirect_handler.redirect_request(attempted, attempted.full_url, 302, "Found", {}, None)
        except urllib.error.HTTPError as refusal:
            refusal.close()
        else:
            self.fail("the review transport must refuse a redirect")

    def test_choose_requires_exactly_one_backend(self):
        with self.assertRaises(ValueError):
            reviewer.choose(HubStub(Path("/not-needed")), PROJECTED)
        with self.assertRaises(ValueError):
            reviewer.choose(HubStub(Path("/not-needed")), PROJECTED, endpoint="http://127.0.0.1:9/v1")


if __name__ == "__main__":
    unittest.main()
