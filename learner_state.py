"""Durable metadata discovery and retry scheduling for the private learner."""
import hashlib
import time
from itertools import zip_longest
from contextlib import contextmanager

import hub_v3 as q

PAGE=100
TRANSIENT_LIMIT=8
FORMAT_LIMIT=3
PROBE_THRESHOLD=12  # 60 * 2**11 reaches the daily cap.
FORMAT_REASONS=("review_contract","no_proposal")
INFERENCE_REASONS=("inference_unavailable","gateway_timeout","gateway_unavailable",
                   "route_changed","provider_rejected")

def _reason(reason):
    if isinstance(reason,str) and reason in FORMAT_REASONS+INFERENCE_REASONS:
        return reason
    return "inference_unavailable"

def offline_reason(exc):
    if isinstance(exc,TimeoutError) or isinstance(exc.__cause__,TimeoutError):
        return "gateway_timeout"
    return _reason(getattr(exc,"reason",None))

def offline(reason):
    exc=q.Offline(_reason(reason))
    exc.reason=exc.args[0]
    return exc

def key(uri,stamp,source=""):
    payload=(source+"\0"+uri) if source else uri
    return hashlib.sha256(payload.encode()).hexdigest()+":"+str(stamp)

@contextmanager
def store(h):
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS auto_cursor (
                    stream TEXT PRIMARY KEY, next_offset INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS auto_jobs (
                    id TEXT PRIMARY KEY, uri TEXT NOT NULL, stamp REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'discovered',
                    attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                    error_code TEXT NOT NULL DEFAULT '', content_sha TEXT,
                    source TEXT NOT NULL DEFAULT '', seeded INTEGER NOT NULL DEFAULT 0)""")
        columns={r[1] for r in c.execute("PRAGMA table_info(auto_jobs)")}
        if "source" not in columns:
            c.execute("ALTER TABLE auto_jobs ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        # A seeded backlog entry is an explicit owner decision to learn an older memory, so the
        # forward discovery watermark must not hide it again.
        if "seeded" not in columns:
            c.execute("ALTER TABLE auto_jobs ADD COLUMN seeded INTEGER NOT NULL DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS auto_jobs_due ON auto_jobs(status,retry_at,stamp)")
        c.execute("CREATE INDEX IF NOT EXISTS auto_jobs_sha ON auto_jobs(content_sha,status)")
        c.execute("CREATE INDEX IF NOT EXISTS auto_jobs_revision ON auto_jobs(source,uri,stamp)")
        c.execute("""CREATE TABLE IF NOT EXISTS retry_counts(
            job TEXT, reason TEXT, n INTEGER NOT NULL, PRIMARY KEY(job,reason))""")
        yield c

def discover(h,stream,page,since,only=None,budget=8,source=""):
    # Revisit page zero each poll and continue a rolling reconciliation of all pages.
    # Old OV builds do not guarantee global time ordering for recursive ls.
    with store(h) as c:
        rec=c.execute("SELECT next_offset FROM auto_cursor WHERE stream=?",(stream,)).fetchone()
    offset=rec[0] if rec else 0
    staged=0
    latest={}
    def record(entries,next_offset=None):
        nonlocal staged
        with store(h) as c:
            touched=set()
            for uri,stamp in entries:
                if stamp>=since and (only is None or uri==only):
                    event_id=key(uri,stamp,source)
                    cur=c.execute("""INSERT OR IGNORE INTO auto_jobs(id,uri,stamp,source)
                                     VALUES (?,?,?,?)""",(event_id,uri,stamp,source))
                    staged+=cur.rowcount
                    # Only the exact source revision reappearing may reopen a missing job.
                    reopened=c.execute("""UPDATE auto_jobs SET status='discovered',retry_at=0,error_code=''
                              WHERE id=? AND status='source_missing' AND COALESCE(
                                (SELECT n FROM retry_counts WHERE job=? AND reason='rediscovery'),0)<?""",
                              (event_id,event_id,TRANSIENT_LIMIT-1))
                    if reopened.rowcount:
                        c.execute("""INSERT INTO retry_counts VALUES (?,'rediscovery',1)
                                     ON CONFLICT(job,reason) DO UPDATE SET n=n+1""",(event_id,))
                    touched.add(uri)
                    latest[uri]=max(stamp,latest.get(uri,stamp))
            # Only this listing confirms a revision, even if it was already queued.
            # Never infer freshness from a historical MAX(stamp) in the database.
            for uri in touched:
                c.execute("""UPDATE auto_jobs SET status='superseded'
                    WHERE source=? AND uri=? AND stamp<? AND status='discovered'
                      AND seeded=0 AND attempts=0 AND (content_sha IS NULL OR content_sha='')""",
                    (source,uri,latest[uri]))
            if next_offset is not None:
                c.execute("INSERT OR REPLACE INTO auto_cursor VALUES (?,?)",(stream,next_offset))
    if offset:
        head,_=page(0)
        record(head)
    for _ in range(budget):
        entries,more=page(offset)
        # Boot recovery never advances a cursor without committing its discovered jobs.
        record(entries,offset+PAGE if more else 0)
        if not more:
            return staged
        offset+=PAGE
    return staged

def due(h,since,only=None,now=None,limit=3,source=""):
    now=time.time() if now is None else now
    with store(h) as c:
        def batch(status):
            return c.execute("""SELECT id,uri,stamp,error_code FROM auto_jobs
                WHERE status=? AND retry_at<=? AND (stamp>=? OR seeded=1)
                  AND source=? AND (? IS NULL OR uri=?)
                ORDER BY retry_at,stamp,id LIMIT ?""",(status,now,since,source,only,only,limit)).fetchall()
        fresh,retries=batch("discovered"),batch("retry")
    # A failed inference may end the worker cycle. Offer fresh work before that probe.
    first,second=retries,fresh
    if retries and retries[0][3] in INFERENCE_REASONS:
        first,second=fresh,retries
    rows=[row[:3] for pair in zip_longest(first,second) for row in pair if row is not None]
    return rows[:limit] if limit>=0 else rows


def previous_content(h,event_id,digest):
    with store(h) as c:
        c.execute("UPDATE auto_jobs SET content_sha=? WHERE id=?",(digest,event_id))
        # An owner's answer adds evidence outside the body, including after an I/O retry.
        if (c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='owner_feedback'").fetchone()
                and c.execute("SELECT 1 FROM owner_feedback WHERE id=? AND status='answered'",
                              (event_id,)).fetchone()):
            return False
        # Only completed decisions count. Pending evidence and transient failures stay open.
        return c.execute("""SELECT 1 FROM auto_jobs WHERE content_sha=? AND id<>?
                          AND source=(SELECT source FROM auto_jobs WHERE id=?)
                          AND status IN ('released','duplicate','duplicate input','duplicate_input','skipped','done',
                              'not reusable','not_reusable','project_only','blocked','held',
                              'held by the benchmark review')
                          LIMIT 1""",(digest,event_id,event_id)).fetchone() is not None

STATUS_ALIASES={"not reusable":"not_reusable","duplicate input":"duplicate_input",
                "skipped sensitive input":"skipped_sensitive_input"}

def mark(h,event_id,status):
    status=STATUS_ALIASES.get(status,status)
    with store(h) as c:
        c.execute("UPDATE auto_jobs SET status=?,retry_at=0,error_code='' WHERE id=?",(status,event_id))

def retry(h,event_id,error_code,limit=TRANSIENT_LIMIT,now=None):
    now=time.time() if now is None else now
    with store(h) as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT attempts,error_code FROM auto_jobs WHERE id=?",(event_id,)).fetchone()
        if row is None:
            return
        if row[0]==0:
            c.execute("DELETE FROM retry_counts WHERE job=?",(event_id,))
        elif row[1] and not c.execute("SELECT 1 FROM retry_counts WHERE job=?",(event_id,)).fetchone():
            c.execute("INSERT OR IGNORE INTO retry_counts VALUES (?,?,?)",(event_id,row[1],row[0]))
        # Changing transport or contract subtypes must not restart the budget.
        reasons=(INFERENCE_REASONS if error_code in INFERENCE_REASONS else
                 FORMAT_REASONS if error_code in FORMAT_REASONS else (error_code,))
        count=sum(n for reason,n in c.execute("SELECT reason,n FROM retry_counts WHERE job=?",(event_id,))
                  if reason in reasons)
        probe=error_code in INFERENCE_REASONS and count>=PROBE_THRESHOLD
        if not probe:
            c.execute("""INSERT INTO retry_counts VALUES (?,?,1) ON CONFLICT(job,reason)
                         DO UPDATE SET n=n+1""",(event_id,error_code))
            count+=1
        delay=min(3600,60*2**min(count-1,6))
        if error_code in INFERENCE_REASONS:
            limit=None
            delay=min(86400,60*2**min(count-1,PROBE_THRESHOLD-1))
        elif error_code in FORMAT_REASONS:
            limit=min(limit or FORMAT_LIMIT,FORMAT_LIMIT)
        status="dead-letter" if limit is not None and count>=limit else "retry"
        c.execute("UPDATE auto_jobs SET attempts=?,status=?,retry_at=?,error_code=? WHERE id=?",
                  (row[0]+int(not probe),status,now+delay,error_code,event_id))
        return status

def summary(h):
    with store(h) as c:
        counts=dict(c.execute("SELECT status,count(*) FROM auto_jobs GROUP BY status"))
        blocked=[{"id":i,"reason":r} for i,r in c.execute(
            "SELECT id,error_code FROM auto_jobs WHERE status='dead-letter' ORDER BY stamp DESC LIMIT 25")]
        triage_exists=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_triage'").fetchone()
        triage_counts=[{"route":r,"reason":why,"count":n} for r,why,n in c.execute(
            "SELECT route,reason,count(*) FROM auto_triage GROUP BY route,reason ORDER BY route,reason")] if triage_exists else []
        drafts=c.execute("SELECT count(*) FROM auto_draft").fetchone()[0] if triage_exists else 0
    return {"counts":counts,"dead_letters":blocked,"triage":triage_counts,"draft_families":drafts}

def revive(h,event_id):
    with store(h) as c:
        cur=c.execute("""UPDATE auto_jobs SET status='retry',attempts=0,retry_at=0,error_code=''
                      WHERE id=? AND status='dead-letter'""",(event_id,))
        q.must(cur.rowcount==1,"no matching dead-letter job")
    return {"status":"requeued","id":event_id}

def suite_window(earlier,delta,limit=24):
    """Keep the first positive and boundary anchors, negative controls, and latest regressions.

    Old cases remain in immutable Git commits. No negative is dropped to fit the budget.
    """
    anchor=set()
    for kind in ("positive","boundary"):
        first=next((c["id"] for c in earlier if c["kind"]==kind),None)
        if first:
            anchor.add(first)
    fixed=[c for c in earlier if c["kind"]=="negative" or c["id"] in anchor]
    q.must(any(c["kind"]!="negative" for c in delta),"no discriminating new case")
    q.must(len(fixed)+len(delta)<=limit,"protected cases exceed the active budget")
    spare=limit-len(fixed)-len(delta)
    rotating=[c for c in earlier if c["kind"]!="negative" and c["id"] not in anchor]
    return fixed+(rotating[-spare:] if spare else [])+delta
