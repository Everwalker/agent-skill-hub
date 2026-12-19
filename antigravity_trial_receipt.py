"""Trusted Antigravity pilot hooks. Capture only hashes, an exact session and event state."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

import evaluation_contracts as c

SESSION=re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
MAX_EVENTS=64

def sha(path):
    c.require(path.is_file() and not path.is_symlink() and path.stat().st_size<=c.MAX_BYTES,
              "unexpected pilot file")
    return hashlib.sha256(path.read_bytes()).hexdigest()

def approved(config):
    c.require(isinstance(config,dict) and set(config)=={"conversation","workspace","installed","input","result","tag"}
              and isinstance(config["conversation"],str) and SESSION.fullmatch(config["conversation"]),
              "invalid exact Antigravity pilot binding")
    work=Path(config["workspace"])
    skill=Path(config["installed"])
    c.require(work.is_absolute() and work.is_dir() and skill.is_absolute() and skill.name=="SKILL.md"
              and all(not p.is_symlink() for path in (work,skill) for p in (path,*path.parents)),
              "redirected pilot workspace or skill")
    return work,skill

def capture(config,proof,event):
    work,skill=approved(config)
    if not isinstance(event,dict) or event.get("conversationId")!=config["conversation"]:
        return False
    if event.get("cwd")!=str(work) or event.get("workspacePaths")!=[str(work)]:
        return False
    kind=event.get("hookEventName")
    row={"session":config["conversation"],"tag":config["tag"]}
    if kind=="SessionStart":
        row.update(kind="start")
    elif kind=="PostToolUse":
        call=event.get("toolCall")
        idx=event.get("stepIdx")
        if (not isinstance(call,dict) or call.get("name")!="read_file" or type(idx) is not int or idx<0
                or event.get("error") or not isinstance(call.get("id"),str)):
            return False
        fields=call.get("args")
        if not isinstance(fields,dict):
            return False
        path=fields.get("Path",fields.get("AbsolutePath"))
        if "Path" in fields and "AbsolutePath" in fields and fields["Path"]!=fields["AbsolutePath"]:
            return False
        if path==str(skill):
            row.update(kind="skill-read",idx=idx,sha=sha(skill))
        elif path==str(work/config["input"]):
            row.update(kind="fixture-read",idx=idx,sha=sha(c.within(work,config["input"])))
        else:
            return False
    elif kind=="Stop":
        if (event.get("terminationReason")!="NO_TOOL_CALL" or event.get("fullyIdle") is not True
                or event.get("error") or event.get("continuationActive")):
            return False
        row.update(kind="stop",sha=sha(c.within(work,config["result"])))
    else:
        return False
    c.require(proof.is_absolute() and not any(p.is_symlink() for p in proof.parents),
              "redirected pilot proof")
    # A host-installed hook is the writer. Never log model text, tool args or unrelated paths.
    import fcntl
    fd=os.open(proof,os.O_APPEND|os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    with os.fdopen(fd,"a+") as f:
        st=os.fstat(f.fileno())
        c.require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and not st.st_mode & 0o077,
                  "unsafe hook journal")
        fcntl.flock(f,fcntl.LOCK_EX)
        f.seek(0,os.SEEK_END)
        c.require(f.tell()<MAX_EVENTS*256,"hook event cap")
        f.write(json.dumps(row,separators=(",",":"))+"\n")
    return True

def verify(root,proof,installed,expected,session,tag,input_file,result_file):
    c.require(isinstance(session,str) and SESSION.fullmatch(session),"invalid session")
    path=c.within(root,proof)
    st=path.stat()
    c.require(st.st_uid==os.getuid() and not st.st_mode & 0o077 and st.st_size<=MAX_EVENTS*256,
              "untrusted or oversized hook journal")
    rows=[json.loads(line) for line in path.read_text().splitlines()]
    c.require(len(rows)<=MAX_EVENTS and all(isinstance(x,dict) and x.get("session")==session
              and x.get("tag")==tag and x.get("kind") in ("start","skill-read","fixture-read","stop")
              for x in rows),"mixed or invalid Antigravity journal")
    stop=(len(rows)>2 and rows[0]["kind"]=="start" and rows[-1]["kind"]=="stop"
          and sum(r["kind"]=="start" for r in rows)==1 and sum(r["kind"]=="stop" for r in rows)==1)
    skill=sha(installed)
    data=sha(c.within(root,input_file))
    observed=[r["idx"] for r in rows if r["kind"]=="skill-read" and r.get("sha")==skill
              and type(r.get("idx")) is int]
    loaded=bool(observed)
    used=loaded and any(r["kind"]=="fixture-read" and r.get("sha")==data
                        and type(r.get("idx")) is int and r["idx"]>min(observed) for r in rows)
    result=c.within(root,result_file)
    exact=bool(stop and rows[-1].get("sha")==sha(result) and c.answer_matches(result.read_bytes(),expected))
    return {"host":"antigravity","passed":bool(loaded and used and exact and stop),
            "skill_read_observed":loaded,"local_tool_observed":bool(used),
            "structured_answer_matched":exact,"turn_completed":bool(stop)}

def bind_first(config,proof,event):
    """Bind an externally controlled pilot to one fresh invocation."""
    import fcntl
    raw=config.get("bind_nonce")
    if raw is None:
        return config,event
    c.require(isinstance(raw,str) and re.fullmatch(r"[0-9a-f]{32}",raw),"invalid pilot nonce")
    clean={k:v for k,v in config.items() if k!="bind_nonce"}
    c.require(clean.get("conversation") is None,"nonce mode cannot override an exact conversation")
    work=Path(clean["workspace"])
    if event.get("cwd")!=str(work) or event.get("workspacePaths")!=[str(work)]:
        return None,event
    chosen=event.get("conversationId")
    if not isinstance(chosen,str) or not SESSION.fullmatch(chosen):
        return None,event
    lock=proof.with_suffix(".binding")
    fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    with os.fdopen(fd,"r+") as f:
        st=os.fstat(f.fileno())
        c.require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid()
                  and not st.st_mode&0o077 and st.st_size<=64,"untrusted pilot binding")
        fcntl.flock(f,fcntl.LOCK_EX)
        current=f.read().strip()
        if current:
            if current!=chosen or event.get("hookEventName") in ("SessionStart","PreInvocation"):
                return None,event
            return dict(clean,conversation=chosen),event
        valid_start=(event.get("hookEventName") in ("SessionStart","PreInvocation")
                    and isinstance(event.get("lastUserInput"),str)
                    and ("[trial:"+raw+"]") in event["lastUserInput"])
        if not valid_start:
            return None,event
        f.write(chosen+"\n")
        f.flush()
    return dict(clean,conversation=chosen),dict(event,hookEventName="SessionStart")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config",type=Path)
    parser.add_argument("proof",type=Path)
    args=parser.parse_args()
    try:
        cfg=args.config.lstat()
        c.require(not args.config.is_symlink() and stat.S_ISREG(cfg.st_mode) and cfg.st_uid==os.getuid()
                  and not cfg.st_mode & 0o077 and cfg.st_size<8192,"untrusted hook binding")
        config=json.loads(args.config.read_bytes())
        raw=sys.stdin.buffer.read(65537)
        if len(raw)<=65536:
            work=Path(config["workspace"])
            c.require(work.is_absolute() and args.config.is_absolute() and args.proof.is_absolute()
                      and not any(p.is_symlink() for path in (args.config,args.proof.parent) for p in (path,*path.parents))
                      and not args.config.resolve().is_relative_to(work.resolve())
                      and not args.proof.resolve().is_relative_to(work.resolve()),
                      "hook policy and evidence must be outside the tool workspace")
            event=json.loads(raw)
            if isinstance(event,dict):
                bound,event=bind_first(config,args.proof,event)
                if bound is not None:
                    capture(bound,args.proof,event)
    except (ValueError,OSError,TypeError,KeyError,UnicodeError):
        pass  # observation is passive and must never change the host's tool result
    print("{}")

if __name__=="__main__":
    main()


def verify_stream(root,trace,work,installed,expected,session,input_file,result_file):
    """Accept one native agy stream bound to a fresh work directory and exact file reads."""
    c.require(isinstance(session,str) and SESSION.fullmatch(session),"invalid conversation")
    events=[json.loads(line) for line in c.within(root,trace).read_bytes().splitlines() if line.strip()]
    c.require(2<=len(events)<=512 and all(isinstance(row,dict) for row in events),"invalid event stream")
    first,last=events[0],events[-1]
    c.require(first.get("event")=="init" and first.get("conversation_id")==session
              and first.get("init",{}).get("cwd")==str(work) and last.get("event")=="result",
              "conversation or workspace mismatch")
    started={}
    seen=[]
    used=set()
    order=False
    allowed={str(installed):"skill",str(work/input_file):"input",str(work/result_file):"result"}
    for row in events[1:-1]:
        c.require(row.get("event")=="step_update","unexpected session boundary")
        step=row["step_update"]
        c.require(step.get("conversation_id")==session,"mixed sessions")
        if not step.get("tool_name"):
            continue
        info=step.get("tool_info",{})
        path=info.get("parameters",{}).get("Path")
        name=step["tool_name"]
        index=step["step_index"]
        c.require(type(index) is int and index>=0 and name==info.get("name")
                  and path in allowed and name==("write_file" if allowed[path]=="result" else "read_file")
                  and not any(x.get("error") or x.get("is_error") for x in (row,step,info)),
                  "unexpected trial operation")
        if step.get("state")=="ACTIVE":
            c.require(index not in started and all(i!=index for _,i in seen),"duplicate native step")
            # Only completed reads can inform a subsequent tool invocation.
            if allowed[path]=="input" and any(k=="skill" and i<index for k,i in seen):
                used.add(index)
            if allowed[path]=="result" and any(k=="input" and i in used and i<index for k,i in seen):
                order=True
            started[index]=(name,path)
        else:
            c.require(step.get("state")=="DONE" and started.pop(index,None)==(name,path),
                      "unpaired native tool step")
            if name=="read_file":
                out=info.get("output")
                c.require(isinstance(out,str) and out and not re.search(
                    r"(?i)error|denied|not found|failed|无法|失败",out),"unconfirmed native read")
            seen.append((allowed[path],index))
    result=last["result"]
    c.require(not started and result.get("conversation_id")==session and result.get("status")=="SUCCESS"
              and result.get("num_turns")==1 and not result.get("error"),"incomplete native run")
    exact=(c.answer_matches(result.get("response"),expected)
           and c.answer_matches(c.within(root,result_file).read_bytes(),expected))
    return {"host":"antigravity","passed":order and exact,
            "skill_read_observed":any(k=="skill" for k,_ in seen),
            "local_tool_observed":order,"structured_answer_matched":exact,"turn_completed":True}
