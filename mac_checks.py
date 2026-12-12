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
    }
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
