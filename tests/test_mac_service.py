import json
import unittest

import auto_learn as learn
import hub_v3 as q
import mac_checks
import mac_service as service
import test_auto_learn as original
import trial_rollout as trial
import usage_tracker


class MacCycle(unittest.TestCase):
    def setUp(self):
        fixture=original.LearningRoute()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.h=fixture.h
        self.f=fixture
        self.homes=service.pilots(self.h)
        fixture.args.mac_since="2026-12-12T00:00:00Z"
        service.setup(self.h)

    def test_confirmed_missing_preserves_rows_and_reappearing_revision(self):
        from types import SimpleNamespace
        source=SimpleNamespace(identity="same",read=lambda _:None)
        uri=learn.ROOT_URI+"/missing.md"
        listing=lambda _:([(uri,1.0)],False)
        service.state.discover(self.h,"stream",listing,0,source=source.identity)
        with service.state.store(self.h) as c:
            c.execute("UPDATE auto_jobs SET status='dead-letter', attempts=3, error_code='invalid_input'")
        self.assertEqual(service.reconcile_sources(self.h,source),{"not_found":1})
        self.assertEqual(service.inspect_queue(self.h)["counts"],{"source_missing":1})
        service.state.discover(self.h,"stream",listing,0,source=source.identity)
        self.assertEqual(service.inspect_queue(self.h)["counts"],{"discovered":1})

    def test_known_results_are_private_before_three_receipts(self):
        def draft(_):
            obj=original.LearningRoute.draft(self.f,None)
            obj["steps"].append("Count repeated export IDs and detect missing receipts.")
            return obj
        self.f.draft=draft
        self.f.learned("verified_observations",lambda s:"Observed result" in s)
        name=self.f.name
        initial=usage_tracker.managed_meta(self.h)[name]
        self.assertEqual(initial["maturity"],"trial")
        self.assertTrue(initial["isolated_trial"])
        self.assertEqual(learn.publish_managed(self.h,None,approved={}),[])
        tag="skill-"+name+"-1.0.0"
        with q.db(self.h) as c:
            c.execute("INSERT INTO mac_checks VALUES(?,?,?,?,?,?)",
                      (tag,initial["package_sha256"],"reconcile",1,"{}",1))
        for idx,(home,host) in enumerate(self.homes):
            trial.stage(self.h,home,host)
            with trial.ledger(self.h) as c:
                c.execute("UPDATE native_trials SET outcome='verified' WHERE target=?",
                          (trial.key(trial.target(self.h,home,host),host),))
            self.assertEqual(service.promote(self.h,self.homes)["promoted"],int(idx==2))
        self.assertEqual(usage_tracker.managed_meta(self.h)[name]["maturity"],"verified")
        for home,host in self.homes:
            trial.reconcile(self.h,home,host)
        with trial.ledger(self.h) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM mac_verified").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM native_trials WHERE status='installed'").fetchone()[0],0)
        self.assertEqual(service.promote(self.h,self.homes)["promoted"],0)

    def test_no_matching_oracle_cannot_publish(self):
        self.f.learned("verified_observations",lambda s:"Observed result" in s)
        meta=usage_tracker.managed_meta(self.h)[self.f.name]
        self.assertEqual(meta["maturity"],"auto-draft")
        self.assertEqual(learn.publish_managed(self.h,None,approved={}),[])

    def test_unknown_outcomes_remain_unregistered(self):
        self.f.learned("verified_observations",lambda s:"export batch" in s)
        self.assertEqual(service.private_drafts(self.h),{"count":1,"blocked":0})
        draft,=(q.state(self.h)/"drafts").glob("*/*/SKILL.md")
        self.assertEqual(self.h.skill_maturity(draft.read_bytes()),"auto-draft")
        self.assertEqual(learn.catalog(self.h),{})
        self.assertEqual(service.private_drafts(self.h)["count"],1)

    def test_machine_comparison_rejects_ties_and_selects_measurable_gain(self):
        for kind in ("balance","reconcile","regression"):
            correct={mac_checks.fixture(kind,i)[1]:mac_checks.fixture(kind,i)[2] for i in range(3)}
            def respond(req):
                return correct[json.dumps(req["input"],sort_keys=True)]
            self.assertFalse(mac_checks.assessment(kind,"new",None,respond)["passed"])
            self.assertTrue(mac_checks.assessment(kind,"new","old",lambda r:respond(r)
                            if r["reference"]=="new" else {"status":"unknown"})["passed"])

    def test_failure_visible_and_other_stages_continue(self):
        health=service.Health(self.h)
        def down():
            raise q.Offline("not logged")
        for _ in range(2):
            health.stage("learning",down)
        health.stage("usage",lambda:{"loads":0})
        self.assertEqual(health.data["learning"]["consecutive"],2)
        self.assertNotIn("not logged",health.path.read_text())
        self.assertIn("last_ok",health.data["usage"])
        health.stage("learning",lambda:{})
        self.assertEqual(health.data["learning"]["consecutive"],0)
