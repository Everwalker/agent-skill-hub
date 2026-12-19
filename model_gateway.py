"""Narrow, owner-managed OpenViking VLM gateway over a local Unix socket."""
import argparse
from contextlib import contextmanager, redirect_stdout
import errno
import fcntl
import json
import os
import ipaddress
from pathlib import Path
import re
import socket
from socketserver import BaseRequestHandler, UnixStreamServer
import stat
import sys
import time
import urllib.parse

from hub_v3 import Offline
from learner_state import offline, offline_reason
import urllib.error

LIMIT = 262144
TIMEOUT = 110
MAX_SNAPSHOT = 128
# Each adapter's actual egress must be reviewed before adding it here.
ROUTES = {("openai-codex", "https://chatgpt.com/backend-api/codex")}
# Loopback OpenAI-compatible servers need no remote egress review beyond the localhost bind.
LOCAL_PROVIDERS = {"omlx", "openai", "openai-compatible", "vllm", "lmstudio", "local"}
# Reviewed HTTPS providers may only use a clean versioned base, never a redirected path.
HTTPS_PROVIDERS = {"openai", "openai-compatible", "deepseek", "anthropic", "qwen"}
HTTPS_BASES = ("/v1", "/api/v1")
# A loopback server may only be asked for a chat or responses completion, never an arbitrary subpath.
LOCAL_BASES = ("/v1", "/v1/chat/completions", "/v1/responses")

def loopback_host(host):
    """True for localhost or a literal loopback address, the same rule hub_v3.json_oracle uses."""
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return address.is_loopback


def reviewed(provider, api_base):
    """True for the reviewed Codex route, loopback servers, and reviewed HTTPS bases only."""
    if (provider, api_base) in ROUTES:
        return True
    parsed = urllib.parse.urlsplit(api_base)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    if provider in LOCAL_PROVIDERS and parsed.scheme == "http":
        return (loopback_host(parsed.hostname) and parsed.port is not None
                and parsed.path in LOCAL_BASES)
    if provider in HTTPS_PROVIDERS and parsed.scheme == "https":
        return bool(parsed.hostname) and parsed.path in HTTPS_BASES
    return False


def checked_socket(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or len(os.fsencode(path)) > 100:
        raise ValueError("socket path must be short and absolute")
    return path


def policy_at(path):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("policy path must be absolute")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o037:
            raise ValueError("policy must be a gateway-owned file with mode 0640 or stricter")
        data = json.load(f)
    if not isinstance(data, dict) or set(data) != {"version", "socket", "account", "allow"}:
        raise ValueError("invalid model gateway policy")
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("unsupported model gateway policy")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data["account"]):
        raise ValueError("invalid OpenViking account")
    path = checked_socket(data["socket"])
    allowed = set()
    for route in data["allow"]:
        if set(route) != {"provider", "api_base"}:
            raise ValueError("invalid allowed route")
        allowed.add((route["provider"], route["api_base"]))
    if not allowed or not all(reviewed(provider, api_base) for provider, api_base in allowed):
        raise ValueError("provider route is not reviewed")
    return path, data["account"], allowed


def read_message(sock, timeout):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) <= LIMIT:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("gateway message deadline exceeded")
        sock.settimeout(remaining)
        part = sock.recv(min(65536, LIMIT + 1 - len(buf)))
        if not part:
            answer = json.loads(buf)
            if not isinstance(answer, dict):
                raise ValueError("gateway message must be an object")
            return answer
        buf.extend(part)
    raise ValueError("gateway message is too large")


def encode_message(value):
    data = json.dumps(value, ensure_ascii=False).encode()
    if len(data) > LIMIT:
        raise ValueError("gateway message is too large")
    return data


class RouteChanged(ValueError):
    pass


class ProviderRejected(ValueError):
    pass


def operation(account, allowed, request, resolver=None, completion=None, tool_completion=None):
    if request == {"action": "resolve"}:
        action = "resolve"
    elif set(request) == {"action", "snapshot", "system", "tokens", "input"} and request["action"] == "complete":
        action = "complete"
        if (not isinstance(request["snapshot"], str) or len(request["snapshot"]) > MAX_SNAPSHOT
            or not isinstance(request["system"], str)
            or type(request["tokens"]) is not int or not 1 <= request["tokens"] <= 5000):
            raise ValueError("invalid completion request")
    elif request.get("action")=="review_complete":
        action="review_complete"
    else:
        raise ValueError("invalid gateway operation")

    if resolver is None:
        from ov_vlm_bridge import selected
        home = Path.home() / ".openviking"
        profile = json.loads((home / "ovcli.conf").read_text())
        cfg, snapshot = selected(profile, home / "ov.conf", account)
    else:
        cfg, snapshot = resolver(account)
    if (cfg.provider, cfg.api_base) not in allowed:
        raise ProviderRejected("active provider is outside the gateway policy")
    if not isinstance(cfg.model, str) or not cfg.model:
        raise ValueError("active model unavailable")
    if action == "resolve":
        return {"model": cfg.model, "snapshot": snapshot}
    if request["snapshot"] != snapshot:
        raise RouteChanged("OpenViking VLM changed")
    if action=="review_complete":
        from native_review_protocol import validate_request
        args=validate_request(request,snapshot)
        if tool_completion is None:
            from ov_vlm_bridge import complete_review
            tool_completion=complete_review
        try:
            return {"message":tool_completion(cfg,args)}
        except (json.JSONDecodeError,KeyError,IndexError):
            raise offline("review_contract") from None
    if completion is None:
        from ov_vlm_bridge import complete
        completion = complete
    return {"value": completion(cfg, request)}


class Handler(BaseRequestHandler):
    def handle(self):
        try:
            request = read_message(self.request, 5)
            with redirect_stdout(sys.stderr):
                reply = self.server.perform(request)
            data = encode_message(reply)
        except Exception as exc:
            reason = "gateway_unavailable"
            if isinstance(exc, RouteChanged):
                reason = "route_changed"
            elif isinstance(exc, (ProviderRejected, urllib.error.HTTPError)):
                reason = "provider_rejected"
            elif isinstance(exc, (TimeoutError, Offline)):
                reason = offline_reason(exc)
            data = encode_message({"unavailable": True, "reason": reason})
        try:
            self.request.settimeout(5)
            self.request.sendall(data)
        except OSError:
            pass


class GatewayFollow:
    """Worker client: this side needs no OpenViking runtime or admin key."""
    def __init__(self, path):
        self.path = checked_socket(path)
        self.route = self.call({"action": "resolve"})
        self.model = self.route.get("model")
        if not isinstance(self.model, str) or not self.model or not isinstance(self.route.get("snapshot"), str):
            raise offline("gateway_unavailable")

    def call(self, body, timeout=TIMEOUT):
        try:
            wire = encode_message(body)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(min(5, timeout))
                sock.connect(os.fspath(self.path))
                sock.sendall(wire)
                sock.shutdown(socket.SHUT_WR)
                answer = read_message(sock, timeout)
            if answer.get("unavailable"):
                raise offline(answer.get("reason", "gateway_unavailable"))
            return answer
        except TimeoutError:
            raise offline("gateway_timeout") from None
        except (OSError, ValueError):
            raise offline("gateway_unavailable") from None

    def factory(self, endpoint, model, timeout, system, max_tokens):
        def complete(prompt):
            answer = self.call(dict(action="complete", snapshot=self.route["snapshot"], system=system,
                                    tokens=max_tokens, input=prompt), timeout=timeout)
            if not isinstance(answer.get("value"), dict):
                raise offline("gateway_unavailable")
            return answer["value"]
        return complete


@contextmanager
def _stage(name):
    try:
        yield
    except (OSError, TypeError, ValueError) as exc:
        exc.gateway_stage = name
        raise


def _directory(path):
    dirinfo = path.parent.stat()
    mode=stat.S_IMODE(dirinfo.st_mode)
    grouped=mode==0o2750
    private=mode in (0o700,0o2700)
    if (path.parent.resolve() != path.parent or not stat.S_ISDIR(dirinfo.st_mode)
        or dirinfo.st_uid != os.geteuid() or not (private or grouped)):
        raise ValueError("socket directory needs a private 0700 or controlled-group 2750 mode")
    # Untrusted users must not be able to replace the gateway socket or its directory.
    for parent in path.parents:
        info = parent.stat()
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise ValueError("socket ancestor is writable by another principal")
        if info.st_mode & stat.S_ISVTX and info.st_uid not in {0, os.geteuid()}:
            raise ValueError("untrusted socket ancestor")
    return grouped, dirinfo.st_gid


@contextmanager
def _singleton(path):
    # Keep the lock inode across restarts so competing opens always serialize.
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with _stage("lock"):
        fd = os.open(str(path) + ".lock", flags, 0o600)
    try:
        with _stage("lock"):
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError("unsafe gateway lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _identity(path):
    info = path.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1):
        raise ValueError("unsafe gateway endpoint")
    return info.st_dev, info.st_ino


def _remove_stale(path):
    try:
        original = _identity(path)
    except FileNotFoundError:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        try:
            probe.connect(os.fspath(path))
        except OSError as exc:
            if exc.errno != errno.ECONNREFUSED:
                raise
        else:
            raise OSError(errno.EADDRINUSE, "gateway already listening")
    if _identity(path) != original:
        raise OSError(errno.EAGAIN, "gateway endpoint changed")
    path.unlink()


def serve(policy):
    import logging
    from signal import SIGTERM, signal
    logging.disable(logging.CRITICAL)
    with _stage("policy"):
        path, account, allowed = policy_at(policy)
    with _stage("directory"):
        grouped, gid = _directory(path)
    with _singleton(path):
        with _stage("probe"):
            _remove_stale(path)
        with _stage("bind"):
            old = os.umask(0o077)
            try:
                server = UnixStreamServer(os.fspath(path), Handler)
            finally:
                os.umask(old)
        with server:
            with _stage("identity"):
                bound = _identity(path)
            try:
                with _stage("permissions"):
                    if grouped and path.lstat().st_gid != gid:
                        os.chown(path, -1, gid)
                    os.chmod(path, 0o660 if grouped else 0o600)
                server.perform = lambda request: operation(account, allowed, request)

                def stop(_signum, _frame):
                    raise KeyboardInterrupt

                with _stage("serve"):
                    previous = signal(SIGTERM, stop)
                    try:
                        server.serve_forever()
                    finally:
                        signal(SIGTERM, previous)
            except KeyboardInterrupt:
                pass
            finally:
                with _stage("cleanup"):
                    try:
                        current = _identity(path)
                    except (FileNotFoundError, ValueError):
                        current = None
                    if current == bound:
                        path.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["serve"])
    parser.add_argument("--policy", required=True)
    args = parser.parse_args()
    try:
        serve(args.policy)
    except (OSError, TypeError, ValueError) as exc:
        stage = getattr(exc, "gateway_stage", "startup")
        number = getattr(exc, "errno", None)
        parser.exit(2, f"gateway failed stage={stage} errno={number} ({type(exc).__name__})\n")
