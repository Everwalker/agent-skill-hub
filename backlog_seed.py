"""Controlled mining of existing OpenViking memory into the learner queue.

OpenViking is only read. A candidate is scored locally and, with --apply, placed
in the same durable queue an Experience already uses, where the existing
evaluation, replay and publication policy stays in charge.
"""
import argparse
from pathlib import Path
import re
import sys

import auto_learn as learn
import hub_v3 as q
import experience_triage as triage
import learner_state as ls
import ov_hub as ov

MEMORIES="viking://~/memories"
ROOTS=("experiences","preferences")
SIDECARS=(".abstract.md",".overview.md",".source.json")
MAX_MEMORY_BYTES=64_000
MIN_CHARS=80
PAGES=20
# The same hard lines experience_triage refuses to project, plus the ordinary key=value
# spellings a configuration note carries, so a mined memory never reaches a model prompt
# with a credential in it.
SECRETS=(triage.HARD,re.compile(r"(?i)(?:api[_-]?key|password|passphrase|secret|token|bearer)\s*[:=]"))
# ov_hub.SEGMENT is the grammar every later ov_hub path check uses; validating with it here
# means backlog_seed never queues a URI the rest of the pipeline would reject.
MEMORY_URI=re.compile(r"viking://(?:~|user/[^/]+)/memories/(?:" + ov.SEGMENT + r"/)*"
                      + ov.SEGMENT + r"\.md\Z")
# Section names the hub and OpenViking actually produce, in both languages.
STRUCTURE=((re.compile(r"(?im)^\s{0,3}#{1,4}\s*(?:(?:situation|context)\b|场景|背景)"),"situation"),
           (re.compile(r"(?im)^\s{0,3}#{1,4}\s*(?:(?:approach|method)\b|方法|做法)"),"approach"),
           (re.compile(r"(?im)^\s{0,3}#{1,4}\s*(?:(?:steps|procedure)\b|步骤|操作)"),"steps"),
           (re.compile(r"(?im)^\s{0,3}#{1,4}\s*(?:(?:reflect|reflection)\b|复盘|反思)"),"reflect"))
VERIFICATION=re.compile(r"(?im)^\s{0,3}#{1,4}\s*verification\b|^[ \t]*[-*][ \t]+.*"
                        r"(verified|confirmed|passed|checked)|验证|验收")
BULLET=re.compile(r"(?m)^[ \t]*[-*+][ \t]+\S")
NOISE=re.compile(r"(?i)<[a-z/][a-z0-9]*\b|https?://|[A-Za-z0-9+/]{64,}={0,2}")

def accepted_path(rel):
    """A recursive listing may reach CJK names and spaces but must stay in the root."""
    if not rel or rel.startswith("/") or "\\" in rel or any(ord(ch)<32 for ch in rel):
        return False
    path=Path(rel)
    if path.is_absolute() or any(part in (".","..","") for part in path.parts):
        return False
    # Generated summaries and provenance sidecars are not memories in their own right.
    if path.name in SIDECARS or any(part.startswith(".") for part in path.parts):
        return False
    return path.suffix.lower()==".md"

def contains_secret(text):
    return any(pattern.search(text) for pattern in SECRETS)

def listing(api,root,offset):
    """One bounded page of memory files under one explicitly configured root."""
    base=MEMORIES+"/"+root
    data=api.call("GET","fs/ls",{"uri":base,"recursive":"true","node_limit":ls.PAGE,"offset":offset,
                                 "sort_by":"mtime","sort_order":"desc","abs_limit":0,
                                 "include_abstract":"false"})
    if data is None:
        return [],False
    if isinstance(data,dict):
        data=data.get("items",data.get("entries"))
    q.must(isinstance(data,list) and len(data)<=ls.PAGE,"unexpected memory list response")
    canonical="viking://user/"+str(api.user)+"/memories/"+root+"/" if getattr(api,"user",None) else None
    found={}
    for row in data:
        if not isinstance(row,dict) or row.get("isDir") is not False:
            continue
        rel=row.get("rel_path")
        if not isinstance(rel,str) or not accepted_path(rel):
            continue
        uri=base+"/"+rel
        reported=row.get("uri")
        # The service may answer with the account-expanded form; keep the configured form.
        if reported!=uri and not (canonical and reported==canonical+rel):
            continue
        if not MEMORY_URI.fullmatch(uri):
            continue
        try:
            stamp=learn.epoch(row.get("modTime"))
        except (ValueError,OverflowError):
            continue
        size=row.get("size")
        if isinstance(size,int) and 0<size<=MAX_MEMORY_BYTES:
            found[uri]={"uri":uri,"root":root,"size":size,"mod_time":stamp}
    return list(found.values()),len(data)==ls.PAGE

def list_memories(api,roots=ROOTS):
    entries=[]
    for root in roots:
        offset=0
        pages=0
        while True:
            rows,more=listing(api,root,offset)
            entries.extend(rows)
            pages+=1
            if not more:
                break
            q.must(pages<PAGES,"memory listing exceeded the bounded scan")
            offset+=ls.PAGE
    return entries

def score_memory(uri,raw_text,min_chars=MIN_CHARS):
    """Rate how well one memory reads as a reusable, checkable procedure."""
    text=raw_text if isinstance(raw_text,str) else ""
    detail={"uri":uri,"chars":len(text)}
    if contains_secret(text):
        return dict(detail,eligible=False,score=0,reason="possible secret or private address")
    sections=[label for pattern,label in STRUCTURE if pattern.search(text)]
    bullets=len(BULLET.findall(text))
    verified=bool(VERIFICATION.search(text))
    noisy=bool(NOISE.search(text))
    score=min(40,15*len(sections))+min(25,5*bullets)+(20 if verified else 0)+(10 if not noisy else 0)
    if len(text.strip())<min_chars:
        return dict(detail,eligible=False,score=score,reason=f"shorter than {min_chars} characters")
    if not sections and bullets<2:
        return dict(detail,eligible=False,score=score,reason="no procedural structure")
    reason=(("sections: "+", ".join(sections)) if sections else "sections: none")
    reason+=f"; {bullets} bullets; "+("verification cue" if verified else "no verification cue")
    if noisy:
        reason+="; noisy content"
    return dict(detail,eligible=True,score=min(100,score),reason=reason,sections=sections,
                bullets=bullets,verification=verified,noisy=noisy)

def scan_backlog(api,roots=ROOTS,limit=10,min_chars=MIN_CHARS,query=None):
    """Rank reusable memories. Nothing is written to OpenViking or to Git."""
    entries=list_memories(api,roots)
    needle=query.strip().casefold() if isinstance(query,str) and query.strip() else None
    scored=[]
    unreadable=0
    for entry in entries:
        if needle and needle not in entry["uri"].casefold():
            continue
        try:
            text=api.read(entry["uri"])
        except (ValueError,OSError):
            unreadable+=1
            continue
        if not isinstance(text,str) or len(text.encode())>MAX_MEMORY_BYTES:
            continue
        verdict=score_memory(entry["uri"],text,min_chars)
        if not verdict["eligible"]:
            continue
        scored.append({"uri":entry["uri"],"root":entry["root"],"score":verdict["score"],
                       "reason":verdict["reason"],"size":entry["size"],"mod_time":entry["mod_time"]})
    scored.sort(key=lambda x:(-x["score"],-x["mod_time"],x["uri"]))
    return {"scanned":len(entries),"eligible":len(scored),"unreadable":unreadable,
            "candidates":scored[:limit]}

def seed_queue(h,api,roots=ROOTS,limit=10,min_chars=MIN_CHARS,query=None,apply=False):
    """Queue selected memories with the learner's own durable job identity."""
    found=scan_backlog(api,roots,limit,min_chars,query)
    source=str(getattr(api,"identity",""))
    jobs=[]
    for row in found["candidates"]:
        job_id=ls.key(row["uri"],row["mod_time"],source)
        legacy=ls.key(row["uri"],row["mod_time"])
        status="preview"
        if apply:
            with ls.store(h) as c:
                c.execute("""CREATE TABLE IF NOT EXISTS auto_seen (
                          id TEXT PRIMARY KEY, status TEXT, skill TEXT)""")
                if c.execute("SELECT 1 FROM auto_seen WHERE id IN (?,?)",(job_id,legacy)).fetchone():
                    status="already processed"
                else:
                    # Seeded jobs carry seeded=1 so the learner can tell a deliberate backlog
                    # queueing from a poll and consume memories older than --since.
                    columns={r[1] for r in c.execute("PRAGMA table_info(auto_jobs)")}
                    if "seeded" not in columns:
                        c.execute("ALTER TABLE auto_jobs ADD COLUMN seeded INTEGER NOT NULL DEFAULT 0")
                    added=c.execute("""INSERT OR IGNORE INTO auto_jobs(id,uri,stamp,source,seeded)
                                      VALUES (?,?,?,?,1)""",
                                (job_id,row["uri"],row["mod_time"],source)).rowcount
                    status="queued" if added else "already queued"
        jobs.append({"uri":row["uri"],"score":row["score"],"mod_time":row["mod_time"],"status":status})
    return {"applied":bool(apply),"scanned":found["scanned"],"eligible":found["eligible"],
            "unreadable":found["unreadable"],"queued":sum(1 for x in jobs if x["status"]=="queued"),
            "jobs":jobs}

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--roots",default=",".join(ROOTS),help="comma separated: experiences,preferences")
    cli.add_argument("--limit",type=int,default=10)
    cli.add_argument("--min-chars",type=int,default=MIN_CHARS)
    cli.add_argument("--query",help="only consider memories whose URI contains this text")
    cli.add_argument("--apply",action="store_true",help="queue the selected URIs; default only previews")
    a=cli.parse_args()
    roots=tuple(dict.fromkeys(x.strip() for x in a.roots.split(",") if x.strip()))
    q.must(roots and set(roots)<=set(ROOTS),"choose roots from "+", ".join(ROOTS))
    q.must(1<=a.limit<=50 and 1<=a.min_chars<=4000,"invalid backlog limits")
    h=learn.registry()
    try:
        result=seed_queue(h,ov.api_from_env("READER"),roots,a.limit,a.min_chars,a.query,a.apply)
    except (ValueError,TypeError,KeyError,OSError) as ex:
        print("backlog_seed: "+str(ex),file=sys.stderr)
        return 1
    print(h.dump(result),end="")
    return 0

if __name__=="__main__":
    raise SystemExit(main())
