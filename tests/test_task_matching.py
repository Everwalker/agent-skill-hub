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

    def test_bilingual_terms(self):
        cases = [
            ("Grouped success rates and pooled proportions", "分组成功率与合并比例"),
            ("Competition and dense rankings with ties", "同分的竞赛排名和稠密排名"),
            ("Mean, median and unscaled median absolute deviation", "求未缩放的中位数和中位绝对偏差"),
        ]
        for description, query in cases:
            self.meta.update(description=description)
            self.h.portable_body.return_value = "", self.body.replace("Unique IDs", "Numeric data")
            for _, task in cases:
                expected = "verified" if task == query else "none"
                self.assertEqual(a.search(self.h, "hermes", task)["mode"], expected, task)
            for task in ("mean median", "平均值和中位数", "整理旅行照片", "plan a holiday"):
                self.assertEqual(a.search(self.h, "hermes", task)["mode"], "none", task)

    def test_mad_scale_exclusions(self):
        self.meta.update(description="Median and unscaled MAD")
        for exclusion in ("normal-consistent scaled MAD", "scaled MAD"):
            self.h.portable_body.return_value = "", self.body.replace("No unique ID", exclusion + "\nmissing values")
            for task in ("median and unscaled MAD", "求未缩放MAD", "未缩放的中位数和中位绝对偏差"):
                self.assertEqual(a.search(self.h, "hermes", task)["mode"], "verified", task)
            for task in ("unscaled MAD with missing values", "median and normal-consistent scaled MAD", "median and scaled MAD",
                         "中位数和已缩放的中位绝对偏差"):
                self.assertEqual(a.search(self.h, "hermes", task)["mode"], "none", task)

    def test_shared_nouns_are_not_missing_prerequisites(self):
        self.meta.update(description="Calculate grouped rates and pooled percentage from counts")
        self.h.portable_body.return_value="",self.body.replace("No unique ID",
            "Inputs provide only precomputed rates without underlying counts.")
        self.assertEqual(self.find("Find pooled percentage and mean of defined grouped rates from accepted and attempted counts"),"verified")
        self.assertEqual(self.find("Find pooled percentage from rates without counts"),"none")

    def test_rank_direction_is_a_condition_not_a_matching_noun(self):
        self.meta.update(description="Competition rank and dense rank for tied descending scores.")
        self.h.portable_body.return_value="",self.body.replace("No unique ID","Lower scores rank first.")
        for task in ("Audit competition rank for tied descending scores",
                     "calculate tied scores competition rank dense rank","同分的竞赛排名和稠密排名"):
            self.assertEqual(self.find(task),"verified",task)
        for task in ("competition rank with lower scores first","ascending dense rank of scores",
                     "低分优先的竞赛排名和稠密排名"):
            self.assertEqual(self.find(task),"none",task)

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
