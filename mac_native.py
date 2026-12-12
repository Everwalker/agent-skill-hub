"""macOS trials. Only the trusted fixed-task scheduler supplies prompt and data."""
from contextlib import ExitStack, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import tempfile
import time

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


def run(h, home: Path, host: str, name: str, tag: str, prompt: str,
        input_text: str, expected: dict):
    root = trial.target(h, home, host)
    name = h.skill_name(name)
    raw = input_text.encode("utf-8")
    require(len(raw) <= MAX_BYTES and isinstance(expected, dict) and expected
            and prompt.strip() and not prompt.lstrip().startswith("-"), "invalid fixed task")
    json.loads(raw)
    prompt += (" If you consult any relevant procedure, read it in its own step first. "
               "Then separately read the input file again before computing the result.")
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
            # The CLI uses its own account, while skills come from the trial HOME.
            env["CODEX_HOME"] = str(Path.home()/".codex")
            argv = [client, "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check",
                    "--ephemeral", "--ignore-user-config", "--model","gpt-6.3-astra",
                    "-c",'model_reasoning_effort="low"',prompt+"\nRead task.json with cat task.json from this directory."]
        elif host == "hermes":
            env["HERMES_HOME"] = str(home/".hermes")
            argv = [client, "chat", "--oneshot", "--format", "stream-json", "--toolsets", "skills,file",
                    "-q", prompt + "\nRead task.json at " + str(task)]
            checkout=Path.home()/".hermes/hermes-agent"
            if home.parent==Path.home()/".hermes/profiles" and (checkout/"pm/environments.py").is_file():
                # Use the application's normal profile selection. Never copy any account data.
                env.update(HOME=str(Path.home()),HERMES_HOME=str(home),HERMES_DISABLE_LAZY_INSTALLS="1")
                argv[2:2]=["--ignore-user-config","--source","tool","--provider","openai-codex",
                           "--model","gpt-6.3-astra","--reasoning","low"]
                argv[1:1]=["--profile",home.name]
            elif (checkout/"pm/environments.py").is_file():
                from native_hermes_review import installed_python
                python=installed_python(checkout.resolve())
                env.update(PYTHONPATH=str(checkout),HERMES_DISABLE_LAZY_INSTALLS="1")
                argv=[python,"-B","-m","hermes_cli.main",*argv[1:]]
        else:
            # Antigravity discovers trial skills through the dedicated workspace.
            env["HOME"]=str(Path.home())
            result = home/"result.json"
            require(not os.path.lexists(result), "occupied result path")
            require(not os.path.lexists(home/".agents/hooks.json"),"unexpected trial hooks")
            stack.callback(result.unlink, missing_ok=True)
            argv = [client, "--output-format", "stream-json", "--sandbox", "--print",
                    prompt + "\nAlso write the identical JSON to result.json using write_file. Use read_file for every read."]
        output = _invoke(argv, work, env)
        if host == "antigravity":
            first=next((line for line in output.splitlines() if line.strip()),b"{}")
            session=json.loads(first).get("conversation_id")
            _create(stack,fixture/"trace",output)
            answer = within(home, "result.json").read_bytes()
            _create(stack, fixture/"result.json", answer)
            _create(stack, fixture/"task.json", within(home, "task.json").read_bytes())
            contract.update(conversation=session, input="task.json", result="result.json", stream=True)
        else:
            _create(stack, fixture/"trace", output)
        _create(stack, fixture/"contract.json", json.dumps(contract).encode())
        return trial.outcome(h, home, host, name, tag, fixture, "contract.json")
