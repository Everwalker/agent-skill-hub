"""Server-local, read-only bridge to OpenViking's already configured VLM."""
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import sys
import urllib.parse
from contextlib import redirect_stdout

import ov_hub as ov

# Providers whose adapter can carry the real Chat tool-call protocol.
TOOL_PROVIDERS = ("openai", "openai-compatible", "omlx", "deepseek", "openai-codex")

def selected(profile,conf,account):
    # This process is launched locally; the admin key never enters the worker's env or output.
    host=urllib.parse.urlsplit(profile["url"]).hostname
    if not ov.same_machine_http(host):
        raise ValueError("VLM inheritance requires a same-machine OpenViking service")
    auth=json.loads(conf.read_text())["server"]["root_api_key"]
    client=ov.API(profile["url"],auth)
    target=urllib.parse.quote(account,safe="")
    file=client.call("GET","admin/configuration",{"source":"file","account_id":account})
    effective=client.call("GET","admin/accounts/"+target+"/configuration")
    if effective["account_id"]!=account or file.get("restart_required") is not False:
        raise ValueError("active model cannot be confirmed; OpenViking restart may be pending")
    if file.get("restart",{}).get("restarting"):
        raise ValueError("OpenViking is restarting")
    override=effective["settings"].get("vlm")
    cluster=json.loads(file["content"])["vlm"]
    from openviking_cli.utils.config.vlm_config import VLMConfig
    from openviking.config.account_config import AccountVLMConfig
    base=VLMConfig.model_validate(cluster)
    cfg=AccountVLMConfig.model_validate(override).to_vlm_config(base) if override else base
    # Ties all calls in a replay cycle to one exact configuration; a model change defers the cycle.
    snap=hashlib.sha256(json.dumps([file.get("revision"),override],sort_keys=True).encode()).hexdigest()
    return cfg,snap

def obj(value):
    if isinstance(value,dict):
        return value
    if not isinstance(value,str):
        raise ValueError("unexpected completion")
    value=value.strip()
    if value.startswith(chr(96)*3) and value.endswith(chr(96)*3):
        value=value.split("\n",1)[1][:-3].strip()
    r=json.loads(value)
    if not isinstance(r,dict):
        raise ValueError("expected JSON object")
    return r

def complete(cfg,request):
    messages=[{"role":"system","content":request["system"]+" Return one valid JSON object only."},
              {"role":"user","content":json.dumps(request["input"],ensure_ascii=False)}]
    result=asyncio.run(cfg.get_completion_async(messages=messages,max_tokens=request["tokens"]))
    return obj(result)

def complete_review(cfg,args):
    """Use the selected backend’s real tool-call API, never plain-text emulation."""
    from native_review_protocol import sdk_message
    if cfg.provider not in TOOL_PROVIDERS:
        raise ValueError("tool protocol route is not approved")
    from openviking.models.vlm.retry_vlm import RetryVLM
    native=cfg.get_vlm_instance()
    if isinstance(native,RetryVLM):
        native=native.inner
    if cfg.provider=="openai-codex":
        from openviking.models.vlm.backends.codex_vlm import CodexVLM
        if not isinstance(native,CodexVLM):
            raise ValueError("native tool routing cannot select a fallback or another provider")
    client=native.get_client() if hasattr(native,"get_client") else None
    completions=getattr(getattr(client,"chat",None),"completions",None)
    if not hasattr(completions,"create"):
        raise ValueError("selected provider does not expose the OpenAI tool-call API")
    # The adapter, not this bridge, maps Chat tools onto the provider's native tool API.
    response=completions.create(model=cfg.model,stream=False,**args)
    try:
        choice=response.choices[0]
        return sdk_message(choice.message,{t["function"]["name"] for t in args["tools"]})
    except (ValueError,TypeError,KeyError,AttributeError,IndexError):
        from learner_state import offline
        raise offline("review_contract") from None

def main():
    wire=sys.stdin.buffer.read(262145)
    if len(wire)>262144:
        raise ValueError("oversized input")
    request=json.loads(wire)
    home=Path.home()/".openviking"
    profile=json.loads((home/"ovcli.conf").read_text())
    account=sys.argv[1]
    with redirect_stdout(sys.stderr):
        cfg,snapshot=selected(profile,home/"ov.conf",account)
        action=request["action"]
        if action=="resolve":
            output={"model":cfg.model,"snapshot":snapshot}
        elif action=="complete":
            if request["snapshot"]!=snapshot:
                raise ValueError("OpenViking VLM changed")
            if not isinstance(request["system"],str) or not 1<=request["tokens"]<=5000:
                raise ValueError("invalid completion request")
            output={"value":complete(cfg,request)}
        else:
            raise ValueError("invalid bridge operation")
    print(json.dumps(output,ensure_ascii=False))

if __name__=="__main__":
    # The worker receives only a completion or a coarse error, never provider logs or credentials.
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception:
        print('{"unavailable":true}')
        sys.exit(2)
