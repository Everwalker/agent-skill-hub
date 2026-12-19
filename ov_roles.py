"""Local per-operation OpenViking roles for servers with a single personal key.

The learner receives no upstream key. This narrows application capabilities,
without pretending to isolate processes running as the same OS user.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import ov_hub as ov
from hub_v3 import must

ROOT="viking://~/skills"
EXPERIENCES="viking://~/memories/experiences"
NAME=r"learned-[a-z0-9]+(?:-[a-z0-9]+)*"


def authorize_write(name,body):
    import auto_learn
    h=auto_learn.registry()
    path=h.ROOT/".skillhub-state/queue.sqlite3"
    must(path.is_file() and not path.is_symlink(),"no release ledger")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("""SELECT tag,digest FROM mac_verified m WHERE skill=?
            AND NOT EXISTS (SELECT 1 FROM native_trials t WHERE t.skill=m.skill
                AND t.tag=m.trial_tag AND t.outcome='failed') ORDER BY rowid DESC LIMIT 1""",
                       (name,)).fetchone()
    must(row,"no verified release")
    tag,digest=row
    meta,files,_=h.snapshot(tag,name)
    must(meta["scope"]=="private" and meta["maturity"]=="verified"
         and meta["package_sha256"]==digest,"release mismatch")
    expected={"target_uri":ROOT,"wait":True}
    if set(files)=={"SKILL.md"}:
        expected["data"]=files["SKILL.md"].decode()
    else:
        expected["files"]=[dict(path=p,data=v.decode()) for p,v in sorted(files.items())]
    must(expected==body,"only the verified package may be published")


def dispatch(api,role,method,path,query=None,body=None):
    must(role in ("READER","PUBLISHER"),"unsupported role")
    if method=="GET" and path=="content/read" and body is None and set(query)=={"uri"}:
        pattern=ov.EXPERIENCE if role=="READER" else re.compile(
            re.escape(ROOT)+"/"+NAME+r"/(?:SKILL\.md|references/(?:[a-zA-Z0-9][a-zA-Z0-9_.-]*/)*[a-zA-Z0-9][a-zA-Z0-9_.-]*\.md)")
        must(pattern.fullmatch(query["uri"]),"read outside role")
    elif role=="READER" and method=="GET" and path=="fs/ls" and body is None:
        offset=query.get("offset")
        must(type(offset) is int and offset>=0 and query==dict(uri=EXPERIENCES,recursive="true",
             node_limit=100,offset=offset,sort_by="mtime",sort_order="desc",abs_limit=0,
             include_abstract="false"),"unexpected discovery request")
    elif role=="READER" and method=="POST" and path=="skills/find" and query is None:
        must(isinstance(body.get("query"),str) and len(body["query"])<=4096 and
             body==dict(query=body["query"],target_uri=ROOT,limit=10),"unexpected similarity request")
    elif role=="PUBLISHER" and method=="GET" and re.fullmatch("skills/"+NAME,path) and body is None:
        must(query==dict(target_uri=ROOT,include_files="true",include_content="true",
                         include_integrity="true"),"unexpected readback")
    elif role=="PUBLISHER" and query is None and method in ("PUT","POST"):
        if method=="PUT":
            must(re.fullmatch("skills/"+NAME,path),"unsupported update")
            name=path.split("/")[1]
        else:
            must(path=="skills","unsupported create")
            text=body["data"] if "data" in body else next(f["data"] for f in body["files"] if f["path"]=="SKILL.md")
            import auto_learn
            name=auto_learn.registry().profile(text.encode())[0]
            must(re.fullmatch(NAME,name),"unmanaged skill")
        authorize_write(name,body)
    else:
        raise ValueError("operation outside role")
    return api.call(method,path,query,body)


class ScopedAPI(ov.API):
    def __init__(self,role):
        must(role in ("READER","PUBLISHER"),"unknown role")
        self.role=role
        super().__init__(self._request(None),None,user=os.environ.get("SKILLHUB_OV_"+role+"_USER"))

    def _request(self,request):
        try:
            p=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),self.role],
                input=json.dumps(request).encode(),capture_output=True,timeout=50,check=True)
            answer=json.loads(p.stdout)
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            raise ov.RetryableOpenViking("role broker unavailable") from exc
        if answer.get("retry"):
            raise ov.RetryableOpenViking("temporary upstream failure")
        must("result" in answer,"role or upstream request rejected")
        return answer["result"]

    def call(self,method,path,query=None,body=None):
        return self._request([self.url,method,path,query,body])


def handle(role):
    must(role in ("READER","PUBLISHER"),"unsupported role")
    profile=Path.home()/".openviking/ovcli.conf"
    must(profile.is_file() and not profile.is_symlink() and profile.stat().st_uid==os.getuid()
         and not profile.stat().st_mode & 0o077,"unsafe credential file")
    cfg=json.loads(profile.read_bytes())
    api=ov.API(cfg["url"],cfg["api_key"],user=os.environ.get("SKILLHUB_OV_"+role+"_USER"))
    request=json.loads(sys.stdin.buffer.read(262145))
    if request is None:
        return api.url
    must(request[0]==api.url,"upstream changed")
    return dispatch(api,role,*request[1:])


if __name__=="__main__":
    try:
        response={"result":handle(sys.argv[1])}
    except ov.RetryableOpenViking:
        response={"retry":True}
    except Exception:
        response={"denied":True}
    print(json.dumps(response,ensure_ascii=False))
