import argparse
import io
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import task_assist as a


class Matching(unittest.TestCase):
    def setUp(self):
        self.h = Mock(ROOT=Path("fictional"))
        self.meta = dict(name="learned-list", version="1.0.0", maturity="trial",
                         reviewer=next(iter(a.q.GATES.values())), package_sha256="digest",
                         description="Reconcile export manifests by unique ID")
        self.h.digest.return_value = "digest"
        self.h.snapshot.return_value = self.meta, {"SKILL.md": b"fixture"}, None
        self.body = "## 适用条件\nUnique IDs\n## 不适用\nNo unique ID\n## 操作步骤\nCompare rows"
        self.h.portable_body.return_value = "", self.body
        for module, key, value in [(a.usage_tracker, "managed_meta", {"learned-list": self.meta}),
                                   (a.host_policy, "decision", ("verified", False)),
                                   (a.task_metrics, "begin", None), (a.task_metrics, "finish", None)]:
            p = patch.object(module, key, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def find(self, task, category="data", **kw):
        return a.call(self.h, "hermes", "session", "skillhub_find",
                      dict(task_id="t", task=task, category=category, **kw))["mode"]

    def test_legacy(self):
        self.assertEqual(self.find("Reconcile export manifests"), "verified")
        for mode in ("none", "trial"):
            a.host_policy.decision.return_value = mode, False
            self.assertEqual(self.find("Reconcile export manifests"), "none")

    def test_match(self):
        self.meta.update(observed_method=True, task_family="reconcile")
        self.assertEqual(self.find("帮我核一下这批导出"), "verified")
        self.assertEqual(self.find("帮我核一下", "export-check"), "verified")
        for task in ("核对导出函数", "检查导出格式", "核对导出速度", "核对苹果库存"):
            self.assertEqual(self.find(task, "export-check"), "none", task)
        self.assertEqual(self.find("核对导出并删除重复项"), "blocked")
        self.meta.update(description="按唯一编号核对两份清单", task_family=None)
        self.assertEqual(self.find("帮我核一下这批导出"), "verified")
        self.h.portable_body.return_value = "", self.body.replace("Compare rows", "Delete rows")
        self.assertEqual(self.find("核对两份清单"), "none")

    def test_exclusions(self):
        self.meta.update(observed_method=True, task_family="reconcile", description="按唯一编号核对导出清单")
        for exclusion in ("没有唯一编号", "No unique ID"):
            self.h.portable_body.return_value = "", self.body.replace("No unique ID", exclusion)
            for phrase in ("没有唯一编号", "无唯一编号", "缺少唯一编号", "without unique IDs"):
                self.assertEqual(self.find("核对导出清单，" + phrase), "none", phrase)
            self.assertEqual(self.find("按唯一编号核对导出清单"), "verified")

    def test_cli(self):
        parser = argparse.ArgumentParser()
        a.register(parser.add_subparsers(dest="command"), self.h)
        def run(command, options, data=""):
            args = parser.parse_args([command, "--agent", "hermes", "--session", "s", "--task-id", "t", *options])
            with patch("sys.stdin", io.StringIO(data)):
                args.fn(args)
        options = ["--category", "exports", "--selection", "named"]
        with self.assertRaises(ValueError):
            run("task-find", options, "核对导出" + " " * 500 + "删除")
        run("task-find", options, "核对导出")
        self.assertEqual(a.task_metrics.begin.call_args.kwargs["selection"], "named")
        for flag, expected in [([], None), (["--used", "no"], False), (["--used", "yes"], True)]:
            run("task-outcome", ["--reminded", "no", "--outcome", "success", *flag])
            self.assertIs(a.task_metrics.finish.call_args.kwargs.get("used"), expected)

    def test_contract(self):
        find, end = (tool["inputSchema"] for tool in a.tools())
        self.assertEqual(set(find["required"]), {"grant", "task_id", "category", "task"})
        self.assertEqual(set(end["required"]), {"grant", "task_id", "reminded", "outcome"})
        self.assertEqual(find["properties"]["selection"]["enum"], ["automatic", "named", "synthetic"])
        self.assertEqual(end["properties"]["used"]["type"], "boolean")
        self.assertEqual(self.find("核对导出", excluded=True), "blocked")
        self.assertEqual(a.task_metrics.begin.call_args.kwargs["selection"], "automatic")
        for bad in (dict(selection="other"), dict(grant="extra"), dict(excluded=1)):
            with self.assertRaises(ValueError):
                self.find("核对导出", **bad)
        for used in (None, 1, "yes"):
            with self.assertRaises(ValueError):
                a.call(self.h, "hermes", "session", "skillhub_outcome",
                       dict(task_id="t", reminded="no", outcome="success", used=used))
        a.task_metrics.finish.assert_not_called()
