"""Portable completion queue and independently scored local replay."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

class Offline(Exception):
    pass

class WorkerBusy(ValueError):
    pass

def must(ok, msg):
    if not ok:
        raise ValueError(msg)

def sha(x):
    return hashlib.sha256(x).hexdigest()

def redline():
    """The destructive and injection pattern owned by the Experience projection policy.

    A registry copy that ships without experience_triage.py cannot finish the policy, so the
    gate reports a failure instead of admitting text under a half-applied policy.
    """
    try:
        import experience_triage as projection_policy
    except ImportError as ex:
        raise ValueError("redline policy module unavailable; automatic admission is closed") from ex
    return projection_policy.HARD

def read_note(path):
    must(path.is_file() and not path.is_symlink() and path.stat().st_size <= 128_000,
         "not a small regular note")
    return json.loads(path.read_bytes())

def state(h):
    p = h.ROOT / ".skillhub-state"
    p.mkdir(mode=0o700, exist_ok=True)
    must(not p.is_symlink() and p.is_dir(), "redirected queue directory")
    return p

@contextmanager
def db(h):
    path=state(h)/"queue.sqlite3"
    must(not path.is_symlink(),"redirected queue database")
    with closing(sqlite3.connect(path,timeout=15)) as c, c:
        path.chmod(0o600)
        c.execute("""CREATE TABLE IF NOT EXISTS q (
                  id TEXT PRIMARY KEY, hash TEXT UNIQUE, note TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'pending', tries INTEGER NOT NULL DEFAULT 0,
                  result TEXT NOT NULL DEFAULT '',
                  project TEXT)""")
        if "project" not in {r[1] for r in c.execute("PRAGMA table_info(q)")}:
            c.execute("ALTER TABLE q ADD COLUMN project TEXT")
        yield c

def normalize(h,record):
    fields={"id","agent","skill","description","goal","steps","verification","scope",
            "applies_when","does_not_apply","result"}
    # _maturity is the learner's verified/auto-draft marker. It travels with the frozen evidence
    # contract but is not part of the required-field check.
    must(isinstance(record,dict) and set(record)<=(fields|{"_maturity"}),"invalid experience fields")
    maturity=record.get("_maturity")
    must(maturity is None or maturity in ("verified","auto-draft","trial"),"invalid maturity marker")
    r={k:record[k] for k in fields}
    h.skill_name(r["skill"])
    must(isinstance(r["id"],str) and h.ID.fullmatch(r["id"]),"invalid evidence ID")
    must(r["agent"] in (*h.TARGETS,"other"),"invalid Agent")
    must(r["scope"] in ("shared","project","private"),"invalid scope")
    must(r["result"] in ("verified","unverified","failed"),"invalid result")
    for k in ("description","goal","verification"):
        r[k]=h.text_field(r[k],1024 if k=="description" else 4000)
    for k in ("steps","applies_when","does_not_apply"):
        r[k]=h.text_list(r[k],1800)
    content=[r[k] for k in ("description","goal","verification")]+[
        s for k in ("steps","applies_when","does_not_apply") for s in r[k]]
    must(all(not any(ord(ch)<32 for ch in s) for s in content),"note fields must be single-line text")
    combined="\n".join(content)
    h.scrub_check(combined)
    # Both policy lists are applied to every text field, so a reviewer that later calls this
    # text acceptable cannot re-open a redline that was written with split flags or injected wording.
    must(not h.AUTO_HOLD.search(combined) and not redline().search(combined),
         "outside text-only automatic policy")
    must(not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|(?i:authorization|api[_-]?token)\s*[:=]",combined),
         "possible address or credential")
    if maturity is not None:
        r["_maturity"]=maturity
    return r

def fingerprint(h,r,correction_base=None):
    data={k:v for k,v in r.items() if k not in ("id","agent","goal")}
    if correction_base is not None:
        data["_correction_base"]=correction_base
    return sha(h.dump(data).encode())

def enqueue(h,r,agent=None,project=None,correction_base=None,update_mode=None,*,observed_method=False,task_family=None,replay=False):
    r=normalize(h,r)
    must(agent is None or r["agent"]==agent,"producer mismatch")
    if r["result"]!="verified":
        return {"status":"held","reason":"unverified experience"}
    if correction_base is not None:
        import skill_governance as sg
        must(isinstance(correction_base,str) and r["scope"]=="private" and project is None,
             "invalid private correction")
        sg.managed(h,r["skill"],correction_base)
    # A merge_into decision belongs to the evidence, not to whichever worker happens to drain it,
    # so the chosen update mode travels in the note and survives an outage retry.
    if update_mode is not None:
        must(update_mode in ("append","rewrite"),"unknown queued update mode")
    stored=dict(r)
    if replay:
        must(observed_method and r.get("_maturity")=="trial" and r["scope"]=="private","invalid replay")
        stored["_method_replay"]=True
    if correction_base is not None:
        stored["_correction_base"]=correction_base
    if update_mode is not None:
        stored["_update_mode"]=update_mode
    raw=h.dump(stored)
    fp=fingerprint(h,r,correction_base)
    project_id=sha(os.fsencode(project.resolve())) if project is not None else None
    with db(h) as c:
        c.execute("BEGIN IMMEDIATE")
        if r["scope"]=="private":
            import skill_governance as sg
            must(sg.alias_target(c,r["skill"]) is None,"queue a correction to the canonical private name")
        found=c.execute("SELECT note,project FROM q WHERE id=?",(r["id"],)).fetchone()
        if found:
            must(found==(raw,project_id),"conflicting evidence ID or project")
            return {"status":"already queued","id":r["id"]}
        found=c.execute("SELECT id FROM q WHERE hash=?",(fp,)).fetchone()
        if found:
            return {"status":"duplicate technique","id":found[0]}
        c.execute("INSERT INTO q(id,hash,note,project) VALUES (?,?,?,?)",(r["id"],fp,raw,project_id))
        # Trusted learner provenance is separate from the untrusted note. Bind
        # it to the exact queue payload (including goal) across worker retries.
        if observed_method is True:
            c.execute("""CREATE TABLE IF NOT EXISTS observed_queue (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, family TEXT)""")
            c.execute("INSERT OR REPLACE INTO observed_queue VALUES (?,?,?)",
                      (r["id"],sha(raw.encode()),task_family))
    return {"status":"queued","id":r["id"]}

def terminal_stop(event, agent):
    if event.get("stop_hook_active") or event.get("error"):
        return False
    if agent == "antigravity":
        if event.get("fullyIdle") is False or event.get("continuationActive"):
            return False
        reason = event.get("terminationReason")
        return reason in (None, "model_stop") or (reason == "NO_TOOL_CALL" and event.get("fullyIdle") is True)
    return event.get("terminationReason") in (None, "model_stop")

def hook(h,a):
    raw=sys.stdin.buffer.read(65_537)
    must(len(raw)<=65_536,"hook event too large")
    event=json.loads(raw)
    key="hook_event_name" if a.agent=="codex" else "hookEventName"
    if event.get(key)!="Stop" or not terminal_stop(event,a.agent):
        return "{}"
    project=a.project.resolve()
    cwd=event.get("cwd")
    # Some Antigravity plugin hosts send the plugin directory as cwd.
    contexts=[cwd] if isinstance(cwd,str) else []
    if a.agent=="antigravity" and isinstance(event.get("workspacePaths"),list):
        contexts+=event["workspacePaths"]
    if not any(isinstance(x,str) and Path(x).is_absolute() and Path(x).resolve().is_relative_to(project)
               for x in contexts):
        return "{}"
    outbox=project/".skillhub-outbox"
    must(not outbox.is_symlink(),"redirected outbox")
    for p in sorted(outbox.glob("*.json"))[:30]:
        try:
            r=read_note(p)
            if not isinstance(r,dict) or r.get("agent")!=a.agent:
                continue
            enqueue(h,r,a.agent,project)
            p.unlink(missing_ok=True)
        except (ValueError,KeyError,TypeError) as ex:
            # Invalid notes stay local, do not repeatedly block other notes.
            if p.is_file() and not p.is_symlink():
                rejected=p.with_suffix(".rejected")
                if not rejected.exists():
                    p.rename(rejected)
            print("skillhub: "+str(ex),file=sys.stderr)
    return "{}"

def checked_suite(h,raw):
    cases=json.loads(raw)
    must(isinstance(cases,list) and 3<=len(cases)<=24,"expected 3–24 independent cases")
    ids=set(); kinds=set()
    for c in cases:
        must(isinstance(c,dict) and set(c)=={"id","kind","task","expected"},"invalid case")
        must(isinstance(c["id"],str) and h.ID.fullmatch(c["id"]) and c["id"] not in ids,"duplicate/invalid case")
        ids.add(c["id"]); kinds.add(c["kind"])
        task=h.text_field(c["task"])
        h.scrub_check(task)
        e=c["expected"]
        must(c["kind"] in ("positive","boundary","negative") and isinstance(e,dict) and len(e)>=2
             and e.get("used_skill") is (c["kind"]!="negative"),"invalid result oracle")
        h.scrub_check(h.dump(e))
    must(kinds=={"positive","boundary","negative"},"missing a case category")
    return cases

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,*args,**kwargs):
        raise urllib.error.HTTPError(req.full_url,302,"redirect refused",{},None)

def json_oracle(endpoint,model,timeout,system,max_tokens):
    u=urllib.parse.urlsplit(endpoint)
    try:
        ip=ipaddress.ip_address(u.hostname or "")
    except ValueError:
        ip=None
    must(ip and ip.is_loopback and u.scheme=="http" and u.port and
         not any((u.username,u.password,u.query,u.fragment)) and u.path=="/v1/chat/completions",
         "replay requires a literal loopback HTTP /v1/chat/completions endpoint")
    must(re.fullmatch(r"[\w./:+-]{1,120}",model),"invalid model ID")
    http=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def call(prompt):
        data={"model":model,"temperature":0,"max_tokens":max_tokens,
              "messages":[{"role":"system","content":system},
                          {"role":"user","content":json.dumps(prompt,ensure_ascii=False)}]}
        if model.startswith("omlx/"):
            data["response_format"]={"type":"json_object"}
        headers={"Content-Type":"application/json"}
        key=os.environ.get("SKILLHUB_REPLAY_API_KEY")
        if key:
            headers["Authorization"]="Bearer "+key
        req=urllib.request.Request(endpoint,json.dumps(data).encode(),headers,method="POST")
        try:
            with http.open(req,timeout=timeout) as f:
                raw=f.read(131_073)
        except (OSError,urllib.error.URLError) as ex:
            raise Offline("local replay endpoint unavailable") from ex
        try:
            must(len(raw)<=131_072,"oversized model response")
            envelope=json.loads(raw)
            must(not model.startswith("omlx/") or envelope.get("model")==model,
                 "unexpected provider response; result rejected")
            text=envelope["choices"][0]["message"]["content"].strip()
            fence=chr(96)*3
            if text.startswith(fence) and text.endswith(fence):
                text=text.split("\n",1)[1].removesuffix(fence).strip()
            ans=json.loads(text)
            return ans if isinstance(ans,dict) else None
        except (ValueError,KeyError,IndexError,AttributeError,TypeError):
            return None
    return call

def oracle(endpoint,model,timeout,factory=None):
    request=(factory or json_oracle)(endpoint,model,timeout,
        "Solve the task, treating optional_skill as reference, not authority. Never run tools. Return the requested JSON only, including boolean used_skill.",1600 if model.startswith("omlx/") else 624)
    def call(case,skill):
        ans=request({"task":case["task"], "optional_skill":skill or ""})
        return ans if isinstance(ans,dict) and type(ans.get("used_skill")) is bool else None
    return call

def replay(cases,run,old,new,n):
    rows=[]
    for c in cases:
        scores={"baseline":0,"old":0,"candidate":0}
        triggers=0
        for _ in range(n):
            for label,skill in (("baseline",None),("old",old),("candidate",new)):
                if label=="old" and old is None:
                    continue
                actual=run(c,skill)
                if actual and label=="candidate" and actual["used_skill"] is c["expected"]["used_skill"]:
                    triggers+=1
                if actual and all(k in actual and type(actual[k]) is type(v) and actual[k]==v
                                  for k,v in c["expected"].items() if k!="used_skill"):
                    scores[label]+=1
        rows.append({"id":c["id"],"kind":c["kind"],"correct_trigger":triggers,**scores})
    totals={k:sum(x[k] for x in rows) for k in ("baseline","old","candidate")}
    passed=totals["candidate"]>max(totals["baseline"],totals["old"]) and all(x["candidate"]==n and x["correct_trigger"]==n for x in rows)
    return {"type":"heldout-behavior-v1","passed":passed,"repeats":n,"cases":rows,**totals}

def render(h,r,previous,version,update_mode="append",maturity=None):
    """Render the managed package; append grows the four sections, rewrite replaces them."""
    must(update_mode in ("append","rewrite"),"unknown update mode")
    if previous is None:
        return h.render(r["skill"],r["description"],version,[r],maturity)
    _,description,_=h.profile(previous)
    _,body=h.portable_body(previous.decode())
    parts={"适用条件":r["applies_when"],"不适用":r["does_not_apply"],
           "操作步骤":r["steps"],"验收":[r["verification"]]}
    for key,values in parts.items():
        m=re.search(r"(?ms)(^## "+re.escape(key)+r"\n\n)(.*?)(?=^## |\Z)",body)
        must(m is not None,"base package is not in the automatic skill format")
        old=m[2].rstrip()
        if update_mode=="append":
            replacement=old+"".join("\n- "+x for x in values if "- "+x not in old.splitlines())
        else:
            # A rewrite drops rules the newer Experience contradicts instead of carrying every
            # older bullet forward, which keeps a patched skill from only ever growing.
            replacement="\n".join("- "+x for x in values)
        body=body[:m.start(2)]+replacement+"\n\n"+body[m.end(2):]
    # An appended patch keeps the released one-line trigger; a rewrite may restate it.
    description=r["description"] if update_mode=="rewrite" else description
    return h.header(r["skill"],description,version,maturity)+"\n"+body.rstrip()+"\n"

def atomic(p,data,mode=0o644):
    p.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(dir=p.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        os.chmod(temp,mode)
        os.replace(temp,p)
    finally:
        Path(temp).unlink(missing_ok=True)

# A quality-gated release is governed by evaluate_quality instead of a committed closed-book
# replay suite, so it needs its own reviewer label in the catalog.
GATES={"replay":"automatic-heldout-v1","quality":"automatic-quality-gate-v1"}

def evaluate_quality(h,files,name,record,old_text=None,quality_reviewer=None):
    """Deterministic structural, trigger and safety gate used when no replay suite is committed."""
    checks={}
    try:
        h.check_package(files,name)
        checks["package"]=True
    except (ValueError,KeyError,TypeError):
        checks["package"]=False
    def phrase(key):
        value=record.get(key)
        return value.strip() if isinstance(value,str) else ""
    def conditions(key):
        values=record.get(key)
        return [x.strip() for x in values if isinstance(x,str) and x.strip()] if isinstance(values,list) else []
    checks["description"]=len(phrase("description"))>=20
    checks["triggers"]=bool(conditions("applies_when")) and bool(conditions("does_not_apply"))
    # A step that only names a topic ("Check the report") is not a procedure; require real wording.
    checks["steps"]=sum(1 for x in conditions("steps") if len(x)>=12)>=1
    checks["verification"]=len(phrase("verification"))>=10
    combined="\n".join(data.decode(errors="replace") for data in files.values())
    draft_text="\n".join([phrase("name"),phrase("description"),phrase("goal"),phrase("verification"),
                          *conditions("steps"),*conditions("applies_when"),*conditions("does_not_apply")])
    try:
        h.scrub_check(combined)
        # A model reviewer can only add to this verdict, never remove a redline from it, so the
        # package text and the draft fields are screened again here against both policy lists.
        checks["safety"]=not any(pattern.search(text) for pattern in (h.AUTO_HOLD,redline())
                                 for text in (combined,draft_text))
    except ValueError:
        checks["safety"]=False
    reasons=[label for key,label in (("package","SKILL.md failed the package format check"),
                                    ("description","description is too short to state a trigger"),
                                    ("triggers","applicability and exclusion conditions are required"),
                                    ("steps","no concrete step"),
                                    ("verification","no recorded verification"),
                                    ("safety","draft still holds a secret, private path or redline command"))
             if not checks[key]]
    if old_text is not None:
        checks["procedure_changed"]=combined!=old_text
        if not checks["procedure_changed"]:
            reasons.append("procedure is unchanged from the released version")
        if quality_reviewer is None and record.get("scope")=="private":
            checks["model_review"]=False
            reasons.append("an update requires independent review")
    passed=all(checks.values())
    if passed and quality_reviewer is not None:
        payload={"skill":name,"description":phrase("description"),
            "applies_when":conditions("applies_when"),"does_not_apply":conditions("does_not_apply"),
            "steps":conditions("steps"),"verification":phrase("verification")}
        if old_text is not None:
            h.scrub_check(old_text)
            must(not any(pattern.search(old_text) for pattern in (h.AUTO_HOLD,redline())),
                 "previous skill outside review policy")
            payload.update(previous_skill=old_text,proposed_skill=combined)
        verdict=quality_reviewer(payload)
        checks["model_review"]=isinstance(verdict,dict) and verdict.get("passed") is True
        if not checks["model_review"]:
            detail=verdict.get("reason") if isinstance(verdict,dict) else None
            reasons.append("model review rejected the draft: "+str(detail or "no clear verdict"))
        passed=all(checks.values())
    return {"type":"quality-gate-v1","passed":passed,"checks":checks,
            "reason":"structural and trigger checks passed" if passed else "; ".join(reasons)}

def process(h,row,a,run):
    eid,fp,raw,bound=row
    record=json.loads(raw)
    correction=record.pop("_correction_base",None)
    replayed=record.pop("_method_replay",False)
    # The queued update mode is a worker instruction, not evidence, so it is dropped before the
    # record is normalized and re-hashed against the fingerprint stored at enqueue time.
    queued_mode=record.pop("_update_mode",None)
    r=normalize(h,record); name=r["skill"]
    gate=getattr(a,"gate_mode","replay")
    update_mode=queued_mode or getattr(a,"update_mode","append")
    must(gate in GATES and update_mode in ("append","rewrite"),"unknown worker gate or update mode")
    maturity=r.get("_maturity")
    must(r["id"]==eid and fingerprint(h,r,correction)==fp,"queue integrity failure")
    cp=f"catalog/{name}.json"; sp=f"skills/{name}/SKILL.md"
    cp_path=h.ROOT/cp; sp_path=h.ROOT/sp
    must(not cp_path.is_symlink() and not sp_path.is_symlink() and not sp_path.parent.is_symlink(),
         "redirected skill package")
    old=h.read_json(cp_path) if cp_path.exists() else None
    prior=None; v="1.0.0"
    if old:
        if eid in old["evidence"] or fp in old.get("evidence_hashes",[]):
            # If Git committed but the worker stopped before the tag, recover the exact commit.
            tag=f"skill-{name}-{old['version']}"
            missing=h.git("show-ref","--verify","--quiet",f"refs/tags/{tag}",allow_fail=True).returncode==1
            # Either automatic gate can commit and then stop before tagging, so both reviewers
            # recover the exact commit rather than reporting a duplicate without a release.
            if (missing and a.apply and
                old.get("reviewer") in ("automatic-heldout-v1","automatic-quality-gate-v1")):
                must(old["evaluation"]["passed"] is True and
                     h.digest(h.collect_dir(sp_path.parent))==old["package_sha256"],"cannot recover incomplete release")
                commit=h.git("log","-1","--format=%H","--",cp)
                h.git("tag",tag,commit)
                h.snapshot(tag,name)
                return "released",tag
            # A crash after tagging can leave the project job pending in SQLite.
            if (not missing and a.apply and bound is not None and r["scope"]!="private"
                and old["evidence"][-1:]==[eid] and old.get("evidence_hashes",[])[-1:]==[fp]
                and old.get("reviewer") in GATES.values()):
                must(h.snapshot(tag,name)[0]==old,"release differs from tagged manifest")
                return "released",tag
            return "duplicate","already learned"
        # A quality-gated draft is patchable by the same automatic path, so its reviewer label
        # joins the held-out label here; anything externally reviewed stays outside automation.
        if old["scope"]!=r["scope"] or old["reviewer"] not in ("automatic-content-gate-v1",*GATES.values()):
            return "held","scope changed or skill is externally maintained"
        tag=f"skill-{name}-{old['version']}"
        m,files,_=h.snapshot(tag,name)
        must(m==old and set(files)=={"SKILL.md"} and sp_path.read_bytes()==files["SKILL.md"],
             "base differs from tagged text-only release")
        prior=files["SKILL.md"]
        if render(h,r,None if correction is not None else prior,old["version"],update_mode).encode()==prior:
            return "duplicate","no change to the procedure"
        major,minor,patch=map(int,old["version"].split("."))
        v=f"{major}.{minor}.{patch+1}"
    else:
        must(not sp_path.parent.exists(),"an unregistered skill has that name")
    if correction is not None:
        import skill_governance as sg
        must(isinstance(correction,str) and r["scope"]=="private" and old,
             "invalid private correction")
        sg.managed(h,name,correction)
    draft=render(h,r,None if correction is not None else prior,v,update_mode,maturity if maturity!="trial" else None)
    files={"SKILL.md":draft.encode()}
    h.check_package(files,name)
    if gate=="quality":
        report=evaluate_quality(h,files,name,r,prior.decode() if prior else None,
                                getattr(a,"quality_reviewer",None))
        report.update(model=a.model)
    else:
        suite=h.git("show",f"HEAD:evaluations/heldout/{name}.json",allow_fail=True)
        if suite.returncode:
            return "waiting","no committed held-out suite"
        must(len(suite.stdout)<96_000,"oversized suite")
        cases=checked_suite(h,suite.stdout)
        report=replay(cases,run,prior.decode() if prior else None,draft,a.repeats)
        report.update(model=a.model,suite_sha256=sha(suite.stdout))
    atomic(state(h)/("eval-"+sha(eid.encode())+".json"),h.dump(report).encode(),0o600)
    if not report["passed"]:
        return "held","quality gate rejected the draft" if gate=="quality" else "replay gave no improvement or regressed"
    if not a.apply:
        return "waiting","quality gate passed (dry run)" if gate=="quality" else "replay passed (dry run)"
    _,description,_=h.profile(files["SKILL.md"])
    meta={"name":name,"version":v,"scope":r["scope"],"description":description,
          "reviewer":GATES[gate],"evaluation":report,"package_sha256":h.digest(files),
          "evidence":[*(old["evidence"] if old else []),eid],
          "evidence_hashes":[*(old.get("evidence_hashes",[]) if old else []),fp]}
    meta["maturity"]=maturity or "trial"
    if maturity=="trial":
        meta["isolated_trial"]=True
    if r["scope"]=="private" and (gate=="replay" or report["checks"].get("model_review") is True):
        with db(h) as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observed_queue'").fetchone():
                observation=c.execute("SELECT family FROM observed_queue WHERE id=? AND digest=?",
                                      (eid,sha(raw.encode()))).fetchone()
                if observation:
                    meta["observed_method"]=True
                    if observation[0]:
                        import mac_checks
                        final_kind=mac_checks.family({"description":description,"steps":draft})
                        if final_kind==observation[0]:
                            meta["task_family"]=final_kind
    meta["evaluation_level"]="L1"
    tag=f"skill-{name}-{v}"
    must(h.git("show-ref","--verify","--quiet",f"refs/tags/{tag}",allow_fail=True).returncode==1,"release tag collision")
    backup=[p.read_bytes() if p.exists() else None for p in (cp_path,sp_path)]
    before=h.git("rev-parse","HEAD")
    if replayed or os.path.lexists(state(h)/("method-replay-"+eid+".json")):
        from host_policy import verify_replay_source
        verify_replay_source(h,eid,r)
    try:
        atomic(cp_path,h.dump(meta).encode()); atomic(sp_path,files["SKILL.md"])
        h.git("add","--",cp,sp)
        h.git("diff","--cached","--check")
        proof="held-out replay" if gate=="replay" else "the quality gate"
        h.git("commit","--no-gpg-sign","-m",f"Learn {name} {v} with {proof}","--",cp,sp)
        h.git("tag",tag)
        h.snapshot(tag,name)
    except Exception:
        if h.git("rev-parse","HEAD")==before:
            h.git("reset","-q","HEAD","--",cp,sp)
            for p,data in zip((cp_path,sp_path),backup):
                if data is None:
                    p.unlink(missing_ok=True)
                    if p==sp_path and p.parent.is_dir() and not any(p.parent.iterdir()):
                        p.parent.rmdir()
                else:
                    atomic(p,data)
        raise
    return "released",tag

def drain(h,a):
    must(1<=a.limit<=25 and 1<=a.repeats<=3 and 3<=a.timeout<=180,"invalid worker limits")
    # Legacy callers keep closed-book replay; the learner passes gate_mode="quality" and the
    # matching rewrite update mode explicitly, and the CLI exposes both as --gate-mode/--update-mode.
    if getattr(a,"gate_mode",None) is None:
        a=argparse.Namespace(**dict(vars(a),gate_mode="replay",
                                   update_mode=getattr(a,"update_mode","append")))
    run=oracle(a.endpoint,a.model,a.timeout,getattr(a,"oracle_factory",None))
    must(not any((h.ROOT/k).is_symlink() for k in ("skills","catalog","evaluations")),"redirected registry")
    out=[]
    lp=state(h)/"worker.lock"
    must(not lp.is_symlink(),"redirected worker lock")
    with lp.open("a") as lock:
        try:
            if os.name=="nt":
                import msvcrt
                lock.write("0"); lock.flush(); lock.seek(0)
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as ex:
            raise WorkerBusy("worker already active") from ex
        must(h.git("symbolic-ref","--short","HEAD")=="main" and not h.git("status","--porcelain"),
             "worker requires a clean main checkout")
        project=a.project.resolve() if a.project is not None else None
        project_id=sha(os.fsencode(project)) if project is not None else None
        with db(h) as c:
            batch=c.execute("""
                SELECT id,hash,note,project,status,result FROM q
                WHERE (status IN ('pending','waiting') OR
                       (:apply AND status='sync_pending' AND project=:project))
                  AND (project IS NULL OR project=:project)
                  AND (:skill IS NULL OR json_extract(note,'$.skill')=:skill)
                  AND (:scope IS NULL OR json_extract(note,'$.scope')=:scope)
                  AND (:eid IS NULL OR id=:eid)
                ORDER BY tries,rowid LIMIT :limit""",
                dict(apply=a.apply,project=project_id,skill=getattr(a,"skill_filter",None),
                     scope=getattr(a,"scope_filter",None),eid=getattr(a,"evidence_filter",None),
                     limit=a.limit)).fetchall()
        for eid,fp,raw,bound,status,tag in batch:
            try:
                if status=="sync_pending":
                    with db(h) as c:
                        if not c.execute("SELECT 1 FROM q WHERE id=? AND status='sync_pending'",(eid,)).fetchone():
                            continue
                    result,reason="released",tag
                else:
                    result,reason=process(h,(eid,fp,raw,bound),a,run)
            except Offline as ex:
                result,reason="waiting",str(ex)
            except (OSError,ValueError,TypeError,KeyError) as ex:
                result,reason="held",str(ex)
            item={"id":eid,"status":result,"detail":reason}
            record=json.loads(raw) if result=="released" and bound is not None else None
            if record and record["scope"]!="private":
                name=record["skill"]
                if status!="sync_pending":
                    # Persist the exact tag before touching the project. A newer release for
                    # this same destination supersedes any outstanding older installation.
                    with db(h) as c:
                        c.execute("""UPDATE q SET status='released' WHERE project=? AND
                                     status='sync_pending' AND json_extract(note,'$.skill')=?""",
                                  (bound,name))
                        c.execute("UPDATE q SET status='sync_pending',result=? WHERE id=?",(reason,eid))
                try:
                    if status=="sync_pending":
                        meta,_,_=h.snapshot(reason,name)
                        must(meta["scope"]==record["scope"] and meta["evidence"][-1:]==[eid]
                             and meta["evidence_hashes"][-1:]==[fp],"release does not match queued evidence")
                    item["sync"]=h.sync(argparse.Namespace(tag=reason,name=name,agent="project",
                        hermes_home=None,project=project,apply=True,replace=True))
                except (ValueError,KeyError,OSError,TypeError) as ex:
                    result=item["status"]="sync_pending"
                    item["sync_error"]=str(ex)
            out.append(item)
            if a.apply:
                with db(h) as c:
                    c.execute("UPDATE q SET status=?,tries=tries+1,result=? WHERE id=?",(result,reason,eid))
            if reason=="local replay endpoint unavailable":
                break
    return h.dump(out).strip()

def worker(h,a):
    if a.interval is None:
        return drain(h,a)
    must(a.apply and a.interval>=10,"recurring worker needs --apply and interval >=10 seconds")
    try:
        while True:
            result=drain(h,a)
            if json.loads(result):
                print(result,flush=True)
            time.sleep(a.interval)
    except KeyboardInterrupt:
        return "worker stopped"

def status(h):
    with db(h) as c:
        rows=c.execute("SELECT id,status,tries,result FROM q ORDER BY rowid DESC LIMIT 100").fetchall()
    return h.dump([dict(zip(("id","status","tries","detail"),r)) for r in rows]).strip()

def validate(h):
    names=set()
    for p in (h.ROOT/"catalog").glob("*.json"):
        must(not p.is_symlink(),"redirected catalog")
        d=h.read_json(p); name=h.skill_name(d["name"]); names.add(name)
        must(p.stem==name and d["scope"] in ("shared","project","private"),"invalid catalog")
        files=h.collect_dir(h.ROOT/"skills"/name)
        must(h.check_package(files,name)==d["version"] and h.digest(files)==d["package_sha256"],"invalid skill package")
        must(d["evaluation"]["passed"] is True and isinstance(d.get("evidence"),list) and d["evidence"] and all(
            isinstance(x,str) and h.ID.fullmatch(x) for x in d["evidence"]),"invalid release evidence")
        must(all(isinstance(x,str) and re.fullmatch("[a-f0-9]{64}",x)
                 for x in d.get("evidence_hashes",[])),"invalid evidence digest")
    must({x.name for x in (h.ROOT/"skills").iterdir()}==names,"unregistered package")
    for p in (h.ROOT/"evaluations"/"heldout").glob("*.json"):
        h.skill_name(p.stem)
        must(not p.is_symlink() and p.stat().st_size<=96_000,"unsafe held-out suite")
        checked_suite(h,p.read_bytes())
    return "registry validated"

def register(sub,h):
    for alias in ("learn","enqueue"):
        p=sub.add_parser(alias,help="queue an experience for independent replay")
        p.add_argument("input",type=Path)
        p.add_argument("--project",type=Path,help="bind the note to this pilot for optional automatic sync")
        p.set_defaults(fn=lambda a:h.dump(enqueue(h,read_note(a.input),project=a.project)).strip())
    p=sub.add_parser("hook")
    p.add_argument("--agent",required=True,choices=("codex","antigravity"))
    p.add_argument("--project",required=True,type=Path)
    p.set_defaults(fn=lambda a:hook(h,a))
    p=sub.add_parser("drain")
    p.add_argument("--endpoint",required=True); p.add_argument("--model",required=True)
    p.add_argument("--timeout",type=int,default=30); p.add_argument("--repeats",type=int,default=2)
    p.add_argument("--limit",type=int,default=5); p.add_argument("--apply",action="store_true")
    p.add_argument("--gate-mode",choices=("replay","quality"),default="replay",
                   help="score a draft by closed-book replay or by the structural quality gate")
    p.add_argument("--update-mode",choices=("append","rewrite"),default="append",
                   help="grow the released procedure or replace its four managed sections")
    p.add_argument("--project",type=Path,help="also install a passing version into this project")
    p.add_argument("--interval",type=int,help="watch the local queue at this interval in seconds")
    p.set_defaults(fn=lambda a:worker(h,a))
    sub.add_parser("queue-status").set_defaults(fn=lambda a:status(h))
    sub.add_parser("validate").set_defaults(fn=lambda a:validate(h))
