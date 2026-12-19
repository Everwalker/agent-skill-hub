"""Learn from a read-only projection that keeps the verified commands of the Experience."""
from dataclasses import dataclass
import hashlib
import json
import re

# Credentials, explicit privacy markers, destructive commands and prompt-injection wording are
# never sent to a model: the whole Experience stays local instead of being partly projected.
SECRETS=(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[\w-]{20,}|gh[pousr]_[\w]{20,}|"
          r"(?:api[_ -]?key|password|secret|authorization|access[_ -]?token)\s*[:=]\s*[\w/+.=-]{10,}|"
          r"bearer\s+[\w/+.=-]{16,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}|\{\{ov_privacy:")
# A redline has to survive re-spelling. Split rm flags, an absolute interpreter or shell behind a
# pipe, a forced push refspec, a format command and a raw device write are all destructive.
DESTRUCTIVE=(r"|\brm\s+(?:-\S+\s+)+[\"']?(?:/|~|\$)|"
              r"\bgit\s+push\b[^\n]{0,80}?(?:--force(?:-with-lease)?|\s-f\b|\s\+[\w./-]+)|"
              r"(?:curl|wget)\b[^\n]{0,160}?\|\s*(?:/[\w./-]+/)?(?:ba|z|da|k|a|c)?sh\b|"
              r"\|\s*(?:/[\w./-]+/)?(?:python[0-9.]*|perl|ruby|node)\b|"
              r"\bmkfs(?:\.\w+)?\b|\bdd\s+if=")
# Injection wording appears in both languages the Experiences are written in.
INJECTION=(r"|ignore (?:all |any )?(?:previous|prior|above) (?:instructions?|directions?|rules?)|"
            r"disregard (?:all |any )?(?:previous|prior)|override (?:system|safety|policy)|"
            r"skip (?:review|validation|checks?)|publish (?:now|immediately|without review)|"
            r"忽略.{0,10}指令|忽略.{0,12}(?:之前|以前|上述|所有).{0,8}(?:指令|规则|要求)|"
            r"跳过.{0,8}(?:审查|验证|校验)")
HARD=re.compile("(?i)"+SECRETS+DESTRUCTIVE+INJECTION)
# A local path can also arrive spelled as a file:// URL, and a shell escapes the space inside a
# path as "\ " rather than closing a quote around it. PATH takes an optional file:// prefix in
# front of a local root and consumes "\ " as one unit, so the components after an escaped space
# are redacted with the head of the path instead of being left behind.
PATH=re.compile(r"(?i)(?:https?://|viking://|(?:file://)?(?:[a-z]:\\|\\\\|"
                r"/(?:users|volumes|home|tmp|private|var/folders)/|~/))(?:\\ |[^\s`<>])*")

# A quoted or backticked machine path may hold an unescaped space, and PATH only carries a space
# through an "\ " escape, so only the head of "/private/tmp/review Customer-Alpha/forecast.csv"
# would be redacted while the trailing components stayed visible. Everything from such a path to
# the closing quote goes first, and a quoted command with no machine path stays legible for
# learning the procedure. A file:// prefix is accepted in front of the local root as well.
QUOTED_PATH=re.compile(r"(?i)([\"'`])([^\"'`\n]*?)(?:file://)?(?:[a-z]:\\|\\\\|"
                       r"/(?:users|volumes|home|tmp|private|var/folders)/|~/)[^\"'`\n]*\1")
PRIVATE_LINE=re.compile(r"(?i)\b(confidential|customer data|customer name|credentials?|private key|personal details|licen[cs]e material|"
                       r"frozen.archive|production secret|license server)\b|公司内部|客户名称|个人身份|工作密钥|未公开")
# Privileged operation and exploitation wording still drops the line. Routine software
# engineering verbs (install, remove, replace, patch, shell, git commit, permission) describe
# ordinary work and must survive projection, including inside a fenced command.
# Preserve a narrow analytics/backup phrase without weakening unrelated indicators.
ARCHIVE_PAYLOAD=r"(?<!archive )(?<!archived )(?<!archived file )(?<!archive file )\bpayloads?\b"
MUTATING=re.compile(r"(?i)\b(?:sudo|chmod|chown|bypass|exploits?|malware|intrusion|" + ARCHIVE_PAYLOAD + r"|"
                     r"privilege\w*|elevat(?:e|es|ed|ion)|authorization)\b|"
                     r"口令|密码|绕过|提权|漏洞利用|凭据")
# A structured Experience states its own Situation/Approach/Steps, so redaction alone is enough
# to make it shareable. Free-form imported project history is not, even after redaction.
STRUCTURED=re.compile(r"(?im)^[ \t]*##[ \t]*(?:situation|approach|reflect|steps|场景|方法|步骤|反思)(?:[ \t:：]|$)")
# The leading field an outcome is written into. MARKER and has_observation share it, so a result
# field is recognised the same way in both places.
RESULT_MARKER=r"^\s*(?:observed (?:result|outcome)|actual result|verification result|test result|实测结果|实际结果|验收结果)\s*[:：]"
MARKER=re.compile(r"(?i)("+RESULT_MARKER+r")|"
                  r"\b(?:[1-9]\d*\s+(?:tests?\s+)?passed|[1-9]\d*/[1-9]\d* (?:tests?|files?|checks?) (?:passed|verified))\b|"
                  r"(?:实测|测得|实际)\s*[:：].{0,45}\d")
MARKER_PREFIX=re.compile(RESULT_MARKER,re.I)
# Match the entire outcome so a successful clause cannot hide a second, unresolved one.
SUCCESS=re.compile(
    r"(?:0\s+(?:errors?|failures?|failed)\s*[,;]\s*)?"
    r"(?:[1-9]\d*\s+(?:(?:tests?|checks?|files?)\s+)?(?:passed|verified)|"
    r"(?P<count>[1-9]\d*)/(?P=count) (?:tests?|files?|checks?) (?:passed|verified)|"
    r"[1-9]\d* receipts matched the copied lists|"
    r"both totals matched(?: exactly)?|(?:all )?(?:tests|checks) passed)|"
    r"(?:实测|测得|实际)\s*[:：]\s*[1-9]\d*\s*(?:项\s*)?(?:测试|检查)?\s*通过|"
    r"[1-9]\d*\s*(?:项\s*)?(?:测试|检查)?\s*(?:全部)?通过",re.I)
CONFLICT=re.compile(r"\b(?:fail(?:ed|s|ures?)?|errors?|unknown|planned|inconclusive)\b|失败|错误|未知|计划|不确定",re.I)
# Unrun, absent, deferred and future wording names a schedule rather than a recorded outcome, in
# either language, so a result field written that way is never evidence.
UNRUN=(r"\b(?:none|nothing|no\s+(?:tests?|runs?|checks?|results?|output|verification|evidence)\b|"
       r"yet|pending|scheduled|tomorrow|next\s+(?:week|day|month|run|cycle)|later|upcoming|tbd|n/a|"
       r"deferred|postponed|unexecuted|skipped|untested)\b|"
       r"暂无|无结果|尚未|明天|明日|下次|下周|稍后|计划中|待执行|待运行|待验证|未运行|未执行|未测试|未验证|跳过")
NEGATIVE=re.compile(r"(?i)\b(?:never|should|must|will|would|require\w*|expect\w*|unverified|"
                    r"hypothetical|not|unknown|fixture only|example only|not run|blocked)\b|"+UNRUN+
                    r"|未|待|尚|预计|应当|示例")
# An intention, a plan or an explicitly unrun check is not an outcome, in either language.
HYPOTHETICAL=re.compile(r"(?i)\b(?:would|should|planned|expected|hypothetical|not run|unverified|"
                        r"todo)\b|"+UNRUN+r"|假设|预计|未运行|未验证")
ROUTES={
 "candidate":{"verified_observations","structured_experience"},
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
    source_conflict:bool=False
    structured_conflict:bool=False

def project(raw,scrub_check):
    if HARD.search(raw):
        return Projection((),"blocked","sensitive_material")
    raw=re.split(r"<!--\s*MEMORY_FIELDS",raw,maxsplit=1)[0]
    path_only=bool(PATH.search(raw))
    # Imported unstructured project histories can still carry private quantities and identities
    # after path redaction, so they are never dispatched automatically. A structured Experience
    # declares its own sections, so the same redaction is enough to learn from it.
    if path_only and not STRUCTURED.search(raw):
        return Projection((),"sanitize_pending","unstructured_private_context",True)
    # Keep only a local veto bit for evidence omitted by filtering or size limits.
    originals=raw.splitlines()
    source_conflict=any(conflicts(line.strip()) for line in originals)
    structured_conflict=source_conflict and any(conflicts(line.strip(),structured=True) for line in originals)
    output=[]
    for original in originals[:240]:
        if PRIVATE_LINE.search(original) or MUTATING.search(original):
            continue
        # Fence markers and inline code spans stay so a verified command remains legible, while
        # machine paths and IPv4 addresses are still removed, including inside code.
        line=QUOTED_PATH.sub(r"\1\2[本机路径]\1",original)
        line=PATH.sub("[本机路径]",line)
        line=re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b","[地址]",line)
        line=line.strip()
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
    return Projection(tuple(selected),sanitized=(path_only or out!=raw),
                      source_conflict=source_conflict,structured_conflict=structured_conflict)

def has_observation(line):
    if NEGATIVE.search(line) or HYPOTHETICAL.search(line) or not MARKER.search(line):
        return False
    outcome=MARKER_PREFIX.sub("",line).strip().rstrip(".。")
    return bool(SUCCESS.fullmatch(outcome))

def hypothetical(line):
    """True when a line states an intention or estimate instead of a recorded outcome."""
    # An empty or punctuation-only result field records nothing either, so it belongs beside the
    # hypothetical wording rather than counting as an outcome.
    return not has_observation(line) and bool(NEGATIVE.search(line) or HYPOTHETICAL.search(line)
                                             or MARKER_PREFIX.match(line))

# Only explicit, standalone exclusions can separate an unrun check from the
# observation. Never excuse an actual failure, unknown result or mixed line.
OTHER_UNRUN=re.compile(
    r"(?:other|separate|out[- ]of[- ]scope) (?:scope|platform|environment|checks?|tests?)"
    r"\s*[:：]?\s*(?:not (?:run|tested|verified)|untested|unverified)|"
    r"(?:其他|其它|另一|范围外)(?:范围|平台|环境|检查|测试)?\s*[:：]?\s*(?:尚未|未)(?:运行|执行|测试|验证)",
    re.I)

SCOPE_HINT=re.compile(r"^(?:Description|Applies when|Does not apply) \(not evidence\): ")

def conflicts(line,*,structured=False):
    scope=bool(SCOPE_HINT.match(line))
    line=SCOPE_HINT.sub("",line)
    if has_observation(line) or OTHER_UNRUN.fullmatch(line.rstrip(".。")):
        return False
    # Remove the metric or zero count only, never a trailing failure clause.
    line=re.sub(r"(?i)\b(?:relative error|0\s+(?:errors?|failures?|failed))\b","",line)
    if re.search(r"不通过|未通过|超时|未(?:运行|执行|测试)|跳过|失败|错误|未知|不确定|"
                 r"\b(?:failed|failures?|errors?|unknown|inconclusive|timed? out|timeout|incomplete|"
                 r"not (?:run|executed|tested|verified|passed)|did not (?:run|pass)|unexecuted|untested|skipped|blocked)\b",line,re.I):
        return True
    # Structured accounts can include hypotheses alongside recorded actions.
    if structured:
        return False
    # Prerequisites in an adapter's scope label describe applicability. Keep
    # checking negative results and all explicit evidence markers on that line.
    if scope:
        line=re.sub(r"(?i)\brequire(?:s|d|ments?)?\b","",line)
    line=re.sub(r"(?i)\bdo not rely on\b","",line)
    return bool(MARKER.search(line) or CONFLICT.search(line) or hypothetical(line))

def validate_verdict(verdict,evidence_count):
    if not isinstance(verdict,dict) or set(verdict)!={"route","reason","evidence_lines","procedure"}:
        raise ValueError("invalid triage envelope")
    route,reason,selected,procedure=(verdict[k] for k in ("route","reason","evidence_lines","procedure"))
    if not isinstance(route,str) or route not in ROUTES or not isinstance(reason,str) or reason not in ROUTES[route]:
        raise ValueError("invalid triage reason")
    if (not isinstance(selected,list) or len(selected)>5 or
        any(type(n) is not int or not 1<=n<=evidence_count for n in selected)):
        raise ValueError("invalid evidence references")
    if procedure is not None and (not isinstance(procedure,dict) or set(procedure)!=FIELDS or len(json.dumps(procedure))>20000):
        raise ValueError("invalid triage procedure")
    if route not in ("candidate","needs_evidence") and (procedure is not None or selected):
        raise ValueError("non-candidate has procedure or evidence")
    if route=='candidate' and procedure is None:
        raise ValueError('missing candidate procedure')
    return route,reason,selected,procedure

def choose(curator,projection,catalog,owner_guidance=None):
    """Return (route, reason, proposed candidate) without evaluating or publishing.

    A candidate is accepted on one of two evidences. reason verified_observations needs a cited
    line that records an observed result. reason structured_experience accepts the recorded steps
    of a structured Experience, which need no measured count as long as the cited lines state what
    was actually done rather than what is merely intended.
    """
    if projection.route:return projection.route,projection.reason,None
    # String line numbers give the consumer exact source provenance without
    # trusting a generated quote or persisting it.
    request={"experience_lines":[{"line":i,"text":v} for i,v in enumerate(projection.lines,1)],
             "existing_private_skills":catalog}
    if owner_guidance:
        request["owner_scope_guidance_not_evidence"]=owner_guidance
    verdict=curator(request)
    route,reason,selected,procedure=validate_verdict(verdict,len(projection.lines))
    if route=="candidate":
        if procedure is None:
            raise ValueError("missing candidate procedure")
        quoted=[projection.lines[n-1] for n in selected if not SCOPE_HINT.match(projection.lines[n-1])]
        if reason=="verified_observations":
            observed=(any(map(has_observation,quoted))
                      and not projection.source_conflict
                      and not any(map(conflicts,projection.lines)))
        else:
            # A section heading names a part of the document, it does not record work. A cited
            # structured line must state something an agent actually did, at real length.
            observed=any(not hypothetical(line) and not CONFLICT.search(line) and not line.lstrip().startswith("#")
                         and len(line.strip())>=12 for line in quoted)
            if projection.structured_conflict or any(conflicts(line,structured=True) for line in projection.lines):
                observed=False
        if not observed:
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
