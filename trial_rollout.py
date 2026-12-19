"""One opt-in, isolated native trial target. No publisher, execution or model calls."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import subprocess
from pathlib import Path
import stat
import tempfile
import time

import evaluation_contracts as checks
import hub_v3 as q

HOSTS=("codex","antigravity","hermes")

def target(h,home,host):
    q.must(host in HOSTS and home.is_absolute() and home.is_dir(),"invalid pilot home or host")
    q.must(not any(p.is_symlink() for p in (home,*home.parents)),"redirected pilot home")
    q.must(home!=Path.home() and home not in h.ROOT.parents and h.ROOT not in home.parents,
           "pilot home must be distinct from the owner home and registry")
    owner=home.stat()
    q.must(owner.st_uid==os.getuid() and not owner.st_mode & 0o077,"pilot home must be private and owned by this user")
    marker=home/".skillhub-trial-home.json"
    mode=marker.lstat()
    q.must(not marker.is_symlink() and stat.S_ISREG(mode.st_mode) and mode.st_uid==os.getuid()
           and not mode.st_mode & 0o077 and mode.st_size<=128,"missing protected pilot marker")
    q.must(h.read_json(marker)=={"host":host,"version":1},"pilot marker does not bind this native host")
    if host=="hermes" and home.parent==Path.home()/".hermes/profiles":
        root=home/"skills"
    else:
        root=home/(".agents/skills" if host=="antigravity" else h.TARGETS[host])
    q.must(not any(p.is_symlink() for p in (root,*root.parents)),"redirected native target")
    return root

@contextmanager
def ledger(h):
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS native_trials (
          target TEXT NOT NULL, skill TEXT NOT NULL, tag TEXT NOT NULL, digest TEXT NOT NULL,
          status TEXT NOT NULL, outcome TEXT, PRIMARY KEY(target,skill,tag))""")
        if "started" not in {r[1] for r in c.execute("PRAGMA table_info(native_trials)")}:
            c.execute("ALTER TABLE native_trials ADD COLUMN started INTEGER")
        yield c

def key(root,host=None):
    # The legacy path hash alone cannot distinguish Codex from Antigravity.
    prefix=b"" if host is None else host.encode()+b"\0"
    return hashlib.sha256(prefix+os.fsencode(root)).hexdigest()

def eligible(h,name,meta):
    if not (meta.get("isolated_trial") is True and meta.get("scope")=="private"
            and meta.get("maturity")=="trial" and meta.get("evaluation",{}).get("passed") is True):
        return None
    tag=f"skill-{name}-{meta['version']}"
    expected,_,_=h.snapshot(tag,name)
    q.must(expected==meta,"pilot requires exact tagged metadata")
    q.must(meta.get("evidence") and meta["evidence"][-1].startswith("auto-"),"pilot has no tagged automatic evidence")
    return tag

DEFAULT_TTL=7*86400

def reconcile(h,home,host,*,ttl_seconds=DEFAULT_TTL,now=None,per_host=False):
    """Retire promoted, explicitly failed or unverified overdue trials on this target."""
    root=target(h,home,host)
    ident=key(root,host)
    now=int(time.time()) if now is None else now
    q.must(type(now) is int and type(ttl_seconds) is int and ttl_seconds>0,"invalid trial clock")
    with ledger(h) as db:
        db.execute("BEGIN IMMEDIATE")
        # Legacy rows have no host proof. Keep failures but require fresh receipts
        # for shared-path hosts. Start the grace period once, on first upgrade.
        db.execute("""UPDATE native_trials SET target=?,started=coalesce(started,?),
                   outcome=CASE WHEN outcome='verified' AND ? THEN NULL ELSE outcome END
                   WHERE target=?""",(ident,now,host!="hermes",key(root)))
        db.execute("UPDATE native_trials SET started=? WHERE target=? AND started IS NULL",(now,ident))
        active=db.execute("""SELECT skill,tag FROM native_trials WHERE target=?
                           AND status='installed' ORDER BY skill""",(ident,)).fetchall()
    rows=[]
    for name,tag in active:
        try:
            h.skill_name(name)
            with ledger(h) as db:
                db.execute("BEGIN IMMEDIATE")
                row=db.execute("""SELECT digest,outcome,started FROM native_trials
                               WHERE target=? AND skill=? AND tag=? AND status='installed'""",
                               (ident,name,tag)).fetchone()
                if not row:
                    continue
                digest,result,started=row
                if result=="failed" or (not per_host and db.execute(
                        "SELECT 1 FROM native_trials WHERE skill=? AND tag=? AND outcome='failed'",
                        (name,tag)).fetchone()):
                    status="withdrawn"
                elif result!="verified" and now-started>=ttl_seconds:
                    status="expired"
                elif per_host:
                    # The caller retires a verified copy only after recording host acceptance.
                    continue
                elif db.execute("""SELECT 1 FROM native_trials WHERE skill=? AND tag=? AND
                                  (status='expired' OR (status='installed' AND outcome IS NOT 'verified'
                                   AND started<=?))""",(name,tag,now-ttl_seconds)).fetchone():
                    # Legacy all-host acceptance is impossible once a peer times out.
                    status="expired"
                else:
                    catalog=h.ROOT/"catalog"/(name+".json")
                    q.must(not catalog.is_symlink() and not catalog.parent.is_symlink(),"redirected catalog")
                    meta=h.read_json(catalog)
                    if meta.get("maturity")!="verified" or meta.get("name")!=name:
                        continue
                    current=f"skill-{name}-{meta['version']}"
                    q.must(current!=tag and h.snapshot(current,name)[0]==meta,"unconfirmed promotion")
                    if os.path.lexists(q.state(h)/"mac.lock"):
                        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mac_verified'").fetchone():
                            continue
                        if not db.execute("""SELECT 1 FROM mac_verified WHERE skill=? AND tag=?
                                           AND trial_tag=? AND digest=?""",
                                          (name,current,tag,meta["package_sha256"])).fetchone():
                            continue
                    status="promoted"
                live=root/name
                sidecar=root/(".hub-"+name+".json")
                # A prior archive may have finished before SQLite committed.
                if os.path.lexists(live) or os.path.lexists(sidecar):
                    withdraw(h,root,name,tag,digest)
                db.execute("UPDATE native_trials SET status=? WHERE target=? AND skill=? AND tag=?",
                           (status,ident,name,tag))
        except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError):
            status="archive blocked; will retry"
        rows.append({"skill":name,"tag":tag,"host":host,"status":status,"job":"isolated-trial"})
    return rows

def stage(h,home,host,limit=3,*,ttl_seconds=DEFAULT_TTL,now=None,approved=None,per_host=False):
    root=target(h,home,host)
    q.must(type(limit) is int and 1<=limit<=5,"invalid pilot limit")
    now=int(time.time()) if now is None else now
    rows=reconcile(h,home,host,ttl_seconds=ttl_seconds,now=now,per_host=per_host)
    blocked={r["skill"] for r in rows if r["status"].startswith("archive blocked")}
    for path in sorted((h.ROOT/"catalog").glob("*.json")):
        name=h.skill_name(path.stem)
        if name in blocked:
            continue
        try:
            q.must(not path.is_symlink(),"redirected catalog metadata")
            meta=h.read_json(path)
            tag=eligible(h,name,meta)
            if not tag:
                continue
            if approved is not None and (tag not in approved or approved[tag][0]!=meta["package_sha256"]):
                continue
            with ledger(h) as db:
                db.execute("BEGIN IMMEDIATE")
                known=db.execute("SELECT status,outcome FROM native_trials WHERE target=? AND skill=? AND tag=?",
                                (key(root,host),name,tag)).fetchone()
                if known and (known[0] not in ("installed","recheck") or known[1]=="failed"):
                    continue
                if not per_host and db.execute(
                    "SELECT 1 FROM native_trials WHERE skill=? AND tag=? AND outcome='failed'",(name,tag)).fetchone():
                    continue
                count="""SELECT count(DISTINCT skill) FROM native_trials t
                         WHERE target=? AND status='installed' AND skill!=?"""
                if per_host and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mac_host_runs'").fetchone():
                    count+=""" AND (t.outcome IS NOT 'verified' OR NOT EXISTS (
                        SELECT 1 FROM mac_host_runs r WHERE r.target=t.target AND r.skill=t.skill
                        AND r.tag=t.tag AND r.digest=t.digest AND r.state='verified'))"""
                active=db.execute(count,(key(root,host),name)).fetchone()[0]
                if active>=limit:
                    continue
                previous=db.execute("""SELECT tag,digest FROM native_trials
                                     WHERE target=? AND skill=? AND status='installed'""",
                                    (key(root,host),name)).fetchone()
                if previous:
                    verify_installed(h,root,name,*previous)
                a=argparse.Namespace(name=name,tag=tag,agent=host,hermes_home=None,project=None,
                                     apply=True,replace=bool(previous),trial_home=home)
                result=h.sync(a).split(":",1)[0]
                q.must(result in ("install","replace","unchanged"),"unexpected native sync result")
                verify_installed(h,root,name,tag,meta["package_sha256"])
                db.execute("UPDATE native_trials SET status='superseded' WHERE target=? AND skill=? AND tag!=? AND status='installed'",
                           (key(root,host),name,tag))
                db.execute("INSERT OR IGNORE INTO native_trials VALUES (?,?,?,?,?,NULL,?)",
                           (key(root,host),name,tag,meta["package_sha256"],"installed",now))
                db.execute("""UPDATE native_trials SET status='installed',started=? WHERE target=? AND skill=?
                            AND tag=? AND digest=? AND status='recheck' AND outcome IS NULL""",
                           (now,key(root,host),name,tag,meta["package_sha256"]))
            rows.append({"skill":name,"tag":tag,"host":host,"status":result,"job":"isolated-trial"})
        except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError):
            rows.append({"skill":name,"status":"trial blocked; will retry","job":"isolated-trial"})
    return rows

def verify_installed(h,root,name,tag,digest):
    sidecar=root/(".hub-"+name+".json")
    q.must(not sidecar.is_symlink() and not (root/name).is_symlink(),"redirected native ownership")
    q.must(h.read_json(sidecar)=={"tag":tag,"package_sha256":digest}
           and h.digest(h.collect_dir(root/name))==digest,"native trial is not the exact managed release")

def withdraw(h,root,name,tag,digest):
    """Archive only the current owned package; a manual edit leaves it untouched."""
    with h.lock(root,name):
        verify_installed(h,root,name,tag,digest)
        shelf=root.parent/".skillhub-withdrawn"
        q.must(not shelf.is_symlink(),"redirected rollback shelf")
        shelf.mkdir(mode=0o700,exist_ok=True)
        backup=Path(tempfile.mkdtemp(prefix=name+"-",dir=shelf))
        live=root/name
        sidecar=root/(".hub-"+name+".json")
        live.rename(backup/name)
        try:
            sidecar.rename(backup/sidecar.name)
        except OSError:
            (backup/name).rename(live)
            raise

def outcome(h,home,host,name,tag,fixture,contract,*,managed=None):
    """Verify the exact installed version and an independently approved fixture/trace."""
    root=target(h,home,host)
    q.must(host in HOSTS,"native outcome adapter unavailable for this host")
    name=h.skill_name(name)
    c=json.loads(checks.within(fixture,contract).read_bytes())
    q.must(isinstance(c,dict) and set(c)==({"tag","skill","package_sha256","checks","trace","expected"} |
                        (({"conversation","input","result"} | ({"stream"} if c.get("stream") is True else set())) if host=="antigravity" else set()))
           and c["tag"]==tag and c["skill"]==name and isinstance(c["checks"],list)
           and 1<=len(c["checks"])<=16 and isinstance(c["expected"],dict) and bool(c["expected"]),
           "invalid approved outcome contract")
    with ledger(h) as db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT digest,status,outcome FROM native_trials WHERE target=? AND skill=? AND tag=?",
                       (key(root,host),name,tag)).fetchone()
        q.must(row and row[1]=="installed" and c["package_sha256"]==row[0],"outcome not bound to an active trial")
        q.must(row[2]!="failed","failed trial awaiting withdrawal")
        verify_installed(h,root,name,tag,row[0])
        installed=root/name/"SKILL.md"
        if host=="antigravity":
            import antigravity_trial_receipt
            if c.get("stream"):
                result=antigravity_trial_receipt.verify_stream(fixture,c["trace"],home,installed,c["expected"],
                                                               c["conversation"],c["input"],c["result"])
            else:
                result=antigravity_trial_receipt.verify(fixture,c["trace"],installed,c["expected"],
                                                    c["conversation"],tag,c["input"],c["result"])
        elif host=="codex":
            tasks=[x for x in c["checks"] if x.get("kind")=="sha256" and x.get("file")=="work/task.json"]
            result=checks.verify_codex_trace(fixture,c["trace"],name,c["expected"],installed=installed,
                                             task_file=tasks[0]["file"] if tasks else None,
                                             task_digest=tasks[0]["expected"] if tasks else None)
        else:
            result=checks.verify_hermes_trace(fixture,c["trace"],name,c["expected"],installed=installed,
                                              artifact_checks=tuple(c["checks"]))
        validation_error=False
        try:
            evidence=[checks.verify_artifact(fixture,x) for x in c["checks"]]
        except (ValueError,OSError,TypeError,KeyError):
            validation_error=True
            evidence=[]
        # Missing usage is not task failure: a random or incomplete trace must not revoke.
        q.must(result["skill_read_observed"] and result["local_tool_observed"] and result["turn_completed"]
               and (host!="codex" or result["final_answer_observed"]),
               "native trace did not prove a complete skill-backed run")
        ident=key(root,host)
        if managed:
            import host_policy
            (run_id,started),prompt=managed
            task="task.json" if host=="antigravity" else "work/task.json"
            contract_hash=host_policy.contract_digest(prompt,checks.within(fixture,task).read_bytes().decode(),c["expected"])
            trace_hash=hashlib.sha256(checks.within(fixture,c["trace"]).read_bytes()).hexdigest()
            q.must(db.execute("""SELECT 1 FROM mac_native_executions WHERE run_id=? AND pid>0
                   AND contract_sha256=? AND trace_sha256=?""",(run_id,contract_hash,trace_hash)).fetchone(),
                   "missing completed native execution")
            run=db.execute("""SELECT r.basis,t.started FROM mac_host_runs r
                JOIN native_trials t USING(target,skill,tag,digest)
                JOIN mac_host_targets m USING(target)
                WHERE r.run_id=? AND r.state='pending' AND r.target=? AND m.host=?
                AND r.skill=? AND r.tag=? AND r.digest=? AND t.outcome IS NULL""",
                (run_id,ident,host,name,tag,row[0])).fetchone()
            q.must(run and run[1]==started and (run[0]=="approved-case" or
                   (run[0]=="fixed" and contract_hash==host_policy.bank_digest(db,tag,row[0]))),
                   "stale or mismatched native run")
        if validation_error or not result["structured_answer_matched"]:
            # Commit the veto before touching the filesystem. A blocked archive
            # must never roll back a proven failure to a previous success.
            db.execute("UPDATE native_trials SET outcome='failed' WHERE target=? AND skill=? AND tag=?",
                       (key(root,host),name,tag))
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""SELECT 1 FROM native_trials WHERE target=? AND skill=? AND tag=?
                          AND status='installed'""",(key(root,host),name,tag)).fetchone():
                withdraw(h,root,name,tag,row[0])
            db.execute("UPDATE native_trials SET status='withdrawn' WHERE target=? AND skill=? AND tag=?",
                       (key(root,host),name,tag))
            return {"status":"withdrawn","tag":tag,"host":host,"task_verified":False}
        if managed:
            db.execute("INSERT INTO mac_native_receipts VALUES(?,?,?,?,?,?,?,?)",
                       (run_id,ident,name,tag,row[0],*run,contract_hash))
        elif db.execute("SELECT 1 FROM sqlite_master WHERE name='mac_host_targets'").fetchone():
            active=db.execute("SELECT 1 FROM mac_host_targets WHERE target=?",(ident,)).fetchone()
            q.must(not active or (not os.path.lexists(q.state(h)/"mac.lock") and not db.execute(
                   "SELECT 1 FROM mac_host_runs WHERE target=? AND tag=?",(ident,tag)).fetchone()),
                   "managed pilot requires native runner")
        db.execute("UPDATE native_trials SET outcome='verified' WHERE target=? AND skill=? AND tag=?",
                   (key(root,host),name,tag))
        return {"status":"verified","tag":tag,"host":host,"task_verified":True,"artifacts":evidence}

def managed_set(h,db,targets,name,tag,digest):
    import host_policy
    if not targets or len(targets)!=len(HOSTS) or {host for _,host in targets}!=set(HOSTS):
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mac_host_targets'").fetchone():
        return False
    if db.execute("SELECT 1 FROM native_trials WHERE skill=? AND tag=? AND outcome='failed'",(name,tag)).fetchone():
        return False
    for home,host in targets:
        ident=key(target(h,home,host),host)
        if not db.execute("SELECT 1 FROM mac_host_targets WHERE host=? AND target=?",(host,ident)).fetchone():
            return False
        if not host_policy.accepted(db,ident,name,tag,digest,fixed=True):
            return False
    return True


def verified_current(h,meta,targets=None,*,managed=False):
    name=h.skill_name(meta["name"])
    if meta.get("isolated_trial") is not True or meta.get("maturity")!="trial":
        return False
    tag=f"skill-{name}-{meta['version']}"
    digest=meta["package_sha256"]
    with ledger(h) as db:
        rows=db.execute("SELECT target,digest,status,outcome FROM native_trials WHERE skill=? AND tag=?",
                        (name,tag)).fetchall()
        if any(result=="failed" for _,_,_,result in rows):
            return False
        good={ident for ident,d,status,result in rows
              if d==digest and status=="installed" and result=="verified"}
        if managed or (os.path.lexists(q.state(h)/"mac.lock") and
                       db.execute("SELECT 1 FROM sqlite_master WHERE name='mac_host_targets'").fetchone()):
            try:
                if not managed_set(h,db,targets,name,tag,digest):
                    return False
            except (ValueError,OSError,TypeError,KeyError):
                return False
        if targets is None:
            return bool(good)
        if not isinstance(targets,(list,tuple)) or not targets:
            return False
        try:
            for home,host in targets:
                root=target(h,home,host)
                if key(root,host) not in good:
                    return False
                verify_installed(h,root,name,tag,digest)
        except (ValueError,OSError,TypeError,KeyError):
            return False
        return True

def confirmed(h,candidates,targets=None):
    accepted=[]
    for x in candidates:
        name=h.skill_name(x["skill"])
        catalog=h.ROOT/"catalog"/(name+".json")
        if not catalog.is_file() or catalog.is_symlink():
            continue
        meta=h.read_json(catalog)
        if x["version"]==meta.get("version") and meta.get("name")==name and verified_current(h,meta,targets):
            accepted.append(x)
    return accepted

def main():
    from auto_learn import registry
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home",required=True,type=Path)
    p.add_argument("--host",required=True,choices=HOSTS)
    p.add_argument("--skill",required=True)
    p.add_argument("--tag",required=True)
    p.add_argument("--fixture",required=True,type=Path)
    p.add_argument("--contract",required=True)
    a=p.parse_args()
    print(json.dumps(outcome(registry(),a.home,a.host,a.skill,a.tag,a.fixture,a.contract),ensure_ascii=False))

if __name__=="__main__":
    main()
