"""Passive cross-agent skill usage telemetry and lifecycle review.

The scanners only read the session logs each host already writes, and only
credit a load when the log names the exact managed SKILL.md. Promotion is a
Git catalog change; stale skills are reported for owner review, never deleted.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import hub_v3 as q

MAX_LOG_BYTES=16*1024*1024
MAX_LINE_BYTES=200_000
HOSTS=("codex","hermes","antigravity")
MANAGED=re.compile(r"learned-[a-z0-9]+(?:-[a-z0-9]+)*\Z")
REVIEWERS=("automatic-heldout-v1","hermes-bridge-v1")
COLUMNS={"codex":"codex_loads","hermes":"hermes_loads","antigravity":"antigravity_loads"}
DEFAULT_LOGS={"codex":".codex/sessions","hermes":".hermes/sessions","antigravity":".gemini/antigravity/brain"}
RESULTS=("tool_result","function_call_output","custom_tool_call_output","tool_call_output")
# These are the install roots skillctl publishes to, so a load is only credited
# for a path the hub itself manages.
AGENT_SKILL_PATH=".agents/skills/"
ANTIGRAVITY_SKILL_PATH=".gemini/config/skills/"
OV_PRIVATE="viking://~/skills"
SAFE_SESSION=re.compile(r"[A-Za-z0-9_.-]{1,160}\Z")

def registry():
    import auto_learn as learn
    return learn.registry()

def managed_meta(h):
    """Active private skills this hub's automation is responsible for."""
    out={}
    for p in sorted((h.ROOT/"catalog").glob("*.json"))[:200]:
        if p.is_symlink():
            continue
        try:
            meta=h.read_json(p)
        except (ValueError,OSError):
            continue
        if not isinstance(meta,dict) or meta.get("name")!=p.stem or meta.get("scope")!="private":
            continue
        # A learned- name or an automated reviewer means this hub owns the skill.
        if not MANAGED.fullmatch(p.stem) and meta.get("reviewer") not in REVIEWERS:
            continue
        out[p.stem]=meta
    return out

def log_files(base,suffixes):
    """Bounded regular log files below an explicitly configured directory.

    Symlinked directories and files are skipped, so a stray link in a session
    store can never pull an unrelated file into the scan.
    """
    if base is None:
        return
    base=Path(base)
    if base.is_symlink() or not base.is_dir():
        return
    stack=[base]
    while stack:
        current=stack.pop()
        try:
            entries=sorted(os.scandir(current),key=lambda x:x.name)
        except OSError:
            continue
        for entry in entries:
            p=Path(entry.path)
            if p.is_symlink():
                continue
            if p.is_dir():
                stack.append(p)
                continue
            try:
                if p.suffix in suffixes and p.is_file() and p.stat().st_size<=MAX_LOG_BYTES:
                    yield p
            except OSError:
                continue

def jsonl(path):
    """Object events in one JSON Lines log; malformed lines are skipped."""
    with path.open("rb") as f:
        for raw in f:
            if len(raw)>MAX_LINE_BYTES:
                continue
            try:
                event=json.loads(raw)
            except ValueError:
                continue
            if isinstance(event,dict):
                yield event

def whole_json(path):
    """Events from a host that stores one JSON document per session."""
    try:
        value=json.loads(path.read_bytes())
    except (ValueError,UnicodeError):
        return
    rows=value.get("events",value.get("messages",[])) if isinstance(value,dict) else value
    if isinstance(rows,dict):
        rows=[rows]
    for row in rows if isinstance(rows,list) else []:
        if isinstance(row,dict):
            yield row

def session_key(path):
    # A stable per-file key is what makes repeated scans idempotent.
    return path.stem if SAFE_SESSION.fullmatch(path.stem) else hashlib.sha256(
        path.stem.encode()).hexdigest()[:32]

def observed_at(event,path):
    stamp=event.get("timestamp") or event.get("ts") or event.get("time")
    if isinstance(stamp,str):
        try:
            value=datetime.fromisoformat(stamp.replace("Z","+00:00"))
        except ValueError:
            value=None
        if value is not None and value.tzinfo is not None:
            return value.timestamp()
    return path.stat().st_mtime

def failed_result(event):
    if event.get("type") not in RESULTS:
        return False
    return event.get("is_error") is True or event.get("isError") is True or bool(event.get("error"))

def load_hits(path,managed,detect):
    """Skills a whole log shows being loaded, mapped to the first observation."""
    rows=list(jsonl(path) if path.suffix==".jsonl" else whole_json(path))
    failed={row.get("tool_call_id") for row in rows if failed_result(row)
            and isinstance(row.get("tool_call_id"),str)}
    hits={}
    for row in rows:
        ident=row.get("tool_call_id")
        if isinstance(ident,str) and ident in failed:
            continue
        for name in detect(row,managed):
            hits.setdefault(name,observed_at(row,path))
    return hits

def codex_load(event,managed):
    """Skills an official Codex rollout line shows being read successfully."""
    item=event.get("item") if isinstance(event.get("item"),dict) else event
    payload=item.get("payload") if isinstance(item.get("payload"),dict) else item
    kind=payload.get("type")
    if kind=="mcp_tool_call":
        # Same shape and rule as evaluation_contracts.verify_codex_trace.
        if item.get("status")=="completed" and not item.get("error") and isinstance(
                payload.get("tool"),str) and payload["tool"].endswith("read"):
            requested=json.dumps(payload.get("arguments",{}),ensure_ascii=False)
            return {x for x in managed if "/"+x+"/SKILL.md" in requested}
        return set()
    if kind not in ("function_call","custom_tool_call","command_execution"):
        return set()
    if kind=="command_execution" and payload.get("exit_code") not in (0,None):
        return set()
    text=json.dumps([payload.get("arguments",""),payload.get("input",""),
                     payload.get("command","")],ensure_ascii=False)
    return {x for x in managed if AGENT_SKILL_PATH+x+"/SKILL.md" in text
            or OV_PRIVATE+"/"+x+"/SKILL.md" in text}

def hermes_load(event,managed):
    """Skills a Hermes session loaded through skill_view or an OpenViking read."""
    if event.get("type") not in ("tool_use","tool_result","tool_call"):
        return set()
    name=event.get("name") or event.get("tool") or ""
    args=event.get("input") or event.get("args") or event.get("arguments") or {}
    if not isinstance(name,str) or event.get("is_error") is True or bool(event.get("error")):
        return set()
    if name=="skill_view" and isinstance(args,dict) and not args.get("file_path"):
        loaded=args.get("name")
        return {loaded} & managed if isinstance(loaded,str) else set()
    if name.endswith("read"):
        text=args if isinstance(args,str) else json.dumps(args,ensure_ascii=False)
        return {x for x in managed if "/"+x+"/SKILL.md" in text}
    return set()

def antigravity_load(event,managed):
    """Skills loaded in an Antigravity brain log, flat or paired tool events."""
    call=event.get("tool_call") if isinstance(event.get("tool_call"),dict) else event
    name=call.get("tool") or call.get("tool_name") or call.get("name") or ""
    if not isinstance(name,str):
        return set()
    args=call.get("args") or call.get("arguments") or call.get("input") or {}
    text=args if isinstance(args,str) else json.dumps(
        [args,call.get("path",""),call.get("uri","")],ensure_ascii=False)
    if name=="read_file":
        return {x for x in managed if ANTIGRAVITY_SKILL_PATH+x+"/SKILL.md" in text}
    if name.endswith("read"):
        return {x for x in managed if "/"+x+"/SKILL.md" in text}
    return set()

def scan_codex_logs(codex_dir,managed):
    out=[]
    for path in log_files(codex_dir,(".jsonl",)):
        session=session_key(path)
        for name,stamp in load_hits(path,managed,codex_load).items():
            out.append({"host":"codex","session_id":session,"skill":name,"observed_at":stamp})
    return out

def scan_hermes_logs(hermes_dir,managed):
    out=[]
    for path in log_files(hermes_dir,(".jsonl",".json")):
        session=session_key(path)
        for name,stamp in load_hits(path,managed,hermes_load).items():
            out.append({"host":"hermes","session_id":session,"skill":name,"observed_at":stamp})
    return out

def scan_antigravity_logs(antigravity_dir,managed):
    out=[]
    for path in log_files(antigravity_dir,(".jsonl",)):
        session=session_key(path)
        for name,stamp in load_hits(path,managed,antigravity_load).items():
            out.append({"host":"antigravity","session_id":session,"skill":name,"observed_at":stamp})
    return out

def configured(host,explicit):
    if explicit is not None:
        return Path(explicit)
    override=os.environ.get("SKILLHUB_"+host.upper()+"_LOGS")
    return Path(override) if override else Path.home()/DEFAULT_LOGS[host]

@contextmanager
def store(h):
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS skill_usage_events (
                  host TEXT NOT NULL, session_id TEXT NOT NULL, skill TEXT NOT NULL,
                  observed_at REAL NOT NULL, PRIMARY KEY (host,session_id,skill))""")
        c.execute("""CREATE TABLE IF NOT EXISTS skill_usage (
                  skill TEXT PRIMARY KEY, total_loads INTEGER NOT NULL, codex_loads INTEGER NOT NULL,
                  hermes_loads INTEGER NOT NULL, antigravity_loads INTEGER NOT NULL,
                  last_used_at REAL NOT NULL)""")
        yield c

def record(h,host,session,skill,stamp):
    """Store one observation once; a repeated scan never inflates a total."""
    with store(h) as c:
        added=c.execute("INSERT OR IGNORE INTO skill_usage_events VALUES (?,?,?,?)",
                        (host,session,skill,stamp)).rowcount
        if not added:
            return False
        column=COLUMNS[host]
        c.execute(f"""INSERT INTO skill_usage(skill,total_loads,codex_loads,hermes_loads,
                          antigravity_loads,last_used_at) VALUES (?,1,?,?,?,?)
                      ON CONFLICT(skill) DO UPDATE SET total_loads=total_loads+1,
                          {column}={column}+1,last_used_at=MAX(last_used_at,excluded.last_used_at)""",
                  (skill,*(1 if host==x else 0 for x in HOSTS),stamp))
        return True

SCANNERS={"codex":scan_codex_logs,"hermes":scan_hermes_logs,"antigravity":scan_antigravity_logs}

def scan_all(h,codex_dir=None,hermes_dir=None,antigravity_dir=None):
    names=managed_meta(h)
    directories={host:configured(host,value) for host,value in
                 (("codex",codex_dir),("hermes",hermes_dir),("antigravity",antigravity_dir))}
    scanned={}
    new_events=0
    observations=0
    for host,directory in directories.items():
        ready=not directory.is_symlink() and directory.is_dir()
        scanned[host]=str(directory) if ready else "not readable"
        if not ready:
            continue
        rows=SCANNERS[host](directory,set(names))
        observations+=len(rows)
        for row in rows:
            new_events+=record(h,host,row["session_id"],row["skill"],row["observed_at"])
    return {"managed_skills":len(names),"scanned":scanned,"observations":observations,
            "new_events":new_events,"usage":usage(h)}

def usage(h):
    with store(h) as c:
        rows=c.execute("""SELECT skill,total_loads,codex_loads,hermes_loads,
                           antigravity_loads,last_used_at FROM skill_usage
                           ORDER BY total_loads DESC,skill""").fetchall()
    return [dict(zip(("skill","total_loads","codex_loads","hermes_loads","antigravity_loads",
                      "last_used_at"),row)) for row in rows]

def created_at(h,name,meta):
    """Registration time, from Git first and a recorded created_at second."""
    shown=h.git("log","-1","--format=%ct","--","catalog/"+name+".json",allow_fail=True)
    if shown.returncode==0 and shown.stdout.strip().isdigit():
        return int(shown.stdout.strip())
    value=meta.get("created_at")
    if isinstance(value,str):
        try:
            stamp=datetime.fromisoformat(value.replace("Z","+00:00"))
        except ValueError:
            return None
        return stamp.timestamp() if stamp.tzinfo is not None else None
    return None

def evaluate_lifecycle(h,min_loads=2,stale_days=30,now=None):
    """Report promotions and stale skills; nothing here deletes a skill."""
    now=time.time() if now is None else now
    q.must(min_loads>=1 and stale_days>=1,"invalid lifecycle limits")
    counts={row["skill"]:row for row in usage(h)}
    promote=[]
    stale=[]
    for name,meta in sorted(managed_meta(h).items()):
        row=counts.get(name)
        total=row["total_loads"] if row else 0
        last=row["last_used_at"] if row else None
        born=created_at(h,name,meta)
        hosts={} if row is None else {k:row[COLUMNS[k]] for k in HOSTS if row[COLUMNS[k]]}
        entry={"skill":name,"version":meta.get("version"),"maturity":meta.get("maturity"),
               "total_loads":total,"created_at":born,"last_used_at":last,"hosts":hosts}
        maturity=meta.get("maturity")
        if maturity in ("auto-draft","trial",None) and total>=min_loads:
            promote.append(dict(entry,reason=f"loaded {total} times since registration"))
        if born is not None and now-born>stale_days*86400 and (total==0 or now-last>stale_days*86400):
            stale.append(dict(entry,reason=f"no load for over {stale_days} days; "
                                           "review with skillctl ov-retire"))
    return {"now":now,"limits":{"min_loads":min_loads,"stale_days":stale_days},
            "promote_candidates":promote,"stale_candidates":stale}

def apply_promotions(h,candidates,apply=False,now=None):
    """Raise an observed skill to verified in the Git catalog, leaving its package bytes alone.

    Candidates come from evaluate_lifecycle. A skill that no longer qualifies,
    including one that is already verified, is reported instead of committed.
    """
    now=time.time() if now is None else now
    if apply:
        q.must(h.git("symbolic-ref","--short","HEAD")=="main" and not h.git("status","--porcelain"),
               "promotion requires a clean main checkout")
    counts={row["skill"]:row for row in usage(h)}
    planned=[]
    for item in candidates:
        name=h.skill_name(item["skill"] if isinstance(item,dict) else item)
        catalog=h.ROOT/"catalog"/(name+".json")
        package=h.ROOT/"skills"/name
        q.must(not catalog.is_symlink() and not package.is_symlink()
               and not package.parent.is_symlink(),"redirected skill package")
        meta=h.read_json(catalog)
        q.must(isinstance(meta,dict) and meta.get("name")==name and meta.get("scope")=="private",
               "not an active private skill")
        total=counts.get(name,{}).get("total_loads",0)
        if meta.get("maturity")=="verified":
            planned.append({"skill":name,"status":"already verified","total_loads":total})
            continue
        if meta.get("maturity") not in ("auto-draft","trial",None):
            planned.append({"skill":name,"status":"maturity set by the owner","total_loads":total})
            continue
        if total<1:
            planned.append({"skill":name,"status":"no usage recorded","total_loads":total})
            continue
        updated=dict(meta,maturity="verified",promoted_by="usage-tracker-v1",usage_loads=total)
        if not apply:
            planned.append({"skill":name,"version":meta.get("version"),"total_loads":total,
                            "status":"promote preview"})
            continue
        with h.lock(q.state(h),"usage-promote"):
            # Only the catalog entry changes, so the released package bytes must still match.
            q.must(h.digest(h.collect_dir(package))==meta.get("package_sha256"),
                   "package no longer matches the release digest")
            rel="catalog/"+name+".json"
            before=catalog.read_bytes()
            try:
                q.atomic(catalog,h.dump(updated).encode())
                h.git("add","--",rel)
                h.git("diff","--cached","--check")
                h.git("commit","--no-gpg-sign","-m",
                      f"Promote {name} to verified by observed usage","--",rel)
            except Exception:
                h.git("reset","-q","HEAD","--",rel)
                q.atomic(catalog,before)
                raise
        planned.append({"skill":name,"version":meta.get("version"),"total_loads":total,
                        "status":"promoted to verified"})
    return {"applied":bool(apply),"promotions":planned}

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    sub=cli.add_subparsers(dest="command",required=True)
    scan=sub.add_parser("scan",help="read agent session logs and update observed usage")
    scan.add_argument("--codex-dir",type=Path)
    scan.add_argument("--hermes-dir",type=Path)
    scan.add_argument("--antigravity-dir",type=Path)
    scan.add_argument("--min-loads",type=int,default=2)
    scan.add_argument("--stale-days",type=int,default=30)
    scan.add_argument("--promote",action="store_true",help="review eligible skills; add --apply to commit")
    scan.add_argument("--apply",action="store_true")
    report=sub.add_parser("report",help="print observed usage and the lifecycle review")
    report.add_argument("--min-loads",type=int,default=2)
    report.add_argument("--stale-days",type=int,default=30)
    a=cli.parse_args()
    h=registry()
    try:
        if a.command=="scan":
            result=scan_all(h,a.codex_dir,a.hermes_dir,a.antigravity_dir)
            life=evaluate_lifecycle(h,a.min_loads,a.stale_days)
            if a.promote:
                result["promotions"]=apply_promotions(h,life["promote_candidates"],a.apply)["promotions"]
            result["lifecycle"]=life
        else:
            result=evaluate_lifecycle(h,a.min_loads,a.stale_days)
            result["usage"]=usage(h)
    except (ValueError,TypeError,KeyError,OSError) as ex:
        print("usage_tracker: "+str(ex),file=sys.stderr)
        return 1
    print(h.dump(result),end="")
    return 0

if __name__=="__main__":
    raise SystemExit(main())
