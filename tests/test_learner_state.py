import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import learner_state as ls

class DurableDiscoveryTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.h=SimpleNamespace(ROOT=Path(t.name))

    def test_inference_probe_and_fresh_work_share_batch(self):
        page=lambda _: ([(str(i),i) for i in range(4)],False)
        ls.discover(self.h,"s",page,0)
        for i in range(3):
            for reason in ("gateway_timeout","gateway_unavailable")*7:
                self.assertEqual(ls.retry(self.h,ls.key(str(i),i),reason,now=0),"retry")
        self.assertEqual([r[1] for r in ls.due(self.h,0,now=86399)],["3"])
        self.assertEqual([r[1] for r in ls.due(self.h,0,now=86400)],["3","0","1"])
        with ls.store(self.h) as c:
            self.assertEqual(c.execute("SELECT max(attempts) FROM auto_jobs").fetchone()[0],ls.PROBE_THRESHOLD)
            c.execute("UPDATE auto_jobs SET status='source_missing',error_code='not_found' WHERE uri='0'")
        ls.discover(self.h,"s",page,0)
        self.assertTrue(ls.due(self.h,0,only="0",now=1))

    def test_format_subtypes_share_a_bounded_budget(self):
        ls.discover(self.h,"s",lambda _: ([("a",1)],False),0)
        for reason,status in zip(("review_contract","no_proposal","review_contract"),
                                 ("retry","retry","dead-letter")):
            self.assertEqual(ls.retry(self.h,ls.key("a",1),reason,None),status)

    def test_large_recursive_listing_wrap_and_restart(self):
        calls=[]
        def page(offset):
            calls.append(offset)
            if offset==2200:
                return [("viking://~/memories/experiences/new.md",20.)],False
            return [],True
        for _ in range(5):
            ls.discover(self.h,"owner",page,10.,budget=5,source="owner")
        self.assertIn(2200,calls)
        self.assertEqual(len(ls.due(self.h,10.,now=30.,source="owner")),1)
        ls.discover(self.h,"owner",page,10.,budget=1,source="owner")
        self.assertEqual(calls[-1],0)
        self.assertFalse(ls.due(self.h,10.,now=30.,source="different-user"))

    def test_failure_does_not_advance_uncommitted_page(self):
        uri="viking://~/memories/experiences/new.md"
        def failed(offset):
            if offset==0:
                return [(uri,20.)],True
            raise OSError("offline test")
        with self.assertRaises(OSError):
            ls.discover(self.h,"owner",failed,10.)
        with ls.store(self.h) as c:
            self.assertEqual(c.execute("SELECT next_offset FROM auto_cursor").fetchone()[0],100)
        self.assertEqual(len(ls.due(self.h,10.,now=30.)),1)

    def test_retries_back_off_dead_letter_and_revive(self):
        uri="viking://~/memories/experiences/new.md"
        ls.discover(self.h,"owner",lambda i: ([(uri,20.)],False),10.)
        eid=ls.due(self.h,10.,now=30.)[0][0]
        self.assertEqual(ls.retry(self.h,eid,"temporary_io",limit=2,now=30.),"retry")
        self.assertFalse(ls.due(self.h,10.,now=89.))
        self.assertTrue(ls.due(self.h,10.,now=90.))
        self.assertEqual(ls.retry(self.h,eid,"temporary_io",limit=2,now=90.),"dead-letter")
        self.assertFalse(ls.due(self.h,10.,now=1000.))
        self.assertEqual(ls.summary(self.h)["dead_letters"][0]["reason"],"temporary_io")
        ls.revive(self.h,eid)
        self.assertTrue(ls.due(self.h,10.,now=1000.))

    def test_content_dedup_keeps_account_boundary(self):
        a="viking://~/memories/experiences/a.md"
        b="viking://~/memories/experiences/b.md"
        digest="arbitrary-test-digest"
        for source in ("one","two"):
            ls.discover(self.h,source,lambda i: ([(a,20.),(b,21.)],False),10.,source=source)
        x=ls.key(a,20.,"one"); y=ls.key(b,21.,"one"); z=ls.key(a,20.,"two")
        self.assertFalse(ls.previous_content(self.h,x,digest))
        ls.mark(self.h,x,"released")
        self.assertTrue(ls.previous_content(self.h,y,digest))
        self.assertFalse(ls.previous_content(self.h,z,digest))

    def test_retries_count_per_reason_and_offline_does_not_exhaust(self):
        ls.discover(self.h,"s",lambda i:([("source",1.)],False),0.)
        job=ls.key("source",1.)
        for _ in range(10):
            self.assertEqual(ls.retry(self.h,job,"inference_unavailable",None,now=10),"retry")
        for _ in range(2):
            self.assertEqual(ls.retry(self.h,job,"invalid_input",3,now=10),"retry")
            self.assertEqual(ls.retry(self.h,job,"temporary_io",now=10),"retry")
        self.assertEqual(ls.retry(self.h,job,"invalid_input",3,now=10),"dead-letter")
        ls.revive(self.h,job)
        self.assertEqual(ls.retry(self.h,job,"invalid_input",3,now=10),"retry")

    def test_seeded_backlog_jobs_are_due_below_the_watermark(self):
        seeded="viking://~/memories/preferences/dawei/older-note.md"
        fresh="viking://~/memories/experiences/newer.md"
        stale="viking://~/memories/experiences/stale.md"
        ls.discover(self.h,"owner",lambda i: ([(fresh,20.)],False),10.,source="owner")
        with ls.store(self.h) as c:
            c.execute("INSERT INTO auto_jobs(id,uri,stamp,source,seeded) VALUES (?,?,?,?,1)",
                      (ls.key(seeded,5.,"owner"),seeded,5.,"owner"))
            c.execute("INSERT INTO auto_jobs(id,uri,stamp,source) VALUES (?,?,?,?)",
                      (ls.key(stale,4.,"owner"),stale,4.,"owner"))
        self.assertEqual(sorted(x[1] for x in ls.due(self.h,10.,now=30.,source="owner")),
                         [fresh,seeded])
        # A memory the owner never queued still respects the forward watermark, and another
        # account's queue stays separate.
        self.assertNotIn(stale,[x[1] for x in ls.due(self.h,10.,now=30.,source="owner")])
        self.assertFalse(ls.due(self.h,10.,now=30.,source="other"))

    def test_legacy_job_table_gains_the_seeded_column(self):
        state=self.h.ROOT/".skillhub-state"; state.mkdir(parents=True,exist_ok=True)
        with contextlib.closing(sqlite3.connect(state/"queue.sqlite3")) as legacy, legacy:
            legacy.execute("""CREATE TABLE auto_jobs (id TEXT PRIMARY KEY, uri TEXT NOT NULL,
                stamp REAL NOT NULL, status TEXT NOT NULL DEFAULT 'discovered',
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                error_code TEXT NOT NULL DEFAULT '', content_sha TEXT)""")
            legacy.execute("INSERT INTO auto_jobs(id,uri,stamp) VALUES (?,?,?)",
                           ("legacy-id","viking://~/memories/preferences/old.md",5.))
        with ls.store(self.h) as c:
            self.assertIn("seeded",[row[1] for row in c.execute("PRAGMA table_info(auto_jobs)")])
            c.execute("UPDATE auto_jobs SET seeded=1,source='owner' WHERE id='legacy-id'")
        self.assertEqual([row[0] for row in ls.due(self.h,10.,now=30.,source="owner")],["legacy-id"])

    def test_bounded_suite_preserves_core_and_all_negative_controls(self):
        earlier=[{"id":"p","kind":"positive"},{"id":"b","kind":"boundary"},{"id":"safety","kind":"negative"}]
        earlier.extend({"id":"b"+str(n),"kind":"boundary"} for n in range(21))
        delta=[{"id":"fresh","kind":"positive"}]
        result=ls.suite_window(earlier,delta)
        ids=[c["id"] for c in result]
        self.assertEqual(len(result),24)
        self.assertTrue({"p","b","safety","b20","fresh"}.issubset(ids))
        self.assertNotIn("b0",ids)

    def test_only_current_metadata_supersedes_unconsumed_revisions(self):
        with ls.store(self.h) as c:
            for stamp in range(1,11):
                c.execute("INSERT INTO auto_jobs(id,source,uri,stamp) VALUES (?,'s','u',?)",
                          (ls.key("u",stamp,"s"),stamp))
            for stamp,change in enumerate(("seeded=1","attempts=1","content_sha='sha'",
                                           "status='retry'","status='done'","source='other'",
                                           "uri='other'"),2):
                c.execute("UPDATE auto_jobs SET "+change+" WHERE stamp=?",(stamp,))
        def poll(stamps):
            return ls.discover(self.h,"s",lambda _: ([("u",i) for i in stamps],False),0,source="s")
        self.assertEqual(poll([1]),0)
        self.assertNotIn("superseded",ls.summary(self.h)["counts"])
        self.assertEqual(poll([9]),0)
        self.assertEqual(ls.summary(self.h)["counts"]["superseded"],1)
        self.assertEqual(poll([12,11]),2)
        with ls.store(self.h) as c:
            rows=dict(c.execute("SELECT stamp,status FROM auto_jobs"))
        self.assertEqual(len(rows),12)
        self.assertEqual([i for i in sorted(rows) if rows[i]=="superseded"],[1,9,10,11])
        self.assertEqual((rows[5],rows[6],rows[12]),("retry","done","discovered"))

    def test_due_retry_precedes_fresh_backlog_only_after_backoff(self):
        ls.discover(self.h,"s",lambda _: ([("new",1),("failed",2)],False),0)
        ls.retry(self.h,ls.key("failed",2),"temporary_io",now=10)
        self.assertEqual(ls.due(self.h,0,now=69,limit=1)[0][1],"new")
        self.assertEqual(ls.due(self.h,0,now=70,limit=1)[0][1],"failed")

    def test_content_decisions_and_supplementary_evidence(self):
        ls.discover(self.h,"s",lambda _: ([("a",1),("b",2)],False),0)
        a,b=ls.key("a",1),ls.key("b",2)
        ls.previous_content(self.h,a,"sha")
        for status in ("retry","waiting","dead-letter","needs_evidence","awaiting_feedback","superseded"):
            ls.mark(self.h,a,status)
            self.assertFalse(ls.previous_content(self.h,b,"sha"),status)
        for status in ("duplicate input","not_reusable","project_only","blocked","held",
                       "held by the benchmark review"):
            ls.mark(self.h,a,status)
            self.assertTrue(ls.previous_content(self.h,b,"sha"),status)
        with ls.store(self.h) as c:
            c.execute("CREATE TABLE owner_feedback(id TEXT PRIMARY KEY,status TEXT)")
            c.execute("INSERT INTO owner_feedback VALUES (?,'answered')",(b,))
        ls.retry(self.h,b,"temporary_io")
        self.assertFalse(ls.previous_content(self.h,b,"sha"))

    def test_older_page_cannot_reopen_a_revision_from_the_same_poll(self):
        def page(offset):
            return ([("u",1)],False) if offset else ([("u",2)],True)
        self.assertEqual(ls.discover(self.h,"s",page,0),2)
        self.assertEqual([r[2] for r in ls.due(self.h,0)],[2])
