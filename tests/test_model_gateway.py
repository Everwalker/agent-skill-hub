import json
import os
from pathlib import Path
import socket
from socketserver import UnixStreamServer
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from hub_v3 import Offline
from model_gateway import GatewayFollow, Handler, operation, policy_at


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
                    with self.assertRaises(Offline):
                        old.factory(None, None, 30, "system", 32)({})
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


if __name__ == "__main__":
    unittest.main()
