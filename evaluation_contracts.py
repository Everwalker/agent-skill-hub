"""Read-only, deterministic acceptance receipts for explicitly approved fixtures.

A candidate never gets to choose an executable or supply a runner. This module
checks an artifact a native host actually produced. It does not treat a model's
self-reported used_skill boolean as evidence.
"""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import shlex

MAX_BYTES=2*1024*1024

def require(ok,msg):
    if not ok:
        raise ValueError(msg)

def within(root,name):
    relative=Path(name)
    require(not relative.is_absolute() and relative.parts and ".." not in relative.parts,
            "artifact must be relative to the approved fixture")
    current=root.resolve()
    for part in relative.parts:
        current=current/part
        require(not current.is_symlink(),"artifact symlinks are not allowed")
    require(current.is_file() and current.stat().st_size<=MAX_BYTES,"artifact missing or oversized")
    return current

def verify_artifact(root,check):
    require(isinstance(check,dict) and set(check)=={"kind","file","expected"},"invalid artifact contract")
    p=within(root,check["file"])
    expected=check["expected"]
    if check["kind"]=="json":
        value=json.loads(p.read_text())
        require(isinstance(value,dict) and isinstance(expected,dict) and all(
            k in value and type(value[k]) is type(v) and value[k]==v for k,v in expected.items()),
            "JSON fields did not match")
    elif check["kind"]=="sha256":
        require(isinstance(expected,str) and re.fullmatch("[a-f0-9]{64}",expected)
                and hashlib.sha256(p.read_bytes()).hexdigest()==expected,"artifact digest did not match")
    elif check["kind"]=="csv-summary":
        require(isinstance(expected,dict) and set(expected)=={"signature","ready_sum","paused_count"}
                and isinstance(expected["signature"],str) and type(expected["ready_sum"]) is int
                and type(expected["paused_count"]) is int,"invalid CSV oracle")
        ready=paused=0
        with p.open(newline="",encoding="utf-8") as stream:
            reader=csv.DictReader(stream)
            require(reader.fieldnames==["signature","state","quantity"],"unexpected CSV schema")
            for row in reader:
                if row["signature"]!=expected["signature"]:
                    continue
                if row["state"]=="ready":
                    ready+=int(row["quantity"])
                elif row["state"]=="pause":
                    paused+=1
                else:
                    raise ValueError("unsupported row state")
        require((ready,paused)==(expected["ready_sum"],expected["paused_count"]),
                "CSV result did not match")
    else:
        raise ValueError("unsupported deterministic verifier")
    return {"passed":True,"verifier":check["kind"],"sha256":hashlib.sha256(p.read_bytes()).hexdigest()}

def answer_matches(value,expected):
    """Compare structured answers including nested JSON types."""
    if isinstance(value,(str,bytes)):
        try:
            value=json.loads(value)
        except ValueError:
            return False
    return (isinstance(value,dict) and isinstance(expected,dict)
            and json.dumps(value,sort_keys=True)==json.dumps(expected,sort_keys=True))

def verify_codex_trace(root,trace_path,skill,answer,*,installed=None,task_file=None,task_digest=None):
    """Validate an isolated Codex exec JSON trace, not exported regular chat history."""
    require(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*",skill),"invalid skill")
    p=within(root,trace_path)
    body=installed.read_text().strip() if installed is not None else None
    read=False
    tool=False
    started=completed=False
    start_count=end_count=0
    answered=exact=False
    for raw in p.read_text().splitlines():
        try:
            event=json.loads(raw)
        except ValueError:
            continue
        typ=event.get("type")
        if typ=="thread.started":
            started=True
            start_count+=1
        if typ=="turn.completed":
            completed=True
            end_count+=1
        if installed is not None and (not started or completed):
            continue
        item=event.get("item") or {}
        if typ!="item.completed":
            continue
        kind=item.get("type")
        if kind=="mcp_tool_call" and item.get("status")=="completed" and not item.get("error"):
            requested=json.dumps(item.get("arguments",{}),ensure_ascii=False)
            # Support the OpenViking read tool and its namespaced provider equivalents.
            if installed is None and item.get("tool","").endswith("read") and "/"+skill+"/SKILL.md" in requested:
                read=True
        elif kind=="command_execution" and item.get("exit_code")==0:
            if installed is None:
                tool=True
            else:
                import usage_tracker as usage
                cmd=item.get("command","")
                output=item.get("aggregated_output","")
                try:
                    head=shlex.split(cmd)
                except ValueError:
                    head=[]
                if len(head)==3 and head[0] in ("/bin/zsh","/bin/bash","/bin/sh") and head[1] in ("-lc","-c"):
                    cmd=head[2]
                exact_scope=re.compile(re.escape(str(installed.parent.parent))+"/("+re.escape(skill)+r")/SKILL\.md\Z")
                if body and body in output and usage.shell_read_hits(cmd,{skill},exact_scope):
                    read=True
                elif read and str(installed) not in cmd:
                    if task_file is None:
                        tool=True
                    else:
                        planned=within(root,task_file)
                        try:
                            words=shlex.split(cmd)
                        except ValueError:
                            continue
                        if (len(words)>=2 and Path(words[0]).name=="cat"
                            and words[1:] in ([str(planned)],[planned.name],["./"+planned.name])
                            and any(hashlib.sha256(body).hexdigest()==task_digest for body in
                                    (output.encode(),output.rstrip("\r\n").encode()))):
                            tool=True
        elif kind=="agent_message":
            if installed is not None and not (read and tool):
                continue
            # A later retraction or malformed answer supersedes earlier JSON.
            answered=exact=False
            if not isinstance(item.get("text"),str):
                continue
            text=item["text"].strip()
            answered=bool(text)
            fence=chr(96)*3
            if text.startswith(fence) and text.endswith(fence) and "\n" in text:
                text=text.split("\n",1)[1][:-3].strip()
            exact=answer_matches(text,answer)
    completed=completed and (installed is None or (start_count,end_count)==(1,1))
    return {"passed":bool(started and completed and read and tool and exact),
            "host":"codex","final_answer_observed":answered,"skill_read_observed":read,"local_tool_observed":tool,
            "structured_answer_matched":exact,"turn_completed":completed}

def _hermes_read_matches(output,file,digests):
    data=file.read_bytes()
    if not data or not isinstance(output,str) or not output.strip():
        return False
    if any(hashlib.sha256(data).hexdigest()!=digest for digest in digests):
        return False
    if output.encode()==data:
        return True
    result=json.loads(output)
    if (not isinstance(result,dict) or result.get("success",True) is not True
            or result.get("error") or result.get("truncated") or result.get("truncated_lines")):
        return False
    text=data.decode()
    # Hermes file_operations drops one final LF and prefixes each line with N|.
    numbered="\n".join(f"{i}|{line}" for i,line in enumerate(text.removesuffix("\n").split("\n"),1))
    return result.get("content") in (text,numbered)

def verify_hermes_trace(root,trace_path,skill,answer,*,installed=None,artifact_checks=()):
    require(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*",skill),"invalid skill")
    p=within(root,trace_path)
    pending={}
    skill_read=artifact_read=completed=exact=False
    session_ids=set()
    ends=0
    started=False
    for line in p.read_text().splitlines():
        try:
            event=json.loads(line)
        except ValueError:
            continue
        kind=event.get("type")
        if installed is not None:
            sid=event.get("session_id")
            if isinstance(sid,str) and sid:
                session_ids.add(sid)
            if kind=="system" and event.get("subtype")=="init":
                started=True
            if not started or (ends and kind!="result"):
                continue
        if kind=="tool_use":
            pending[event.get("tool_call_id")]=(event.get("name"),event.get("input") or {})
        elif kind=="tool_result" and event.get("is_error") is False:
            name,args=pending.pop(event.get("tool_call_id"),(None,{}))
            if installed is None and name=="viking_read" and event.get("name")==name:
                if args.get("uri") and args["uri"].endswith("/"+skill+"/SKILL.md") and args.get("level")=="full":
                    skill_read=True
            if name=="skill_view" and event.get("name")==name and args.get("name")==skill and not args.get("file_path"):
                try:
                    loaded=json.loads(event.get("output", ""))
                    directory=Path(loaded["skill_dir"])
                    if installed is None:
                        skill_file=within(root,str(directory.relative_to(root.resolve())/"SKILL.md"))
                    else:
                        require(directory==installed.parent,"read came from another native directory")
                        skill_file=installed
                    body=loaded["content"]
                    if (loaded.get("success") is True and loaded.get("name")==skill
                            and skill_file.parent.name==skill and isinstance(body,str) and bool(body.strip())
                            and ((installed is None and body.strip() in skill_file.read_text().strip())
                                 or (installed is not None and skill_file==installed
                                     and body.strip()==skill_file.read_text().strip()))):
                        skill_read=True
                except (KeyError,OSError,TypeError,ValueError):
                    pass
            if name=="read_file" and event.get("name")==name and skill_read:
                try:
                    source=Path(args["path"])
                    if not source.is_absolute():
                        source=root/source
                    source=source.resolve().relative_to(root.resolve())
                    file=within(root,str(source))
                    matching=[c for c in artifact_checks if c["file"]==str(source)]
                    if installed is None or matching:
                        digests=[c["expected"] for c in matching if c["kind"]=="sha256"]
                        artifact_read |= _hermes_read_matches(event.get("output"),file,digests)
                except (KeyError,OSError,TypeError,ValueError):
                    pass
            if installed is not None and name=="terminal" and event.get("name")==name and skill_read:
                # A successful digest command with the independently expected file hash is a
                # concrete task step; a blocked call or arbitrary exit-zero command isn't.
                try:
                    observed=json.loads(event["output"])
                    cmd=args["command"]
                    raw=observed["output"]
                    import usage_tracker as u
                    parts=u._shell_segments(cmd)
                    eligible={c["expected"]:within(root,c["file"]) for c in artifact_checks
                              if c.get("kind")=="sha256"}
                    if (observed.get("exit_code")==0 and not observed.get("error")
                            and observed.get("success",True) is True and parts):
                        for group in parts:
                            for segment in group:
                                words=shlex.split(segment,comments=True)
                                if not words or Path(words[0]).name not in ("shasum","sha256sum"):
                                    continue
                                for digest,file in eligible.items():
                                    if hashlib.sha256(file.read_bytes()).hexdigest()!=digest:
                                        continue
                                    # Relative paths are only allowed when the command positively
                                    # anchors the working directory, not an unrelated same-named file.
                                    anchored=any(
                                        shlex.split(x,comments=True)==["cd",str(file.parent)]
                                        for x in parts[0])
                                    if (str(file) in words[1:] or (anchored and file.name in words[1:])) and re.search(
                                            r"(?m)^"+re.escape(digest)+r"\s+[ *]?"+re.escape(file.name)+r"$",raw):
                                        artifact_read=True
                except (KeyError,OSError,TypeError,ValueError):
                    pass
        elif kind=="result":
            ends+=1
            completed=event.get("exit_code")==0
            exact=answer_matches(event.get("text"),answer)
    completed=completed and (installed is None or (started and ends==1 and len(session_ids)==1))
    return {"passed":bool(completed and skill_read and artifact_read and exact),
            "host":"hermes","skill_read_observed":skill_read,"local_tool_observed":artifact_read,
            "structured_answer_matched":exact,"turn_completed":completed}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root",type=Path,help="isolated acceptance fixture directory")
    parser.add_argument("contract",help="approved JSON contract file relative to fixture")
    args=parser.parse_args()
    manifest=json.loads(within(args.root,args.contract).read_text())
    require(isinstance(manifest,dict) and set(manifest).issubset({"checks","codex_trace","hermes_trace"})
            and isinstance(manifest.get("checks"),list) and 1<=len(manifest["checks"])<=16,
            "invalid acceptance manifest")
    report={"L2":[verify_artifact(args.root,check) for check in manifest["checks"]]}
    receipts=[]
    for field,verify in (("codex_trace",verify_codex_trace),("hermes_trace",verify_hermes_trace)):
        if field not in manifest:
            continue
        t=manifest[field]
        require(isinstance(t,dict) and set(t)=={"file","skill","expected"}
                and isinstance(t["expected"],dict) and bool(t["expected"]),"invalid native trace oracle")
        receipts.append(verify(args.root,t["file"],t["skill"],t["expected"]))
    if receipts:
        report["L3"]=receipts
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if all(r["passed"] for r in receipts) else 1

if __name__=="__main__":
    raise SystemExit(main())
