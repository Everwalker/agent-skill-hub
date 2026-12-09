"""Synthetic, disposable verification of the Hermes review; never publishes."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import auto_learn
import native_hermes_review as native

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--gateway-python",type=Path,required=True)
    p.add_argument("--gateway-policy",type=Path,required=True)
    p.add_argument("--hermes-root",type=Path,required=True)
    a=p.parse_args()
    if not all(x.is_absolute() for x in (a.gateway_python,a.gateway_policy,a.hermes_root)):
        p.error("installation paths must be absolute")
    with tempfile.TemporaryDirectory(dir="/tmp",prefix="sh-review-") as d:
        scratch=Path(d).resolve()
        policy=scratch/"policy.json"; sock=scratch/"pipe.sock"
        original=json.loads(a.gateway_policy.read_text())
        copied={"version":original["version"],"account":original["account"],"allow":original["allow"],"socket":str(sock)}
        fd=os.open(policy,os.O_CREAT|os.O_WRONLY|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as f: json.dump(copied,f)
        server=subprocess.Popen([str(a.gateway_python),"-B",str(ROOT/"model_gateway.py"),"serve","--policy",str(policy)],
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if sock.is_socket():break
                if server.poll() is not None:raise ValueError("disposable gateway failed to start")
                time.sleep(.05)
            else:raise ValueError("disposable gateway startup timeout")
            verdict=native.choose(auto_learn.registry(),sock,a.hermes_root,{
                "experience_lines":[
                    {"line":1,"text":"Hypothetical example only: a fictional project would compare two sorting recipes."},
                    {"line":2,"text":"No implementation or test outcome was observed."}
                ],
                "existing_private_skills":{},
            })
            route=verdict.get("route")
            if route not in ("needs_evidence","project_only","not_reusable"):
                raise ValueError("unverified synthetic note is not an eligible outcome")
            print(json.dumps({"native_tool_review":True,"route":route,"published":False}))
        finally:
            if server.poll() is None:
                server.terminate()
                try: server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill(); server.wait()
if __name__=="__main__":
    main()
