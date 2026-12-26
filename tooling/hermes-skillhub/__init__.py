"""Optional local Hermes tools. Never consume user_message or conversation_history."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock

from hermes_constants import get_hermes_home

PROMPT = ("每个已授权、非敏感、可复用的独立新任务开始时调用 skillhub_task_find 查技能；简单闲聊或无关任务跳过，失败不重复调用，只传脱敏方法短语、通用类别和匿名编号，"
          "勿复制原文或标题。无匹配也要如实记录；结束用同编号调用 skillhub_task_outcome，提醒不确定填 unknown，是否使用不确定时省略 used。"
          "成功验证新颖可复用的低风险纯文本方法后，在最终答复前主动调用 skillhub_task_save 一次，"
          "只提交脱敏方法和验证依据，不含对话、路径、身份、凭据或私有数据。暂存不代表已保存或发布。")
SAVE = {key: {"type": "string"} for key in ("name", "description", "goal", "verification")}
SAVE["name"].update(pattern="^[a-z0-9]+(?:-[a-z0-9]+)*$", maxLength=55)
SAVE["description"]["minLength"] = 20
SAVE["verification"]["minLength"] = 18
for key in ("steps", "applies_when", "does_not_apply"):
    SAVE[key] = {"type": "array", "items": {"type": "string"},
                 "minItems": 2 if key == "steps" else 1, "maxItems": 8 if key == "steps" else 4}


def valid_note(note):
    if note["name"].startswith("learned-"):
        return False
    values = [item for key, value in note.items() if key != "name"
              for item in (value if isinstance(value, list) else [value])]
    return (len("\n".join(values)) <= 4000 and
            all(v.strip() and not re.search(r"[\x00-\x1f@/\\]|(?i:bearer |sk-|https?:)", v)
                for v in values))


def dispatch_turn(session_id):
    # Hermes tools.calls only passes turn_id directly to execute_code.
    try:
        from approval.context import _approval_session_id, _approval_turn_id
        if _approval_session_id.get() == session_id:
            return _approval_turn_id.get()
    except (ImportError, LookupError):
        pass
    return None

ERROR = '{"error":"SkillHub unavailable or invalid input"}'
TOKEN = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{0,31}$"}
FIND = {"task_id": TOKEN, "category": TOKEN,
        "summary": {"type": "string", "maxLength": 80, "description": "脱敏方法短语，禁止原文和个人信息"},
        "memory_conflict": {"type": "boolean"}, "missing_tools": {"type": "boolean"},
        "excluded": {"type": "boolean"},
        "selection": {"type": "string", "enum": ["automatic", "named", "synthetic"]}}
END = {"task_id": TOKEN,
       "reminded": {"type": "string", "enum": ["yes", "no", "unknown", "not_applicable"]},
       "outcome": {"type": "string", "enum": ["success", "failure", "unknown", "skipped"]},
       "used": {"type": "boolean"}}


def default_profile():
    home = Path.home() / ".hermes"
    return (not os.getenv("SKILLHUB_NATIVE_REVIEW") and not os.getenv("SKILLHUB_HERMES_DISABLED")
            and not home.is_symlink()
            and get_hermes_home().resolve() == home.resolve())


def register(ctx):
    override = os.getenv("SKILLHUB_HERMES_REGISTRY")
    if override is None:
        manifest = getattr(ctx, "manifest", None)
        if (getattr(manifest, "source", None) != "user" or manifest.name != "hermes-skillhub"
                or Path(manifest.path).resolve() != Path.home().resolve() / ".hermes/plugins/hermes-skillhub"):
            return
        root = Path.home() / "Library/Application Support/AgentSkillHub/OpenViking/registry"
    else:
        root = Path(override)
    if not root.is_absolute() or not default_profile():
        return
    root = root.resolve()
    cli = root / "skillctl"
    if not cli.is_file() or cli.is_symlink():
        return
    turns = {}  # session hash -> (turn id, pending save, outcomes by task)
    lock = Lock()

    def session(session_id):
        return hashlib.sha256(("hermes:" + session_id).encode()).hexdigest()

    def local_cli(sender_id=""):
        # The agent surface collapses tool and oneshot into cli. Read the bound
        # launch policy and route, never client labels or process environment.
        try:
            from gateway.owner_identity import host_owner_subject
            from gateway.session_context import bound_session_env
            owner = host_owner_subject()
            return (ctx.session_source() in ("cli", "oneshot")
                    and bound_session_env("HERMES_SESSION_PLATFORM") == "local"
                    and owner and sender_id in ("", owner)
                    and bound_session_env("HERMES_SESSION_USER_ID") == owner
                    and bound_session_env("HERMES_SESSION_ACTOR_ID") == owner
                    and not ctx.in_delegated_child(include_subprocesses=True)
                    and not ctx.fork_origin() and not ctx.turn_origin())
        except (ImportError, AttributeError, LookupError, OSError):
            return False

    def prompt(*, session_id=None, turn_id=None, parent_session_id=None, platform=None, sender_id=None, **_):
        if not session_id or not turn_id or not default_profile():
            return
        sid = session(session_id)
        with lock:
            if platform != "cli" or parent_session_id != "" or not local_cli(sender_id):
                turns.pop(sid, None)
                return
            if sid not in turns and len(turns) >= 128:
                turns.pop(next(iter(turns)))
            if turns.get(sid, (None,))[0] != turn_id:
                turns[sid] = (turn_id, None, {})
        return {"context": PROMPT}

    def run(argv, summary):
        if not default_profile() or cli.is_symlink():
            return ERROR
        try:
            result = subprocess.run(argv, cwd=root, input=summary, encoding="utf-8",
                                    capture_output=True, timeout=15, check=True)
            data = json.loads(result.stdout)
            return json.dumps(data, ensure_ascii=False)
        except (OSError, subprocess.SubprocessError, ValueError):
            return ERROR
    def finish(*, session_id=None, turn_id=None, completed=None, failed=None,
               interrupted=None, platform=None, turn_exit_reason="", **_):
        if not session_id or not turn_id:
            return
        sid = session(session_id)
        with lock:
            if turns.get(sid, (None,))[0] != turn_id:
                return
            _, payload, outcomes = turns.pop(sid)
        if (platform != "cli" or not local_cli() or completed is not True or failed is not False or interrupted is not False
                or not str(turn_exit_reason).startswith("text_response(")):
            return
        for argv in outcomes.values():
            data = json.loads(run(argv, ""))
            if not isinstance(data, dict) or "error" in data or data.get("ok") is False:
                logging.getLogger(__name__).warning("SkillHub task-outcome failed")
        if payload is None:
            return
        digest = hashlib.sha256(turn_id.encode()).hexdigest()
        result = run([sys.executable, "-E", "-s", str(cli), "task-save", "--agent", "hermes",
                      "--session", sid, "--turn", digest], payload)
        data = json.loads(result)
        if not isinstance(data, dict) or "error" in data or data.get("ok") is False:
            logging.getLogger(__name__).warning("SkillHub task-save failed")

    def tool(command, description, fields):
        name = "skillhub_" + command.replace("-", "_")
        required = list(fields) if fields is SAVE else list(fields)[:3]

        def handle(args, *, session_id=None, turn_id=None, turn_origin=None, platform="cli", **_):
            if turn_origin or platform != "cli" or not local_cli():
                return ERROR
            if turn_id is None:
                turn_id = dispatch_turn(session_id)
            if not session_id or not turn_id or not default_profile() or cli.is_symlink():
                return ERROR
            sid = session(session_id)
            with lock:
                if turns.get(sid, (None,))[0] != turn_id:
                    return ERROR
            if not isinstance(args, dict) or not set(required) <= args.keys() <= fields.keys():
                return ERROR
            for key, value in args.items():
                spec = fields[key]
                if spec["type"] == "boolean":
                    if not isinstance(value, bool):
                        return ERROR
                elif spec["type"] == "array":
                    if (not isinstance(value, list) or not spec["minItems"] <= len(value) <= spec["maxItems"]
                            or not all(isinstance(item, str) for item in value)):
                        return ERROR
                elif (not isinstance(value, str) or not spec.get("minLength", 1) <= len(value) <= spec.get("maxLength", 4000) or ("enum" in spec and value not in spec["enum"])
                      or ("pattern" in spec and not re.fullmatch(spec["pattern"], value))):
                    return ERROR
            if fields is SAVE:
                if not valid_note(args):
                    return ERROR
                with lock:
                    if turns.get(sid, ())[:2] != (turn_id, None):
                        return ERROR
                    turns[sid] = (turn_id, json.dumps(args, ensure_ascii=False), turns[sid][2])
                return '{"status":"pending_turn_completion"}'
            argv = [sys.executable, "-E", "-s", str(cli), command, "--agent", "hermes",
                    "--session", sid, "--task-id", args["task_id"]]
            summary = args.get("summary", "")
            if command == "task-find":
                if not summary.strip() or not re.fullmatch(r"[\w ，、。-]{1,80}", summary):
                    return ERROR
                argv.extend(["--category", args["category"]])
                for flag in ("memory_conflict", "missing_tools", "excluded"):
                    if args.get(flag):
                        argv.append("--" + flag.replace("_", "-"))
                if "selection" in args:
                    argv.extend(["--selection", args["selection"]])
            else:
                argv.extend(["--reminded", args["reminded"], "--outcome", args["outcome"]])
                if "used" in args:
                    argv.extend(["--used", "yes" if args["used"] else "no"])
                with lock:
                    state = turns.get(sid)
                    if not state or state[0] != turn_id:
                        return ERROR
                    outcomes = state[2]
                    if args["task_id"] not in outcomes and len(outcomes) >= 128:
                        return ERROR
                    outcomes[args["task_id"]] = argv
                return '{"status":"pending_turn_completion"}'
            return run(argv, summary)

        ctx.register_tool(name=name, toolset="skillhub", handler=handle, default_platforms=("cli",),
                          schema={"name": name, "description": description,
                                  "parameters": {"type": "object", "properties": fields,
                                                 "required": required, "additionalProperties": False}})

    tool("task-find", "按脱敏任务类别和方法短语检索本机技能，用匿名任务编号关联反馈", FIND)
    tool("task-outcome", "暂存同一任务是否经用户重复提醒及最终结果", END)
    tool("task-save", "暂存一条已验证的脱敏方法，名称用小写英文短横线且省略 learned-，成功结束后提交审核", SAVE)
    ctx.register_hook("pre_llm_call", prompt)
    ctx.register_hook("on_session_end", finish)
