"""Narrow native tool protocol for detached Hermes skill-only review."""
import json
import re

NAMES={"skills_list","skill_view","skillhub_propose"}
MAX_CALLS=3
MAX_BODY=200_000
ID=re.compile(r"[A-Za-z0-9_-]{1,120}\Z")
TEXT_FIELDS=("description","goal","verification")
LIST_FIELDS=("steps","applies_when","does_not_apply")
PROC={"type":"object","properties":{
    "name":{"type":"string","minLength":8,"maxLength":80,"pattern":"^learned-[a-z0-9]+(?:-[a-z0-9]+)*$",
            "description":"Stable lowercase kebab-case slug including the learned- prefix."},
    **{n:{"type":"string"} for n in TEXT_FIELDS},
    **{n:{"type":"array","items":{"type":"string"}} for n in LIST_FIELDS}
},"required":["name",*TEXT_FIELDS,*LIST_FIELDS],"additionalProperties":False}

def schema(name,description,props,required=()):
    return {"type":"function","function":{"name":name,"description":description,
          "parameters":{"type":"object","properties":props,"required":list(required),"additionalProperties":False}}}

TOOLS={
    "skills_list":schema("skills_list","List available approved private skills.",{}),
    "skill_view":schema("skill_view","Read a named approved private skill.",{"name":{"type":"string"}},("name",)),
    "skillhub_propose":schema("skillhub_propose","Record one private skill proposal, scope question or no-change result.",{
      "action":{"type":"string","enum":["create","patch","skip","ask_scope"]},
      "route":{"type":"string","enum":["candidate","needs_evidence","project_only","not_reusable"]},
      "reason":{"type":"string","enum":["verified_observations","structured_experience","no_observed_outcome","mixed_scope","insufficient_evidence",
                         "unconfirmed_boundary","environment_specific","permission_bound","one_off_fact","no_transferable_procedure"]},
      "evidence_lines":{"type":"array","items":{"type":"integer","minimum":1},"maxItems":5,
                        "description":"Use experience_lines line IDs for actual results. Leave empty for no_observed_outcome or skip."},
      "procedure":{"anyOf":[PROC,{"type":"null"}]},
    },("route","reason","evidence_lines","procedure")),
}

def calls(items,allow):
    if items is None:
        return []
    if not isinstance(items,list) or len(items)>MAX_CALLS:
        raise ValueError("unsupported review calls")
    output=[]
    for row in items:
        fn=row.get("function") if isinstance(row,dict) else None
        if not isinstance(fn,dict) or fn.get("name") not in allow:
            raise ValueError("unexpected review function")
        ident=row.get("id")
        args=fn.get("arguments")
        if not isinstance(ident,str) or not ID.fullmatch(ident) or not isinstance(args,str) or len(args.encode())>18500:
            raise ValueError("invalid review call")
        if not isinstance(json.loads(args),dict):
            raise ValueError("invalid review call arguments")
        output.append({"id":ident,"type":"function","function":{"name":fn["name"],"arguments":args}})
    return output

def normalize_messages(messages):
    if not isinstance(messages,list) or not 1<=len(messages)<=45:
        raise ValueError("invalid review messages")
    output=[]
    for item in messages:
        if not isinstance(item,dict):
            raise ValueError("invalid review message")
        role=item.get("role")
        content=item.get("content")
        if role not in {"system","developer","user","assistant","tool"} or content is not None and not isinstance(content,str):
            raise ValueError("unsupported review role/content")
        if content is not None and len(content.encode())>48000:
            raise ValueError("review message too long")
        obj={"role":role,"content":content}
        if role=="assistant":
            actions=calls(item.get("tool_calls"),NAMES)
            if actions: obj["tool_calls"]=actions
        if role=="tool":
            ident=item.get("tool_call_id")
            if not isinstance(ident,str) or not ID.fullmatch(ident):
                raise ValueError("missing tool result link")
            obj["tool_call_id"]=ident
        output.append(obj)
    if len(json.dumps(output,ensure_ascii=False).encode())>MAX_BODY:
        raise ValueError("review snapshot too long")
    return output

def validate_request(request,snapshot):
    if set(request)!={"action","snapshot","messages","tool_names","tokens"} or request["snapshot"]!=snapshot:
        raise ValueError("invalid or stale native review request")
    names=request["tool_names"]
    tokens=request["tokens"]
    if not isinstance(names,list) or not names or any(not isinstance(n,str) or n not in NAMES for n in names) or len(set(names))!=len(names) or type(tokens) is not int or not 1<=tokens<=3000:
        raise ValueError("invalid review settings")
    return dict(messages=normalize_messages(request["messages"]),tools=[TOOLS[n] for n in names],max_tokens=tokens)

def sdk_message(msg,allow):
    def field(o,k,default=None):
        return o.get(k,default) if isinstance(o,dict) else getattr(o,k,default)
    actions=[]
    for row in field(msg,"tool_calls") or ():
        fn=field(row,"function")
        actions.append({"id":field(row,"id"),"function":{"name":field(fn,"name"),"arguments":field(fn,"arguments")}})
    content=field(msg,"content")
    if content is not None and (not isinstance(content,str) or len(content.encode())>18000):
        raise ValueError("invalid review content")
    out={"role":"assistant","content":content}
    actions=calls(actions,allow)
    if actions: out["tool_calls"]=actions
    if content is None and not actions: raise ValueError("empty review response")
    return out
