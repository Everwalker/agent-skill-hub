"""Thin post-turn evidence adapter, following Hermes' background-review boundary.

The hook hands off only bounded, locally derived facts, never a transcript,
command arguments, tool stdout, paths, or chat text. The private learner and
its existing model/evaluation/publication policy remain responsible for writing.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

MAX_TAIL = 640_000
SAFE_ID = re.compile(r"[\w.-]{8,160}\Z")
TEST_RESULT = (
    re.compile(r"(?m)^=+ ([1-9][0-9]{0,3}) passed(?:, [0-9]+ (?:skipped|deselected))? in [0-9.]+s =+\s*$"),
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
        f.seek(max(0,mode.st_size-MAX_TAIL))
        if f.tell():
            f.readline()
        data=f.read(MAX_TAIL).splitlines()[-420:]
    out=[]
    for line in data:
        if len(line)>120_000:
            continue
        try:
            x=json.loads(line)
        except (ValueError,UnicodeError):
            continue
        if isinstance(x,dict) and isinstance(x.get("payload"),dict):
            out.append((x.get("type"),x["payload"]))
    return out

def collect(event,agent,home,procedure=()):
    """Return only one local handoff, tied to the latest started turn."""
    if agent=="antigravity":
        return antigravity(event,procedure)
    if agent!="codex":
        return None
    rows=raw_events(event.get("transcript_path"),event.get("session_id"),home)
    turns=[i for i,(kind,p) in enumerate(rows) if kind=="event_msg" and p.get("type")=="task_started"]
    if not turns:
        return None
    start=turns[-1]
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
    calls=set()
    outcome=[]
    for kind,p in rows[start+1:]:
        if kind=="event_msg" and p.get("type")=="user_message" and isinstance(p.get("message"),str):
            human=p["message"]
        elif kind=="response_item" and p.get("type")=="message" and p.get("role")=="user":
            content=p.get("content")
            if isinstance(content,list) and len(content)==1 and isinstance(content[0],dict):
                msg=content[0].get("text")
                # Environment/context records are not owner messages; they are usually multi-line tags.
                if isinstance(msg,str) and not msg.strip().startswith(("<","[","{","#")):
                    human=msg
        elif kind=="response_item" and p.get("type") in ("function_call","custom_tool_call") and p.get("name") in CODEX_TOOLS:
            ident=p.get("call_id")
            if isinstance(ident,str):
                calls.add(ident)
        elif kind=="response_item" and p.get("type") in ("function_call_output","custom_tool_call_output"):
            ident,out=p.get("call_id"),p.get("output")
            if isinstance(ident,str) and ident in calls and isinstance(out,str) and len(out)<=14000 and EXIT0.search(out):
                for pattern in TEST_RESULT:
                    m=pattern.search(out)
                    if m:
                        outcome.append(int(m.group(1)))
                        break
    correction=canonical(human)
    # Counts alone are not a method. Only attach them to an existing scoped, scrubbed handoff.
    if not correction and not (outcome and procedure):
        return None
    if correction:
        rule,topic=correction
        lines=["## Approach",rule,OWNED_NOTE]
    else:
        topic="verified-procedure"
        lines=["## Approach",*procedure]
        lines.append(f"Trace evidence: the matching terminal invocation exited successfully with a positive test count of {max(outcome)}. Do not infer those tests covered the entire proposal.")
    # A correction is not converted into fabricated observed execution. The learner can draft,
    # update an existing matching managed skill via its usual evidence path, or ask about scope.
    summary="\n".join(lines)
    return fingerprint("codex",turn,summary),topic,summary

def scrub_check(text):
    """Raise when text still carries a credential, an e-mail address or a personal machine path."""
    if SCRUB_TRIPWIRE.search(text):
        raise ValueError("possible secret, email or private machine path")

def host_line(text):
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
    if RISK.search(line) or triage.HARD.search(line) or triage.PRIVATE_LINE.search(line):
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
        steps=[host_line(item) for item in procedure]
        if any(step is None for step in steps):
            return None
        topic="verified-procedure"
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

def capture(event,agent,home,procedure=(),at=None):
    # If rejected/unsupported, never break the host's successful Stop.
    try:
        data=collect(event,agent,home,procedure)
        p=root()
        if not data or not p.is_file() or any(x.is_symlink() for x in (p,*p.parents)):
            return False
        key,topic,summary=data
        if len(summary.encode())>6500:
            return False
        with closing(sqlite3.connect(p.as_uri()+"?mode=rw",uri=True,timeout=0.25)) as c,c:
            c.execute(SCHEMA)
            return c.execute("INSERT OR IGNORE INTO turn_signals VALUES (?,?,?,?,?)",
                (key,time.time() if at is None else at,agent,topic,summary)).rowcount == 1
    except Exception:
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
    with learner_state.store(h) as c:
        c.execute(SCHEMA)
        rows=c.execute("""SELECT s.id,s.stamp FROM turn_signals s
            WHERE s.stamp >= ? AND NOT EXISTS (SELECT 1 FROM auto_jobs a WHERE a.source=? AND a.uri=s.id)
            ORDER BY s.stamp LIMIT 20""",(since,source)).fetchall()
        for uri,ts in rows:
            c.execute("INSERT OR IGNORE INTO auto_jobs(id,uri,stamp,source) VALUES (?,?,?,?)",
                      (learner_state.key(uri,ts,source),uri,ts,source))

class Reader:
    identity="native-turn"
    def __init__(self,h,q):
        self.h=h
        self.q=q
    def experience(self,uri):
        if not re.fullmatch(r"[a-f0-9]{64}",uri):
            raise ValueError("invalid native handoff key")
        with self.q.db(self.h) as c:
            row=c.execute("SELECT summary FROM turn_signals WHERE id=?",(uri,)).fetchone()
        if not row:
            raise ValueError("missing native handoff")
        return row[0]
