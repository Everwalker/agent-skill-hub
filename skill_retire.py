"""Explicitly withdraw a verified private skill without dropping Git history."""
import argparse
import hashlib
import re
import time
from pathlib import Path

import hub_v3 as q

def marker(base,identity,name):
    q.must(isinstance(identity,str) and re.fullmatch(r"[A-Za-z0-9_-]+",identity),"invalid remote identity")
    return base/f"ov-disabled-{identity}-{name}.json"

def native_withdraw(h,a,tag):
    home=a.hermes_home
    if home is None:
        return None
    q.must(home.is_absolute() and home.is_dir(),"invalid Hermes home")
    root=home/"skills"
    q.must(not any(p.is_symlink() for p in (root,*root.parents)),"redirected Hermes path")
    target=root/a.name
    state=root/f".hub-{a.name}.json"
    if not target.exists() and not state.exists():
        return "already absent"
    manifest,_,_=h.snapshot(tag,a.name)
    with h.lock(root,a.name):
        owned=q.read_note(state)
        q.must(owned.get("tag")==tag and owned.get("package_sha256")==manifest["package_sha256"]
               and h.digest(h.collect_dir(target))==manifest["package_sha256"],
               "native copy is not the verified managed version; left unchanged")
        shelf=q.state(h)/"native-retired"
        shelf.mkdir(mode=0o700,exist_ok=True)
        q.must(not shelf.is_symlink(),"redirected native archive")
        entry=shelf/(a.name+"-"+str(time.time_ns()))
        entry.mkdir(mode=0o700)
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
    expected=ov.snapshot(h,a.tag,name,h.PRIVATE)
    def check_remote(allow_absent):
        q.must(api.read(f"{h.SHARED}/{name}/SKILL.md") is None,
               "a shared skill with this name exists; withdrawal would expose it")
        actual=api.read(uri)
        if actual is None and allow_absent:
            return False
        q.must(ov.same(h,actual,expected),"private skill does not match the exact expected release")
        info=api.info(h.PRIVATE,name)
        root=info.get("root_uri","") if isinstance(info,dict) else ""
        q.must(root in (h.PRIVATE,h.PRIVATE+"/"+name) or re.fullmatch(
            r"viking://user/[A-Za-z0-9_.-]+/skills(?:/"+re.escape(name)+r")?",root),
            "remote skill root could not be verified as private")
        files=info.get("files")
        q.must(isinstance(files,list) and all(isinstance(x,dict) and x.get("name",x.get("path"))
               in ("SKILL.md",".abstract.md",".overview.md",".source.json") for x in files),
               "unmanaged remote files; refusing withdrawal")
        return True
    if not a.apply:
        check_remote(False)
        return {"status":"withdraw preview","tag":a.tag}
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
        q.must(api.read(uri) is None,"remote withdrawal was not verified")
        receipt,state=ov.private_release_state(h,base,api.identity,name,uri)
        clean=dict(state,verified=None,intent=None,hermes=None)
        q.atomic(receipt,h.dump(clean).encode(),0o600)
        result={"status":"withdrawn; Git release retained","tag":a.tag}
        try:
            result["hermes"]=native_withdraw(h,a,a.tag)
        except (ValueError,OSError,KeyError,TypeError):
            result["hermes"]="blocked; native copy left unchanged"
        return result
