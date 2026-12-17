"""Install the projectless skill adapter without weakening host trust controls."""
import argparse,json,os,shlex,shutil,sys,tempfile,tomllib
from pathlib import Path
p=argparse.ArgumentParser(description=__doc__)
p.add_argument("--apply",action="store_true")
p.add_argument("--handsfree",action="store_true",help="hand off to the three-host registry without direct installation")
p.add_argument("--capture-root",action="append",default=[],help="explicit additional workspace root, repeatable")
a=p.parse_args()
home=Path.home().resolve()
source=Path(__file__).resolve().parents[1]
base=home/"Library/Application Support/AgentSkillHub"
target=base/"DailyAdapter"
if a.capture_root and not a.handsfree:
    sys.exit("--capture-root requires --handsfree")
if a.handsfree:
    from mac_install import _wrapper
    runtime=base/"OpenViking/registry"
    for filename in ("daily.py","turn_review.py","mac_service.py","skillctl"):
        path=runtime/filename
        if not path.is_file() or path.resolve()!=path or path.read_bytes()!=(source/filename).read_bytes():
            sys.exit("Provision the matching OpenViking registry first.")
    if any(not Path(d).is_absolute() or not Path(d).is_dir() or os.pathsep in d for d in a.capture_root):
        sys.exit("Use existing absolute capture roots without colons.")
    wrapper=_wrapper(str(runtime/"daily.py"),a.capture_root).decode()
backup=base/"daily-preinstall-config"
names=["daily.py","skillctl","hub_v3.py","skill_governance.py","turn_review.py","experience_triage.py"]
paths=[
 home/".codex/config.toml", home/".codex/hooks.json",
 home/".gemini/config/mcp_config.json",home/".gemini/config/hooks.json"]
for dest in [target,backup,*paths]:
    if any(x.is_symlink() for x in (dest,*dest.parents)):
        sys.exit("Refusing symlink: "+str(dest))
if target.exists() or backup.exists():
    sys.exit("Daily adapter or backup exists; no files changed.")
def raw(path,default):
    return path.read_text() if path.is_file() else default
def launch(mode,agent):
    return [sys.executable,str(target/"daily.py"),mode,agent]
def handler(agent):
    return {"type":"command","command":shlex.join(launch("hook",agent)),"timeout":25}
old=[raw(paths[0],""),raw(paths[1],'{"hooks":{}}'),
     raw(paths[2],'{"mcpServers":{}}'),raw(paths[3],"{}")]
codex=tomllib.loads(old[0])
if "skillhub_local" in codex.get("mcp_servers",{}):
    sys.exit("Existing Codex skillhub_local MCP entry.")
if codex.get("features",{}).get("hooks") is False:
    sys.exit("Codex hooks explicitly disabled.")
addon="\n[mcp_servers.skillhub_local]\ncommand = "+json.dumps(sys.executable)+"\nargs = "+json.dumps(launch("mcp","codex")[1:])+"\n"
new_codex=old[0].rstrip()+"\n"+addon
tomllib.loads(new_codex)
ch=json.loads(old[1]); ah=json.loads(old[3]); gm=json.loads(old[2])
if "skillhub_local" in gm.setdefault("mcpServers",{}):
    sys.exit("Existing Antigravity skillhub_local MCP entry.")
antih=handler("antigravity")
if "agent-skill-hub" in ah:
    sys.exit("Existing Antigravity agent-skill-hub hooks entry.")
if any(isinstance(v,list) and any(h==antih for h in v) for v in ah.values()):
    sys.exit("Legacy top-level SkillHub hooks in Antigravity config; migrate them first.")
gm["mcpServers"]["skillhub_local"]={"command":sys.executable,"args":launch("mcp","antigravity")[1:]}
for key in ("SessionStart","Stop"):
    ch.setdefault("hooks",{}).setdefault(key,[]).append({"hooks":[handler("codex")]})
    ah.setdefault("agent-skill-hub",{}).setdefault(key,[]).append(antih)
new=[new_codex,*[json.dumps(x,ensure_ascii=False,indent=2)+"\n" for x in (ch,gm,ah)]]
if not a.apply:
    print("Dry run: preserve existing user configuration and add four Skill Hub entries.")
    sys.exit(0)
backup.mkdir(parents=True,mode=0o700)
target.mkdir(mode=0o700)
def atomic(path,text,mode):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp,mode); os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)
if a.handsfree:
    atomic(target/"daily.py",wrapper,0o600)
else:
    for name in names:
        shutil.copy2(source/name,target/name)
        (target/name).chmod(0o600)
written=[]
try:
    for i,(path,text) in enumerate(zip(paths,new)):
        existed=path.exists()
        original=path.read_text() if existed else None
        if existed and original!=old[i]:
            raise RuntimeError("Configuration changed during setup; refusing overwrite.")
        mode=(path.stat().st_mode & 0o777) if existed else 0o600
        if existed:
            atomic(backup/f"{i}-{path.name}",original,0o600)
        atomic(path,text,mode)
        written.append((path,original,mode,text))
except Exception:
    for path,original,mode,text in reversed(written):
        if path.read_text()!=text:
            continue
        if original is None:
            path.unlink()
        else:
            atomic(path,original,mode)
    raise
print("Installed global standalone hooks and MCP for both hosts; existing project settings unchanged.")
