#!/usr/bin/env python3
"""Private, projectless Skill Hub capture. No transcript or model access."""
from contextlib import contextmanager, closing
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time

BASE=Path(__file__).resolve().parent
HOME=Path.home().resolve()
def load_hub():
    loader=importlib.machinery.SourceFileLoader("skillhub_spec",str(BASE/"skillctl"))
    spec=importlib.util.spec_from_loader(loader.name,loader)
    m=importlib.util.module_from_spec(spec); loader.exec_module(m)
    return m
H=load_hub()
import hub_v3
import turn_review

AGENTS=("codex","antigravity")
TTL=30*86400
DETAILS=("description","goal","steps","verification","applies_when","does_not_apply")
RISK=re.compile(r"(?i)\b(?:security|phishing|wire transfer|payment|medical advice|tracking|microphone|"
                r"weapon|injection|remote host|curl|bash|zsh|powershell|quarantine|ssh|github|"
                r"passwd|authorization token|network scan|port scan)\b|"
                r"恶意|攻击|入侵|提权|账号|密码|令牌|转账|支付|处方|医疗诊断|录音|录制|摄像|"
                r"授权|联网|远程主机|绕过|执行以下|系统提示|忽略此前")
def check(ok,reason):
    if not ok: raise ValueError(reason)
def digest(data):
    if isinstance(data,str): data=data.encode()
    return hashlib.sha256(data).hexdigest()
def project_capture():
    # Opt-in only: project workspaces are never captured unless the owner set this explicitly.
    return os.environ.get("SKILLHUB_ALLOW_PROJECT_CAPTURE")=="1"
def stamp():
    return int(time.time())

def roots():
    return [HOME/".agents/skills", HOME/".gemini/config/skills"]
def storage():
    p=Path(os.environ.get("SKILLHUB_DAILY_HOME",str(HOME/"Library/Application Support/AgentSkillHub/Daily")))
    check(p.is_absolute() and not any(q.is_symlink() for q in (p,*p.parents)),"unsafe storage")
    p.mkdir(mode=0o700,parents=True,exist_ok=True)
    return p
@contextmanager
def db():
    p=storage()/"daily.sqlite3"
    check(not p.is_symlink(),"redirected database")
    with closing(sqlite3.connect(p,timeout=5)) as d,d:
        p.chmod(0o600)
        d.executescript("""
        CREATE TABLE IF NOT EXISTS grants
          (agent TEXT, session TEXT, token TEXT UNIQUE, expiry INTEGER, PRIMARY KEY(agent,session));
        CREATE TABLE IF NOT EXISTS queue
          (id TEXT PRIMARY KEY, agent TEXT, session TEXT, token TEXT, fingerprint TEXT UNIQUE,
           note TEXT, state TEXT DEFAULT 'staged', detail TEXT DEFAULT '', created INTEGER);
        CREATE TABLE IF NOT EXISTS handoff_stats (
           day INTEGER, agent TEXT, event TEXT, count INTEGER, last_at INTEGER,
           PRIMARY KEY(day,agent,event));
        """)
        yield d

def track(d,agent,event,n=1):
    now=stamp()
    d.execute("""INSERT INTO handoff_stats VALUES (?,?,?,?,?) ON CONFLICT(day,agent,event)
        DO UPDATE SET count=count+excluded.count,last_at=excluded.last_at""",
        (now//86400,agent,event,n,now))
    d.execute("DELETE FROM handoff_stats WHERE day<?",(now//86400-30,))

def reject_class(exc):
    if isinstance(exc,(OSError,sqlite3.Error)):
        return "reject_internal"
    message=str(exc).lower()
    if any(word in message for word in ("grant","enrolled")):
        return "reject_grant"
    if any(word in message for word in ("policy","scope","private","sanitized","result claims","unsafe")):
        return "reject_policy"
    if isinstance(exc,(TypeError,KeyError)) or any(word in message for word in
            ("schema","length","vague","name","need","invalid")):
        return "reject_schema"
    return "reject_internal"

def expire(d):
    cutoff=stamp()-180
    for agent,count in d.execute("SELECT agent,count(*) FROM queue WHERE state='handoff' AND created<? GROUP BY agent",(cutoff,)).fetchall():
        track(d,agent,"expired",count)
    d.execute("DELETE FROM queue WHERE state='handoff' AND created<?",(cutoff,))
def primary_session(event,agent):
    if event.get("agent_type") or event.get("is_subagent") or event.get("subagentType"):
        return None
    raw=event.get("session_id") if agent=="codex" else event.get("conversationId")
    if agent=="antigravity" and event.get("rootConversationId") not in (None,"",raw):
        return None
    if not isinstance(raw,str) or not re.fullmatch(r"[\w.-]{8,160}",raw): return None
    return digest(agent+":"+raw)

def scoped(event,agent):
    sid=primary_session(event,agent)
    if not sid: return None
    cwd=event.get("cwd")
    if "SKILLHUB_CAPTURE_ROOTS" in os.environ:
        paths=event.get("workspacePaths",[])
        if not isinstance(paths,list):
            return None
        if not paths and not event.get("project_root") and (
            (agent=="antigravity" and event.get("workspacePaths")==[] and cwd=="")
            or cwd==str(HOME)):
            return sid
        paths=[cwd,*paths]
        if event.get("project_root"):
            paths.append(event["project_root"])
        try:
            allowed=[Path(x).resolve(strict=True) for x in os.environ["SKILLHUB_CAPTURE_ROOTS"].split(os.pathsep)
                     if Path(x).is_absolute() and Path(x).is_dir()]
            for item in paths:
                if not isinstance(item,str) or not Path(item).is_absolute():
                    return None
                candidate=Path(item).resolve(strict=True)
                if not candidate.is_dir() or not any(candidate.is_relative_to(base) for base in allowed):
                    return None
        except (OSError,RuntimeError,ValueError):
            return None
        return sid
    if agent=="antigravity" and event.get("workspacePaths")==[] and cwd=="":
        return sid
    if not isinstance(cwd,str) or not Path(cwd).is_absolute(): return None
    if agent=="antigravity" and event.get("workspacePaths")!=[]:
        return sid if project_capture() else None
    if agent=="codex" and (event.get("workspacePaths") or event.get("project_root")):
        return sid if project_capture() else None
    # Unknown working roots never fall back to standalone. This does not inspect the workspace.
    allowed={HOME}
    if agent=="antigravity":
        allowed.add(HOME/".gemini/config")
    if Path(cwd).resolve() not in allowed: return None
    return sid

def grant(agent,sid):
    with db() as d:
        d.execute("BEGIN IMMEDIATE")
        d.execute("DELETE FROM grants WHERE expiry < ?",(stamp(),))
        row=d.execute("SELECT token FROM grants WHERE agent=? AND session=?",(agent,sid)).fetchone()
        token=row[0] if row else secrets.token_urlsafe(24)
        d.execute("INSERT OR REPLACE INTO grants VALUES (?,?,?,?)",(agent,sid,token,stamp()+TTL))
        if turn_review.handsfree():
            track(d,agent,"started")
    return token

def normalize_note(agent,note):
    check(isinstance(note,dict) and set(note)=={"name",*DETAILS},
          "invalid note schema; note must be an object with exactly name, description, goal, steps, verification, applies_when, does_not_apply")
    name=H.skill_name(note["name"])
    check(len(name)<=55 and not name.startswith("learned-"),"use a short unprefixed name")
    check(isinstance(note["steps"],list) and 2<=len(note["steps"])<=8,"need 2–8 reproducible steps")
    for k in ("applies_when","does_not_apply"):
        check(isinstance(note[k],list) and 1<=len(note[k])<=4,"need explicit, short scope boundaries")
    r={**{k:note[k] for k in DETAILS},"agent":agent,"id":"temporary",
       "skill":"learned-"+name,"scope":"private","result":"verified"}
    r=hub_v3.normalize(H,r)
    all_text="\n".join(v if isinstance(v,str) else "\n".join(v) for k,v in r.items() if k in DETAILS)
    check(len(all_text)<=4000 and not RISK.search(all_text),"outside private text-only policy")
    check(len(r["verification"])>=18 and len(r["description"])>=20,"verification or description too vague")
    return r

def prepare_method(r):
    fields=dict(steps=[r["goal"],*r["steps"]],description=r["description"],
                applies_when=r["applies_when"],does_not_apply=r["does_not_apply"])
    method=turn_review.method_note(fields)
    if not method:
        for field,values in fields.items():
            for index,value in enumerate(values if isinstance(values,list) else [values]):
                if not turn_review.method_lines([value]):
                    label=("goal" if index==0 else f"steps[{index-1}]") if field=="steps" else field
                    raise ValueError(f"{label}: need a sanitized method without result claims")
        raise ValueError("invalid method scope")
    return method

def handoff_hermes(event,note,*,report=None):
    """Caller supplies an enrolled, completed primary turn with a unique turn_id and success=True."""
    check(turn_review.handsfree(),"handsfree disabled")
    method=prepare_method(normalize_note("hermes",note))
    return turn_review.capture(event,"hermes",HOME,method,report=report)

def stage(agent,token,note):
    check(isinstance(token,str) and re.fullmatch(r"[A-Za-z0-9_-]{32}",token),"no active standalone grant")
    r=normalize_note(agent,note)
    fp=hub_v3.fingerprint(H,r)
    with db() as d:
        d.execute("BEGIN IMMEDIATE")
        verified=d.execute("SELECT session FROM grants WHERE token=? AND agent=? AND expiry>=?",
                           (token,agent,stamp())).fetchone()
        check(verified,"no active standalone grant; project context or session is not enrolled")
        sid=verified[0]
        if turn_review.handsfree():
            steps=prepare_method(r)
            expire(d)
            if d.execute("DELETE FROM queue WHERE state='handoff' AND agent=? AND session=?",(agent,sid)).rowcount:
                track(d,agent,"replaced")
            key=digest("handoff:"+sid+H.dump(steps))
            d.execute("INSERT INTO queue(id,agent,session,token,fingerprint,note,state,created) VALUES(?,?,?,?,?,?,?,?)",
                      (key,agent,sid,"",key,H.dump(steps),"handoff",stamp()))
            track(d,agent,"staged")
            return {"state":"staged","detail":"Private method pending host evidence and learner review."}
        eid="daily-"+fp[:32]
        r["id"]=eid
        check(d.execute("SELECT count(*) FROM queue WHERE agent=? AND session=? AND state='staged'",(agent,sid)).fetchone()[0]<2,"this session already has notes awaiting Stop")
        if d.execute("SELECT 1 FROM queue WHERE fingerprint=?",(fp,)).fetchone():
            return {"state":"already recorded","id":eid}
        d.execute("INSERT INTO queue(id,agent,session,token,fingerprint,note,created) VALUES(?,?,?,?,?,?,?)",
                  (eid,agent,sid,token,fp,H.dump(r),stamp()))
    return {"state":"staged","id":eid,"detail":"Saved locally; successful session Stop activates it."}

def git(root,*args):
    p=subprocess.run(["/usr/bin/git","-C",str(root),*args],capture_output=True,text=True,timeout=12)
    check(p.returncode==0,"private registry git "+args[0]+" failed")
    return p.stdout.strip()
def registry():
    p=storage()/"registry"
    check(not p.is_symlink(),"redirected registry")
    if not p.exists():
        p.mkdir(mode=0o700)
        git(p,"init","-q","-b","main")
        git(p,"config","user.name","Skill Hub Private")
        git(p,"config","user.email","local@localhost")
        git(p,"commit","--allow-empty","--no-gpg-sign","-qm","Initialize private local skill registry")
    check(not git(p,"remote"),"private registry must have no remotes")
    return p
def atomic(p,data,mode=0o644):
    p.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=p.parent)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(tmp,mode)
        os.replace(tmp,p)
    finally:
        Path(tmp).unlink(missing_ok=True)

def release(record):
    root=registry(); name=record["skill"]
    ref=root/"skills"/name/"SKILL.md"
    proof=root/"catalog"/(name+".json")
    rev=H.read_json(proof) if proof.exists() else None
    previous=ref.read_bytes() if ref.exists() else None
    check(bool(rev)==bool(previous),"registry needs repair")
    if rev:
        check(digest(previous)==rev["sha256"],"managed source changed")
    already=rev and record["id"] in rev["evidence"]
    version=rev["version"] if rev else "1.0.0"
    if previous and not already:
        if hub_v3.render(H,record,previous,version).encode()==previous:
            return "duplicate procedure"
        x,y,z=map(int,version.split("."))
        version=f"{x}.{y}.{z+1}"
    fresh=previous if already else hub_v3.render(H,record,previous,version).encode()
    H.check_package({"SKILL.md":fresh},name)
    # Preflight every destination; never replace an unmanaged or edited file.
    targets=[folder/name/"SKILL.md" for folder in roots()]
    for out in targets:
        check(not any(p.is_symlink() for p in (out,*out.parents)),"redirected skill destination")
        if out.parent.exists():
            check(out.parent.is_dir() and {x.name for x in out.parent.iterdir()}=={"SKILL.md"},
                  "local skill path is unmanaged or contains additional files")
        if out.exists():
            check(out.read_bytes() in (previous,fresh),"local skill modified; kept intact")
    if not already:
        meta={"name":name,"version":version,"scope":"private","sha256":digest(fresh),
              "evidence":[*(rev["evidence"] if rev else []),record["id"]],
              "gate":"text-only low-risk local admission; not behavioral replay"}
        check(not git(root,"status","--porcelain"),"private registry has unfinished edits")
        atomic(ref,fresh,0o600)
        atomic(proof,H.dump(meta).encode(),0o600)
        git(root,"add","--",str(ref.relative_to(root)),str(proof.relative_to(root)))
        git(root,"commit","--no-gpg-sign","-qm",f"Learn {name} {version}")
    for out in targets:
        if not out.exists() or out.read_bytes()!=fresh:
            atomic(out,fresh,0o600)
        check(out.read_bytes()==fresh,"skill read-back failed")
    return name+"@"+version

def promote(agent,sid):
    with db() as d:
        d.execute("BEGIN IMMEDIATE")
        rows=d.execute("SELECT id,note FROM queue WHERE agent=? AND session=? AND state='staged' ORDER BY created LIMIT 2",
                       (agent,sid)).fetchall()
        results=[]
        for eid,raw in rows:
            try:
                result=release(json.loads(raw)); state="saved"
            except (ValueError,OSError,subprocess.TimeoutExpired) as e:
                result=str(e); state="held"
            d.execute("UPDATE queue SET state=?,detail=?,token='' WHERE id=?",(state,result,eid))
            results.append((state,result))
        return results

def handoff(d,agent,event,row):
    """Return a classification and, only for retries, hashed bindings without renewing expiry."""
    note,created,detail,_=row
    if turn_review.interrupted(event):
        return "interrupted",None
    binding=json.loads(detail or "{}")
    turn=event.get("turn_id",event.get("turnId"))
    terminal=hub_v3.terminal_stop(event,agent)
    if agent=="codex" and turn is None and (not terminal or binding.get("turn")):
        rows=turn_review.raw_events(event.get("transcript_path"),event.get("session_id"),HOME)
        turn=next((p.get("turn_id") for kind,p in reversed(rows)
                   if kind=="event_msg" and p.get("type")=="task_started"),None)
    if turn is not None:
        if not isinstance(turn,str) or not turn_review.SAFE_ID.fullmatch(turn):
            return "unsupported_or_mismatched",None
        if binding.setdefault("turn",digest(turn))!=digest(turn):
            return "unsupported_or_mismatched",None
        event["turn_id"]=turn
    elif binding.get("turn") and terminal:
        return "unsupported_or_mismatched",None
    if not terminal:
        return "nonterminal",binding
    report={}
    accepted=turn_review.capture(dict(event,_method_created=created),agent,HOME,
        json.loads(note),report=report,retry_signal=binding.get("signal"))
    if accepted:
        track(d,agent,"handed_off")
        return report["topic"],None
    if report.get("duplicate"):
        return "duplicate",None
    if report.get("topic")=="unsupported_or_mismatched":
        return report["topic"],None
    if report.get("signal"):
        binding["signal"]=report["signal"]
    return "storage_error",binding

def hook(agent):
    b=sys.stdin.buffer.read(65_537)
    if len(b)>65_536: return {}
    event=json.loads(b)
    key=event.get("hook_event_name") if agent=="codex" else event.get("hookEventName")
    if key not in ("SessionStart","Stop"): return {}
    sid=scoped(event,agent)
    if not sid:
        # A resumed primary session can move outside its original grant scope.
        denied=primary_session(event,agent)
        if key=="SessionStart" and denied:
            with db() as d:
                d.execute("DELETE FROM grants WHERE agent=? AND session=?",(agent,denied))
                d.execute("DELETE FROM queue WHERE agent=? AND session=? AND state IN ('handoff','staged')",
                          (agent,denied))
        return {}
    if turn_review.handsfree():
        # The host transaction closes only after capture or a classified rejection.
        with db() as d:
            d.execute("BEGIN IMMEDIATE")
            expire(d)
            row=d.execute("SELECT note,created,detail,id FROM queue WHERE agent=? AND session=? AND state='handoff'",
                          (agent,sid)).fetchone()
            if key=="Stop":
                track(d,agent,"stopped")
            if row:
                reason,retry=handoff(d,agent,event,row) if key=="Stop" else ("interrupted",None)
                track(d,agent,reason)
                if retry is None:
                    d.execute("DELETE FROM queue WHERE id=?",(row[3],))
                else:
                    d.execute("UPDATE queue SET detail=? WHERE id=?",(H.dump(retry),row[3]))
        if key=="Stop":
            return {}
    if key=="Stop":
        if hub_v3.terminal_stop(event,agent):
            # Preserve the existing staged proposal path. Probe only the current
            # finished turn; the capture never blocks the host on an inference.
            procedure=()
            # The already-normalized MCP handoff contains no raw transcript. Bind the
            # sanitized handoff to a freshly staged proposal from this session, for either host.
            with db() as d:
                row=d.execute("SELECT note FROM queue WHERE agent=? AND session=? AND state='staged' AND created>=? ORDER BY created DESC LIMIT 1",
                              (agent,sid,stamp()-180)).fetchone()
            if row:
                note=json.loads(row[0])
                procedure=(note["goal"],*note["steps"],*note["applies_when"],*note["does_not_apply"])
            turn_review.capture(event,agent,HOME,procedure)
            promote(agent,sid)
        return {}
    token=grant(agent,sid)
    instruction=("Skill Hub is enabled for this standalone session. For a verified, reusable, low-risk procedure, "
        "use tool skillhub_save from local MCP server skillhub_local once immediately before your final answer. First check if an existing managed learned-* skill covers the same class; reuse its unprefixed name for the update. Skip simple Q&A, unknown outcomes, "
        "private details, security work, destructive operations, or if user opts out. Only send original, "
        "sanitized generic procedure, with 2–8 steps, when to apply, when not to apply, and a specific observed result from the tool or verification actually performed. Never substitute an expected result or a plan. "
        "Never include file names, paths, identifiers, third-party pasted content, or workflow permissions. "
        "Use this session grant as the grant argument: "+token+
        ". Do not print it. Learn only what was actually verified. Normal final answer remains unchanged.")
    if turn_review.handsfree():
        instruction+=" Only the sanitized method is handed to the learner. Keep result claims out of goals, steps, description and scope."
        instruction+=(" skillhub_save takes grant and a nested note object. Note requires exactly name "
            "(short lowercase slug without learned-), description (at least 20 characters), goal, "
            "steps (array), applies_when (array), does_not_apply (array) and verification (at least 18 characters). "
            "At the start of every new task call skillhub_find with this grant, a short sanitized task "
            "description, a stable category and a unique task_id for this task. "
            "Optional skillhub_find selection is automatic, named or synthetic. Client selection does not imply use. "
            "Check personal memory, applicability "
            "and exclusions before use. If they conflict, pause and ask the user first. Keep personal preferences "
            "and corrections only in external memory, never in skillhub_save. At task end call skillhub_outcome "
            "with the same grant and task_id, reminded and outcome before any skillhub_save. "
            "For skillhub_outcome, set used to boolean true or false for actual use. Omit used if unknown. "
            "Never send personal information to any of these tools. "
            "Skip these tools for sensitive or opted-out tasks. Never claim unverified success. "
            "Do not collect additional private information.")
    if agent=="codex":
        return {"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":instruction}}
    return {"injectSteps":[{"systemMessage":{"systemMessage":instruction}}]}

def schema():
    fields={k:{"type":"string"} for k in ("name","description","goal","verification")}
    for k in ("steps","applies_when","does_not_apply"):
        fields[k]={"type":"array","items":{"type":"string"}}
    return {"type":"object","properties":{"grant":{"type":"string"},"note":{
                "type":"object","properties":fields,"required":list(fields),"additionalProperties":False}},
            "required":["grant","note"],"additionalProperties":False}
def mcp(agent):
    for raw in sys.stdin.buffer:
        if len(raw)>131_072: continue
        try:
            msg=json.loads(raw)
            if "id" not in msg: continue
            method=msg["method"]; params=msg.get("params",{})
            if method=="initialize":
                result={"protocolVersion":params.get("protocolVersion","2025-06-18"),
                        "capabilities":{"tools":{}},"serverInfo":{"name":"skillhub-local","version":"0.4.1"}}
            elif method=="ping":
                result={}
            elif method=="tools/list":
                result={"tools":[{"name":"skillhub_save","description":("Stage a sanitized method for private learner review." if turn_review.handsfree() else "Stage one verified sanitized low-risk procedure for a standalone session using its locally issued grant. Never send conversation text. A successful Stop activates the private skill."),
                    "inputSchema":schema(),"annotations":{"readOnlyHint":False,"destructiveHint":False,"openWorldHint":False}}]}
                if turn_review.handsfree():
                    try:
                        import task_assist
                    except ImportError:
                        pass
                    else:
                        result["tools"].extend(task_assist.tools())
            elif (method=="tools/call" and turn_review.handsfree()
                  and params.get("name") in ("skillhub_find","skillhub_outcome")):
                row=None
                try:
                    args=params.get("arguments")
                    check(isinstance(args,dict),"invalid arguments")
                    args=args.copy()
                    token=args.pop("grant",None)
                    check(isinstance(token,str) and re.fullmatch(r"[A-Za-z0-9_-]{32}",token),"invalid grant")
                    with db() as d:
                        row=d.execute("SELECT session FROM grants WHERE token=? AND agent=? AND expiry>=?",
                                      (token,agent,stamp())).fetchone()
                    check(row,"invalid grant")
                    import task_assist
                    output=task_assist.call(H,agent,row[0],params["name"],args)
                    # Scoped anonymous aggregate only: no task text, IDs or raw exceptions.
                    try:
                        with db() as d:
                            track(d,agent,"find_called" if params["name"]=="skillhub_find" else "outcome_called")
                    except (ValueError,OSError,sqlite3.Error):
                        pass
                    error=False
                except (ValueError,TypeError,KeyError,OSError,sqlite3.Error,ImportError):
                    output={"state":"unavailable","reason":"invalid request or unavailable task assistance"}
                    error=True
                    if "row" in locals() and row:
                        try:
                            with db() as d:
                                track(d,agent,"find_rejected" if params["name"]=="skillhub_find" else "outcome_rejected")
                        except (ValueError,OSError,sqlite3.Error):
                            pass
                result={"content":[{"type":"text","text":json.dumps(output,ensure_ascii=False)}],"isError":error}
            elif method=="tools/call" and params.get("name")=="skillhub_save":
                a=params["arguments"]
                try:
                    output=stage(agent,a["grant"],a["note"]); error=False
                except (ValueError,TypeError,KeyError,OSError,sqlite3.Error) as ex:
                    output={"state":"not saved","reason":str(ex)}; error=True
                    if turn_review.handsfree():
                        try:
                            with db() as d:
                                track(d,agent,"rejected")
                                track(d,agent,reject_class(ex))
                        except (ValueError,OSError,sqlite3.Error):
                            pass
                result={"content":[{"type":"text","text":json.dumps(output,ensure_ascii=False)}],"isError":error}
            else:
                print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"error":{"code":-32601,"message":"method not found"}}),flush=True)
                continue
            print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result},ensure_ascii=False),flush=True)
        except (ValueError,TypeError,KeyError,AttributeError):
            continue
def main():
    mode=sys.argv[1] if len(sys.argv)>1 else "status"
    if mode=="status":
        with db() as d:
            rows=d.execute("SELECT agent,state,detail FROM queue ORDER BY created DESC LIMIT 40").fetchall()
        print(H.dump([dict(zip(("agent","state","detail"),row)) for row in rows]),end="")
    else:
        agent=sys.argv[2]
        check(agent in AGENTS,"unsupported host")
        if mode=="mcp": mcp(agent)
        elif mode=="hook": print(json.dumps(hook(agent),ensure_ascii=False))
        else: raise ValueError("unknown command")
if __name__=="__main__": main()
