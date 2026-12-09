"""A per-review localhost bridge from Hermes Chat tools to the existing VLM socket."""
from contextlib import contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from threading import Thread
import time

import native_review_protocol as protocol

def scrub_messages(messages):
    """Provider receives projected text, never the temporary machine paths."""
    messages=protocol.normalize_messages(messages)
    for item in messages:
        s=item["content"]
        if isinstance(s,str):
            s=re.sub(r"(?i)/(?:private/)?(?:var/folders|tmp)/[^\s\"']+", "[review-scratch]", s)
            s=re.sub(r"(?i)/(?:users|volumes|home)/[^\s\"']+", "[local-path]", s)
            item["content"]=s
    return messages

def event(raw):
    return ("data: "+json.dumps(raw,ensure_ascii=False)+"\n\n").encode()

@contextmanager
def local_bridge(gateway):
    token=secrets.token_urlsafe(32)
    class Attempts(list):
        error=None
    request_count=Attempts([0])
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_args):
            return
        def deliver(self,status,data,ctype="application/json"):
            if not isinstance(data,bytes):
                data=json.dumps(data,ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type",ctype)
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            supplied=self.headers.get("Authorization","")
            if self.path!="/v1/chat/completions" or not hmac.compare_digest(supplied,"Bearer "+token):
                self.deliver(403,{"error":{"message":"isolated review request denied"}}); return
            stage="request"
            try:
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=protocol.MAX_BODY or request_count[0]>=15:
                    raise ValueError("review budget")
                body=json.loads(self.rfile.read(n))
                if body.get("model")!=gateway.model:
                    raise ValueError("unbound route")
                tools=body.get("tools") or []
                names=[x["function"]["name"] for x in tools]
                if not names or set(names)!=protocol.NAMES or len(names)!=len(protocol.NAMES):
                    raise ValueError("native review advertised an unexpected tool surface")
                messages=scrub_messages(body["messages"])
                request_count[0]+=1
                stage="selected-model"
                ans=gateway.call({"action":"review_complete","snapshot":gateway.route["snapshot"],
                                  "messages":messages,"tool_names":names,"tokens":2500})["message"]
                stage="reply"
                message=protocol.sdk_message(ans,protocol.NAMES)
                reason="tool_calls" if message.get("tool_calls") else "stop"
                header={"id":"chatcmpl-"+str(request_count[0]),"created":int(time.time()),"model":gateway.model}
                if body.get("stream") is True:
                    chunk={**header,"object":"chat.completion.chunk"}
                    delta=message.copy()
                    if delta.get("tool_calls"):
                        delta["tool_calls"]=[dict(call,index=i) for i,call in enumerate(delta["tool_calls"])]
                    payload=event({**chunk,"choices":[{"index":0,"delta":delta,"finish_reason":None}]})+event({**chunk,
                        "choices":[{"index":0,"delta":{},"finish_reason":reason}]})+b"data: [DONE]\n\n"
                    self.deliver(200,payload,"text/event-stream")
                else:
                    self.deliver(200,{**header,"object":"chat.completion",
                        "choices":[{"index":0,"message":message,"finish_reason":reason}],
                        "usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}})
            except Exception as e:
                request_count.error=stage+":"+type(e).__name__
                self.deliver(502,{"error":{"message":"native review unavailable; selected route not changed"}})
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    server.daemon_threads=True
    worker=Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1",token,request_count
    finally:
        server.shutdown(); server.server_close(); worker.join(2)
