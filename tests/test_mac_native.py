import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import auto_learn
import mac_native as native
import trial_rollout as trial

FAKE = r'''
import json, os, pathlib, shlex, subprocess, sys
P = pathlib.Path
host = P(sys.argv[0]).name
home = P.cwd() if host=="agy" else P.home()
args = sys.argv[1:]
assert "TEST_PRIVATE" not in os.environ and sys.stdin.read() == ""
assert "demo" not in args[-1] and "answer" not in args[-1]
task = P.cwd()/"task.json"
assert task.read_bytes() == b'{"n": 2}\n' and task.stat().st_mode & 0o777 == 0o400
assert not (task.parent/"contract.json").exists()
skill = home/(".hermes" if host=="hermes" else ".agents")/"skills/demo/SKILL.md"
answer = '{"answer":4}'
def emit(kind, **fields):
    print(json.dumps(dict(type=kind, session_id="one", **fields)))
if host == "codex":
    assert args[:-1] == ["exec","--json","--sandbox","read-only","--skip-git-repo-check","--ephemeral",
                        "--ignore-user-config","--model","gpt-6.3-astra","-c",'model_reasoning_effort="low"']
    emit("thread.started")
    for path in (skill,task):
        emit("item.completed",item=dict(type="command_execution",command="cat "+shlex.quote(str(path)),
             exit_code=0,aggregated_output=path.read_text()))
    emit("item.completed",item=dict(type="agent_message",text=answer))
    emit("turn.completed")
elif host == "hermes":
    assert args[:-1] == ["chat","--oneshot","--format","stream-json","--toolsets","skills,file","-q"]
    assert P(os.environ["HERMES_HOME"]) == home/".hermes"
    emit("system",subtype="init")
    for name,params,value in [
        ("skill_view",dict(name="demo"),json.dumps(dict(success=True,name="demo",skill_dir=str(skill.parent),content=skill.read_text()))),
        ("read_file",dict(path=str(task)),task.read_text())]:
        emit("tool_use",name=name,tool_call_id=name,input=params)
        emit("tool_result",name=name,tool_call_id=name,is_error=False,output=value)
    emit("result",exit_code=0,text=answer)
else:
    assert args[:-1] == ["--output-format","stream-json","--sandbox","--print"] and P.cwd()==home
    sid="12345678-1234-1234-1234-123456789abc"
    def send(event,**kw):
        print(json.dumps(dict(event=event,**kw)))
    send("init",conversation_id=sid,init=dict(cwd=str(home)))
    for idx,path in enumerate((skill,task,home/"result.json")):
        name="read_file" if idx<2 else "write_file"
        for state in ("ACTIVE","DONE"):
            send("step_update",step_update=dict(conversation_id=sid,step_index=idx,state=state,
                tool_name=name,tool_info=dict(name=name,parameters={"Path":str(path)},output="Read complete")))
    P("result.json").write_text(answer)
    send("result",result=dict(conversation_id=sid if args[-1].startswith("Compute") else "other",
        status="SUCCESS",num_turns=1,response=answer))
'''


class NativeTest(unittest.TestCase):
    def test_scoped_model_and_observer_preflight(self):
        import mac_native
        from unittest.mock import patch
        with patch.dict(os.environ,SKILLHUB_AGY_MODEL="test-high"):
            self.assertEqual(mac_native.antigravity_model(),["--model","test-high"])
            os.environ["SKILLHUB_AGY_MODEL"]="--settings"
            with self.assertRaises(ValueError):
                mac_native.antigravity_model()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            client=root/"hermes"
            client.write_text("Hermes Auto Review observer missing or mismatched")
            with self.assertRaises(ValueError):
                mac_native.check_observer(client,root)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.base), TEST_PRIVATE="secret")
        env.start()
        self.addCleanup(env.stop)
        self.h = auto_learn.registry()
        self.h.ROOT = self.base/"registry"
        self.h.ROOT.mkdir()
        (self.base/".local/bin").mkdir(parents=True)

    def prepare(self, host, home=None):
        home = home or self.base/host
        home.mkdir(mode=0o700, parents=True)
        marker = home/".skillhub-trial-home.json"
        marker.write_text(json.dumps(dict(version=1, host=host)))
        marker.chmod(0o600)
        root = trial.target(self.h, home, host)
        (root/"demo").mkdir(parents=True)
        (root/"demo/SKILL.md").write_text("Double the number.")
        digest = self.h.digest(self.h.collect_dir(root/"demo"))
        (root/".hub-demo.json").write_text(json.dumps(dict(tag="v1", package_sha256=digest)))
        with trial.ledger(self.h) as db:
            db.execute("INSERT INTO native_trials VALUES (?,?,?,?,?,NULL,1)",
                       (trial.key(root,host),"demo","v1",digest,"installed"))
        client = self.base/".local/bin"/native._CLIENT[host]
        client.write_text("#!"+sys.executable+"\n"+FAKE)
        client.chmod(0o700)
        return home

    def invoke(self, home, prompt="Compute"):
        return native.run(self.h, home, home.name, "demo", "v1", prompt, '{"n": 2}\n', {"answer":4})

    def test_gateway_serves_only_for_trial_and_recovers_after_interrupt(self):
        home=self.base/".hermes/profiles/skillhub-pilot"
        home.mkdir(parents=True)
        marker=home/"gateway.parked"
        lease=home/".skillhub-parked-during-trial"
        marker.touch()
        def roster(*args):
            return json.dumps(dict(pid=12,gateway_state="running",served_profiles=
                                   ["default"]+([] if marker.exists() else [home.name]))).encode()
        with patch.object(Path,"read_bytes",roster):
            with self.assertRaises(TimeoutError),native.hermes_window(home):
                self.assertFalse(marker.exists())
                self.assertTrue(lease.exists())
                raise TimeoutError()
            self.assertTrue(marker.exists())
            marker.rename(lease)
            native.restore_parked(home)
            self.assertTrue(marker.exists())
            self.assertFalse(lease.exists())

    def test_profile_without_source_checkout(self):
        home=self.prepare("hermes",self.base/".hermes/profiles/skillhub-pilot")
        with patch.object(native,"hermes_window") as window, patch.object(
                native,"_invoke",side_effect=TimeoutError) as invoke:
            with self.assertRaises(TimeoutError):
                native.run(self.h,home,"hermes","demo","v1","Compute",'{"n":2}',{"answer":4})
            window.assert_called_once_with(home)
            argv,_,env=invoke.call_args.args
            self.assertEqual(argv[1:4],["--profile",home.name,"chat"])
            self.assertEqual(env["HERMES_HOME"],str(home))

    def test_parallel_reads_do_not_prove_reuse(self):
        home=self.prepare("antigravity")
        original=native._invoke
        def overlap(*args):
            trace,pid=original(*args)
            rows=trace.splitlines()
            rows[2],rows[3]=rows[3],rows[2]
            return b"\n".join(rows),pid
        with patch.object(native,"_invoke",side_effect=overlap):
            with self.assertRaisesRegex(ValueError,"did not prove"):
                self.invoke(home)

    def test_launch_budget_boundary(self):
        home = self.prepare("antigravity")
        hooks = home/".agents/hooks.json"
        hooks.write_text("keep")
        calls = []
        def launch():
            return native.run(self.h, home, home.name, "demo", "v1", "Compute",
                              '{"n": 2}\n', {"answer":4}, before_launch=lambda: calls.append("budget"))
        with patch.object(native, "_invoke", side_effect=TimeoutError) as invoke:
            with self.assertRaises(ValueError):
                launch()
            self.assertEqual(calls, [])
            hooks.unlink()
            with self.assertRaises(TimeoutError):
                launch()
            invoke.assert_called_once()
            self.assertEqual(calls, ["budget"])

    def test_legacy_single_host_waits_for_mac_receipt(self):
        home = self.prepare("codex")
        self.invoke(home)
        args = self.h, home, home.name
        meta = dict(name="demo", version="2", maturity="verified", package_sha256="new")
        catalog = self.h.ROOT/"catalog"
        catalog.mkdir()
        (catalog/"demo.json").write_text(json.dumps(meta))
        (trial.q.state(self.h)/"mac.lock").touch()
        with patch.object(self.h, "snapshot", return_value=(meta, {}, None)):
            self.assertEqual(trial.reconcile(*args), [])
            with trial.ledger(self.h) as db:
                db.execute("CREATE TABLE mac_verified(skill,tag,trial_tag,digest,verified)")
                db.execute("INSERT INTO mac_verified VALUES ('demo','skill-demo-2','v1','new',1)")
            self.assertEqual(trial.reconcile(*args)[0]["status"], "promoted")

    def test_host_expiry_preserves_manual_changes(self):
        home = self.prepare("codex")
        args = self.h, home, home.name
        skill = trial.target(*args)/"demo/SKILL.md"
        skill.write_text("manual edit")
        rows = trial.reconcile(*args, now=11, ttl_seconds=10, per_host=True)
        self.assertIn("blocked", rows[0]["status"])
        self.assertEqual(skill.read_text(), "manual edit")

    def test_partial_expiry_releases_legacy_slots(self):
        homes = [self.prepare(host) for host in trial.HOSTS]
        for home in homes[:2]:
            self.invoke(home)
        for home in reversed(homes):
            rows = trial.reconcile(self.h, home, home.name, now=11, ttl_seconds=10)
            self.assertEqual([r["status"] for r in rows], ["expired"])

    def test_host_failure_preserves_verified_and_expires_unknown(self):
        good, bad, unknown = [self.prepare(host) for host in trial.HOSTS]
        self.invoke(good)
        result = native.run(self.h, bad, bad.name, "demo", "v1", "Compute", '{"n": 2}\n', {"answer":5})
        self.assertEqual(result["status"], "withdrawn")
        self.assertEqual(trial.stage(self.h, good, good.name, per_host=True), [])
        self.assertTrue((trial.target(self.h,good,good.name)/"demo/SKILL.md").exists())
        rows = trial.reconcile(self.h, unknown, unknown.name, now=11, ttl_seconds=10, per_host=True)
        self.assertEqual(rows[0]["status"], "expired")
        with trial.ledger(self.h) as db:
            self.assertEqual(db.execute("SELECT status FROM native_trials WHERE outcome='verified'").fetchone()[0],
                             "installed")

    def test_three_native_receipts(self):
        for host in trial.HOSTS:
            with self.subTest(host=host):
                home = self.prepare(host)
                self.assertEqual(self.invoke(home)["status"], "verified")
                for path in ("task.json","result.json",".agents/hooks.json"):
                    self.assertFalse((home/path).exists())

    def test_wrong_session_and_existing_hooks(self):
        home = self.prepare("antigravity")
        with self.assertRaises(ValueError):
            self.invoke(home,"No marker")
        hooks = home/".agents/hooks.json"
        hooks.write_text("keep")
        with self.assertRaisesRegex(ValueError,"unexpected trial hooks"):
            self.invoke(home)
        self.assertEqual(hooks.read_text(),"keep")
        self.assertFalse((home/"task.json").exists())

    def test_busy_and_timeout_leave_no_trial_files(self):
        home = self.prepare("antigravity")
        fd = os.open(home, os.O_RDONLY)
        try:
            native.fcntl.flock(fd, native.fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.invoke(home)
        finally:
            os.close(fd)
        with patch.object(native, "_TIMEOUT", 0), self.assertRaisesRegex(ValueError, "timed out"):
            self.invoke(home)
        for path in ("task.json", "result.json", ".agents/hooks.json"):
            self.assertFalse((home/path).exists())

    def test_modified_input_cannot_pass(self):
        home = self.prepare("codex")
        client = self.base/".local/bin/codex"
        with client.open("a") as stream:
            stream.write('task.chmod(0o600)\ntask.write_text("{}")\n')
        self.assertEqual(self.invoke(home)["status"], "withdrawn")
