"""macOS trials. Only the trusted fixed-task scheduler supplies prompt and data."""
from contextlib import ExitStack, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time

import antigravity_trial_receipt as receipt
from evaluation_contracts import MAX_BYTES, require, within
import trial_rollout as trial

_TIMEOUT = 180
_CLIENT = {"codex": "codex", "hermes": "hermes", "antigravity": "agy"}


def _invoke(argv, cwd, env):
    deadline = time.monotonic() + _TIMEOUT
    data = bytearray()
    with selectors.DefaultSelector() as events, subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True, umask=0o077) as child:
        try:
            events.register(child.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                require(left > 0 and events.select(left), "native trial timed out")
                block = os.read(child.stdout.fileno(), 65536)
                if not block:
                    break
                data.extend(block)
                require(len(data) <= MAX_BYTES, "native trace oversized")
            require(child.wait(timeout=max(0, deadline-time.monotonic())) == 0, "native trial failed")
        except subprocess.TimeoutExpired:
            raise ValueError("native trial timed out") from None
        finally:
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
    return bytes(data)


def _create(stack, path, data, mode=0o600):
    with path.open("xb") as stream:
        stack.callback(path.unlink, missing_ok=True)
        os.fchmod(stream.fileno(), mode)
        stream.write(data)


def _hooks(stack, home, fixture, installed, tag):
    nonce = secrets.token_hex(16)
    config = fixture/"binding.json"
    binding = dict(workspace=str(home), installed=str(installed), input="task.json",
                   result="result.json", tag=tag, bind_nonce=nonce)
    _create(stack, config, json.dumps(binding).encode())
    # The native hook schema takes one command string. Only trusted paths, no task text.
    command = shlex.join([sys.executable, "-B", str(Path(receipt.__file__).resolve()),
                          str(config), str(fixture/"trace")])
    hooks = {event: [dict(type="command", command=command, timeout=10)]
             for event in ("SessionStart", "PreInvocation", "PostToolUse", "Stop")}
    _create(stack, home/".agents/hooks.json", json.dumps(hooks).encode())
    return nonce


def run(h, home: Path, host: str, name: str, tag: str, prompt: str,
        input_text: str, expected: dict):
    root = trial.target(h, home, host)
    name = h.skill_name(name)
    raw = input_text.encode("utf-8")
    require(len(raw) <= MAX_BYTES and isinstance(expected, dict) and expected
            and prompt.strip() and not prompt.lstrip().startswith("-"), "invalid fixed task")
    json.loads(raw)
    with ExitStack() as stack:
        lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with trial.ledger(h) as db:
            row = db.execute("SELECT digest FROM native_trials WHERE target=? AND skill=? AND tag=? "
                             "AND status='installed' AND outcome IS NOT 'failed'",
                             (trial.key(root, host), name, tag)).fetchone()
        require(row, "inactive native trial")
        trial.verify_installed(h, root, name, tag, row[0])
        fixture = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        require(not fixture.is_relative_to(home), "trial evidence inside home")
        work = home if host == "antigravity" else fixture/"work"
        if work != home:
            work.mkdir(mode=0o700)
        task = work/"task.json"
        _create(stack, task, raw, 0o400)
        check = dict(kind="sha256", file="work/task.json" if work != home else "task.json",
                     expected=hashlib.sha256(raw).hexdigest())
        contract = dict(skill=name, tag=tag, package_sha256=row[0], trace="trace",
                        checks=[check], expected=expected)
        scratch = fixture/"tmp"
        scratch.mkdir(mode=0o700)
        env = dict(HOME=str(home), TMPDIR=str(scratch), PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
                   LANG="en_US.UTF-8", PYTHONDONTWRITEBYTECODE="1")
        client = Path.home()/".local/bin"/_CLIENT[host]
        if host == "codex":
            env["CODEX_HOME"] = str(home/".codex")
            argv = [client, "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check",
                    "--ephemeral", prompt+"\nRead task.json with cat task.json from this directory."]
        elif host == "hermes":
            env["HERMES_HOME"] = str(home/".hermes")
            argv = [client, "chat", "--oneshot", "--format", "stream-json", "--toolsets", "skills,file",
                    "-q", prompt + "\nRead task.json at " + str(task)]
        else:
            result = home/"result.json"
            require(not os.path.lexists(result), "occupied result path")
            nonce = _hooks(stack, home, fixture, root/name/"SKILL.md", tag)
            stack.callback(result.unlink, missing_ok=True)
            argv = [client, "--sandbox", "--print",
                    prompt + "\nAlso write the identical JSON to result.json. [trial:" + nonce + "]"]
        output = _invoke(argv, work, env)
        if host == "antigravity":
            session = within(fixture, "trace.binding").read_text().strip()
            answer = within(home, "result.json").read_bytes()
            require(isinstance(json.loads(output), dict) and output.strip() == answer.strip(),
                    "unbound native answer")
            _create(stack, fixture/"result.json", answer)
            _create(stack, fixture/"task.json", within(home, "task.json").read_bytes())
            contract.update(conversation=session, input="task.json", result="result.json")
        else:
            _create(stack, fixture/"trace", output)
        _create(stack, fixture/"contract.json", json.dumps(contract).encode())
        return trial.outcome(h, home, host, name, tag, fixture, "contract.json")
