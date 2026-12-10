import unittest
import auto_learn
import experience_triage as tri
import hub_v3 as q
import native_hermes_review as native
import skill_reviewer as hub
from test_skill_reviewer import CANDIDATE, PROPOSAL
h=auto_learn.registry()
class ReviewContractV2(unittest.TestCase):
    def test_shared_tool_recovers_from_invalid_procedure(self):
        cat=hub.Catalog({}, {}, h.scrub_check)
        bad=dict(CANDIDATE,procedure=dict(PROPOSAL,goal_note="extra"))
        with self.assertRaisesRegex(ValueError,"procedure"):
            hub.propose(bad,{},set(),[{"line":1}],cat,set())
        with self.assertRaisesRegex(ValueError,"evidence"):
            hub.propose(dict(route="not_reusable",reason="one_off_fact",evidence_lines=[1],procedure=None),
                        {},set(),[{"line":1}],cat,set())
    def test_native_uses_same_contract_with_read_gate(self):
        n="learned-existing"
        cat=hub.Catalog({n:"Existing approved example."},{n:"body"},h.scrub_check)
        patch=dict(CANDIDATE,action="patch",procedure=dict(PROPOSAL,name=n))
        with self.assertRaisesRegex(ValueError,"read the existing"):
            native.validate_proposal(patch,cat,set(),[{"line":1}])
        v=native.validate_proposal(patch,cat,{n},[{"line":1}])
        self.assertEqual(set(v),set(CANDIDATE))
        self.assertEqual(v["procedure"]["name"],n)
    def test_plain_archive_phrases_are_not_held(self):
        for s in ("Compare the signed archive payload bytes without modifying them.",
                  "Never modify archived payload bytes.", "核对归档清单 SHA-256。"):
            self.assertFalse(h.AUTO_HOLD.search(s))
            self.assertIsNone(tri.MUTATING.search(s))
        self.assertTrue(h.AUTO_HOLD.search("malware payload"))
        self.assertTrue(h.AUTO_HOLD.search("payload"))
        self.assertTrue(tri.MUTATING.search("malware payload"))
