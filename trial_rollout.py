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
    return home/(".agents/skills" if host=="antigravity" else h.TARGETS[host])

@contextmanager
def ledger(h):
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS native_trials (
          target TEXT NOT NULL, skill TEXT NOT NULL, tag TEXT NOT NULL, digest TEXT NOT NULL,
          status TEXT NOT NULL, outcome TEXT, PRIMARY KEY(target,skill,tag))""")
        yield c

def key(root):
    return hashlib.sha256(os.fsencode(root)).hexdigest()

def eligible(h,name,meta):
    if not (meta.get("isolated_trial") is True and meta.get("scope")=="private"
            and meta.get("maturity")=="trial" and meta.get("evaluation",{}).get("passed") is True):
        return None
    tag=f"skill-{name}-{meta['version']}"
    expected,_,_=h.snapshot(tag,name)
    q.must(expected==meta,"pilot requires exact tagged metadata")
    q.must(meta.get("evidence") and meta["evidence"][-1].startswith("auto-"),"pilot has no tagged automatic evidence")
    return tag

def stage(h,home,host,limit=3):
    root=target(h,home,host)
    q.must(type(limit) is int and 1<=limit<=5,"invalid pilot limit")
    q.must(not any(p.is_symlink() for p in (root,*root.parents)),"redirected native target")
    rows=[]
    for path in sorted((h.ROOT/"catalog").glob("*.json")):
        name=h.skill_name(path.stem)
        try:
            q.must(not path.is_symlink(),"redirected catalog metadata")
            meta=h.read_json(path)
            tag=eligible(h,name,meta)
            if not tag:
                continue
            with ledger(h) as db:
                db.execute("BEGIN IMMEDIATE")
                known=db.execute("SELECT status FROM native_trials WHERE target=? AND skill=? AND tag=?",
                                (key(root),name,tag)).fetchone()
                if known and known[0]=="withdrawn":
                    continue
                active=db.execute("SELECT count(DISTINCT skill) FROM native_trials WHERE target=? AND status='installed' AND skill!=?",
                                  (key(root),name)).fetchone()[0]
                if active>=limit:
                    continue
                a=argparse.Namespace(name=name,tag=tag,agent=host,hermes_home=None,project=None,
                                     apply=True,replace=True,trial_home=home)
                result=h.sync(a).split(":",1)[0]
                q.must(result in ("install","replace","unchanged"),"unexpected native sync result")
                verify_installed(h,root,name,tag,meta["package_sha256"])
                db.execute("UPDATE native_trials SET status='superseded' WHERE target=? AND skill=? AND tag!=? AND status='installed'",
                           (key(root),name,tag))
                db.execute("INSERT OR IGNORE INTO native_trials VALUES (?,?,?,?,?,NULL)",
                           (key(root),name,tag,meta["package_sha256"],"installed"))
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

def outcome(h,home,host,name,tag,fixture,contract):
    """Verify the exact installed version and an independently approved fixture/trace."""
    root=target(h,home,host)
    q.must(host in HOSTS,"native outcome adapter unavailable for this host")
    name=h.skill_name(name)
    c=json.loads(checks.within(fixture,contract).read_bytes())
    q.must(isinstance(c,dict) and set(c)==({"tag","skill","package_sha256","checks","trace","expected"} |
                        ({"conversation","input","result"} if host=="antigravity" else set()))
           and c["tag"]==tag and c["skill"]==name and isinstance(c["checks"],list)
           and 1<=len(c["checks"])<=16 and isinstance(c["expected"],dict) and bool(c["expected"]),
           "invalid approved outcome contract")
    with ledger(h) as db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT digest,status,outcome FROM native_trials WHERE target=? AND skill=? AND tag=?",
                       (key(root),name,tag)).fetchone()
        q.must(row and row[1]=="installed" and c["package_sha256"]==row[0],"outcome not bound to an active trial")
        verify_installed(h,root,name,tag,row[0])
        installed=root/name/"SKILL.md"
        if host=="antigravity":
            import antigravity_trial_receipt
            result=antigravity_trial_receipt.verify(fixture,c["trace"],installed,c["expected"],
                                                    c["conversation"],tag,c["input"],c["result"])
        elif host=="codex":
            result=checks.verify_codex_trace(fixture,c["trace"],name,c["expected"],installed=installed)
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
        q.must(result["skill_read_observed"] and result["local_tool_observed"] and result["turn_completed"],
               "native trace did not prove a complete skill-backed run")
        if validation_error or not result["structured_answer_matched"]:
            withdraw(h,root,name,tag,row[0])
            db.execute("UPDATE native_trials SET status='withdrawn',outcome='failed' WHERE target=? AND skill=? AND tag=?",
                       (key(root),name,tag))
            return {"status":"withdrawn","tag":tag,"host":host,"task_verified":False}
        db.execute("UPDATE native_trials SET outcome='verified' WHERE target=? AND skill=? AND tag=?",
                   (key(root),name,tag))
        return {"status":"verified","tag":tag,"host":host,"task_verified":True,"artifacts":evidence}

def verified_current(h,meta):
    name=h.skill_name(meta["name"])
    if meta.get("isolated_trial") is not True or meta.get("maturity")!="trial":
        return False
    with ledger(h) as db:
        return bool(db.execute(
          "SELECT 1 FROM native_trials WHERE skill=? AND tag=? AND digest=? AND status='installed' AND outcome='verified'",
          (name,f"skill-{name}-{meta['version']}",meta["package_sha256"])).fetchone())

def confirmed(h,candidates):
    accepted=[]
    for x in candidates:
        name=h.skill_name(x["skill"])
        catalog=h.ROOT/"catalog"/(name+".json")
        if not catalog.is_file() or catalog.is_symlink():
            continue
        meta=h.read_json(catalog)
        if x["version"]==meta.get("version") and verified_current(h,meta):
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
