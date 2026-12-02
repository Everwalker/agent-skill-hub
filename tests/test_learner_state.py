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

    def test_bounded_suite_preserves_core_and_all_negative_controls(self):
        earlier=[{"id":"p","kind":"positive"},{"id":"b","kind":"boundary"},{"id":"safety","kind":"negative"}]
        earlier.extend({"id":"b"+str(n),"kind":"boundary"} for n in range(21))
        delta=[{"id":"fresh","kind":"positive"}]
        result=ls.suite_window(earlier,delta)
        ids=[c["id"] for c in result]
        self.assertEqual(len(result),24)
        self.assertTrue({"p","b","safety","b20","fresh"}.issubset(ids))
        self.assertNotIn("b0",ids)
