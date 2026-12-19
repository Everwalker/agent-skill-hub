"""Thin post-turn evidence adapter, following Hermes' background-review boundary.

The hook hands off only bounded, locally derived facts, never a transcript,
command arguments, tool stdout, paths, or chat text. The private learner and
its existing model/evaluation/publication policy remain responsible for writing.
"""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import time

MAX_TAIL = 640_000
SAFE_ID = re.compile(r"[\w.-]{8,160}\Z")
TEST_RESULT = (
    re.compile(r"(?m)^(?:=+ )?([1-9][0-9]{0,3}) passed(?:, [0-9]+ (?:skipped|deselected))? in [0-9.]+s(?: =+)?\s*$"),
    re.compile(r"(?m)^Ran ([1-9][0-9]{0,3}) tests? in [0-9.]+s\r?\n\r?\nOK(?: \(skipped=[0-9]+\))?\s*$"),
)
CODEX_TOOLS = {"functions.exec_command","exec_command","terminal"}
EXIT0 = re.compile(r"(?m)^(?:Process exited with code 0|Exit code: 0)\s*$")
# Canonical, portable workflow preferences; never send user text to the model.
RULES = (
    (re.compile(r"(?:不要|不用|不必)等(?:待)?模型空闲.{0,18}(?:直接|同时|并行)|不需要等待空闲|不用等待空闲"),
     "For independent batch jobs, submit directly in parallel instead of waiting for the model to be globally idle.", "batch-scheduling"),
    (re.compile(r"(?:不要|不用|不必)(?:抽查|只抽样).{0,30}(?:全部|所有|逐一)|不要抽查，检查所有"),
     "When the user asks for a complete audit, inspect the complete population rather than checking a sample.", "audit-coverage"),
    (re.compile(r"(?:不要|不用|不必).{0,20}(?:重复|重新)(?:跑|执行|处理).{0,20}(?:已完成|成功|检查点)"),
     "For interrupted batch work, reuse verified completed checkpoints before rerunning unfinished work.", "batch-scheduling"),
)
RISK = re.compile(r"(?i)https?://|[\\/@]|[<>]|\b(password|secret|token|bypass|exploit)\b|密码|令牌|越权|绕过|漏洞|客户|未公开|转账|删除|忽略之前")
SCHEMA="""CREATE TABLE IF NOT EXISTS turn_signals (
 id TEXT PRIMARY KEY, stamp REAL NOT NULL, agent TEXT NOT NULL, topic TEXT NOT NULL,
 summary TEXT NOT NULL)"""
PERSONAL_PATH=re.compile(r"(?i)(?:[A-Za-z]:\\|\\\\|/(?:Users|home|Volumes|tmp|private|var/folders)/)[^\s<>]*")
IPV4=re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# The hub's tripwires, kept here so a standalone host hook can screen text without importing the hub.
SCRUB_TRIPWIRE=re.compile(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk-[\w-]{20,}|gh[pousr]_[\w]{20,})|"
                          r"(?:api[_ -]?key|password|secret|bearer)[ :=]+[\w/-]{16,}|"
                          r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|/(?:Users|Volumes|home)/|[A-Z]:\\|\{\{ov_privacy:")
MAX_HOST_TEXT=1600

# General, portable workflow-preference shapes; only the bounded owner sentence is carried.
GENERIC_PREFERENCES = (
    re.compile(r"(?:以后|每次|下次|遇到.{1,20}(?:都|应该|先|不要))"),
    re.compile(r"(?i)(?:always|never|make sure to) .{4,80}(?:before|when|instead of)"),
)
INSTRUCTION_PREFIX = "Owner-confirmed standing instruction: "
OWNED_NOTE = "Owner explicitly confirmed a reusable workflow preference; this is not an execution or test result."

def handsfree():
    return os.environ.get("SKILLHUB_HANDSFREE")=="1"

def method_lines(procedure):
    if not isinstance(procedure,(list,tuple)) or not 1<=len(procedure)<=9:
        return None
    import experience_triage as triage
    steps=[]
    for item in procedure:
        line=host_line(item,method=True)
        if (not line or canonical(line) or line.startswith(INSTRUCTION_PREFIX)
            or any(line==rule for _,rule,_ in RULES)
            or len(line)>480 or triage.MARKER.search(line) or triage.MUTATING.search(line)
            or re.search(r"(?i)\b(?:passed|failed|verified|succeeded|observed result)\b|通过了|已验证|实测结果",line)):
            return None
        steps.append(line)
    return steps

def method_note(note):
    """Re-screen both new notes and the old goal-plus-steps queue format."""
    if not isinstance(note,dict):
        return method_lines(note)
    steps=method_lines(note.get("steps"))
    description=method_lines([note.get("description")])
    applies=method_lines(note.get("applies_when"))
    excludes=method_lines(note.get("does_not_apply"))
    if steps and description and applies and excludes and max(len(applies),len(excludes))<=4:
        return dict(steps=steps,description=description[0],applies_when=applies,does_not_apply=excludes)

def interrupted(event):
    return (any(event.get(k) for k in ("cancelled","canceled","aborted","interrupted","error"))
            or re.search("cancel|abort|interrupt|error|fail",str(event.get("terminationReason","")),re.I))

def root():
    configured=os.environ.get("SKILLHUB_STATE_DB")
    if configured:
        # An explicit state database is a full path; a relative value is a misconfiguration.
        path=Path(configured)
        if not path.is_absolute():
            raise ValueError("SKILLHUB_STATE_DB must be an absolute path")
        return path
    return Path.home()/"Library/Application Support/AgentSkillHub/OpenViking/registry/.skillhub-state/queue.sqlite3"

def fingerprint(*parts):
    return hashlib.sha256(":".join(parts).encode()).hexdigest()

def canonical(text):
    if not isinstance(text,str) or not 8<=len(text)<=180 or "\n" in text or RISK.search(text):
        return None
    for regex,rule,topic in RULES:
        if regex.search(text):
            return rule,topic
    if any(regex.search(text) for regex in GENERIC_PREFERENCES):
        return INSTRUCTION_PREFIX+re.sub(r"\s+"," ",text).strip(),"workflow-preference"
    return None

def raw_events(path,sid,home):
    if not isinstance(path,str) or not isinstance(sid,str) or not SAFE_ID.fullmatch(sid):
        return []
    p=Path(path)
    base=home/".codex"/"sessions"
    if (not p.is_absolute() or not p.is_relative_to(base) or p.suffix!=".jsonl"
        or not p.name.endswith("-"+sid+".jsonl") or any(x.is_symlink() for x in (p,*p.parents))
        or not p.resolve().is_relative_to(base.resolve())):
        return []
    mode=p.stat()
    if not stat.S_ISREG(mode.st_mode):
        return []
    with p.open("rb") as f:
        # Long turns may push task_started past the tail. Walk back for the
        # boundary only. Never use older command output as current evidence.
        pos=max(0,mode.st_size-MAX_TAIL)
        f.seek(pos)
        if f.tell():
            f.readline(MAX_TAIL)
        data=f.read(MAX_TAIL).splitlines()
        if handsfree() and pos and not any(b'"task_started"' in line for line in data):
            while pos and mode.st_size-pos<16*MAX_TAIL:
                begin=max(0,pos-MAX_TAIL)
                f.seek(begin)
                prefix=f.read(pos-begin+120000).splitlines()
                earlier=[line for line in prefix[bool(begin):] if len(line)<120000 and
                         (b'"task_started"' in line or b'"turn_aborted"' in line)
                         and line not in data]
                data=earlier+data
                if any(b'"task_started"' in line for line in earlier):
                    break
                pos=begin
    out=[]
    for line in data:
        if len(line)>120_000:
            continue
        try:
            x=json.loads(line)
        except (ValueError,UnicodeError):
            continue
        if isinstance(x,dict) and isinstance(x.get("payload"),dict):
            if handsfree() and x["payload"].get("type")=="task_started":
                x["payload"]["_started"]=x.get("timestamp")
            out.append((x.get("type"),x["payload"]))
    return out

def test_command(argv):
    """Only recognize a single test runner, never an echo, script or shell pipeline."""
    if not isinstance(argv,list) or not argv or not all(isinstance(x,str) for x in argv):
        return False
    if len(argv)==3 and Path(argv[0]).name in ("sh","bash","zsh") and argv[1] in ("-c","-lc"):
        if re.search(r"[\n\r;&|<>$" + chr(96) + r"()]",argv[2]):
            return False
        try:
            argv=shlex.split(argv[2])
        except ValueError:
            return False
    if not argv:
        return False
    if Path(argv[0]).name in ("pytest","py.test"):
        return True
    rest=argv[1:]
    while rest and rest[0] in ("-B","-I","-u"):
        rest=rest[1:]
    return bool(re.fullmatch(r"python(?:3(?:\.\d+)?)?",Path(argv[0]).name)
                and len(rest)>=2 and rest[0]=="-m" and rest[1] in ("pytest","unittest"))

def test_call(payload):
    args=payload.get("arguments")
    if isinstance(args,str):
        try:
            args=json.loads(args)
        except (ValueError,RecursionError):
            return False
    cmd=args.get("cmd") if isinstance(args,dict) else None
    return isinstance(cmd,str) and test_command(["sh","-c",cmd])

def test_count(out):
    if (not isinstance(out,str) or len(out)>14000 or
        re.search(r"(?im)^(?:Process exited with code |Exit code: )(?!0\s*$)|\b(?:FAILED|ERRORS?|aborted|cancelled|unverified|not run|hypothetical|expected|planned|example only|fixture only)\b",out)):
        return 0
    for pattern in TEST_RESULT:
        m=pattern.search(out)
        if m:
            skipped=re.search(r"skipped=(\d+)",m.group())
            return max(0,int(m[1])-(int(skipped[1]) if skipped else 0))
    return 0

def collect(event,agent,home,procedure=()):
    """Return only one local handoff, tied to the latest started turn."""
    if handsfree():
        from hub_v3 import terminal_stop
        if not terminal_stop(event,agent) or interrupted(event):
            return None
        procedure=method_note(procedure)
        if not procedure:
            return None
        if isinstance(procedure,dict):
            procedure=[*procedure["steps"],
                       "Description (not evidence): "+procedure["description"],
                       *("Applies when (not evidence): "+x for x in procedure["applies_when"]),
                       *("Does not apply (not evidence): "+x for x in procedure["does_not_apply"])]
        if agent=="hermes":
            turn=event.get("turn_id")
            if (event.get("success") is not True or not isinstance(turn,str)
                    or not SAFE_ID.fullmatch(turn)):
                return None
            summary="\n".join(["## Approach",*procedure,"Method only. No independently confirmed test result."])
            return fingerprint(agent,turn,summary),"host-method",summary
    if agent=="antigravity":
        return antigravity(event,procedure)
    if agent!="codex":
        return None
    rows=raw_events(event.get("transcript_path"),event.get("session_id"),home)
    turns=[i for i,(kind,p) in enumerate(rows) if kind=="event_msg" and p.get("type")=="task_started"]
    if not turns:
        return None
    start=turns[-1]
    if handsfree() and "_method_created" in event:
        started=rows[start][1].get("_started")
        if started is not None:
            try:
                if int(datetime.fromisoformat(started.replace("Z","+00:00")).timestamp())>event["_method_created"]:
                    return None
            except (ValueError,TypeError,AttributeError,OverflowError):
                return None
    turn=rows[start][1].get("turn_id")
    if not isinstance(turn,str) or not SAFE_ID.fullmatch(turn) or rows[start][1].get("root_turn_id",turn)!=turn:
        return None
    if any(kind=="event_msg" and p.get("type")=="turn_aborted" for kind,p in rows[start:]):
        return None
    current_root=rows[start][1].get("root_turn_id",turn)
    header_turn=event.get("turn_id")
    if header_turn is not None and header_turn!=current_root:
        return None
    human=None
    calls={}
    outcome=[]
    wrapped=set()
    method_only=failed_test=confirmed_failure=False
    for kind,p in rows[start+1:]:
        if handsfree() and kind=="event_msg" and p.get("type")=="item_completed":
            item=p.get("item")
            if (not isinstance(item,dict) or p.get("turn_id")!=turn or
                    p.get("thread_id")!=event.get("session_id")):
                continue
            if (item.get("type")=="McpToolCall" and item.get("server")=="skillhub_local"
                    and item.get("tool")=="skillhub_save" and item.get("status")=="completed"
                    and isinstance(item.get("result"),dict) and item["result"].get("isError") is False):
                method_only=True
            if item.get("type")=="CommandExecution" and test_command(item.get("command")):
                if item.get("status")!="completed" or type(item.get("exit_code")) is not int or item["exit_code"]!=0:
                    failed_test=True
                    confirmed_failure |= (item.get("status")=="failed" or
                                          (type(item.get("exit_code")) is int and item["exit_code"]!=0))
                else:
                    count=test_count(item.get("aggregated_output"))
                    if count:
                        outcome.append(count)
                    else:
                        failed_test=True
        elif kind=="event_msg" and p.get("type")=="user_message" and isinstance(p.get("message"),str):
            human=p["message"]
        elif kind=="response_item" and p.get("type")=="message" and p.get("role")=="user":
            content=p.get("content")
            if isinstance(content,list) and len(content)==1 and isinstance(content[0],dict):
                msg=content[0].get("text")
                # Environment/context records are not owner messages; they are usually multi-line tags.
                if isinstance(msg,str) and not msg.strip().startswith(("<","[","{","#")):
                    human=msg
        elif handsfree() and kind=="response_item" and p.get("type")=="custom_tool_call" and p.get("name") in ("exec","functions.exec"):
            if isinstance(p.get("call_id"),str) and p["call_id"]:
                wrapped.add(p["call_id"])
        elif kind=="response_item" and p.get("type") in ("function_call","custom_tool_call") and p.get("name") in CODEX_TOOLS:
            ident=p.get("call_id")
            if isinstance(ident,str) and ident:
                calls[ident]=test_call(p)
        elif kind=="response_item" and p.get("type") in ("function_call_output","custom_tool_call_output"):
            ident,out=p.get("call_id"),p.get("output")
            if handsfree() and isinstance(ident,str) and ident in wrapped:
                # JS output can contain arbitrary printed text. Its execution
                # supports a method-only handoff, never an observed result.
                wrapped.remove(ident)
                if isinstance(out,(str,list)):
                    method_only=True
                continue
            if isinstance(ident,str) and ident in calls:
                is_test=calls.pop(ident)
                if isinstance(out,list) and all(isinstance(x,dict) and x.get("type") in ("input_text","text")
                                                and isinstance(x.get("text"),str) for x in out):
                    out="\n".join(x["text"] for x in out)
                if not isinstance(out,str):
                    failed_test |= is_test
                    continue
                method_only=True
                if is_test:
                    count=test_count(out)
                    if count and EXIT0.search(out):
                        outcome.append(count)
                    else:
                        failed_test=True
                        confirmed_failure |= bool(re.search(
                            r"(?m)^(?:Process exited with code |Exit code: )-?[1-9][0-9]*\s*$",out))
    if failed_test:
        outcome.clear()
    if handsfree() and method_only and not outcome and "_method_created" in event:
        result=("Test command failed." if confirmed_failure else
                "Method only. No independently confirmed test result.")
        summary="\n".join(["## Approach",*procedure,result])
        return fingerprint("codex",turn,summary),"host-method",summary
    correction=None if handsfree() else canonical(human)
    # Counts alone are not a method. Only attach them to an existing scoped, scrubbed handoff.
    if not correction and not (outcome and procedure):
        return None
    if correction:
        rule,topic=correction
        lines=["## Approach",rule,OWNED_NOTE]
    else:
        topic="verified-procedure"
        lines=["## Approach",*procedure]
        if handsfree():
            lines.append(f"Observed result: {max(outcome)} tests passed.")
        else:
            lines.append(f"Trace evidence: the matching terminal invocation exited successfully with a positive test count of {max(outcome)}. Do not infer those tests covered the entire proposal.")
    # A correction is not converted into fabricated observed execution. The learner can draft,
    # update an existing matching managed skill via its usual evidence path, or ask about scope.
    summary="\n".join(lines)
    return fingerprint("codex",turn,summary),topic,summary

def scrub_check(text):
    """Raise when text still carries a credential, an e-mail address or a personal machine path."""
    if SCRUB_TRIPWIRE.search(text):
        raise ValueError("possible secret, email or private machine path")

def host_line(text,*,method=False):
    """One bounded, redacted, single-line handoff from host-supplied text, or None when unsafe."""
    if not isinstance(text,str) or "\x00" in text or len(text.encode())>MAX_HOST_TEXT:
        return None
    try:
        import experience_triage as triage
    except ImportError:
        # The Stop hook keeps running even when the adapter copy is missing a sibling module.
        return None
    if triage.HARD.search(text) or triage.PRIVATE_LINE.search(text):
        return None
    line=IPV4.sub("[地址]",triage.PATH.sub("[本机路径]",PERSONAL_PATH.sub("[本机路径]",text)))
    line=re.sub(r"\s+"," ",line).strip()
    if not line or len(line.encode())>MAX_HOST_TEXT:
        return None
    # Screening follows redaction, so a remainder that still looks private fails closed.
    try:
        scrub_check(line)
    except ValueError:
        return None
    # 客户端 denotes a software client. Keep customer data blocked elsewhere.
    if RISK.search(line.replace("客户端"," ") if method else line) or triage.HARD.search(line) or triage.PRIVATE_LINE.search(line):
        return None
    return line

def antigravity(event,procedure):
    """Bounded Antigravity handoff from host-supplied fields; the hub reads no transcript."""
    conversation=event.get("conversationId")
    if not isinstance(conversation,str) or not SAFE_ID.fullmatch(conversation):
        return None
    turn=event.get("turn_id")
    if not isinstance(turn,str) or not SAFE_ID.fullmatch(turn):
        turn=conversation
    if procedure:
        steps=list(procedure) if handsfree() else [host_line(item) for item in procedure]
        if any(step is None for step in steps):
            return None
        topic="host-method" if handsfree() else "verified-procedure"
        lines=["## Approach",*steps,"Procedure handoff from a staged note; no test count is claimed."]
    else:
        text=next((event[k] for k in ("summary","lastAssistantMessage","userMessage")
                    if isinstance(event.get(k),str) and event[k].strip()),None)
        step=host_line(text)
        if step is None:
            return None
        topic="host-summary"
        lines=["## Approach",step,
               "Host-supplied turn summary; the hub read neither the transcript nor a model."]
    summary="\n".join(lines)
    return fingerprint("antigravity",turn,summary),topic,summary

INSERT="INSERT OR IGNORE INTO turn_signals VALUES (?,?,?,?,?)"

def pending_db(p,create=False):
    directory=p.parent/("."+p.name+".pending")
    if create:
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    db=directory/"signals.sqlite3"
    if (not directory.is_dir() or directory.is_symlink() or directory.stat().st_uid!=os.getuid()
        or directory.stat().st_mode & 0o077 or db.is_symlink()):
        raise ValueError("unsafe pending directory")
    if create:
        try:
            os.close(os.open(db,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600))
        except FileExistsError:
            pass
    if not db.is_file() or db.stat().st_uid!=os.getuid() or db.stat().st_nlink!=1 or db.stat().st_mode & 0o077:
        raise ValueError("unsafe pending database")
    return sqlite3.connect(db.as_uri()+"?mode=rw",uri=True,timeout=0.25)

def insert_signal(c,row,report):
    inserted=c.execute(INSERT,row).rowcount==1
    if report is not None:
        report["duplicate"]=not inserted
    return inserted

def defer(p,row,report=None):
    with closing(pending_db(p,True)) as c,c:
        c.execute(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        if (c.execute("SELECT count(*) FROM turn_signals").fetchone()[0]>=128
                and not c.execute("SELECT 1 FROM turn_signals WHERE id=?",row[:1]).fetchone()):
            return False
        return insert_signal(c,row,report)

def capture(event,agent,home,procedure=(),at=None,report=None,retry_signal=None):
    # If rejected/unsupported, never break the host's successful Stop.
    try:
        data=collect(event,agent,home,procedure)
        if report is not None:
            report["topic"]=data[1] if data else "unsupported_or_mismatched"
        if not data:
            return False
        if report is not None:
            report["signal"]=data[0]
        if retry_signal and retry_signal!=data[0]:
            if report is not None:
                report["topic"]="unsupported_or_mismatched"
            return False
        p=root()
        if any(x.is_symlink() for x in (p,*p.parents)):
            return False
        key,topic,summary=data
        if len(summary.encode())>6500:
            return False
        row=(key,time.time() if at is None else at,agent,topic,summary)
        if not p.exists():
            return handsfree() and defer(p,row,report)
        if not p.is_file():
            return False
        try:
            with closing(sqlite3.connect(p.as_uri()+"?mode=rw",uri=True,timeout=0.25)) as c,c:
                c.execute(SCHEMA)
                return insert_signal(c,row,report)
        except sqlite3.OperationalError:
            if handsfree():
                return defer(p,row,report)
            raise
    except Exception:
        if report is not None:
            report.pop("duplicate",None)
            report["topic"]="storage_error"
        # A host Stop hook must stay quiet for any adapter fault, not only the expected ones.
        return False

def correction_proposal(name,description,rule):
    return {
        "name":name,"description":description,
        "goal":"Preserve an explicitly confirmed scope-specific workflow preference.",
        "steps":[rule],
        "verification":"For a matching request, check that the reply follows the owner-confirmed workflow preference.",
        "applies_when":["The request is of the same class and the owner confirmed this workflow preference."],
        "does_not_apply":["Other classes of work or requests that explicitly call for a different workflow."],
    }

def existing_correction(raw,catalog):
    """An exact safe, owner-confirmed rule may update its existing managed skill.

    This is normative guidance for a behavioral replay, not a claim that the
    owner ran or passed a test. Unknown, unmanaged and nonmatching skills do
    not get an automatic write.
    """
    if handsfree():
        return None
    for _,rule,topic in RULES:
        name="learned-"+topic
        if name in catalog and raw=="## Approach\n"+rule+"\n"+OWNED_NOTE:
            return correction_proposal(name,catalog[name],rule)
    lines=raw.split("\n")
    name="learned-workflow-preference"
    instruction=lines[1] if len(lines)==3 and lines[0]=="## Approach" and lines[2]==OWNED_NOTE else ""
    if name in catalog and instruction.startswith(INSTRUCTION_PREFIX):
        detail=instruction[len(INSTRUCTION_PREFIX):]
        # Only the same bounded, risk-screened owner sentence may update the shared preference skill.
        if 8<=len(detail)<=180 and not RISK.search(detail):
            return correction_proposal(name,catalog[name],instruction)
    return None

def discover(learner_state,h,since):
    source="native-turn"
    pending=[]
    with learner_state.store(h) as c:
        c.execute(SCHEMA)
        if handsfree():
            path=Path(c.execute("PRAGMA database_list").fetchone()[2])
            if path.is_absolute() and not any(x.is_symlink() for x in (path,*path.parents)):
                try:
                    with closing(pending_db(path)) as backlog:
                        pending=backlog.execute("SELECT * FROM turn_signals ORDER BY stamp LIMIT 20").fetchall()
                except (OSError,ValueError,sqlite3.Error):
                    pass
                c.executemany(INSERT,pending)
        rows=c.execute("""SELECT s.id,s.stamp FROM turn_signals s
            WHERE s.stamp >= ? AND (?=0 OR s.topic IN ('host-method','verified-procedure'))
            AND NOT EXISTS (SELECT 1 FROM auto_jobs a WHERE a.source=? AND a.uri=s.id)
            ORDER BY s.stamp LIMIT 20""",(since,handsfree(),source)).fetchall()
        for uri,ts in rows:
            c.execute("INSERT OR IGNORE INTO auto_jobs(id,uri,stamp,source) VALUES (?,?,?,?)",
                      (learner_state.key(uri,ts,source),uri,ts,source))

    # A crash between commit and cleanup replays the same primary keys.
    if pending:
        try:
            with closing(pending_db(path)) as backlog,backlog:
                backlog.executemany("DELETE FROM turn_signals WHERE id=?",[(r[0],) for r in pending])
        except (OSError,ValueError,sqlite3.Error):
            pass

class Reader:
    identity="native-turn"
    def __init__(self,h,q):
        self.h=h
        self.q=q
    def method_only(self,uri):
        with self.q.db(self.h) as c:
            return c.execute("SELECT topic FROM turn_signals WHERE id=?",(uri,)).fetchone()!=("verified-procedure",)
    def experience(self,uri):
        if not re.fullmatch(r"[a-f0-9]{64}",uri):
            raise ValueError("invalid native handoff key")
        with self.q.db(self.h) as c:
            row=c.execute("SELECT summary,topic FROM turn_signals WHERE id=?",(uri,)).fetchone()
        if not row:
            raise ValueError("missing native handoff")
        if handsfree() and row[1] not in ("host-method","verified-procedure"):
            raise ValueError("unsupported handsfree signal")
        return row[0]
