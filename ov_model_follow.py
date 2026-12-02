"""Client for the server-local OpenViking VLM bridge; no model credentials here."""
import json
from pathlib import Path
import subprocess

from hub_v3 import Offline, must

class Follow:
    def __init__(self,python,account):
        path=Path(python)
        must(path.is_absolute() and path.is_file(),"OpenViking Python runtime unavailable")
        must(account and account.replace("-","").replace("_","").isalnum(),"invalid OpenViking account")
        self.argv=[str(path),"-B",str(Path(__file__).with_name("ov_vlm_bridge.py")),account]
        self.route=self.call({"action":"resolve"})
        self.model=self.route["model"]
        must(isinstance(self.model,str) and self.model,"no active OpenViking VLM")
    def call(self,body):
        try:
            result=subprocess.run(self.argv,input=json.dumps(body),text=True,stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL,timeout=110,check=True)
            answer=json.loads(result.stdout)
            if not isinstance(answer,dict) or answer.get("unavailable"):
                raise ValueError("bridge unavailable")
            return answer
        except (OSError,ValueError,subprocess.SubprocessError) as e:
            raise Offline("OpenViking VLM unavailable; no automatic fallback") from e
    def factory(self,endpoint,model,timeout,system,max_tokens):
        def complete(prompt):
            return self.call(dict(action="complete",snapshot=self.route["snapshot"],system=system,
                                  tokens=max_tokens,input=prompt)).get("value")
        return complete
