"""One declarative entry point for automatic, fixed-route and legacy project tasks."""
import argparse
import json
import os
from pathlib import Path
import shlex
import sys

def need(ok,msg):
    if not ok:
        raise ValueError(msg)

def absolute(value):
    need(isinstance(value,str) and Path(value).is_absolute(),"use an absolute path")
    return value

def command(root,cfg):
    need(isinstance(cfg,dict) and cfg.get("version")==1,"runtime config version must be 1")
    mode=cfg.get("workflow")
    if mode=="automatic":
        need(set(cfg)<={"version","workflow","since","interval","model","targets","native_hermes_root"}
             and isinstance(cfg.get("since"),str),"invalid automatic workflow")
        model=cfg.get("model",{})
        targets=cfg.get("targets",[])
        need(isinstance(model,dict) and isinstance(targets,list),"invalid model or target configuration")
        args=[str(root/"auto_learn.py"),"--since",cfg["since"]]
        selection=model.get("type")
        if selection=="gateway":
            need(set(model)=={"type","socket"},"invalid gateway config")
            args+=["--model-gateway-socket",absolute(model["socket"])]
        elif selection=="local":
            need(set(model)=={"type","endpoint","name"},"invalid local model config")
            args+=["--endpoint",model["endpoint"],"--model",model["name"]]
        elif selection=="follow-openviking":
            need(set(model)=={"type","python","account"},"invalid model-follow config")
            args+=["--follow-openviking","--ov-python",absolute(model["python"]),"--ov-account",model["account"]]
        else:
            raise ValueError("unsupported model type")
        if "native_hermes_root" in cfg:
            need(selection=="gateway","native Hermes review requires the model gateway")
            args+=["--native-hermes-root",absolute(cfg["native_hermes_root"])]
        interval=cfg.get("interval")
        if interval is not None:
            need(type(interval) is int and interval>=120,"interval must be at least 120 seconds")
            args+=["--interval",str(interval)]
        seen=set()
        for target in targets:
            need(isinstance(target,dict) and target.get("type") not in seen,"duplicate or invalid target")
            kind=target.get("type"); seen.add(kind)
            if kind=="openviking-private":
                need(set(target)=={"type"},"invalid private target")
            elif kind in ("codex","antigravity"):
                need(set(target)=={"type"},"invalid native target")
                args+=["--sync-native",kind]
            elif kind=="hermes":
                need(set(target)=={"type","home"},"invalid Hermes target")
                args+=["--sync-hermes-home",absolute(target["home"])]
            else:
                raise ValueError("unsupported distribution target")
        if seen.intersection({"codex","antigravity","hermes"}):
            need("openviking-private" in seen,"native sync requires a verified private release")
        if "openviking-private" in seen:
            args+=["--publish-private"]
    elif mode in ("fixed-routes","project"):
        need(set(cfg)<={"version","workflow","parameters"} and isinstance(cfg.get("parameters"),list)
             and all(isinstance(x,str) for x in cfg["parameters"]),"invalid legacy workflow options")
        args=[str(root/"skillctl"),"ov-worker" if mode=="fixed-routes" else "drain",*cfg["parameters"]]
    else:
        raise ValueError("unsupported workflow")
    return [sys.executable,*args]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("config",type=Path)
    p.add_argument("--run",action="store_true",help="execute; default prints the exact command")
    a=p.parse_args()
    need(a.config.is_file() and not a.config.is_symlink() and a.config.stat().st_size<=32768,
         "config must be a small regular JSON file")
    argv=command(Path(__file__).resolve().parent,json.loads(a.config.read_text()))
    if a.run:
        os.execv(argv[0],argv)
    print(shlex.join(argv))
if __name__=="__main__":
    main()
