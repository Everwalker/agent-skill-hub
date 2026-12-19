import errno
import json
import os
from pathlib import Path
import socket
from socketserver import UnixStreamServer
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hub_v3 import Offline
from learner_state import offline_reason
from model_gateway import GatewayFollow, Handler, operation, policy_at, reviewed, serve


APPROVED = ("openai-codex", "https://chatgpt.com/backend-api/codex")


class ModelGateway(unittest.TestCase):
    def setUp(self):
        self.allowed = {APPROVED}
        self.active = SimpleNamespace(provider=APPROVED[0], api_base=APPROVED[1], model="first")
        self.snapshot = "revision-a"
        self.complete = Mock(return_value={"ok": True})
        self.resolver = Mock(side_effect=lambda account: (self.active, self.snapshot))

    def perform(self, request):
        return operation("one-account", self.allowed, request, self.resolver, self.complete)

    def test_timeout_and_sanitized_legacy_failure(self):
        with patch("model_gateway.socket.socket"), patch("model_gateway.read_message") as read:
            read.return_value = {"model": "fixture", "snapshot": "a"}
            client = GatewayFollow("/tmp/unused.sock")
            for response, reason in ((TimeoutError("private"), "gateway_timeout"),
                                     ({"unavailable": True}, "gateway_unavailable"),
                                     ({"unavailable": True, "reason": "private"}, "inference_unavailable")):
                read.side_effect = [response]
                with self.assertRaises(Offline) as caught:
                    client.factory(None, None, 2, "system", 32)({})
                self.assertEqual(read.call_args.args[1], 2)
                self.assertEqual(offline_reason(caught.exception), reason)
                self.assertNotIn("private", str(caught.exception))

    def test_worker_has_scoped_contract_and_inherits_new_model_next_cycle(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            path = os.path.join(folder, "local.sock")
            with UnixStreamServer(path, Handler) as server:
                server.perform = self.perform
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    old = GatewayFollow(path)
                    self.assertEqual(old.model, "first")
                    self.assertEqual(old.factory(None, None, 30, "system", 32)({}), {"ok": True})
                    self.active.model = "second"
                    self.snapshot = "revision-b"
                    with self.assertRaises(Offline) as changed:
                        old.factory(None, None, 30, "system", 32)({})
                    self.assertEqual(offline_reason(changed.exception), "route_changed")
                    new = GatewayFollow(path)
                    self.assertEqual(new.model, "second")
                    self.assertEqual(new.factory(None, None, 30, "system", 32)({}), {"ok": True})
                    self.assertEqual(self.complete.call_count, 2)
                    for c in self.resolver.call_args_list:
                        self.assertEqual(c.args, ("one-account",))
                finally:
                    server.shutdown()
                    thread.join()

    def test_rejects_nonapproved_egress_and_unknown_fields_before_completion(self):
        old = self.perform({"action":"resolve"})
        self.active.api_base = "https://unexpected.example/v1"
        with self.assertRaises(ValueError):
            self.perform(dict(action="complete", snapshot=old["snapshot"], system="system", tokens=32, input={}))
        with self.assertRaises(ValueError):
            self.perform(dict(action="resolve", account="another"))
        self.complete.assert_not_called()
        self.assertEqual(self.resolver.call_count, 2)

    def test_invalid_payload_bounds(self):
        for tokens in (True, 0, 5001, 1.5):
            with self.assertRaises(ValueError):
                self.perform(dict(action="complete", snapshot=self.snapshot, system="system", tokens=tokens, input={}))
        self.resolver.assert_not_called()

    def test_offline_has_no_fallback(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            with self.assertRaises(Offline):
                GatewayFollow(os.path.join(folder, "missing.sock"))

    def test_loopback_route_still_bound_to_the_allowed_pair(self):
        self.allowed = {("omlx", "http://127.0.0.1:8000/v1")}
        self.active = SimpleNamespace(provider="omlx", api_base="http://127.0.0.1:9999/v1", model="first")
        with self.assertRaises(ValueError):
            self.perform(dict(action="complete", snapshot=self.snapshot, system="system", tokens=32, input={}))
        self.active.api_base = "http://127.0.0.1:8000/v1"
        self.assertEqual(self.perform(dict(action="complete", snapshot=self.snapshot, system="system",
                                           tokens=32, input={})), {"value": {"ok": True}})
        self.assertEqual(self.complete.call_count, 1)

    def test_policy_is_positive_allowlist_and_cannot_be_world_readable_or_symlinked(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            file = Path(folder) / "policy.json"
            body = dict(version=1, socket=str(Path(folder) / "local.sock"), account="owner",
                        allow=[dict(provider=APPROVED[0], api_base=APPROVED[1])])
            file.write_text(json.dumps(body))
            file.chmod(0o600)
            self.assertEqual(policy_at(file), (Path(body["socket"]), "owner", {APPROVED}))
            link = Path(folder) / "alias.json"
            link.symlink_to(file)
            with self.assertRaises(OSError):
                policy_at(link)
            file.chmod(0o644)
            with self.assertRaises(ValueError):
                policy_at(file)
            file.chmod(0o600)
            body["allow"][0]["api_base"] += "/redirect"
            file.write_text(json.dumps(body))
            with self.assertRaises(ValueError):
                policy_at(file)

    def test_local_loopback_routes_are_limited_to_reviewed_completion_paths(self):
        self.assertTrue(reviewed("omlx", "http://[::1]:8000/v1/chat/completions"))
        self.assertTrue(reviewed("openai-compatible", "http://localhost:8080/v1/responses"))
        self.assertTrue(reviewed("vllm", "http://127.0.0.2:8000/v1"))
        for api_base in ("http://127.0.0.1:8000/v1/redirect", "http://127.0.0.1:8000/v1/chat/completions/next",
                         "http://127.0.0.1:8000/v1/models", "http://127.0.0.1:8000/v1beta",
                         "http://localhost:8080/v1/responses/stream",
                         "http://[::1]:8000/v1?token=1", "http://[::1]:8000/v1#next",
                         "http://owner:secret@127.0.0.1:8000/v1", "http://198.168.1.5:8000/v1"):
            self.assertFalse(reviewed("omlx", api_base))


class ConfiguredProviderPolicy(unittest.TestCase):
    def allowed_for(self, allow):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            file = Path(folder) / "policy.json"
            file.write_text(json.dumps(dict(version=1, socket=str(Path(folder) / "local.sock"),
                                            account="owner", allow=allow)))
            file.chmod(0o600)
            return policy_at(file)[2]

    def test_loopback_openai_compatible_routes_are_accepted(self):
        for provider, api_base in (("omlx", "http://127.0.0.1:8000/v1"),
                                   ("openai-compatible", "http://localhost:8080/v1"),
                                   ("vllm", "http://127.0.0.1:8000/v1/chat/completions"),
                                   ("lmstudio", "http://localhost:1234/v1")):
            self.assertEqual(self.allowed_for([dict(provider=provider, api_base=api_base)]),
                             {(provider, api_base)})

    def test_reviewed_https_providers_need_a_clean_versioned_base(self):
        allow = [dict(provider="openai", api_base="https://api.openai.com/v1"),
                 dict(provider="deepseek", api_base="https://api.deepseek.com/api/v1"),
                 dict(provider="anthropic", api_base="https://api.anthropic.com/v1"),
                 dict(provider="openai-compatible", api_base="https://gateway.example.com/api/v1")]
        self.assertEqual(len(self.allowed_for(allow)), len(allow))

    def test_unreviewed_egress_still_fails_closed(self):
        for allow in ([dict(provider="openai-codex",
                             api_base="https://chatgpt.com/backend-api/codex/redirect")],
                      [dict(provider="omlx", api_base="http://127.0.0.1:8000/v1?token=1")],
                      [dict(provider="omlx", api_base="http://127.0.0.1:8000/v1/redirect")],
                      [dict(provider="omlx", api_base="http://[::1]:8000/v1/chat/completions/stream")],
                      [dict(provider="omlx", api_base="http://model.example/v1")],
                      [dict(provider="omlx", api_base="http://127.0.0.1/v1")],
                      [dict(provider="unreviewed-vlm", api_base="http://127.0.0.1:8000/v1")],
                      [dict(provider="openai", api_base="https://api.openai.com/v1/chat/completions")],
                      [dict(provider="openai", api_base="https://api.openai.com")],
                      [dict(provider="openai", api_base="https://intruder.example/v1#x")],
                      [dict(provider="qwen", api_base="https://dashscope.aliyuncs.com/compatible-mode/v1")]):
            with self.assertRaises(ValueError):
                self.allowed_for(allow)
        with self.assertRaises(ValueError):
            self.allowed_for([])


class GatewayRestart(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.path = root / "local.sock"
        self.policy = root / "policy.json"
        self.policy.write_text(json.dumps(dict(
            version=1, socket=str(self.path), account="owner",
            allow=[dict(provider=APPROVED[0], api_base=APPROVED[1])])))
        self.policy.chmod(0o600)
        import logging
        self.addCleanup(logging.disable, logging.root.manager.disable)

    def test_restart_and_cleanup(self):
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        with patch.object(UnixStreamServer, "serve_forever") as run:
            serve(self.policy)
            run.assert_called_once()
        self.assertFalse(self.path.exists())

    def test_live_listener_preserved(self):
        with UnixStreamServer(str(self.path), Handler):
            original = self.path.lstat()
            with self.assertRaises(OSError) as caught:
                serve(self.policy)
            self.assertEqual(caught.exception.errno, errno.EADDRINUSE)
            self.assertTrue(os.path.samestat(self.path.lstat(), original))

    def test_file_and_symlink_preserved(self):
        self.path.write_text("keep")
        with self.assertRaises(ValueError):
            serve(self.policy)
        self.assertEqual(self.path.read_text(), "keep")
        self.path.unlink()
        self.path.symlink_to(self.policy)
        with self.assertRaises(ValueError):
            serve(self.policy)
        self.assertTrue(self.path.is_symlink())

    def test_probe_error_and_replacement_preserved(self):
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        with patch.object(socket.socket, "connect", side_effect=OSError(errno.EACCES, "denied")):
            with self.assertRaises(PermissionError):
                serve(self.policy)
        self.assertTrue(self.path.is_socket())

        def replace(_address):
            self.path.rename(self.path.with_suffix(".old"))
            with socket.socket(socket.AF_UNIX) as other:
                other.bind(str(self.path))
            raise ConnectionRefusedError(errno.ECONNREFUSED, "stale")

        with patch.object(socket.socket, "connect", side_effect=replace):
            with self.assertRaises(OSError) as caught:
                serve(self.policy)
        self.assertEqual(caught.exception.errno, errno.EAGAIN)
        self.assertTrue(self.path.is_socket())

    def test_lock_and_exit_preserve_replacement(self):
        def replace():
            with self.assertRaises(BlockingIOError) as caught:
                serve(self.policy)
            self.assertEqual(caught.exception.gateway_stage, "lock")
            self.path.rename(self.path.with_suffix(".old"))
            with socket.socket(socket.AF_UNIX) as other:
                other.bind(str(self.path))

        with patch.object(UnixStreamServer, "serve_forever", side_effect=replace):
            serve(self.policy)
        self.assertTrue(self.path.is_socket())


class CodexReviewProtocol(unittest.TestCase):
    def test_proposal_enum_types(self):
        from native_review_protocol import TOOLS
        props = TOOLS["skillhub_propose"]["function"]["parameters"]["properties"]
        for name in ("action", "route", "reason"):
            self.assertEqual(props[name]["type"], "string")
            self.assertTrue(props[name]["enum"])

    def test_installed_adapter_requires_completed_stream(self):
        try:
            from openviking.models.vlm.backends.codex_responses_adapter import CodexCompletionsAdapter
            from openviking.models.vlm.backends.codex_vlm import CodexVLM
        except ModuleNotFoundError as exc:
            if exc.name!="openviking":
                raise
            self.skipTest("optional OpenViking SDK unavailable")
        try:
            from openviking.session.bounded_input import scoped_output_limit
        except ModuleNotFoundError:
            scoped_output_limit=lambda:None
        ns = SimpleNamespace
        events = []
        adapter = CodexCompletionsAdapter(lambda: ns(responses=ns(create=lambda **kw: iter(events))), "fixture")
        native = Mock(spec=CodexVLM)
        native.get_client.return_value = ns(chat=ns(completions=adapter))
        cfg = ns(provider=APPROVED[0], api_base=APPROVED[1], model="fixture", get_vlm_instance=lambda: native)
        request = dict(action="review_complete", snapshot="s", messages=[dict(role="user", content="fixture")],
                       tool_names=["skills_list"], tokens=2500)

        def review():
            return operation("fixture", {APPROVED}, request, resolver=lambda _: (cfg, "s"))

        item = ns(type="function_call", name="skills_list", arguments="{}", call_id="call_fixture")
        done = ns(type="response.output_item.done", item=item)
        for events in ([ns(type="response.failed")], [done], [done, ns(type="response.incomplete")]):
            with self.assertRaises(Offline) as failure:
                review()
            self.assertEqual(offline_reason(failure.exception), "inference_unavailable")
            self.assertIsNone(scoped_output_limit())
        events = [ns(type="response.completed", response=ns(status="completed", output=[item]))]
        self.assertEqual(review()["message"]["tool_calls"][0]["id"], "call_fixture")
        item.arguments = "broken"
        with self.assertRaises(Offline) as error:
            review()
        self.assertEqual(offline_reason(error.exception), "review_contract")


if __name__ == "__main__":
    unittest.main()
