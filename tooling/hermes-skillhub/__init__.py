"""Optional local Hermes tools. Never consume user_message or conversation_history."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock

from hermes_constants import get_hermes_home

PROMPT = ("新任务开始时按需用 skillhub_task_find 查技能，只传脱敏方法短语、通用类别和匿名编号，"
          "勿复制原文或标题。结束用同编号调用 skillhub_task_outcome，提醒不确定填 unknown，是否使用不确定时省略 used。")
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
    return (not os.getenv("SKILLHUB_NATIVE_REVIEW") and not home.is_symlink()
            and get_hermes_home().resolve() == home.resolve())


def register(ctx):
    root = Path(os.getenv("SKILLHUB_HERMES_REGISTRY", ""))
    if not root.is_absolute() or not default_profile():
        return
    root = root.resolve()
    cli = root / "skillctl"
    if not cli.is_file() or cli.is_symlink():
        return
    turns = {}
    lock = Lock()

    def session(session_id):
        return hashlib.sha256(("hermes:" + session_id).encode()).hexdigest()

    def prompt(*, session_id=None, turn_id=None, parent_session_id=None, **_):
        if not session_id or not turn_id or not default_profile():
            return
        sid = session(session_id)
        with lock:
            if parent_session_id != "":
                turns.pop(sid, None)
                return
            if len(turns) >= 128:
                turns.pop(next(iter(turns)))
            turns[sid] = turn_id
        return {"context": PROMPT}

    def tool(command, description, fields):
        name = "skillhub_" + command.replace("-", "_")
        required = list(fields)[:3]

        def handle(args, *, session_id=None, turn_id=None, **_):
            if not session_id or not turn_id or not default_profile() or cli.is_symlink():
                return ERROR
            sid = session(session_id)
            with lock:
                if turns.get(sid) != turn_id:
                    return ERROR
            if not isinstance(args, dict) or not set(required) <= args.keys() <= fields.keys():
                return ERROR
            for key, value in args.items():
                spec = fields[key]
                if spec["type"] == "boolean":
                    if not isinstance(value, bool):
                        return ERROR
                elif (not isinstance(value, str) or ("enum" in spec and value not in spec["enum"])
                      or ("pattern" in spec and not re.fullmatch(spec["pattern"], value))):
                    return ERROR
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
            try:
                result = subprocess.run(argv, cwd=root, input=summary, encoding="utf-8",
                                        capture_output=True, timeout=15, check=True)
                data = json.loads(result.stdout)
                return json.dumps(data, ensure_ascii=False)
            except (OSError, subprocess.SubprocessError, ValueError):
                return ERROR

        ctx.register_tool(name=name, toolset="skillhub", handler=handle,
                          schema={"name": name, "description": description,
                                  "parameters": {"type": "object", "properties": fields,
                                                 "required": required, "additionalProperties": False}})

    tool("task-find", "按脱敏任务类别和方法短语检索本机技能，用匿名任务编号关联反馈", FIND)
    tool("task-outcome", "反馈同一任务是否经用户重复提醒及最终结果", END)
    ctx.register_hook("pre_llm_call", prompt)
