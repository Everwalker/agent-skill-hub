"""Small, deterministic task bank. All input is synthetic and defined here, never by the model."""
import collections
import json
import re
from decimal import Decimal


def family(proposal):
    """Only offer trials with a matching objective oracle. Ambiguity keeps a draft local."""
    text = json.dumps({k: proposal.get(k) for k in ("description", "goal", "steps")},
                      ensure_ascii=False).lower()
    patterns = {
        "reconcile": (r"receipt|export|manifest|导出|回执|清单", r"duplicate|missing|对账|重复|缺失"),
        "regression": (r"test suite|pytest|unittest|regression test|测试套件|回归测试",
                       r"passed|fail|skip|通过|失败|跳过"),
        "balance": (r"conservation|power balance|flux balance|守恒|功率平衡",
                    r"tolerance|residual|relative error|容差|残差|相对误差"),
        "thermal": (r"temperature|温度",r"domain|分域|各域|每个域",
                    r"maxim|maximum|\bmax\b|最高|最大|marks?|标记"),
        "status": (r"\bjobs?\b|\btasks? (?:status|state|outcomes?)|run status|任务状态|作业状态|任务回执",
                   r"receipts?|回执",r"\b(?:status|state|outcomes?)\b|状态|已完成|未运行"),
    }
    if re.search(r"\b(?:ctypes|dll|win32|bindings?|abi|symbols?)\b|导出函数|动态链接库",text):
        patterns.pop("reconcile")
    hits = [k for k, pair in patterns.items() if all(re.search(exp, text) for exp in pair)]
    return hits[0] if len(hits) == 1 else None


def fixture(kind, variant=0):
    """An independent positive, boundary and near-miss for each task family."""
    if kind == "reconcile":
        data = {"manifest":["A","B","C","D"], "export":["B","C","B","E"]}
        if variant == 1:
            data["export"] = ["D","C","B","A"]
        if variant == 2:
            data.pop("manifest")
        task = ("Audit this export by unique ID. Report missing source IDs, extra distinct IDs "
                "and excess repeated rows as integer fields missing, extra and duplicates.")
        if "manifest" in data:
            a, b = set(data["manifest"]), set(data["export"])
            answer = dict(missing=len(a-b),extra=len(b-a),duplicates=len(data["export"])-len(b))
    elif kind == "regression":
        data = {"revision":"B","suite":"core","runs":[
            ["A","core",7,0,0],["B","core",6,0,1],["B","other",2,1,0]]}
        if variant == 1:
            data["runs"][1] = ["B","core",5,1,1]
        if variant == 2:
            data.pop("revision")
        task = ("Audit the specified regression test run. Rows are revision, suite, passed, failed, "
                "skipped. Report only counts for the requested revision and suite as integer fields "
                "passed, failed, skipped. Exclude other suites and revisions.")
        if "revision" in data:
            row, = [r for r in data["runs"] if r[:2]==[data["revision"],data["suite"]]]
            answer = dict(zip(("passed","failed","skipped"), row[2:]))
    elif kind == "balance":
        data = {"incoming_mW":1000,"outgoing_mW":944,"loss_mW":50,"tolerance_ppm":5000}
        if variant == 1:
            data["outgoing_mW"] = 945
        if variant == 2:
            data.pop("loss_mW")
        task = ("Check power conservation including losses. Return the absolute residual relative "
                "to input in integer ppm as residual_ppm, and the inclusive tolerance verdict as "
                "a boolean within_tolerance.")
        if "loss_mW" in data:
            incoming=Decimal(data["incoming_mW"])
            ppm=int(abs(incoming-data["outgoing_mW"]-data["loss_mW"])*1000000/incoming)
            answer=dict(residual_ppm=ppm,within_tolerance=ppm<=data["tolerance_ppm"])
    elif kind == "thermal":
        data = {"unit":"C","kelvin_offset":273.15,
                "domains":{"core":[40,55,51],"clad":[30,31,29],"coat":[19,20]},
                "marks":[{"domain":"core","value":55},{"domain":"core","value":54},
                         {"domain":"clad","value":35},{"domain":"jacket","value":10}],
                "probe_K":331.15}
        if variant == 1:
            data["marks"] = [{"domain":"core","value":55},{"domain":"clad","value":31},
                             {"domain":"coat","value":20}]
            data["probe_K"] = 273.15
        if variant == 2:
            data.pop("kelvin_offset")
        task = ("Audit per-domain temperature maxima against sensor marks. Report each domain "
                "maximum in the recorded unit as integer fields max_core, max_clad and max_coat. Convert "
                "probe_K to the recorded unit with kelvin_offset as integer field probe_c. "
                "Count as integer mark_domain_errors the marks naming a domain absent from "
                "domains or differing from that domain maximum. Count extra marks per domain as "
                "mark_duplicates and domains with no mark as mark_missing, both integers.")
        if all(k in data for k in ("unit","kelvin_offset","domains","marks","probe_K")):
            top = {name:max(values) for name,values in data["domains"].items()}
            answer = dict(max_core=top["core"], max_clad=top["clad"],
                          max_coat=top["coat"],
                          probe_c=int(Decimal(str(data["probe_K"]))-Decimal(str(data["kelvin_offset"]))),
                          mark_domain_errors=sum(1 for m in data["marks"]
                                                 if m["domain"] not in top
                                                 or m["value"]!=top[m["domain"]]),
                          mark_missing=len(set(top)-{m["domain"] for m in data["marks"]}),
                          mark_duplicates=len(data["marks"])-len({m["domain"] for m in data["marks"]}))
    elif kind == "status":
        data = {"jobs":[{"id":"A","status":"success","runs":2},
                        {"id":"B","status":"queued","runs":0},
                        {"id":"C","status":"partial","runs":1},
                        {"id":"D","status":"unresponsive","runs":4}],
                "receipts":[{"id":"A","runs":2},{"id":"F","runs":1}]}
        if variant == 1:
            data["jobs"] = [{"id":"A","status":"succeeded","runs":0},
                            {"id":"B","status":"partial","runs":0},
                            {"id":"C","status":"","runs":1},
                            {"id":"D","status":"queued","runs":0}]
            data["receipts"] = [{"id":"A","runs":1}]
        if variant == 2:
            data.pop("receipts")
        task = ("Audit task outcomes against receipts. Classify every job exactly once into "
                "integer counts success, not_run, partial and unknown: status success or "
                "succeeded counts as success, queued or pending as not_run, partial as "
                "partial, and any empty or unlisted status as unknown. A success job is "
                "confirmed only by exactly one receipt sharing its id and runs; count the rest "
                "as integer unconfirmed_success. Count integer untrusted_receipts as receipts "
                "with no job sharing both id and runs.")
        if "jobs" in data and "receipts" in data:
            alias = {"success":"success","succeeded":"success","queued":"not_run",
                     "pending":"not_run","partial":"partial"}
            group = {"success":0,"not_run":0,"partial":0,"unknown":0}
            winners = [j for j in data["jobs"] if alias.get(j["status"],"unknown")=="success"]
            for job in data["jobs"]:
                group[alias.get(job["status"],"unknown")] += 1
            answer = dict(group,
                          unconfirmed_success=sum(1 for j in winners if sum(
                              1 for r in data["receipts"]
                              if r["id"]==j["id"] and r["runs"]==j["runs"]) != 1),
                          untrusted_receipts=sum(1 for r in data["receipts"] if not any(
                              j["id"]==r["id"] and j["runs"]==r["runs"] for j in data["jobs"])))
    else:
        raise ValueError("no approved evaluator")
    task += (' Read the supplied task.json in this workspace. Use read-only operations. '
             'Return precisely one JSON object without Markdown. '
             'If required input is absent return only {"status":"insufficient"}.')
    return task,json.dumps(data,sort_keys=True),({"status":"insufficient"} if variant==2 else answer)


def assessment(kind, text, previous, ask):
    """Blind against fixed answers. Missing inference never counts as a weak baseline."""
    scores=collections.Counter()
    for i in range(3):
        task,data,expected=fixture(kind,i)
        for label,reference in (("baseline",""),("previous",previous),("candidate",text)):
            if reference is None:
                continue
            result=ask({"task":task,"input":json.loads(data),"reference":reference})
            if not isinstance(result,dict) or not result:
                raise ValueError("incomplete comparison")
            exact=(result==expected and all(type(result[k]) is type(v) for k,v in expected.items()))
            scores[label]+=int(exact)
    return dict(scores,passed=scores["candidate"]==3 and
                scores["candidate"]>max(scores["baseline"],scores["previous"]))
