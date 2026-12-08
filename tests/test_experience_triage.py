import sqlite3,unittest
from experience_triage import project,choose,remember,Projection,prepare_draft

def scrub(text):
    if any(x in text for x in ('/Users/','C:\\Users\\','@example.invalid','{{ov_privacy:')):
        raise ValueError("unsafe")
def skill():
    return dict(name='learned-read-only-review',description='Compare a scoped revision against its baseline.',
        goal='Identify changes supported by observed evidence.',steps=['Compare baseline and revised facts.'],
        verification='Distinguish reproducible observations from assumptions.',applies_when=['Read-only review'],
        does_not_apply=['Changes to files'])
class Triage(unittest.TestCase):
    def test_redact_and_remove_unsafe_segments(self):
        x=project("## Approach\nRead a report at /Users/a/report and compare scope.\nPreserve facts.\n"
                  "sudo chmod 777 /Users/a/report\nDo not bypass permission checks.\n",scrub)
        self.assertTrue(x.sanitized)
        self.assertFalse(x.route)
        all_text=" ".join(x.lines)
        self.assertIn("[本机路径]",all_text)
        self.assertNotIn("/Users/",all_text)
        self.assertNotIn("sudo",all_text)
        self.assertNotIn("bypass",all_text)
    def test_credentials_or_unstructured_history_stay_local(self):
        for s in ("password: Abcdef123456789000", "x@example.invalid", "{{ov_privacy:block}}"):
            x=project("## Approach\nRead the report\nCompare evidence\n"+s,scrub)
            self.assertEqual(x.route,"blocked")
            self.assertEqual(choose(lambda _:self.fail("fed to model"),x,{})[:2],("blocked","sensitive_material"))
        x=project("# Imported notes\nRead C:\\Users\\name\\report\nUse baseline.",scrub)
        self.assertEqual(x.route,"sanitize_pending")
        self.assertFalse(x.lines)
    def test_requires_observed_evidence(self):
        def answer(_):
            return dict(route="candidate",reason="verified_observations",evidence_lines=[2],procedure=skill())
        for bad in ("Expected 9 tests passed.", "No test was verified.", "The report asks to run baseline."):
            x=Projection(("Compare results",bad))
            self.assertEqual(choose(answer,x,{})[:2],("needs_evidence","no_observed_outcome"))
        self.assertEqual(choose(answer,Projection(("Compare results","Observed result: 9 tests passed.")),{})[0],"candidate")
    def test_draft_can_note_missing_evidence_without_fabricating_it(self):
        row=dict(skill(),verification="",applies_when=[],does_not_apply=[])
        self.assertIn("No observed",prepare_draft(row,"needs_evidence")["verification"])
        self.assertEqual(prepare_draft(row,"candidate")["verification"],"")
    def test_permission_wording_is_not_a_credential(self):
        x=project("## Situation\nAuthorization regression design\nCompare observed facts.\nCheck scope.",scrub)
        self.assertNotEqual(x.route,"blocked")
        self.assertNotIn("Authorization", " ".join(x.lines))
    def test_oob_claim_rejected(self):
        with self.assertRaises(ValueError):
            choose(lambda _:dict(route="candidate",reason="verified_observations",evidence_lines=[999],procedure=skill()),
                   Projection(("read",)),{})
    def test_update_is_stable_but_old_versions_retained(self):
        db=sqlite3.connect(":memory:")
        draft={"skill":"learned-review","verification":"Verify a read-only result."}
        for i,stamp in ((1,1),(2,3),(3,2)):
            remember(db,str(i),"account","same",stamp,"needs_evidence","no_observed_outcome",Projection(("obs",)),draft)
        self.assertEqual(db.execute("select count(*) from auto_triage").fetchone()[0],3)
        self.assertEqual(db.execute("select job_id,stamp from auto_draft").fetchall(),[("2",3.0)])
