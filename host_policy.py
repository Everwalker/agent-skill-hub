"""Local qualification for an exact host, trial target, tag and package.

The private OpenViking publisher continues to consult only mac_verified.
A client task report is deliberately never an input to this module.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import hub_v3 as q
import trial_rollout as trial


def enabled(h):
    path = h.ROOT / ".skillhub-state" / "queue.sqlite3"
    if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
        return False
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=2)) as c:
        return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mac_host_targets'").fetchone())


def configure(h, targets):
    bindings = [(host, trial.key(trial.target(h,home,host),host)) for home,host in targets]
    q.must(len(bindings)==len({x[0] for x in bindings}),"duplicate isolated target")
    with trial.ledger(h) as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS mac_host_targets(
              host TEXT PRIMARY KEY, target TEXT UNIQUE NOT NULL);
            CREATE TABLE IF NOT EXISTS mac_host_runs(
              target TEXT NOT NULL, skill TEXT NOT NULL, tag TEXT NOT NULL,
              digest TEXT NOT NULL, basis TEXT NOT NULL, state TEXT NOT NULL,
              updated INTEGER NOT NULL, PRIMARY KEY(target,tag));
        """)
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM mac_host_targets")
        c.executemany("INSERT INTO mac_host_targets VALUES(?,?)",bindings)


def reserve(h, home, host, meta, basis):
    """Called under the pilot lock after all preflight checks and before launch."""
    target = trial.key(trial.target(h,home,host),host)
    name = meta["name"]
    tag = trial.eligible(h,name,meta)
    digest = meta["package_sha256"]
    q.must(tag and basis in ("fixed","approved-case"),"missing native task contract")
    now = int(time.time())
    with q.db(h) as c:
        c.execute("BEGIN IMMEDIATE")
        q.must(c.execute("""SELECT 1 FROM mac_host_targets m JOIN native_trials t ON t.target=m.target
              WHERE m.host=? AND t.target=? AND t.skill=? AND t.tag=? AND t.digest=?
              AND t.status='installed' AND t.outcome IS NULL""",(host,target,name,tag,digest)).fetchone(),
              "trial is not pending on this target")
        row=c.execute("SELECT attempts,resume FROM mac_attempts WHERE tag=? AND host=?",(tag,host)).fetchone()
        q.must(not row or (row[0]<3 and row[1]<=now),"trial attempt not due")
        n=1+row[0] if row else 1
        day=time.strftime("%Y-%m-%d")
        c.execute("INSERT OR IGNORE INTO mac_budget VALUES(?,?,0)",(day,"native"))
        q.must(c.execute("""UPDATE mac_budget SET consumed=consumed+1
            WHERE day=? AND kind='native' AND consumed<9""",(day,)).rowcount,"native budget deferred")
        c.execute("INSERT OR REPLACE INTO mac_attempts VALUES(?,?,?,?)",(tag,host,n,now+600*2**(n-1)))
        previous=c.execute("SELECT * FROM mac_host_runs WHERE target=? AND tag=?",(target,tag)).fetchone()
        c.execute("INSERT OR REPLACE INTO mac_host_runs VALUES(?,?,?,?,?,'pending',?)",
                  (target,name,tag,digest,basis,now))
    def undo():
        with q.db(h) as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("DELETE FROM mac_attempts WHERE tag=? AND host=? AND attempts=? AND resume=?",
                             (tag,host,n,now+600*2**(n-1))).rowcount:
                return
            if row:
                c.execute("INSERT INTO mac_attempts VALUES(?,?,?,?)",(tag,host,*row))
            c.execute("DELETE FROM mac_host_runs WHERE target=? AND tag=? AND state='pending'",(target,tag))
            if previous:
                c.execute("INSERT INTO mac_host_runs VALUES(?,?,?,?,?,?,?)",previous)
            c.execute("UPDATE mac_budget SET consumed=consumed-1 WHERE day=? AND kind='native' AND consumed>0",(day,))
    return undo


def refresh(h, targets):
    """Recover an interrupted local acceptance before releasing any trial slot."""
    updated=blocked=0
    for home,host in targets:
        try:
            root=trial.target(h,home,host)
            target=trial.key(root,host)
            with q.db(h) as c:
                rows=c.execute("""SELECT t.skill,t.tag,t.digest,t.outcome,t.status,r.state,r.basis,t.started
                    FROM native_trials t JOIN mac_host_targets m ON t.target=m.target
                    LEFT JOIN mac_host_runs r ON t.target=r.target AND t.skill=r.skill
                      AND t.tag=r.tag AND t.digest=r.digest
                    WHERE m.host=? AND t.target=? AND (r.state='pending' OR t.status='installed'
                          OR (t.outcome='failed' AND r.state='verified'))""",
                    (host,target)).fetchall()
        except (OSError,ValueError,KeyError,TypeError):
            blocked+=1
            continue
        for name,tag,digest,outcome,status,old,basis,started in rows:
            try:
                state = ("paused" if outcome=="failed" else
                         "expired" if status in ("expired","superseded") else old)
                if outcome=="verified" and old=="pending" and status=="installed":
                    meta=h.snapshot(tag,name)[0]
                    q.must(meta["package_sha256"]==digest and trial.eligible(h,name,meta)==tag,
                           "receipt does not match the reviewed tag")
                    trial.verify_installed(h,root,name,tag,digest)
                    state="verified"
                if state!=old:
                    with q.db(h) as c:
                        updated+=c.execute("""UPDATE mac_host_runs SET state=?,updated=?
                            WHERE target=? AND tag=? AND digest=? AND state=?""",
                            (state,int(time.time()),target,tag,digest,old)).rowcount
                legacy=old is None and outcome=="verified"
                if (state!="verified" and not legacy) or status!="installed":
                    continue
                # Keep a current passing set installed until global promotion is durable.
                with q.db(h) as c:
                    c.execute("BEGIN IMMEDIATE")
                    released=c.execute("SELECT tag,digest FROM mac_verified WHERE trial_tag=? AND skill=?",
                                       (tag,name)).fetchone()
                    global_ok=False
                    if released:
                        promoted=h.snapshot(released[0],name)[0]
                        original=h.snapshot(tag,name)[0]
                        q.must(promoted.get("maturity")=="verified" and promoted["package_sha256"]==released[1]
                               and original["package_sha256"]==digest,"mismatched release receipt")
                        global_ok=True
                    strict=c.execute("SELECT 1 FROM mac_checks WHERE tag=? AND digest=? AND passed=1",
                                     (tag,digest)).fetchone()
                    if not global_ok and (strict or legacy):
                        # A late peer can still complete this set. Verified replicas
                        # are not pending slots. Only retire an obsolete set.
                        veto=c.execute("""SELECT 1 FROM native_trials WHERE tag=? AND digest=?
                                        AND (outcome='failed' OR status IN ('expired','superseded'))""",
                                        (tag,digest)).fetchone()
                        if not veto:
                            continue
                    if legacy and not global_ok and not strict:
                        continue
                    if os.path.lexists(root/name) or os.path.lexists(root/(".hub-"+name+".json")):
                        trial.withdraw(h,root,name,tag,digest)
                    c.execute("""UPDATE native_trials SET status=? WHERE target=? AND tag=? AND digest=?
                              AND outcome='verified' AND status='installed'""",
                              ("promoted" if global_ok else "qualified",target,tag,digest))
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,subprocess.SubprocessError):
                blocked+=1
    return {"updated":updated,"blocked":blocked}


def decision(h, host, meta):
    """Return scope for this exact revision. No table, no implicit local approval."""
    q.must(host in trial.HOSTS,"invalid client")
    name=meta["name"]
    tag=f"skill-{name}-{meta['version']}"
    digest=meta["package_sha256"]
    if not enabled(h):
        return "none",False
    with q.db(h) as c:
        own=c.execute("SELECT target FROM mac_host_targets WHERE host=?",(host,)).fetchone()
        if not own:
            return "none",False
        parent=c.execute("SELECT trial_tag FROM mac_verified WHERE skill=? AND tag=? AND digest=?",
                         (name,tag,digest)).fetchone() if meta.get("maturity")=="verified" else None
        rows=c.execute("""SELECT t.target,t.outcome,r.state FROM native_trials t
          LEFT JOIN mac_host_runs r
            ON r.target=t.target AND r.skill=t.skill AND r.tag=t.tag AND r.digest=t.digest
          WHERE t.skill=? AND ((t.tag=? AND t.digest=?) OR (t.tag=? AND t.outcome='failed'))""",
          (name,tag,digest,parent[0] if parent else None)).fetchall()
        if any(t==own[0] and (obs=="failed" or state=="paused") for t,obs,state in rows):
            return "blocked",False
        review=any(obs=="failed" or state=="paused" for _,obs,state in rows)
        if not review and (any(t==own[0] and obs=="verified" and state=="verified"
                               for t,obs,state in rows)
                or parent):
            return "verified",False
        if review and (parent or any(t==own[0] and state=="verified" for t,obs,state in rows)):
            return "trial",True
        if meta.get("observed_method") is True and meta.get("maturity")=="trial" and meta.get("isolated_trial") is True:
            return "trial",review
    return "none",False


def summary(h):
    if not enabled(h):
        return {"enabled":False,"verified":0}
    with q.db(h) as c:
        counts=c.execute("""SELECT m.host,r.state,count(*) FROM mac_host_runs r
                         JOIN mac_host_targets m ON m.target=r.target GROUP BY 1,2""").fetchall()
    hosts={host:{} for host in trial.HOSTS}
    for host,state,count in counts:
        hosts[host][state]=count
    return {"enabled":True,"by_host":hosts,
            "verified":sum(info.get("verified",0) for info in hosts.values())}


def check_case(h,home,host,case,apply=False):
    """Operator-provided synthetic input and independent expected result, never an MCP operation."""
    import experience_triage as triage
    import mac_native
    import mac_service
    q.must(isinstance(case,dict) and set(case)=={"skill","tag","package_sha256","task","input","expected"},
           "expected a single independent case bound to a version and digest")
    name=h.skill_name(case["skill"])
    tag=case["tag"]
    meta=h.read_json(h.ROOT/"catalog"/(name+".json"))
    q.must(meta.get("observed_method") is True and trial.eligible(h,name,meta)==tag
           and case["package_sha256"]==meta["package_sha256"],"case does not match a current observed method")
    q.must(not meta.get("task_family"),"use the built-in bank for a recognized task family")
    prompt=case["task"]
    expected=case["expected"]
    q.must(isinstance(prompt,str) and prompt.strip() and len(prompt)<=1500
           and isinstance(case["input"],dict) and case["input"]
           and isinstance(expected,dict) and expected and all(type(v) in (str,int,bool) for v in expected.values()),
           "provide a synthetic task, input and independent flat JSON answer")
    text=json.dumps(case,ensure_ascii=False,allow_nan=False)
    h.scrub_check(text)
    q.must(len(text.encode())<=16000 and not any(r.search(text) for r in
           (triage.HARD,triage.MUTATING,triage.PRIVATE_LINE,triage.PATH,h.AUTO_HOLD)),
           "unsupported private or mutating case")
    target=trial.key(trial.target(h,home,host),host)
    q.must(enabled(h),"start the Mac worker first")
    with q.db(h) as c:
        q.must(c.execute("SELECT 1 FROM mac_host_targets WHERE host=? AND target=?",
                         (host,target)).fetchone(),"not the active pilot")
    if not apply:
        return {"agent":host,"tag":tag,"action":"isolated check preview","uses_native_client":True}
    q.must(mac_service.ready_client(home,host),"native client is not ready")
    trial.stage(h,home,host,approved={tag:(meta["package_sha256"],None)},per_host=True)
    task=prompt+"\nUse read-only operations to inspect task.json. Return only a flat JSON object."
    result=mac_native.run(h,home,host,name,tag,task,json.dumps(case["input"],ensure_ascii=False),
                          expected,before_launch=lambda:reserve(h,home,host,meta,"approved-case"))
    refresh(h,[(home,host)])
    mode,review=decision(h,host,meta)
    return {"agent":host,"tag":tag,"native_status":result["status"],"mode":mode,"recheck":review}


def register(sub,h):
    def run(a):
        home=(Path.home()/".hermes/profiles/skillhub-pilot" if a.agent=="hermes"
              else h.ROOT.parent/"PrivateTrials"/a.agent)
        q.must(a.case.is_file() and not a.case.is_symlink() and a.case.stat().st_size<=32000,
               "expected a small, trusted synthetic case")
        return h.dump(check_case(h,home,a.agent,h.read_json(a.case),a.apply)).strip()
    p=sub.add_parser("host-check",help="preview or run an independent synthetic case on an isolated client")
    p.add_argument("--agent",choices=trial.HOSTS,required=True)
    p.add_argument("--case",type=Path,required=True)
    p.add_argument("--apply",action="store_true")
    p.set_defaults(fn=run)
