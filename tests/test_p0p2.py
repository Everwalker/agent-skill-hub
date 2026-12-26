import unittest, json, sqlite3, tempfile
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch
from types import SimpleNamespace
import mac_checks, mac_service, task_metrics
class P0P2(unittest.TestCase):
 def test_statistical_families_and_objective_cases(self):
  for desc,kind in (
   ("Compute unscaled median absolute deviation with manual median sorting audit","median_mad"),
   ("Validate grouped numerator and denominator counts then calculate pooled and equal-weight group percentage rates","grouped_rate"),
   ("Compute competition rank dense rank and inclusive tie count for descending score ranking","descending_rank")):
   self.assertEqual(mac_checks.family({"description":desc}),kind)
   for i in range(3):
    prompt,data,answer=mac_checks.fixture(kind,i)
    self.assertTrue(prompt); self.assertIsInstance(json.loads(data),dict); self.assertTrue(answer)
    self.assertTrue(all(type(v) in (str,int,bool) for v in answer.values()))
  self.assertIsNone(mac_checks.family({"description":"Compare general statistics, average numbers"}))
 def test_old_observed_method_resolves_from_exact_content(self):
  m={"observed_method":True,"task_family":None,"description":"Compute an unscaled median absolute deviation using sorting"}
  self.assertEqual(mac_checks.resolve_family(m,"Compute median absolute deviation manually, unscaled."),"median_mad")
  self.assertIsNone(mac_checks.resolve_family(dict(m,task_family="reconcile"),"Compute median MAD unscaled"))
 def test_usage_denominators_not_found_is_not_unused_match(self):
  c=task_metrics._counts()
  c.update(tasks=10,used=2,unused=5,matched=3,matched_used=2,matched_unused=1,matched_unknown=0)
  self.assertAlmostEqual(task_metrics._rates(c)["matched_usage_rate"],2/3)
 def test_requalification_preserves_approved_case_history_and_veto(self):
  c=sqlite3.connect(":memory:"); self.addCleanup(c.close)
  c.executescript("""
  CREATE TABLE mac_checks(tag,digest,family,passed);
  CREATE TABLE native_trials(target,skill,tag,digest,status,outcome);
  CREATE TABLE mac_host_runs(target,skill,tag,digest,state,basis,run_id);
  CREATE TABLE mac_host_targets(host,target);
  CREATE TABLE mac_attempts(tag,host,attempts);
  INSERT INTO mac_checks VALUES('t','d','median_mad',1),('bad','d','median_mad',1);
  INSERT INTO native_trials VALUES('one','s','t','d','qualified','verified'),('one','b','bad','d','qualified','verified'),('two','b','bad','d','withdrawn','failed');
  INSERT INTO mac_host_runs VALUES('one','s','t','d','verified','approved-case','old'),('one','b','bad','d','verified','approved-case','veto');
  INSERT INTO mac_host_targets VALUES('codex','one'),('hermes','two');
  INSERT INTO mac_attempts VALUES('t','codex',2),('bad','codex',1);
  """)
  @contextmanager
  def db(_):
   with c: yield c
  with patch.object(mac_service.q,"db",db):
   self.assertEqual(mac_service.reopen_qualified_for_fixed(None,{"t":("d","median_mad"),"bad":("d","median_mad")}),1)
   self.assertEqual(mac_service.reopen_qualified_for_fixed(None,{"t":("d","median_mad")}),0)
  self.assertEqual(c.execute("select status,outcome from native_trials where tag='t'").fetchone(),("recheck",None))
  self.assertEqual(c.execute("select old_run,old_attempts from mac_requalification_history").fetchone(),("old",2))
  self.assertEqual(c.execute("select state,run_id from mac_host_runs where tag='t'").fetchone(),("unverified","old"))
  self.assertEqual(c.execute("select count(*) from native_trials where tag='bad' and outcome='failed'").fetchone()[0],1)
 def test_tie_does_not_promote(self):
  def ask(payload):
   for i in range(3):
    _,data,answer=mac_checks.fixture("median_mad",i)
    if payload["input"]==json.loads(data):return answer
   raise AssertionError(payload)
  scores=mac_checks.assessment("median_mad","candidate",None,ask)
  self.assertEqual(scores["candidate"],3)
  self.assertEqual(scores["baseline"],3)
  self.assertFalse(scores["passed"])
 def test_statistical_oracles(self):
  self.assertEqual(mac_checks.fixture("median_mad",0)[2],{"median":6,"mad":4})
  self.assertEqual(mac_checks.fixture("grouped_rate",0)[2],{"pooled_basis_points":5000,"mean_basis_points":4063,"excluded_groups":1})
  self.assertEqual(mac_checks.fixture("descending_rank",0)[2],{"competition_rank":3,"dense_rank":2,"inclusive_tie_count":3})
 def test_custom_suite_validates_binding_and_rejects_duplicate_inputs(self):
  import mac_checks
  class Hub:
   def __init__(self,r): self.ROOT=r
   def skill_name(self,n):return n
   def git(self,*a):return self.payload
   def scrub_check(self,t):pass
   AUTO_HOLD=__import__("re").compile(r"never-match-this")
  with tempfile.TemporaryDirectory() as tmp:
   h=Hub(Path(tmp).resolve()); meta={"name":"learned-audit","package_sha256":"a"*64}; tag="skill-learned-audit-1.0.0"
   f=h.ROOT/"evaluations/qualification/learned-audit.json";f.parent.mkdir(parents=True)
   rows=[{"task":"Summarize the item counts.","input":{"values":[i,i+7]},"expected":{"total":2}} for i in (10,20,30,40)]
   obj={"tag":tag,"package_sha256":"a"*64,"suite_version":1,"approved_by_owner":True,"cases":rows[:3],"native_case":rows[3]}
   def write():
    h.payload=json.dumps(obj);f.write_text(h.payload)
   write();got=mac_checks.approved_suite(h,meta,tag);self.assertEqual(len(got["cases"]),3)
   obj["native_case"]=rows[0];write()
   with self.assertRaisesRegex(ValueError,"duplicate"):mac_checks.approved_suite(h,meta,tag)
   obj["native_case"]=rows[3];obj["package_sha256"]="b"*64;write()
   with self.assertRaisesRegex(ValueError,"exact package"):mac_checks.approved_suite(h,meta,tag)
 def test_reject_class_fixed_reasons(self):
  import daily
  self.assertEqual(daily.reject_class(ValueError("outside private text-only policy")),"reject_policy")
  self.assertEqual(daily.reject_class(ValueError("no active standalone grant")),"reject_grant")
  self.assertEqual(daily.reject_class(OSError("sensitive path")),"reject_internal")
 def test_matched_usage_and_stale_late_completion(self):
  c=sqlite3.connect(":memory:"); self.addCleanup(c.close)
  @contextmanager
  def db(_):
   with c: yield c
  with patch.object(task_metrics,"db",db):
   task_metrics.begin(None,"codex","session1","unmatched","audit",mode="none")
   task_metrics.finish(None,"codex","session1","unmatched","not_applicable","success",False)
   task_metrics.begin(None,"hermes","session1","found","audit",skill="test",version="1.0.0",mode="trial")
   task_metrics.begin(None,"antigravity","session1","synthetic","audit",selection="synthetic",mode="none")
   c.execute("UPDATE task_metrics SET started_at=datetime('now','-3 days') WHERE mode='trial'")
   report=task_metrics.summary(None)
   self.assertEqual(report["tasks"],2)
   self.assertEqual(report["no_match"],1)
   self.assertEqual(report["matched_unknown"],1)
   self.assertEqual(report["stale_open"],1)
   self.assertIsNone(report["matched_usage_rate"])
   task_metrics.finish(None,"hermes","session1","found","no","success",True)
   report=task_metrics.summary(None)
   self.assertEqual(report["stale_open"],0)
   self.assertEqual(report["matched_usage_rate"],1)
 def test_alert_recent_failure_reason_aware(self):
  self.assertNotIn("codex_save_rejected",mac_service.handoff_alerts("codex",{"rejected":1,"staged":0},now=86400*3))
  self.assertIn("codex_save_rejected",mac_service.handoff_alerts("codex",{"rejected":100,"staged":0},now=120))
  self.assertNotIn("codex_save_rejected",mac_service.handoff_alerts("codex",{"rejected":100,"reject_policy":100},now=120))
if __name__=="__main__": unittest.main()
