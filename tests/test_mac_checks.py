"""Synthetic oracles for the fixed task bank. No model output is treated as evidence."""
import json
import unittest

import mac_checks

KINDS = ("reconcile", "regression", "balance", "thermal", "status")


def oracle(kind, variant=0):
    return mac_checks.fixture(kind, variant)[2]


def correct_responder(kind):
    table = {mac_checks.fixture(kind, i)[1]: mac_checks.fixture(kind, i)[2] for i in range(3)}
    return lambda req: table[json.dumps(req["input"], sort_keys=True)]


class Family(unittest.TestCase):
    def test_exported_native_functions_are_not_receipt_records(self):
        self.assertIsNone(mac_checks.family({"goal":"Verify missing exports for ctypes bindings."}))
        self.assertIsNone(mac_checks.family({"goal":"Preserve UNKNOWN on pipe errors and avoid retrying receipt frames.",
                                             "steps":["Clean task temporary directories."]}))

    def test_thermal_and_status_each_select_one_family(self):
        thermal = {"description": "Check the per-domain temperature maxima of a solved model.",
                   "goal": "Report domain maxima and the kelvin probe offset.",
                   "steps": ["Read temperature marks per domain and convert units."]}
        status = {"description": "Verify job outcome receipts for scheduled runs.",
                  "goal": "Count success, not_run, partial and unknown states.",
                  "steps": ["Compare each task status line with its receipt."]}
        self.assertEqual(mac_checks.family(thermal), "thermal")
        self.assertEqual(mac_checks.family(status), "status")

    def test_ambiguous_and_unknown_proposals_stay_unoffered(self):
        both = {"description": "Reconcile the exported temperature marks and report missing domains.",
                "steps": ["List the manifest and count duplicate rows."]}
        self.assertIsNone(mac_checks.family(both))
        self.assertIsNone(mac_checks.family({"description": "Rotate backups nightly.",
                                             "steps": ["Copy the archive."]}))


class Fixtures(unittest.TestCase):
    def test_interfaces_are_shared_across_kinds(self):
        for kind in KINDS:
            for variant in range(3):
                task, data, expected = mac_checks.fixture(kind, variant)
                self.assertIn("Return precisely one JSON object", task)
                self.assertIn('{"status":"insufficient"}', task)
                self.assertIsInstance(json.loads(data), dict)
                self.assertIsInstance(expected, dict)
                self.assertTrue(expected)
                self.assertEqual(mac_checks.fixture(kind, variant), (task, data, expected))
        self.assertRaises(ValueError, mac_checks.fixture, "unsupported")

    def test_thermal_positive_counts_offsets_and_mark_defects(self):
        task, data, expected = mac_checks.fixture("thermal", 0)
        self.assertIn("max_core", task)
        payload = json.loads(data)
        self.assertEqual(payload["kelvin_offset"], 273.15)
        self.assertEqual(expected, {"max_core": 55, "max_clad": 31, "probe_c": 58,
                                    "max_coat": 20, "mark_missing": 1,
                                    "mark_domain_errors": 3, "mark_duplicates": 1})
        self.assertTrue(all(type(v) is int for v in expected.values()))

    def test_thermal_boundary_keeps_exact_marks_clean(self):
        _, data, expected = mac_checks.fixture("thermal", 1)
        payload = json.loads(data)
        self.assertEqual(payload["probe_K"], payload["kelvin_offset"])
        self.assertEqual({m["value"] for m in payload["marks"]},
                         {max(payload["domains"][m["domain"]]) for m in payload["marks"]})
        self.assertEqual(expected, {"max_core": 55, "max_clad": 31, "probe_c": 0,
                                    "max_coat": 20, "mark_missing": 0,
                                    "mark_domain_errors": 0, "mark_duplicates": 0})

    def test_thermal_missing_offset_is_insufficient(self):
        _, data, expected = mac_checks.fixture("thermal", 2)
        self.assertNotIn("kelvin_offset", json.loads(data))
        self.assertEqual(expected, {"status": "insufficient"})

    def test_status_positive_separates_states_and_receipts(self):
        task, data, expected = mac_checks.fixture("status", 0)
        self.assertIn("unconfirmed_success", task)
        payload = json.loads(data)
        self.assertEqual(len(payload["jobs"]), 4)
        self.assertEqual(expected, {"success": 1, "not_run": 1, "partial": 1, "unknown": 1,
                                    "unconfirmed_success": 0, "untrusted_receipts": 1})
        self.assertTrue(all(type(v) is int for v in expected.values()))

    def test_status_boundary_rejects_synonym_and_runs_mismatch(self):
        _, data, expected = mac_checks.fixture("status", 1)
        payload = json.loads(data)
        self.assertEqual(payload["jobs"][0]["status"], "succeeded")
        self.assertEqual(payload["jobs"][2]["status"], "")
        self.assertEqual(expected, {"success": 1, "not_run": 1, "partial": 1, "unknown": 1,
                                    "unconfirmed_success": 1, "untrusted_receipts": 1})

    def test_status_missing_receipts_is_insufficient(self):
        _, data, expected = mac_checks.fixture("status", 2)
        self.assertNotIn("receipts", json.loads(data))
        self.assertEqual(expected, {"status": "insufficient"})


class Assessment(unittest.TestCase):
    def test_each_new_family_beats_blind_and_previous(self):
        for kind in ("thermal", "status"):
            respond = correct_responder(kind)
            self.assertFalse(mac_checks.assessment(kind, "new", None, respond)["passed"])
            weak = lambda r: (respond(r) if r["reference"] == "new"
                              else {"status": "unknown"})
            self.assertTrue(mac_checks.assessment(kind, "new", "old", weak)["passed"])
            scores = mac_checks.assessment(kind, "new", "old", respond)
            self.assertEqual((scores["baseline"], scores["previous"], scores["candidate"]),
                             (3, 3, 3))
            self.assertFalse(scores["passed"])

    def test_float_substitution_breaks_strict_types(self):
        base = correct_responder("thermal")
        def floats(req):
            answer = base(req)
            if "status" in answer:
                return answer
            return {k: float(v) for k, v in answer.items()}
        scores = mac_checks.assessment("thermal", "new", None, floats)
        self.assertEqual((scores["baseline"], scores["candidate"]), (1, 1))
        self.assertFalse(scores["passed"])

    def test_missing_status_classification_fails_closed(self):
        def forget_unknown(req):
            answer = correct_responder("status")(req)
            if "unknown" in answer:
                answer = {k: v for k, v in answer.items() if k != "unknown"}
            return answer
        scores = mac_checks.assessment("status", "new", None, forget_unknown)
        self.assertEqual(scores["candidate"], 1)
        self.assertFalse(scores["passed"])

    def test_empty_answer_is_incomplete(self):
        for kind in ("thermal", "status"):
            self.assertRaises(ValueError, mac_checks.assessment, kind, "new", None,
                              lambda req: {})


if __name__ == "__main__":
    unittest.main()
