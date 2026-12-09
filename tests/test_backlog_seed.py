import tempfile
from types import SimpleNamespace
from pathlib import Path
import unittest
from unittest.mock import patch

import auto_learn as learn
import backlog_seed as bs
import learner_state as ls
import ov_hub as ov

STAMP="2030-01-01T00:00:00Z"
LATER="2030-02-01T00:00:00Z"
GOOD="""## Situation
The owner asked for a complete audit of a pinned catalogue and rejected a sampled answer.

## Approach
Enumerate every entry once, then compare the reported count with the enumerated count.

## Steps
- Build the full list from the primary index.
- Compare both counts before reporting anything.
- Checked that the reported count matched the enumerated count.

## Reflect
A sampled audit repeated the same miss twice, so coverage is the check that matters.
"""
PLAIN="""Working notes kept after a long review pass.

- Reused the checkpoint list instead of restarting finished work.
- Re-checked only the failed items in the second pass.
- Confirmed the final count matched the recorded checkpoint count.
"""
SECRETIZED=GOOD+"Use the token sk-"+"T3stCredential"*3+" when calling the reader.\n"
MAILED=PLAIN+"Send the summary to owner.name@example.com before publishing it.\n"
SHORT="## Approach\n- Compare the two counts once.\n"
PROSE=("The reviewer restated the same long observation about how the pipeline behaved during "
        "the migration window, and the note records no check anyone could repeat. ") * 4

def row(root,rel,stamp=STAMP,size=None,uri=None):
    return {"rel_path":rel,"uri":uri or f"viking://~/memories/{root}/{rel}","isDir":False,
            "modTime":stamp,"size":size if size is not None else len(GOOD.encode())}

class FakeOpenViking:
    """Read-only stand-in for ov_hub.API over an explicitly supplied listing."""
    def __init__(self,listings,contents,user="dawei"):
        self.user=user
        self.identity="9f2ce5b0"
        self.listings=listings
        self.contents=contents
        self.calls=[]
        self.reads=[]
    def call(self,method,path,query=None):
        self.calls.append((method,path,query["uri"],query["offset"]))
        if path!="fs/ls":
            raise AssertionError("backlog mining must only list memories")
        rows=self.listings.get(query["uri"],[])
        return rows[query["offset"]:query["offset"]+query["node_limit"]]
    def read(self,uri):
        self.reads.append(uri)
        if uri not in self.contents:
            raise ov.RetryableOpenViking("memory unavailable")
        return self.contents[uri]

class ScoringTests(unittest.TestCase):
    def test_structure_sections_and_bullets_are_ranked(self):
        good=bs.score_memory("viking://~/memories/experiences/good.md",GOOD)
        plain=bs.score_memory("viking://~/memories/experiences/plain.md",PLAIN)
        self.assertTrue(good["eligible"] and plain["eligible"])
        self.assertEqual(good["sections"],["situation","approach","steps","reflect"])
        self.assertTrue(good["verification"] and plain["verification"])
        self.assertGreater(good["score"],plain["score"])
        self.assertTrue(0<plain["score"]<=100)
    def test_secret_short_and_unstructured_content_is_rejected(self):
        rejected={"secret":SECRETIZED,"email":MAILED,"short":SHORT,"prose":PROSE,
                  "privacy ref":GOOD+"{{ov_privacy:openviking-reader-key}}\n"}
        for label,text in rejected.items():
            verdict=bs.score_memory("viking://~/memories/experiences/x.md",text)
            self.assertFalse(verdict["eligible"],label)
        self.assertIn("secret",bs.score_memory("u",SECRETIZED)["reason"])
    def test_key_value_credentials_are_rejected(self):
        # Ordinary key=value spellings join the experience_triage hard lines.
        for label,text in (("api key",PLAIN+"export api_key = A1b2C3d4E5f6G7h8\n"),
                           ("password",GOOD+"password: hunter2\n"),
                           ("bearer",GOOD+"Authorization = Bearer "+"Z1q9W8e7R6t5Y4u3I2o9P0s8\n")):
            verdict=bs.score_memory("u",text)
            self.assertFalse(verdict["eligible"],label)
            self.assertIn("secret",verdict["reason"],label)
        self.assertIn("shorter than 80",bs.score_memory("u",SHORT)["reason"])
        self.assertIn("no procedural structure",bs.score_memory("u",PROSE)["reason"])
    def test_noise_lowers_the_score(self):
        clean=bs.score_memory("u",GOOD)
        noisy=bs.score_memory("u",GOOD+"See https://example.invalid for the full trace.\n")
        self.assertTrue(noisy["eligible"])
        self.assertLess(noisy["score"],clean["score"])

class BacklogTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.hub=Path(tmp.name).resolve()/"hub"; self.hub.mkdir()
        self.h=SimpleNamespace(ROOT=self.hub)
        self.experiences="viking://~/memories/experiences"
        self.preferences="viking://~/memories/preferences"
    def api(self,experiences=(),preferences=(),contents=None):
        return FakeOpenViking({self.experiences:list(experiences),self.preferences:list(preferences)},
                              contents or {})
    def test_recursive_listing_pages_and_normalizes_account_uris(self):
        page=[row("experiences","audit-%03d.md"%n) for n in range(5)]
        api=self.api(experiences=page)
        api.contents={r["uri"]:GOOD for r in page}
        with patch.object(ls,"PAGE",2):
            found=bs.scan_backlog(api,("experiences",),limit=3)
        self.assertEqual(found["scanned"],5)
        self.assertEqual([call[3] for call in api.calls],[0,2,4])
        self.assertEqual(len(found["candidates"]),3)
        self.assertEqual(set(found["candidates"][0]),
                         {"uri","root","score","reason","size","mod_time"})
        self.assertEqual(found["candidates"][0]["mod_time"],learn.epoch(STAMP))
    def test_sidecars_directories_and_escaping_paths_are_skipped(self):
        rows=[row("preferences","dawei/Life-Logger Track A workflow.md"),
              row("preferences","dawei/.abstract.md"),row("preferences","dawei/.source.json"),
              {"rel_path":"dawei/nested","uri":self.preferences+"/dawei/nested","isDir":True,
               "modTime":STAMP,"size":0},
              row("preferences","../escape.md",uri="viking://~/escape.md"),
              row("preferences","outside.md",uri="viking://agent/memories/preferences/outside.md"),
              row("preferences","dawei/审计存量.md",
                  uri="viking://user/dawei/memories/preferences/dawei/审计存量.md")]
        api=self.api(preferences=rows)
        api.contents={self.preferences+"/dawei/Life-Logger Track A workflow.md":GOOD,
                      self.preferences+"/dawei/审计存量.md":PLAIN}
        found=bs.scan_backlog(api,("preferences",))
        self.assertEqual([x["uri"] for x in found["candidates"]],
                         [self.preferences+"/dawei/Life-Logger Track A workflow.md",
                          self.preferences+"/dawei/审计存量.md"])
        self.assertEqual({x["root"] for x in found["candidates"]},{"preferences"})
        self.assertEqual(found["scanned"],2)
    def test_uris_outside_the_ov_hub_segment_grammar_are_never_queued(self):
        rows=[row("experiences","plain audit.md"),
              row("experiences","weird%20name.md"),
              row("experiences","bad trailing space .md")]
        api=self.api(experiences=rows)
        api.contents={self.experiences+"/"+r["rel_path"]:GOOD for r in rows}
        found=bs.scan_backlog(api,("experiences",))
        # A URI ov_hub would reject is dropped before scoring, not queued and retried later.
        self.assertEqual(found["scanned"],1)
        self.assertEqual([x["uri"] for x in found["candidates"]],
                         [self.experiences+"/plain audit.md"])
    def test_unreadable_memory_is_counted_and_skipped(self):
        rows=[row("experiences","missing.md"),row("experiences","present.md")]
        api=self.api(experiences=rows,contents={self.experiences+"/present.md":GOOD})
        found=bs.scan_backlog(api,("experiences",))
        self.assertEqual((found["scanned"],found["unreadable"]),(2,1))
        self.assertEqual([x["uri"] for x in found["candidates"]],[self.experiences+"/present.md"])
    def test_query_filter_selects_a_cjk_uri(self):
        rows=[row("experiences","audit-notes.md"),
              row("preferences","dawei/审计存量.md",
                  uri="viking://user/dawei/memories/preferences/dawei/审计存量.md")]
        api=self.api(experiences=rows[:1],preferences=rows[1:])
        api.contents={self.experiences+"/audit-notes.md":GOOD,
                      self.preferences+"/dawei/审计存量.md":GOOD}
        found=bs.scan_backlog(api,query="审计")
        self.assertEqual([x["uri"] for x in found["candidates"]],
                         [self.preferences+"/dawei/审计存量.md"])
        self.assertEqual(found["scanned"],2)
    def test_apply_adds_the_seeded_column_to_an_older_queue(self):
        rows=[row("experiences","audit-notes.md",stamp=LATER)]
        uri=self.experiences+"/audit-notes.md"
        api=self.api(experiences=rows,contents={uri:GOOD})
        with ls.store(self.h) as c:
            # Rebuild the schema exactly as an older checkout stored it: no source, no seeded.
            c.execute("DROP TABLE auto_jobs")
            c.execute("""CREATE TABLE auto_jobs (id TEXT PRIMARY KEY, uri TEXT NOT NULL,
                      stamp REAL NOT NULL, status TEXT NOT NULL DEFAULT 'discovered',
                      attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                      error_code TEXT NOT NULL DEFAULT '', content_sha TEXT)""")
        applied=bs.seed_queue(self.h,api,limit=5,apply=True)
        self.assertEqual(applied["queued"],1)
        self.assertEqual(applied["jobs"][0]["status"],"queued")
        with ls.store(self.h) as c:
            self.assertEqual(c.execute("SELECT seeded,source FROM auto_jobs").fetchone(),
                             (1,api.identity))
    def test_dry_run_never_writes_and_never_mutates_openviking(self):
        rows=[row("experiences","audit-notes.md",stamp=LATER)]
        api=self.api(experiences=rows,contents={self.experiences+"/audit-notes.md":GOOD})
        result=bs.seed_queue(self.h,api,limit=5)
        self.assertFalse(result["applied"])
        self.assertEqual(result["queued"],0)
        self.assertEqual([x["status"] for x in result["jobs"]],["preview"])
        # Both configured roots are listed, and nothing besides a listing is attempted.
        self.assertEqual({call[0] for call in api.calls},{"GET"})
        self.assertEqual({call[1] for call in api.calls},{"fs/ls"})
        self.assertFalse((self.hub/".skillhub-state").exists())
    def test_apply_queues_once_and_keeps_deduplication(self):
        rows=[row("experiences","audit-notes.md",stamp=LATER)]
        uri=self.experiences+"/audit-notes.md"
        api=self.api(experiences=rows,contents={uri:GOOD})
        applied=bs.seed_queue(self.h,api,limit=5,apply=True)
        self.assertEqual(applied["queued"],1)
        self.assertEqual(applied["jobs"][0]["status"],"queued")
        stamp=learn.epoch(LATER)
        key=ls.key(uri,stamp,api.identity)
        with ls.store(self.h) as c:
            self.assertEqual(c.execute(
                "SELECT uri,stamp,source,status,seeded FROM auto_jobs").fetchone(),
                (uri,stamp,api.identity,"discovered",1))
            c.execute("INSERT INTO auto_seen VALUES (?,'duplicate',NULL)",(ls.key(uri,stamp),))
            c.execute("DELETE FROM auto_jobs WHERE id=?",(key,))
        again=bs.seed_queue(self.h,api,limit=5,apply=True)
        self.assertEqual(again["queued"],0)
        self.assertEqual(again["jobs"][0]["status"],"already processed")
        with ls.store(self.h) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM auto_jobs").fetchone()[0],0)
            c.execute("INSERT INTO auto_seen VALUES (?,NULL,NULL)",(key,))
        repeated=bs.seed_queue(self.h,api,limit=5,apply=True)
        self.assertEqual(repeated["jobs"][0]["status"],"already processed")
        with ls.store(self.h) as c:
            c.execute("DELETE FROM auto_seen")
        second=bs.seed_queue(self.h,api,limit=5,apply=True)
        self.assertEqual(second["queued"],1)
        third=bs.seed_queue(self.h,api,limit=5,apply=True)
        self.assertEqual((third["queued"],third["jobs"][0]["status"]),(0,"already queued"))
        with ls.store(self.h) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM auto_jobs").fetchone()[0],1)

if __name__=="__main__":
    unittest.main()
