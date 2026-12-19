"""macOS trials. Only the trusted fixed-task scheduler supplies prompt and data."""
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import time

from evaluation_contracts import MAX_BYTES, require, within
import trial_rollout as trial

_TIMEOUT = 180
_CLIENT = {"codex": "codex", "hermes": "hermes", "antigravity": "agy"}


def check_observer(client,home):
    """Fail before unpausing a pilot when the installed launcher's observer changed."""
    if not client.is_file() or client.stat().st_size>256_000:
        return
    launcher=client.read_bytes()
    if b"Hermes Auto Review observer missing or mismatched" not in launcher:
        return
    for rel in ("plugin.yaml","__init__.py"):
        path=home/"plugins/hermes-auto-review"/rel
        require(path.resolve()==path and path.is_file() and path.stat().st_size<=2_000_000
                and hashlib.sha256(path.read_bytes()).hexdigest().encode() in launcher,
                "pilot observer differs from the installed Hermes launcher")


def antigravity_model():
    name=os.environ.get("SKILLHUB_AGY_MODEL")
    if not name:
        return []
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}",name),"invalid Antigravity model name")
    return ["--model",name]


def restore_parked(home):
    lease=home/".skillhub-parked-during-trial"
    marker=home/"gateway.parked"
    if os.path.lexists(lease):
        require(lease.is_file() and not lease.is_symlink() and lease.stat().st_size==0,
                "invalid trial parking marker")
        if not os.path.lexists(marker):
            lease.rename(marker)
        elif marker.is_file() and not marker.is_symlink():
            lease.unlink()


@contextmanager
def hermes_window(home,timeout=50):
    """A multiplexing gateway must serve the dedicated profile for one shot only."""
    require(home==Path.home()/".hermes/profiles/skillhub-pilot" and not home.is_symlink(),
            "unexpected trial profile")
    marker=home/"gateway.parked"
    lease=home/".skillhub-parked-during-trial"
    require(marker.is_file() and not marker.is_symlink() and marker.stat().st_size==0
            and not os.path.lexists(lease),"pilot is not parked")
    state=home.parent.parent/"gateway_state.json"
    def roster():
        status=json.loads(state.read_bytes())
        require(status.get("gateway_state")=="running" and "default" in status.get("served_profiles",[]),
                "default Hermes gateway unavailable")
        return status["pid"],home.name in status["served_profiles"]
    pid,served=roster()
    require(not served,"pilot already served")
    def wait_for(active):
        deadline=time.monotonic()+timeout
        while roster()!=(pid,active):
            require(time.monotonic()<deadline,"Hermes profile transition timed out")
            time.sleep(0.5)
    marker.rename(lease)
    try:
        wait_for(True)
        yield
    finally:
        restore_parked(home)
        wait_for(False)


class NotStarted(OSError):
    """The OS did not start the child, so an execution reservation is refundable."""


def _invoke(argv, cwd, env):
    deadline = time.monotonic() + _TIMEOUT
    data = bytearray()
    try:
        process=subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True, umask=0o077)
    except OSError as exc:
        raise NotStarted("native executable unavailable") from exc
    with process as child, selectors.DefaultSelector() as events:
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
    return bytes(data),process.pid


def _create(stack, path, data, mode=0o600):
    with path.open("xb") as stream:
        stack.callback(path.unlink, missing_ok=True)
        os.fchmod(stream.fileno(), mode)
        stream.write(data)


def run(h, home: Path, host: str, name: str, tag: str, prompt: str,
        input_text: str, expected: dict, *, before_launch=None):
    root = trial.target(h, home, host)
    name = h.skill_name(name)
    raw = input_text.encode("utf-8")
    require(len(raw) <= MAX_BYTES and isinstance(expected, dict) and expected
            and prompt.strip() and not prompt.lstrip().startswith("-"), "invalid fixed task")
    json.loads(raw)
    original_prompt = prompt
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
            if home.parent==Path.home()/".hermes/profiles":
                # Use the application's normal profile selection. Never copy any account data.
                check_observer(client,home)
                stack.enter_context(hermes_window(home))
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
            argv = [client, *antigravity_model(), "--output-format", "stream-json", "--sandbox", "--print",
                    prompt + "\nAlso write the identical JSON to result.json using write_file. Use read_file for every read."]
        undo=before_launch() if before_launch is not None else None
        run_id=getattr(undo,"run_id",None)
        proof=None
        if run_id:
            import host_policy
            actual=host_policy.contract_digest(original_prompt,input_text,expected)
            with trial.ledger(h) as db:
                run=db.execute("SELECT basis FROM mac_host_runs WHERE run_id=?",(run_id,)).fetchone()
                if not run or (run[0]=="fixed" and actual!=host_policy.bank_digest(db,tag,row[0])):
                    undo()
                    raise ValueError("native task differs from registered bank")
        try:
            output,pid = _invoke(argv, work, env)
        except NotStarted:
            if undo is not None:
                undo()
            raise
        if run_id:
            # Only completed, successful child processes produce a usable execution record.
            with trial.ledger(h) as db:
                db.execute("INSERT INTO mac_native_executions VALUES(?,?,?,?)",
                           (run_id,pid,hashlib.sha256(output).hexdigest(),actual))
            proof=((run_id,undo.started),original_prompt)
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
        return trial.outcome(h, home, host, name, tag, fixture, "contract.json", managed=proof)
