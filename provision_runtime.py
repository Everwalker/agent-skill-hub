"""Provision or update an isolated runtime Git copy without importing its source remote."""
import argparse
import ast
import os
from pathlib import Path
import subprocess
import tempfile

PROGRAMS=("skillctl","auto_learn.py","daily.py","hub_v3.py","learner_state.py",
          "ov_hub.py","ov_model_follow.py","ov_vlm_bridge.py","model_gateway.py",
          "skill_governance.py","skill_retire.py","evaluation_contracts.py","runtime_dispatch.py",
          "experience_triage.py","feedback_board.py","turn_review.py","native_review_protocol.py",
          "native_hermes_gateway.py","native_hermes_review.py","skill_reviewer.py",
          "hermes_bridge.py","trial_rollout.py","antigravity_trial_receipt.py","usage_tracker.py",
          "backlog_seed.py","provision_runtime.py","mac_service.py","mac_native.py","mac_checks.py",
          "ov_roles.py","task_assist.py","task_metrics.py","host_policy.py")

def git(cwd,*args,check=True):
    return subprocess.run(["git","-C",str(cwd),*args],capture_output=True,check=check,timeout=45)

def require(ok,message):
    if not ok:
        raise ValueError(message)

def provision(source,dest,ref,apply=False):
    source=source.resolve()
    require(dest.is_absolute(),"runtime registry path must be absolute")
    require(not any(p.is_symlink() for p in (dest,*dest.parents)),"runtime path may not traverse symlinks")
    require(not dest.exists(),"runtime destination must not exist")
    require(source!=dest and source not in dest.parents and dest not in source.parents,
            "the program checkout and runtime must be separate")
    commit=git(source,"rev-parse","--verify",ref+"^{commit}").stdout.decode().strip()
    if not apply:
        return "create isolated runtime from "+commit
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    # Clone only the approved source, then remove its remote before activation.
    with tempfile.TemporaryDirectory(prefix=".skillhub-runtime-",dir=dest.parent) as state:
        fresh=Path(state)/"registry"
        subprocess.run(["git","clone","--quiet","--no-hardlinks","--no-checkout",
                        str(source),str(fresh)],check=True,timeout=120)
        git(fresh,"checkout","-q","-B","main",commit)
        git(fresh,"remote","remove","origin")
        git(fresh,"config","user.name","Skill Hub Runtime")
        git(fresh,"config","user.email","skillhub@localhost")
        require(not git(fresh,"remote").stdout.strip(),"runtime unexpectedly has a remote")
        fresh.chmod(0o700)
        fresh.rename(dest)
    return "created isolated runtime at "+str(dest)

def update(source,dest,ref,apply=False):
    require(not any(p.is_symlink() for p in (dest,*dest.parents)),"redirected runtime")
    require(dest.is_absolute() and dest!=source.resolve() and (dest/".git").is_dir(),
            "provide a distinct existing runtime Git registry")
    require(not git(dest,"remote").stdout.strip() and not git(dest,"status","--porcelain").stdout.strip()
            and git(dest,"symbolic-ref","--short","HEAD").stdout.strip()==b"main",
            "runtime must be clean, on main and without remotes")
    commit=git(source,"rev-parse","--verify",ref+"^{commit}").stdout.decode().strip()
    # Read the selected release's literal inventory without executing its code.
    present=set(git(source,"ls-tree","-z","--name-only",commit,"--",*PROGRAMS).stdout.decode().split("\0"))
    programs=present.intersection(PROGRAMS)
    require(programs,"no program files in source")
    if "provision_runtime.py" in present:
        tree=ast.parse(git(source,"show",commit+":provision_runtime.py").stdout)
        inventories=[ast.literal_eval(node.value) for node in tree.body if isinstance(node,ast.Assign)
                     and any(isinstance(t,ast.Name) and t.id=="PROGRAMS" for t in node.targets)]
        require(len(inventories)==1 and isinstance(inventories[0],(tuple,list))
                and "provision_runtime.py" in inventories[0],"invalid program inventory")
        programs=set(inventories[0])
        require(programs<=set(PROGRAMS),"unsupported program inventory")
        require(programs<=present,"missing program files: "+", ".join(sorted(programs-present)))
    changes={}
    for rel in PROGRAMS:
        if rel not in programs:
            continue
        data=git(source,"show",commit+":"+rel).stdout
        # v0.8.2 omitted this mandatory import from its literal inventory.
        if rel=="auto_learn.py" and "experience_triage.py" not in programs:
            if any(isinstance(node,ast.Import) and any(alias.name=="experience_triage"
                   for alias in node.names) for node in ast.parse(data).body):
                require("experience_triage.py" in present,"missing program files: experience_triage.py")
                programs.add("experience_triage.py")
        p=dest/rel
        require(not p.is_symlink(),"refusing redirected program file")
        if not p.exists() or p.read_bytes()!=data:
            if p.exists():
                require(git(dest,"ls-files","--error-unmatch","--",rel,check=False).returncode==0,
                        "refusing untracked program file: "+rel)
            changes[rel]=data
    if not apply:
        return "program-only updates: "+", ".join(changes)
    if not changes:
        return "program already current"
    # Never copy catalog, skills, suites, outboxes, environment files, or SQLite state on upgrade.
    backups={rel:(dest/rel).read_bytes() if (dest/rel).exists() else None for rel in changes}
    try:
        for rel,data in changes.items():
            p=dest/rel
            mode=p.stat().st_mode&0o777 if p.exists() else 0o644
            with tempfile.NamedTemporaryFile(dir=dest,delete=False) as out:
                out.write(data)
            try:
                os.chmod(out.name,mode)
                os.replace(out.name,p)
            finally:
                Path(out.name).unlink(missing_ok=True)
        git(dest,"add","--",*changes)
        git(dest,"diff","--cached","--check")
        git(dest,"commit","--no-gpg-sign","-m","Update Skill Hub program to "+commit[:12],"--",*changes)
    except Exception:
        git(dest,"reset","-q","HEAD","--",*changes,check=False)
        for rel,data in backups.items():
            if data is None:
                (dest/rel).unlink(missing_ok=True)
            else:
                (dest/rel).write_bytes(data)
        raise
    return "updated program only: "+", ".join(changes)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("init","update"))
    p.add_argument("registry",type=Path)
    p.add_argument("--source",type=Path,default=Path(__file__).resolve().parent)
    p.add_argument("--ref",required=True,help="trusted source Git ref")
    p.add_argument("--apply",action="store_true")
    a=p.parse_args()
    print((provision if a.action=="init" else update)(a.source,a.registry,a.ref,a.apply))

if __name__=="__main__":
    main()
