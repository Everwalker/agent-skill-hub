"""Passive cross-agent skill usage telemetry and lifecycle review.

The scanners only read the session logs each host already writes, and only
credit a load when the log names the exact managed SKILL.md. Promotion is a
Git catalog change; stale skills are reported for owner review, never deleted.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import sys
import time

import hub_v3 as q

MAX_LOG_BYTES=16*1024*1024
MAX_LINE_BYTES=200_000
HOSTS=("codex","hermes","antigravity")
MANAGED=re.compile(r"learned-[a-z0-9]+(?:-[a-z0-9]+)*\Z")
# The same automated reviewers auto_learn and the hub write into the catalog, so their releases are
# the ones this hub is responsible for tracking.
REVIEWERS=("automatic-heldout-v1","automatic-quality-gate-v1","hermes-bridge-v1")
COLUMNS={"codex":"codex_loads","hermes":"hermes_loads","antigravity":"antigravity_loads"}
DEFAULT_LOGS={"codex":".codex/sessions","hermes":".hermes/sessions","antigravity":".gemini/antigravity/brain"}
OUTPUT_TYPES=("function_call_output","custom_tool_call_output","tool_result","tool_call_output")
ANTIGRAVITY_LOGS_CHAIN=(".system_generated","logs")
# Antigravity keeps working files in a scratch directory beside the logs; it is never a conversation.
ANTIGRAVITY_INTERNAL_DIRS=frozenset({"scratch"})
# These are the install roots skillctl publishes to, so a load is only credited for a path
# the hub itself manages; an unrelated copy of the same file never counts.
SKILL_NAME=r"[a-z0-9]+(?:-[a-z0-9]+)*"
# Every pattern is anchored (^...\Z) and matched only against whole path tokens, so a missing
# user segment (/Users/.agents/...), a /tmp scratch copy, a ../ traversal hop or a .bak suffix
# never matches; only the exact canonical install path does. Hermes category directories are
# matched one segment at a time so a ../ or ./ hop can never slide the match onto a managed name.
VIKING_SKILL=re.compile(r"^viking://(?:~|user/[A-Za-z0-9._-]+)/skills/("+SKILL_NAME+r")/SKILL\.md\Z")
AGENTS_SKILL=re.compile(r"^(?:~|/(?:Users|home)/[A-Za-z0-9._-]+|/root)/\.agents/skills/("+SKILL_NAME+r")/SKILL\.md\Z")
HERMES_SKILL=re.compile(r"^(?:~|/(?:Users|home)/[A-Za-z0-9._-]+|/root)/\.hermes/skills/(?:(?!(?:\.\.?)(?:/|\Z))[A-Za-z0-9._-]+/)*("+SKILL_NAME+r")/SKILL\.md\Z")
ANTIGRAVITY_SKILL=re.compile(r"^(?:~|/(?:Users|home)/[A-Za-z0-9._-]+|/root)/\.gemini/config/skills/("+SKILL_NAME+r")/SKILL\.md\Z")
# Naming a path is not loading a skill. A shell-shaped call only counts when it runs a command
# that really opens a file, so echo, printf, ls or stat of the managed SKILL.md never credits a
# load, and any other tool has to be a reader whose argument value names the exact path.
SHELL_TOOLS=("exec","exec_command","terminal","shell","shell_command")
READ_BINARIES=frozenset({"cat","head","tail","sed","nl","awk","bat","less","more","grep","rg"})
# A read whose output runs on is only as honest as the stage after it, because a masked
# pipeline such as cat <missing> | true still exits 0, so every stage downstream of a read has
# to be a plain text filter.
PIPE_FILTERS=READ_BINARIES|frozenset({"wc","cut","tr","sort","uniq","tee"})
# Control words decide whether a segment runs at all and ! inverts its exit code, so a segment
# that starts with one is never credited.
CONTROL_KEYWORDS=frozenset({"if","then","elif","else","fi","for","while","until","case","esac",
                            "select","!","{","}"})

def registry():
    import auto_learn as learn
    return learn.registry()

def managed_meta(h):
    """Active private skills this hub's automation is responsible for."""
    out={}
    for p in sorted((h.ROOT/"catalog").glob("*.json")):
        if p.is_symlink():
            continue
        try:
            meta=h.read_json(p)
        except (ValueError,OSError):
            continue
        if not isinstance(meta,dict) or meta.get("name")!=p.stem or meta.get("scope")!="private":
            continue
        # A learned- name or an automated reviewer means this hub owns the skill.
        if not MANAGED.fullmatch(p.stem) and meta.get("reviewer") not in REVIEWERS:
            continue
        out[p.stem]=meta
    return out

def log_files(base,suffixes,*,stream=False):
    """Bounded regular log files below an explicitly configured directory.

    Symlinked directories and files are skipped, so a stray link in a session
    store can never pull an unrelated file into the scan.
    """
    if base is None:
        return
    base=Path(base)
    if base.is_symlink() or not base.is_dir():
        return
    stack=[base]
    while stack:
        current=stack.pop()
        try:
            entries=sorted(os.scandir(current),key=lambda x:x.name)
        except OSError:
            continue
        for entry in entries:
            p=Path(entry.path)
            if p.is_symlink():
                continue
            if p.is_dir():
                stack.append(p)
                continue
            try:
                if p.suffix in suffixes and p.is_file() and ((stream and p.suffix==".jsonl") or p.stat().st_size<=MAX_LOG_BYTES):
                    yield p
            except OSError:
                continue

def antigravity_log_files(base,*,stream=False):
    """JSONL logs in Antigravity's confirmed log locations under an explicitly configured root.

    The brain root holds one directory per conversation, and Antigravity writes each
    conversation's logs under <conversation>/.system_generated/logs, rotating older turns
    into subdirectories below it. Everything else in a conversation directory (scratch,
    uploads, working copies) is unrelated and never walked. The shallow levels the
    pre-native layout used, plus a logs chain directly under the root, stay readable so
    custom roots and historical logs keep working. Symlinks are skipped as in log_files.
    """
    if base is None:
        return
    base=Path(base)
    if base.is_symlink() or not base.is_dir():
        return
    def logs(directory,recursive):
        try:
            entries=sorted(os.scandir(directory),key=lambda x:x.name)
        except OSError:
            return
        for entry in entries:
            p=Path(entry.path)
            try:
                if p.is_symlink():
                    continue
                if p.is_dir():
                    if recursive:
                        yield from logs(p,True)
                    continue
                if p.suffix==".jsonl" and p.is_file() and (stream or p.stat().st_size<=MAX_LOG_BYTES):
                    yield p
            except OSError:
                continue
    def native(directory):
        marker=directory
        for segment in ANTIGRAVITY_LOGS_CHAIN:
            marker=marker/segment
            if marker.is_symlink() or not marker.is_dir():
                return
        yield from logs(marker,True)
    yield from logs(base,False)
    yield from native(base)
    try:
        entries=sorted(os.scandir(base),key=lambda x:x.name)
    except OSError:
        return
    for entry in entries:
        p=Path(entry.path)
        # A conversation directory is a plain named folder; hidden internals such as
        # .user_uploaded and the scratch area never pass as one.
        if p.name.startswith(".") or p.name in ANTIGRAVITY_INTERNAL_DIRS \
                or p.is_symlink() or not p.is_dir():
            continue
        yield from logs(p,False)
        yield from native(p)

def jsonl(path):
    """Object events in one JSON Lines log; malformed lines are skipped."""
    with path.open("rb") as f:
        for raw in f:
            if len(raw)>MAX_LINE_BYTES:
                continue
            try:
                event=json.loads(raw)
            except ValueError:
                continue
            if isinstance(event,dict):
                yield event

def whole_json(path):
    """Events from a host that stores one JSON document per session."""
    try:
        value=json.loads(path.read_bytes())
    except (ValueError,UnicodeError):
        return
    yield from _document_rows(value)

def _document_rows(value):
    rows=value.get("events",value.get("messages",[])) if isinstance(value,dict) else value
    if isinstance(rows,dict):
        rows=[rows]
    for row in rows if isinstance(rows,list) else []:
        if isinstance(row,dict):
            yield row

def session_key(root,path):
    # The path under the scan root is the stable per-file identity that makes repeated scans
    # idempotent, so identically named logs in different session directories never collapse
    # into one session and inflate nothing.
    return hashlib.sha256(path.relative_to(root).as_posix().encode()).hexdigest()[:24]

def observed_at(event,path):
    stamp=event.get("timestamp") or event.get("ts") or event.get("time")
    if isinstance(stamp,str):
        try:
            value=datetime.fromisoformat(stamp.replace("Z","+00:00"))
        except ValueError:
            value=None
        if value is not None and value.tzinfo is not None:
            return value.timestamp()
    if isinstance(stamp,(float,int)) and not isinstance(stamp,bool):
        return stamp
    return path.stat().st_mtime

def unwrap(event):
    """The rollout item and payload of one line, or the event itself for flat host logs."""
    item=event.get("item") if isinstance(event.get("item"),dict) else event
    payload=item.get("payload") if isinstance(item.get("payload"),dict) else item
    return item,payload

def confirmed_calls(rows):
    """call_id -> True only when a matching successful output exists and none of them failed."""
    seen={}
    for event in rows:
        _,payload=unwrap(event)
        if payload.get("type") not in OUTPUT_TYPES:
            continue
        call=payload.get("call_id") or payload.get("tool_call_id")
        if not isinstance(call,str):
            continue
        output=payload.get("output")
        failed=(payload.get("is_error") is True or payload.get("isError") is True
                or bool(payload.get("error")) or payload.get("exit_code") not in (None,0)
                or payload.get("returncode") not in (None,0)
                or payload.get("return_code") not in (None,0)
                or payload.get("exitCode") not in (None,0)
                or str(payload.get("status","")).lower() in ("error","failed","failure")
                or _value_reports_failure(output))
        seen[call]=seen.get(call,True) and not failed
    return seen

# A host that only marks the envelope as successful still writes its own failure into the
# output, at any nesting depth: {"result": {"ok": false}}, "Process exited with code 2",
# "returncode: 2" and an "error:" first line all cancel the load. Bounded recursion keeps a
# hostile or cyclic log payload from stalling the scan.
FAILURE_TEXT=(re.compile(r"(?i)\b(?:process\s+exited\s+with\s+code|exited?\s+with\s+(?:exit\s+)?code"
                         r"|exit[\s_-]?code|return[\s_-]?code|returncode)\s*[:=]?\s*[1-9]\d*\b"),
              re.compile(r"(?i)\bstatus\s*[:=]\s*(?:error|failed|failure|[1-9]\d*)\b"),
              re.compile(r"(?im)^\s*(?:error|failed|exception|traceback|fatal)\b"))
FAILURE_STATUS=("error","failed","failure")

def _value_reports_failure(value,depth=0):
    """True when a tool output value, or anything nested inside it, says the call failed."""
    if depth>6:
        return False
    if isinstance(value,str):
        if any(pattern.search(value) for pattern in FAILURE_TEXT):
            return True
        if value.lstrip().startswith(("{","[")):
            try:
                return _value_reports_failure(json.loads(value),depth+1)
            except ValueError:
                return False
        return False
    if isinstance(value,dict):
        if (value.get("ok") is False or value.get("success") is False
                or value.get("is_error") is True or value.get("isError") is True
                or bool(value.get("error"))
                or str(value.get("status","")).lower() in FAILURE_STATUS
                or any(value.get(key) not in (None,0,"0") for key in
                       ("exit_code","exitCode","returncode","return_code"))):
            return True
        return any(_value_reports_failure(item,depth+1) for item in value.values())
    if isinstance(value,list):
        return any(_value_reports_failure(item,depth+1) for item in value)
    return False

def _exact_canonical_hit(value,managed,*patterns):
    """The managed skill name when this single value is exactly one canonical SKILL.md path.

    Only whole path tokens are considered, surrounding whitespace or one pair of matching
    quotes is trimmed, and any path containing a . or .. segment is refused, so a /tmp scratch
    copy, a /Users/.agents/... path with no user segment, a ../ traversal or a .bak suffix
    never credits a load.
    """
    if not isinstance(value,str):
        return None
    candidate=value.strip()
    if len(candidate)>1 and candidate[0]==candidate[-1] and candidate[0] in "\"'\x60":
        candidate=candidate[1:-1]
    if any(part in (".","..") for part in candidate.split("/")):
        return None
    for pattern in patterns:
        match=pattern.fullmatch(candidate)
        if match and match.group(1) in managed:
            return match.group(1)
    return None

def canonical_hits(text,managed,*patterns):
    """Managed skills whose name appears in the text as a whole canonical SKILL.md token."""
    found=set()
    for token in re.split(r"[^\S\r\n\"'\x60,;()\[\]{}]+",text):
        name=_exact_canonical_hit(token,managed,*patterns)
        if name is not None:
            found.add(name)
    return found

def _arg_string_values(obj):
    """String leaves of a tool-call argument structure, JSON-decoding nested string args.

    Structured calls (mcp_tool_call, read_file, view_file, *.read) are inspected by parameter
    value, never by scanning arbitrary serialized text, so a path can only credit a load when
    it is an actual argument value.
    """
    if isinstance(obj,dict):
        for value in obj.values():
            yield from _arg_string_values(value)
    elif isinstance(obj,list):
        for value in obj:
            yield from _arg_string_values(value)
    elif isinstance(obj,str):
        try:
            parsed=json.loads(obj)
        except ValueError:
            parsed=None
        if isinstance(parsed,(dict,list)):
            yield from _arg_string_values(parsed)
        else:
            yield obj

def _program_index(tokens):
    """Index of the token naming the program a parsed segment runs, or None when there is none.

    Leading VAR=val assignments and an optional env or command wrapper plus its flags are
    skipped, so LC_ALL=C command cat <path> still names cat.
    """
    index=0
    while index<len(tokens) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*",tokens[index]):
        index+=1
    if index<len(tokens) and tokens[index] in ("env","command"):
        index+=1
        while index<len(tokens) and tokens[index].startswith("-"):
            index+=1
    return index if index<len(tokens) else None

def _program_name(tokens):
    """The basename of the program a parsed segment runs, or None when there is none."""
    index=_program_index(tokens)
    return None if index is None else Path(tokens[index]).name

def _shell_segments(command):
    """Unquoted shell operators, as && separated pipelines of | separated segments.

    Returns a list of pipelines, each one a list of segment strings, or None when the command
    cannot be reasoned about stage by stage: a quote that never closes, or an unquoted ;, ||,
    newline, &, (, ), backtick or $(. Only && and | survive as separators, because && guarantees
    every earlier stage ran and succeeded, while ||, ; and & let a trailing true report success
    for a read that never ran, and subshells or command substitutions hide what ran at all. An
    unquoted # starts a shell comment, so the rest of the command is dropped whole without
    looking for quotes or operators in it, which also keeps an apostrophe inside a comment from
    looking like an open quote.
    """
    pipelines,group,current=[],[],[]
    quote=None
    index=0
    while index<len(command):
        char=command[index]
        if quote:
            if char=="\\" and quote=='"' and index+1<len(command):
                current.append(char)
                current.append(command[index+1])
                index+=2
                continue
            current.append(char)
            if char==quote:
                quote=None
            index+=1
            continue
        if char=="#" and (index==0 or command[index-1].isspace()
                          or command[index-1] in ";|&()"):
            break
        if char in "\"'":
            quote=char
            current.append(char)
            index+=1
            continue
        if char=="\\" and index+1<len(command):
            current.append(char)
            current.append(command[index+1])
            index+=2
            continue
        if char in ";\n()`" or (char=="$" and command[index+1:index+2]=="("):
            return None
        if char=="&":
            if command[index+1:index+2]!="&":
                return None
            group.append("".join(current))
            current=[]
            pipelines.append(group)
            group=[]
            index+=2
            continue
        if char=="|":
            if command[index+1:index+2]=="|":
                return None
            group.append("".join(current))
            current=[]
            index+=1
            continue
        current.append(char)
        index+=1
    if quote is not None:
        return None
    group.append("".join(current))
    pipelines.append(group)
    return pipelines

def shell_read_hits(command,managed,*patterns):
    """Managed skills whose canonical SKILL.md a shell command really opens for reading.

    The command is parsed stage by stage with shlex, leading VAR=val assignments and an optional
    env or command wrapper are skipped, and credit needs a real read binary as the program (echo,
    printf, sh, bash and python never qualify) plus one non-flag argument that is exactly a
    canonical managed SKILL.md path. An && chain credits only because every stage of it has to
    have run and succeeded, and a read inside a pipeline credits only when every stage after it
    is a plain text filter, so cat <path> | head -40 counts while true || cat <path>,
    false && cat <path>; true, cat <path> | true, ! cat <path> and a path written after a #
    comment credit nothing. A command carrying an unsafe operator, an open quote, a stage shlex
    cannot parse, or a segment that starts with a control keyword is refused as a whole.
    """
    found=set()
    pipelines=_shell_segments(command)
    if pipelines is None:
        return found
    for group in pipelines:
        stages=[]
        for segment in group:
            try:
                tokens=shlex.split(segment,comments=True)
            except ValueError:
                return set()
            if tokens and tokens[0] in CONTROL_KEYWORDS:
                return set()
            stages.append(tokens)
        for position,tokens in enumerate(stages):
            index=_program_index(tokens)
            if index is None or Path(tokens[index]).name not in READ_BINARIES:
                continue
            # Anything downstream of the read has to be a filter, otherwise a downstream true or
            # : reports success for a cat that never managed to open the file.
            if any(name not in PIPE_FILTERS
                   for name in (_program_name(stage) for stage in stages[position+1:])):
                continue
            for token in tokens[index+1:]:
                if token.startswith("-"):
                    continue
                name=_exact_canonical_hit(token,managed,*patterns)
                if name is not None:
                    found.add(name)
    return found

def load_hits(path,managed,detect):
    """Skills a whole log shows being loaded, mapped to the first observation."""
    rows=list(jsonl(path) if path.suffix==".jsonl" else whole_json(path))
    hits={}
    for name,row in detect(rows,managed):
        hits.setdefault(name,observed_at(row,path))
    return hits

def codex_load(rows,managed):
    """(skill, event) pairs for skills an official Codex rollout shows read successfully."""
    confirmed=confirmed_calls(rows)
    hits=[]
    for event in rows:
        item,payload=unwrap(event)
        kind=payload.get("type")
        if kind=="mcp_tool_call":
            # Same shape and rule as evaluation_contracts.verify_codex_trace: the call itself
            # completed without an error, on a canonical managed path.
            if (item.get("status")=="completed" and not item.get("error") and isinstance(
                    payload.get("tool"),str) and payload["tool"].endswith("read")):
                for value in _arg_string_values(payload.get("arguments",{})):
                    x=_exact_canonical_hit(value,managed,VIKING_SKILL,AGENTS_SKILL)
                    if x is not None:
                        hits.append((x,event))
        elif kind in ("function_call","custom_tool_call"):
            # The call alone proves nothing; it is credited only with its successful output.
            call=payload.get("call_id")
            if isinstance(call,str) and confirmed.get(call):
                if payload.get("name") in SHELL_TOOLS:
                    # A shell-shaped call counts only through parsed command parsing, never by
                    # scanning the serialized payload, so echo 'cat <path>' credits nothing.
                    command=payload.get("arguments",payload.get("input",""))
                    hits += [(x,event) for x in shell_read_hits(_shell_command_text(command),
                                                                managed,AGENTS_SKILL,VIKING_SKILL)]
                elif isinstance(payload.get("name"),str) and (
                        payload["name"] in ("read_file","view_file")
                        or payload["name"].endswith("read")):
                    for value in _arg_string_values([payload.get("arguments",""),
                                                    payload.get("input","")]):
                        x=_exact_canonical_hit(value,managed,AGENTS_SKILL,VIKING_SKILL)
                        if x is not None:
                            hits.append((x,event))
        elif kind=="command_execution" and payload.get("exit_code")==0:
            hits += [(x,event) for x in shell_read_hits(str(payload.get("command","")),
                                                        managed,AGENTS_SKILL,VIKING_SKILL)]
    return hits

def _shell_command_text(command):
    """The shell string a function/custom call runs, from the usual keys or the raw value."""
    if isinstance(command,str):
        try:
            command=json.loads(command)
        except ValueError:
            return command
    if isinstance(command,dict):
        for key in ("cmd","command","CommandLine"):
            if isinstance(command.get(key),str):
                return command[key]
        return ""
    if command is None:
        return ""
    return str(command)

def hermes_load(rows,managed):
    """(skill, event) pairs for confirmed Hermes skill_view or OpenViking reads."""
    confirmed=confirmed_calls(rows)
    hits=[]
    for event in rows:
        if event.get("type") not in ("tool_use","tool_call"):
            continue
        # A tool_use is credited only with a matching non-error tool_result; a failed or
        # unconfirmed call is never a load.
        call=event.get("tool_call_id")
        if not isinstance(call,str) or not confirmed.get(call):
            continue
        name=event.get("name") or event.get("tool") or ""
        args=event.get("input") or event.get("args") or event.get("arguments") or {}
        if name=="skill_view" and isinstance(args,dict) and not args.get("file_path"):
            loaded=args.get("name")
            if isinstance(loaded,str) and loaded in managed:
                hits.append((loaded,event))
        elif name in SHELL_TOOLS:
            # A Hermes-side shell call is credited only through parsed command parsing, the
            # same rule as on Codex, so naming the path in echo or printf credits nothing.
            command=_shell_command_text(args) if isinstance(args,(str,dict)) else ""
            hits += [(x,event) for x in shell_read_hits(command,managed,HERMES_SKILL,VIKING_SKILL)]
        elif isinstance(name,str) and name.endswith("read"):
            for value in _arg_string_values(args):
                x=_exact_canonical_hit(value,managed,VIKING_SKILL,HERMES_SKILL)
                if x is not None:
                    hits.append((x,event))
    return hits

def antigravity_load(rows,managed):
    """(skill, event) pairs for confirmed loads in an Antigravity brain log."""
    confirmed=confirmed_calls(rows)
    hits=[]
    for event in rows:
        call=event.get("tool_call") if isinstance(event.get("tool_call"),dict) else event
        if call.get("type") in OUTPUT_TYPES:
            continue
        name=call.get("tool") or call.get("tool_name") or call.get("name") or ""
        if not isinstance(name,str):
            continue
        ident=call.get("tool_call_id")
        if isinstance(ident,str):
            if not confirmed.get(ident):
                continue
        elif not (event.get("status")=="completed" and event.get("is_error") is not True
                  and not event.get("error")):
            # An unpaired call counts only when the log itself marks it completed without error.
            continue
        args=call.get("args") or call.get("arguments") or call.get("input") or {}
        if name in SHELL_TOOLS:
            command=_shell_command_text(args) if isinstance(args,(str,dict)) else ""
            hits += [(x,event) for x in shell_read_hits(command,managed,
                                                        ANTIGRAVITY_SKILL,VIKING_SKILL)]
        elif name=="read_file" or name.endswith("read"):
            for value in _arg_string_values([args,call.get("path",""),call.get("uri","")]):
                x=_exact_canonical_hit(value,managed,ANTIGRAVITY_SKILL,VIKING_SKILL)
                if x is not None:
                    hits.append((x,event))
    return hits

def scan_codex_logs(codex_dir,managed):
    out=[]
    root=Path(codex_dir)
    for path in log_files(codex_dir,(".jsonl",)):
        session=session_key(root,path)
        for name,stamp in load_hits(path,managed,codex_load).items():
            out.append({"host":"codex","session_id":session,"skill":name,"observed_at":stamp})
    return out

def scan_hermes_logs(hermes_dir,managed):
    out=[]
    root=Path(hermes_dir)
    for path in log_files(hermes_dir,(".jsonl",".json")):
        session=session_key(root,path)
        for name,stamp in load_hits(path,managed,hermes_load).items():
            out.append({"host":"hermes","session_id":session,"skill":name,"observed_at":stamp})
    return out

def scan_antigravity_logs(antigravity_dir,managed):
    out=[]
    root=Path(antigravity_dir)
    for path in antigravity_log_files(antigravity_dir):
        session=session_key(root,path)
        for name,stamp in load_hits(path,managed,antigravity_load).items():
            out.append({"host":"antigravity","session_id":session,"skill":name,"observed_at":stamp})
    return out

def configured(host,explicit):
    if explicit is not None:
        return Path(explicit)
    override=os.environ.get("SKILLHUB_"+host.upper()+"_LOGS")
    if override:
        return Path(override)
    home=os.environ.get(host.upper()+"_HOME") if host in ("codex","hermes") else None
    return Path(home)/"sessions" if home else Path.home()/DEFAULT_LOGS[host]

@contextmanager
def store(h):
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS skill_usage_events (
                  host TEXT NOT NULL, session_id TEXT NOT NULL, skill TEXT NOT NULL,
                  observed_at REAL NOT NULL, PRIMARY KEY (host,session_id,skill))""")
        c.execute("""CREATE TABLE IF NOT EXISTS skill_usage (
                  skill TEXT PRIMARY KEY, total_loads INTEGER NOT NULL, codex_loads INTEGER NOT NULL,
                  hermes_loads INTEGER NOT NULL, antigravity_loads INTEGER NOT NULL,
                  last_used_at REAL NOT NULL)""")
        yield c

def record(h,host,session,skill,stamp):
    """Store one observation once; a repeated scan never inflates a total."""
    with store(h) as c:
        return _record(c,host,session,skill,stamp)

def _record(c,host,session,skill,stamp):
    added=c.execute("INSERT OR IGNORE INTO skill_usage_events VALUES (?,?,?,?)",
                    (host,session,skill,stamp)).rowcount
    if not added:
        return False
    column=COLUMNS[host]
    c.execute(f"""INSERT INTO skill_usage(skill,total_loads,codex_loads,hermes_loads,
                      antigravity_loads,last_used_at) VALUES (?,1,?,?,?,?)
                  ON CONFLICT(skill) DO UPDATE SET total_loads=total_loads+1,
                      {column}={column}+1,last_used_at=MAX(last_used_at,excluded.last_used_at)""",
              (skill,*(1 if host==x else 0 for x in HOSTS),stamp))
    return True

SCANNERS={"codex":scan_codex_logs,"hermes":scan_hermes_logs,"antigravity":scan_antigravity_logs}

def scan_all(h,codex_dir=None,hermes_dir=None,antigravity_dir=None):
    names=managed_meta(h)
    directories={host:configured(host,value) for host,value in
                 (("codex",codex_dir),("hermes",hermes_dir),("antigravity",antigravity_dir))}
    scanned={}
    new_events=0
    observations=0
    observations_by_host={host:0 for host in HOSTS}
    for host,directory in directories.items():
        ready=not directory.is_symlink() and directory.is_dir()
        scanned[host]=str(directory) if ready else "not readable"
        if not ready or not names:
            continue
        rows=SCANNERS[host](directory,set(names))
        observations_by_host[host]=len(rows)
        observations+=len(rows)
        for row in rows:
            new_events+=record(h,host,row["session_id"],row["skill"],row["observed_at"])
    return {"managed_skills":len(names),"scanned":scanned,"observations":observations,
            "new_events":new_events,"observations_by_host":observations_by_host,"usage":usage(h)}

def _incremental_hits(rows,path,host,versions,pending,since):
    """Persist only hashed call IDs and candidate releases, never tool arguments."""
    detect={"codex":codex_load,"hermes":hermes_load,"antigravity":antigravity_load}[host]
    hits={}
    confirmed={}
    for event in rows:
        _,payload=unwrap(event)
        call=event.get("tool_call") if host=="antigravity" else payload
        if not isinstance(call,dict):
            call=payload
        ident=call.get("call_id") or call.get("tool_call_id")
        key=hashlib.sha256(ident.encode()).hexdigest() if isinstance(ident,str) else None
        stamp=observed_at(event,path)
        if not since<=stamp<=time.time()+120:
            continue
        if key and payload.get("type") in OUTPUT_TYPES:
            candidates=pending.pop(key,{})
            if not confirmed_calls([event]).get(ident) or _value_reports_failure(payload):
                confirmed[key]=None
            elif candidates and confirmed.get(key,True):
                confirmed[key]=(candidates,stamp)
            continue
        direct=detect([event],versions)
        for name,_ in direct:
            hits.setdefault(name,stamp)
        if key and not direct:
            # Probe the existing path/command parser only to identify candidates.
            # Only a real output in the branch above can credit a paired load.
            probe={"type":"tool_result","call_id":ident}
            candidates={name:versions[name] for name,_ in detect([event,probe],versions)}
            pending.pop(key,None)
            if candidates:
                pending[key]=candidates
                if len(pending)>256:
                    pending.pop(next(iter(pending)))
    for result in confirmed.values():
        if result:
            candidates,stamp=result
            for name,release in candidates.items():
                if versions.get(name)==release:
                    hits.setdefault(name,stamp)
    return hits

def _anchor(f,offset):
    f.seek(max(0,offset-128))
    return hashlib.sha256(f.read(min(offset,128))).hexdigest()

def _read_delta(f,path,size,state):
    """Bound each JSONL read and leave an incomplete final line for the next tick."""
    if path.suffix==".json":
        # Hermes rewrites the document. Skip an unchanged prefix without
        # re-binding old calls to a newly registered release.
        try:
            value=json.loads(f.read(MAX_LOG_BYTES+1))
        except (ValueError,RecursionError):
            return
        rows=list(_document_rows(value))
        count=state.get("count",0)
        def digest(items):
            return hashlib.sha256(json.dumps(items,sort_keys=True).encode()).hexdigest()
        if count and (len(rows)<count or digest(rows[:count])!=state["digest"]):
            state["pending"].clear()
            count=0
        state.update(count=len(rows),digest=digest(rows))
        yield from rows[count:]
        return
    offset=state["offset"]
    f.seek(offset)
    end=min(size,offset+MAX_LOG_BYTES)
    while f.tell()<end:
        start=f.tell()
        raw=f.readline(min(MAX_LINE_BYTES+1,end-start))
        if not raw.endswith(b"\n"):
            if len(raw)<=MAX_LINE_BYTES and not state.get("discard"):
                f.seek(start)
                break
            state["discard"]=True
            continue
        if state.pop("discard",False) or len(raw)>MAX_LINE_BYTES:
            continue
        try:
            event=json.loads(raw)
        except (ValueError,RecursionError):
            continue
        if isinstance(event,dict):
            yield event
    state["offset"]=f.tell()
    state["anchor"]=_anchor(f,state["offset"])
    if end<size:
        state["signature"]=None

def scan_incremental(h,*,since,limit=32):
    """Passive daemon scan. since is the fixed authorization epoch, limit counts changed files."""
    if isinstance(since,str):
        value=datetime.fromisoformat(since.replace("Z","+00:00"))
        q.must(value.tzinfo is not None,"missing watermark timezone")
        since=value.timestamp()
    q.must(isinstance(since,(int,float)) and not isinstance(since,bool)
           and math.isfinite(since) and since>=0 and isinstance(limit,int) and limit>0,
           "invalid usage scan bounds")
    versions={name:[meta["version"],meta.get("package_sha256")]
              for name,meta in managed_meta(h).items() if meta.get("version")}
    report={"managed_skills":len(versions),"scanned":{},"observations":0,"new_events":0,
            "files_scanned":0,"files_scanned_by_host":{host:0 for host in HOSTS}}
    if not versions:
        return dict(report,usage=usage(h))
    with store(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS usage_cursors (
                     source TEXT PRIMARY KEY, origin TEXT NOT NULL, state TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS usage_origin ON usage_cursors(origin)")
        changed=[]
        for host in HOSTS:
            if host=="hermes" and os.environ.get("SKILLHUB_HANDSFREE")=="1":
                # Only the separate managed_usage SQLite path can establish CLI origin.
                report["scanned"][host]="scoped SQLite only"
                continue
            root=configured(host,None)
            ready=root.is_dir() and not root.is_symlink()
            report["scanned"][host]=str(root) if ready else "not readable"
            if not ready:
                continue
            suffixes=(".jsonl",".json") if host=="hermes" else (".jsonl",)
            walk=(antigravity_log_files(root,stream=True) if host=="antigravity"
                  else log_files(root,suffixes,stream=True))
            for path in walk:
                try:
                    st=path.stat()
                except OSError:
                    continue
                identity=[host,str(root.absolute()),st.st_dev,st.st_ino,getattr(st,"st_birthtime",0)]
                source=hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                row=c.execute("SELECT state FROM usage_cursors WHERE source=?",(source,)).fetchone()
                state=json.loads(row[0]) if row else {}
                signature=[st.st_size,st.st_mtime_ns]
                if state.get("since")==since and state.get("signature")==signature:
                    continue
                origin=host+":"+session_key(root,path)
                if st.st_mtime<since or (path.suffix==".jsonl" and state.get("since")!=since
                                         and getattr(st,"st_birthtime",st.st_mtime)<since):
                    # Remember EOF without opening historical logs, including active sessions.
                    if path.suffix==".jsonl":
                        baseline={"since":since,"signature":signature,"offset":st.st_size,
                                  "pending":{},"session":session_key(root,path)}
                        c.execute("INSERT OR REPLACE INTO usage_cursors VALUES (?,?,?)",
                                  (source,origin,json.dumps(baseline)))
                    continue
                changed.append((state.get("checked",0),st.st_mtime_ns,host,path,origin,source,state,st))
        for _,_,host,path,origin,source,state,st in sorted(changed)[:limit]:
            report["files_scanned"]+=1
            report["files_scanned_by_host"][host]+=1
            try:
                with open(path,"rb",opener=lambda p,flags:os.open(p,flags|os.O_NOFOLLOW)) as f:
                    if not os.path.samestat(st,os.fstat(f.fileno())):
                        continue
                    offset=state.get("offset",0)
                    reset=(offset>st.st_size or
                           ("anchor" in state and state["anchor"]!=_anchor(f,offset)))
                    if reset or state.get("since")!=since:
                        session=state.get("session",origin.split(":",1)[1])
                        if reset or (not state and c.execute("SELECT 1 FROM usage_cursors WHERE origin=? AND source!=?",
                                              (origin,source)).fetchone()):
                            session=hashlib.sha256(f"{source}:{st.st_mtime_ns}".encode()).hexdigest()[:24]
                        state={"since":since,"offset":0,"session":session,"pending":{}}
                    state.update(signature=[st.st_size,st.st_mtime_ns],checked=time.time())
                    rows=_read_delta(f,path,st.st_size,state)
                    hits=_incremental_hits(rows,path,host,versions,state["pending"],since)
            except (OSError,ValueError,RecursionError,OverflowError):
                continue
            report["observations"]+=len(hits)
            for name,stamp in hits.items():
                report["new_events"]+=_record(c,host,state["session"],name,stamp)
            c.execute("INSERT OR REPLACE INTO usage_cursors VALUES (?,?,?)",(source,origin,json.dumps(state)))
    return dict(report,usage=usage(h))

def usage(h):
    with store(h) as c:
        rows=c.execute("""SELECT skill,total_loads,codex_loads,hermes_loads,
                           antigravity_loads,last_used_at FROM skill_usage
                           ORDER BY total_loads DESC,skill""").fetchall()
    return [dict(zip(("skill","total_loads","codex_loads","hermes_loads","antigravity_loads",
                      "last_used_at"),row)) for row in rows]

def created_at(h,name,meta):
    """Registration time, from Git first and a recorded created_at second."""
    shown=h.git("log","-1","--format=%ct","--","catalog/"+name+".json",allow_fail=True)
    if shown.returncode==0 and shown.stdout.strip().isdigit():
        return int(shown.stdout.strip())
    value=meta.get("created_at")
    if isinstance(value,str):
        try:
            stamp=datetime.fromisoformat(value.replace("Z","+00:00"))
        except ValueError:
            return None
        return stamp.timestamp() if stamp.tzinfo is not None else None
    return None

def evaluate_lifecycle(h,min_loads=2,stale_days=30,now=None):
    """Report promotions and stale skills; nothing here deletes a skill."""
    now=time.time() if now is None else now
    q.must(min_loads>=1 and stale_days>=1,"invalid lifecycle limits")
    counts={row["skill"]:row for row in usage(h)}
    promote=[]
    stale=[]
    for name,meta in sorted(managed_meta(h).items()):
        row=counts.get(name)
        total=row["total_loads"] if row else 0
        last=row["last_used_at"] if row else None
        born=created_at(h,name,meta)
        hosts={} if row is None else {k:row[COLUMNS[k]] for k in HOSTS if row[COLUMNS[k]]}
        entry={"skill":name,"version":meta.get("version"),"maturity":meta.get("maturity"),
               "total_loads":total,"created_at":born,"last_used_at":last,"hosts":hosts}
        maturity=meta.get("maturity")
        if maturity in ("auto-draft","trial",None) and total>=min_loads:
            promote.append(dict(entry,reason=f"loaded {total} times since registration"))
        if born is not None and now-born>stale_days*86400 and (total==0 or now-last>stale_days*86400):
            stale.append(dict(entry,reason=f"no load for over {stale_days} days; "
                                           "review with skillctl ov-retire"))
    return {"now":now,"limits":{"min_loads":min_loads,"stale_days":stale_days},
            "promote_candidates":promote,"stale_candidates":stale}

def _tag_exists(h,tag):
    return h.git("show-ref","--verify","--quiet","refs/tags/"+tag,allow_fail=True).returncode==0

def _bump(version):
    major,minor,patch=(int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"

def apply_promotions(h,candidates,apply=False,now=None,*,targets=None):
    """Raise an observed skill to verified as a new patch release of its package.

    A release tag must always point at the exact catalog metadata and package bytes it
    describes, so a promotion bumps the patch version, rebuilds SKILL.md without the draft
    marker, commits the catalog and package together, and cuts the new skill-<name>-<version>
    tag; the previous tag stays a faithful record of what it released. Candidates come from
    evaluate_lifecycle. A skill that no longer qualifies, including one that is already
    verified, is reported instead of committed.
    """
    now=time.time() if now is None else now
    if apply:
        q.must(h.git("symbolic-ref","--short","HEAD")=="main" and not h.git("status","--porcelain"),
               "promotion requires a clean main checkout")
    counts={row["skill"]:row for row in usage(h)}
    planned=[]
    for item in candidates:
        name=h.skill_name(item["skill"] if isinstance(item,dict) else item)
        catalog=h.ROOT/"catalog"/(name+".json")
        package=h.ROOT/"skills"/name
        q.must(not catalog.is_symlink() and not package.is_symlink()
               and not package.parent.is_symlink(),"redirected skill package")
        meta=h.read_json(catalog)
        q.must(isinstance(meta,dict) and meta.get("name")==name and meta.get("scope")=="private",
               "not an active private skill")
        total=counts.get(name,{}).get("total_loads",0)
        if meta.get("maturity")=="verified":
            planned.append({"skill":name,"status":"already verified","total_loads":total})
            continue
        if (q.state(h)/"mac.lock").exists() and not meta.get("isolated_trial"):
            planned.append({"skill":name,"status":"missing independent trial","total_loads":total})
            continue
        if meta.get("maturity") not in ("auto-draft","trial",None):
            planned.append({"skill":name,"status":"maturity set by the owner","total_loads":total})
            continue
        if meta.get("isolated_trial") is True:
            import trial_rollout
            if (q.state(h)/"mac.lock").exists():
                if not targets or len(targets)!=len(HOSTS) or {x[1] for x in targets}!=set(HOSTS):
                    planned.append({"skill":name,"status":"Mac promotion requires all targets","total_loads":total})
                    continue
                with q.db(h) as c:
                    tag=f"skill-{name}-{meta['version']}"
                    q.must(c.execute("SELECT 1 FROM mac_checks WHERE tag=? AND digest=? AND passed=1",
                                     (tag,meta["package_sha256"])).fetchone(),"missing independent comparison")
            if not trial_rollout.verified_current(h,meta,targets):
                planned.append({"skill":name,"status":"no verified outcome for this trial version","total_loads":total})
                continue
        elif total<1:
            planned.append({"skill":name,"status":"no usage recorded","total_loads":total})
            continue
        version=meta.get("version")
        q.must(isinstance(version,str) and h.VERSION.fullmatch(version)
               and _tag_exists(h,f"skill-{name}-{version}"),
               "the current version has no release tag to promote from")
        new_version=_bump(version)
        while _tag_exists(h,f"skill-{name}-{new_version}"):
            new_version=_bump(new_version)
        if not apply:
            planned.append({"skill":name,"version":new_version,"total_loads":total,
                            "status":"promote preview"})
            continue
        tag=f"skill-{name}-{new_version}"
        with h.lock(q.state(h),"usage-promote"):
            # The base must still be the exact tagged release, so the old tag stays truthful
            # and skill_governance/hub_v3 snapshot lookups keep working after the bump.
            old_catalog=catalog.read_bytes()
            q.must(h.digest(h.collect_dir(package))==meta.get("package_sha256"),
                   "package no longer matches the release digest")
            pinned,_,_=h.snapshot(f"skill-{name}-{version}",name)
            q.must(pinned==meta,"catalog no longer matches its release tag")
            files=h.collect_dir(package)
            old_skill=files["SKILL.md"]
            _,body=h.portable_body(old_skill.decode())
            # Promotion drops the draft marker, restoring the canonical four-line header.
            files["SKILL.md"]=(h.header(name,meta["description"],new_version)
                               +"\n"+body.rstrip()+"\n").encode()
            h.check_package(files,name)
            updated=dict(meta,version=new_version,maturity="verified",
                         promoted_by="usage-tracker-v1",usage_loads=total,
                         package_sha256=h.digest(files))
            paths=["catalog/"+name+".json",*[f"skills/{name}/{rel}" for rel in sorted(files)]]
            before=h.git("rev-parse","HEAD")
            try:
                for rel,data in files.items():
                    q.atomic(package/rel,data)
                q.atomic(catalog,h.dump(updated).encode())
                h.git("add","--",*paths)
                h.git("diff","--cached","--check")
                h.git("commit","--no-gpg-sign","-m",
                      f"Promote {name} to verified at {new_version} by observed usage","--",*paths)
                h.git("tag",tag)
                h.snapshot(tag,name)
            except Exception:
                if h.git("rev-parse","HEAD")==before:
                    h.git("reset","-q","HEAD","--",*paths)
                    q.atomic(catalog,old_catalog)
                    q.atomic(package/"SKILL.md",old_skill)
                raise
        planned.append({"skill":name,"version":new_version,"tag":tag,"total_loads":total,
                        "status":"promoted to verified"})
    return {"applied":bool(apply),"promotions":planned}

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    sub=cli.add_subparsers(dest="command",required=True)
    scan=sub.add_parser("scan",help="read agent session logs and update observed usage")
    scan.add_argument("--codex-dir",type=Path)
    scan.add_argument("--hermes-dir",type=Path)
    scan.add_argument("--antigravity-dir",type=Path)
    scan.add_argument("--min-loads",type=int,default=2)
    scan.add_argument("--stale-days",type=int,default=30)
    scan.add_argument("--promote",action="store_true",help="review eligible skills; add --apply to commit")
    scan.add_argument("--apply",action="store_true")
    report=sub.add_parser("report",help="print observed usage and the lifecycle review")
    report.add_argument("--min-loads",type=int,default=2)
    report.add_argument("--stale-days",type=int,default=30)
    a=cli.parse_args()
    h=registry()
    try:
        if a.command=="scan":
            result=scan_all(h,a.codex_dir,a.hermes_dir,a.antigravity_dir)
            life=evaluate_lifecycle(h,a.min_loads,a.stale_days)
            if a.promote:
                result["promotions"]=apply_promotions(h,life["promote_candidates"],a.apply)["promotions"]
            result["lifecycle"]=life
        else:
            result=evaluate_lifecycle(h,a.min_loads,a.stale_days)
            result["usage"]=usage(h)
    except (ValueError,TypeError,KeyError,OSError) as ex:
        print("usage_tracker: "+str(ex),file=sys.stderr)
        return 1
    print(h.dump(result),end="")
    return 0

if __name__=="__main__":
    raise SystemExit(main())
