"""Learn from a read-only projection, not a silenced or unfiltered Experience."""
from dataclasses import dataclass
import hashlib
import json
import re

# Credentials/explicit privacy markers are never sent to a model.
HARD=re.compile(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[\w-]{20,}|gh[pousr]_[\w]{20,}|"
                r"(?:api[_ -]?key|password|secret|authorization|access[_ -]?token)\s*[:=]\s*[\w/+.=-]{10,}|bearer\s+[\w/+.=-]{16,}|"
                r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|\{\{ov_privacy:")
PATH=re.compile(r"(?i)(?:https?://|viking://|[a-z]:\\|\\\\|/(?:users|volumes|home)/|~/)[^\s`<>]+")
PRIVATE_LINE=re.compile(r"(?i)\b(confidential|customer data|customer name|credentials?|private key|personal details|licen[cs]e material|"
                       r"frozen.archive|production secret|license server)\b|公司内部|客户名称|个人身份|工作密钥|未公开")
MUTATING=re.compile(r"(?i)\b(?:chmod|chown|sudo|powershell|shell|pip install|git push|git commit|"
                     r"signal (?:a|the|existing)|kill |terminate |install (?:the|a|it|them)|remove (?:only|the|a)|"
                     r"replace (?:only|the|a)|create (?:a|the) (?:service|account)|weakEN|bypass|exploits?|payloads?|"
                     r"revok\w*|grant\w*|privilege\w*|patch\w*|authoriz\w*|security|permission\w*)\b|"
                     r"口令|密码|绕过|提权|漏洞利用|删除|权限|凭据|安装|终止进程")
MARKER=re.compile(r"(?i)(^\s*(?:observed (?:result|outcome)|actual result|verification result|test result|实测结果|实际结果|验收结果)\s*[:：])|"
                  r"\b(?:[1-9]\d*\s+(?:tests?\s+)?passed|[1-9]\d*/[1-9]\d* (?:tests?|files?|checks?) (?:passed|verified))\b|"
                  r"(?:实测|测得|实际)\s*[:：].{0,45}\d")
NEGATIVE=re.compile(r"(?i)\b(?:never|should|must|will|would|require\w*|expect\w*|unverified|hypothetical|not|unknown|fixture only|example only|not run|blocked)\b|未|待|尚|预计|应当|示例")
ROUTES={
 "candidate":{"verified_observations"},
 "needs_evidence":{"no_observed_outcome","mixed_scope","insufficient_evidence","unconfirmed_boundary"},
 "project_only":{"environment_specific","permission_bound"},
 "not_reusable":{"one_off_fact","no_transferable_procedure"},
}
FIELDS={"name","description","goal","steps","verification","applies_when","does_not_apply"}

@dataclass(frozen=True)
class Projection:
    lines:tuple
    route:str=""
    reason:str=""
    sanitized:bool=False

def project(raw,scrub_check):
    if HARD.search(raw):
        return Projection((),"blocked","sensitive_material")
    raw=re.split(r"<!--\s*MEMORY_FIELDS",raw,maxsplit=1)[0]
    path_only=bool(PATH.search(raw))
    # Imported unstructured project histories can contain private quantities and
    # identities after path redaction. Never dispatch those automatically.
    if path_only and not re.search(r"(?im)^##\s+(?:approach|方法|步骤)\s*$",raw):
        return Projection((),"sanitize_pending","unstructured_private_context",True)
    output=[];fenced=False
    for original in raw.splitlines()[:240]:
        if original.strip().startswith(("```","~~~")):
            fenced=not fenced
            continue
        if fenced or PRIVATE_LINE.search(original) or MUTATING.search(original):
            continue
        line=PATH.sub("[本机路径]",original)
        line=re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b","[地址]",line)
        line=re.sub(r"`[^`]*`", "[代码名称]",line).strip()
        if line and len(line)<=480:
            output.append(line)
        if len(output)>=90:break
    out="\n".join(output)
    try:scrub_check(out)
    except ValueError:return Projection((),"sanitize_pending","redaction_unconfirmed",True)
    if len(output)<2 or len(out)<48:
        return Projection((),"project_only","too_little_read_only_evidence",path_only or out!=raw)
    # Bound every provider input, independent of the source size.
    selected=[];length=0
    for item in output:
        length+=len(item.encode())
        if length>14000:break
        selected.append(item)
    if len(selected)<2:return Projection((),"project_only","too_little_read_only_evidence",True)
    return Projection(tuple(selected),sanitized=(path_only or out!=raw))

def has_observation(line):
    return bool(MARKER.search(line) and not NEGATIVE.search(line))

def choose(curator,projection,catalog,owner_guidance=None):
    """Return (route, reason, proposed candidate) without evaluating or publishing."""
    if projection.route:return projection.route,projection.reason,None
    # String line numbers give the consumer exact source provenance without
    # trusting a generated quote or persisting it.
    request={"experience_lines":[{"line":i,"text":v} for i,v in enumerate(projection.lines,1)],
             "existing_private_skills":catalog}
    if owner_guidance:
        request["owner_scope_guidance_not_evidence"]=owner_guidance
    verdict=curator(request)
    if not isinstance(verdict,dict) or set(verdict)!={"route","reason","evidence_lines","procedure"}:
        raise ValueError("invalid triage envelope")
    route,reason,selected,procedure=(verdict[k] for k in ("route","reason","evidence_lines","procedure"))
    if not isinstance(route,str) or route not in ROUTES or not isinstance(reason,str) or reason not in ROUTES[route]:
        raise ValueError("invalid triage reason")
    if (not isinstance(selected,list) or len(selected)>5 or
        any(type(n) is not int or not 1<=n<=len(projection.lines) for n in selected)):
        raise ValueError("invalid evidence references")
    if procedure is not None and (not isinstance(procedure,dict) or set(procedure)!=FIELDS or len(json.dumps(procedure))>20000):
        raise ValueError("invalid triage procedure")
    if route not in ("candidate","needs_evidence") and (procedure is not None or selected):
        raise ValueError("non-candidate has procedure or evidence")
    if route=="candidate":
        if procedure is None:
            raise ValueError("missing candidate procedure")
        if not any(has_observation(projection.lines[n-1]) for n in selected):
            route,reason="needs_evidence","no_observed_outcome"
    return route,reason,procedure

def prepare_draft(proposal,route):
    if route!="needs_evidence" or proposal is None:return proposal
    row=dict(proposal)
    # Incomplete evidence is the defining property of this route, not fake proof.
    for k in ("description","goal","verification"):
        v=row[k]
        if isinstance(v,list) and all(isinstance(x,str) for x in v):
            row[k]="; ".join(x.strip() for x in v if x.strip())
    if not row["description"] and isinstance(row["goal"],str):row["description"]=row["goal"]
    if not row["goal"] and isinstance(row["description"],str):row["goal"]=row["description"]
    if row["verification"] is None or row["verification"]=="":
        row["verification"]="No observed validation result has been recorded; leave this as a draft."
    for k in ("steps","applies_when","does_not_apply"):
        if isinstance(row[k],str):row[k]=[row[k]]
    if not row["applies_when"]:row["applies_when"]=["A scoped read-only verification task."]
    if not row["does_not_apply"]:row["does_not_apply"]=["Any request to alter files or operating state."]
    return row

def family_key(source,uri):
    return hashlib.sha256((source+"\0"+uri).encode()).hexdigest()

def remember(db,job_id,source,uri,stamp,route,reason,projection,procedure=None):
    """Store bounded enum decisions; only normalized safe drafts are saved."""
    family=family_key(source,uri)
    db.execute("""CREATE TABLE IF NOT EXISTS auto_triage (
        job_id TEXT PRIMARY KEY,family TEXT NOT NULL,stamp REAL NOT NULL,route TEXT NOT NULL,reason TEXT NOT NULL, sanitized INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS auto_draft (
        family TEXT PRIMARY KEY,job_id TEXT NOT NULL,stamp REAL NOT NULL,skill TEXT NOT NULL,
        reason TEXT NOT NULL,proposal TEXT NOT NULL)""")
    db.execute("INSERT OR REPLACE INTO auto_triage VALUES (?,?,?,?,?,?)",
               (job_id,family,stamp,route,reason,int(projection.sanitized)))
    if route=="needs_evidence" and procedure:
        db.execute("""INSERT INTO auto_draft VALUES (?,?,?,?,?,?) ON CONFLICT(family) DO UPDATE SET
           job_id=excluded.job_id,stamp=excluded.stamp,skill=excluded.skill,reason=excluded.reason,proposal=excluded.proposal
           WHERE excluded.stamp>=auto_draft.stamp""",
           (family,job_id,stamp,procedure["skill"],reason,json.dumps(procedure,ensure_ascii=False,separators=(",",":"))))
