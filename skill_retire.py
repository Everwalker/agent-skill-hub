"""Explicitly withdraw a verified private skill without dropping Git history."""
import re
import time
from pathlib import Path

import hub_v3 as q

def marker(base,identity,name):
    q.must(isinstance(identity,str) and re.fullmatch(r"[A-Za-z0-9_-]+",identity),"invalid remote identity")
    return base/f"ov-disabled-{identity}-{name}.json"

def native_withdraw(h,a,tag,agent=None):
    home=getattr(a,"hermes_home",None)
    if agent is None:
        if home is None:
            return None
        agent="hermes"
    if agent=="hermes" and home is not None:
        q.must(home.is_absolute() and home.is_dir(),"invalid Hermes home")
        root=home/"skills"
    else:
        root=Path.home()/h.TARGETS[agent]
    q.must(".." not in root.parts and not any(p.is_symlink() for p in (root,*root.parents)),
           "redirected native path")
    target=root/a.name
    state=root/f".hub-{a.name}.json"
    q.must(not target.is_symlink() and not state.is_symlink(),"redirected native copy")
    if not target.exists() and not state.exists():
        return "already absent"
    manifest,files,_=h.snapshot(tag,a.name)
    def verify():
        q.must(target.is_dir() and not target.is_symlink(),"invalid native directory")
        paths={Path(rel) for rel in files}
        dirs={parent for rel in paths for parent in rel.parents}
        for item in target.rglob("*"):
            rel=item.relative_to(target)
            q.must(not item.is_symlink() and ((rel in paths and item.is_file()) or
                   (rel in dirs and item.is_dir())),"unmanaged native entry")
        owned=q.read_note(state)
        q.must(owned=={"tag":tag,"package_sha256":manifest["package_sha256"]}
               and h.digest(h.collect_dir(target))==manifest["package_sha256"],
               "native copy is not the verified managed version; left unchanged")
    if not a.apply:
        verify()
        return "archive preview"
    with h.lock(root,a.name):
        verify()
        shelf=q.state(h)/"native-retired"
        shelf.mkdir(mode=0o700,exist_ok=True)
        q.must(not shelf.is_symlink(),"redirected native archive")
        entry=shelf/(agent+"-"+a.name+"-"+str(time.time_ns()))
        entry.mkdir(mode=0o700)
        q.atomic(entry/"restore.json",h.dump({"root":str(root),"agent":agent,"tag":tag}).encode(),0o600)
        target.rename(entry/a.name)
        try:
            state.rename(entry/state.name)
        except OSError:
            (entry/a.name).rename(target)
            raise
    return "archived verified native copy"

def retire(h,a,api):
    import ov_hub as ov
    name=h.skill_name(a.name)
    uri=f"{h.PRIVATE}/{name}/SKILL.md"
    expected=ov.package(h,a.tag,name,h.PRIVATE)
    agents=list(getattr(a,"retire_native",None) or getattr(a,"sync_native",None) or [])
    if getattr(a,"hermes_home",None) is not None and "hermes" not in agents:
        agents.append("hermes")
    q.must(len(set(agents))==len(agents) and set(agents)<={"codex","antigravity","hermes"},
           "invalid native targets")
    def native_results(result):
        for agent in agents:
            try:
                result[agent]=native_withdraw(h,a,a.tag,agent)
            except (ValueError,OSError,KeyError,TypeError):
                result[agent]="blocked; native copy left unchanged"
        return result
    def check_remote(allow_absent):
        q.must(api.read(f"{h.SHARED}/{name}/SKILL.md") is None,
               "a shared skill with this name exists; withdrawal would expose it")
        actual=api.read(uri)
        if actual is None and allow_absent:
            q.must(api.info(h.PRIVATE,name) is None,"incomplete remote package")
            return False
        ov.check_inventory(h,api,h.PRIVATE,name,expected)
        q.must(ov.remote_matches(h,api,h.PRIVATE,name,expected),
               "private skill does not match the exact expected release")
        return True
    if not a.apply:
        check_remote(False)
        return native_results({"status":"withdraw preview","tag":a.tag})
    base=q.state(h)
    with h.lock(base,"openviking-"+name):
        flag=marker(base,api.identity,name)
        if flag.exists() or flag.is_symlink():
            q.must(q.read_note(flag)["tag"]==a.tag,"another version is already marked for withdrawal")
        exists=check_remote(flag.exists())
        q.atomic(flag,h.dump({"tag":a.tag}).encode(),0o600)
        if exists:
            # Exact filesystem URI, never the name-only skill endpoint (which may fall back to shared).
            api.call("DELETE","fs",{"uri":f"{h.PRIVATE}/{name}","recursive":"true","wait":"true"})
        q.must(api.read(uri) is None and api.info(h.PRIVATE,name) is None,
               "remote withdrawal was not verified")
        receipt,state=ov.private_release_state(h,base,api.identity,name,uri)
        clean=dict(state,verified=None,intent=None,hermes=None)
        q.atomic(receipt,h.dump(clean).encode(),0o600)
        result={"status":"withdrawn; Git release retained","tag":a.tag}
        result.setdefault("hermes",None)
        return native_results(result)
