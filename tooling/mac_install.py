"""Upgrade an existing macOS DailyAdapter without editing host configuration."""
import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile

LEGACY_SHA256 = "80810476b35900fab60db5ef0250d86c5e5866b76a4cbeb0c308e79927c49517"
STANDALONE_SHA256 = {
    "0cb30ceb4fb32050baf20642dc287ba186f7b452c2afca9be12a197a0ad9839b",  # v1.2.0
    "bba6283d5680f843a1568ddc955400dc6b6e7406ffd90e1811aae35e2811703d",  # v1.3.0
}
ANTIGRAVITY_GROUP = "agent-skill-hub"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def migrate_antigravity_hooks(config: dict, handler: dict) -> dict:
    """Return a corrected copy of an Antigravity hooks.json mapping.

    The global ~/.gemini/config/hooks.json groups events under a named
    configuration, for example {"agent-skill-hub": {"SessionStart": [...]}}.
    Early installers wrongly appended handlers straight onto top-level
    SessionStart/Stop arrays. This pure function moves only the entries equal
    to handler from top-level lists into that named group, keeping every
    other key and entry untouched and dropping keys left empty. Running it
    twice changes nothing. A pre-existing agent-skill-hub group holding
    anything other than the given handler is refused with ValueError.
    """
    if not isinstance(config, dict) or not isinstance(handler, dict):
        raise ValueError("config and handler must be dicts")
    if not handler:
        raise ValueError("handler must not be empty")
    result = copy.deepcopy(config)
    group = result.get(ANTIGRAVITY_GROUP, {})
    if not isinstance(group, dict) or any(
            not isinstance(entries, list) or any(e != handler for e in entries)
            for entries in group.values()):
        raise ValueError(f"Conflicting {ANTIGRAVITY_GROUP} hooks group")
    migrated = False
    for key, entries in list(result.items()):
        if key == ANTIGRAVITY_GROUP or not isinstance(entries, list):
            continue
        remaining = [entry for entry in entries if entry != handler]
        if len(remaining) == len(entries):
            continue
        if remaining:
            result[key] = remaining
        else:
            del result[key]
        if handler not in group.setdefault(key, []):
            group[key].append(copy.deepcopy(handler))
        migrated = True
    if migrated or ANTIGRAVITY_GROUP in result:
        result[ANTIGRAVITY_GROUP] = group
    return result


def _wrapper(source, roots):
    return f"""#!/usr/bin/env python3
import os, sys
os.environ["SKILLHUB_HANDSFREE"] = "1"
os.environ["SKILLHUB_CAPTURE_ROOTS"] = {os.pathsep.join(roots)!r}
os.execv(sys.executable, [sys.executable, {source!r}, *sys.argv[1:]])
""".encode()


def _installer_wrapper(data, target):
    # Direct --handsfree installs have no staging manifest. Only the roots vary.
    prefix = b'os.environ["SKILLHUB_CAPTURE_ROOTS"] = '
    try:
        value = ast.literal_eval(data.splitlines()[3].removeprefix(prefix).decode())
    except (IndexError, ValueError, SyntaxError):
        return False
    if not isinstance(value, str):
        return False
    roots = value.split(os.pathsep) if value else []
    runtime = target.parent.resolve() / "OpenViking/registry/daily.py"
    return (all(Path(root).is_absolute() and "\0" not in root for root in roots)
            and data == _wrapper(str(runtime), roots))


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or unsafe adapter file: {path}")
    return path.read_bytes()


def _private_write(path, data, expected=None):
    # Publish complete immutable records before switching the entry point.
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if expected is None:
            try:
                os.link(name, path)
            except FileExistsError:
                if _read(path) != data or path.stat().st_mode & 0o077:
                    raise ValueError(f"Conflicting or non-private file: {path}")
        else:
            if _read(path) != expected:
                raise ValueError("daily.py changed during staging")
            os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def stage_daily(source: Path, target: Path, roots: list[str]) -> dict:
    """Accept a source directory or daily.py and an existing adapter directory."""
    if source.is_dir():
        source = source / "daily.py"
    source = source.resolve(strict=True)
    entry = target / "daily.py"
    if target.is_symlink() or not source.is_file() or source.samefile(entry):
        raise ValueError("Unsafe adapter destination or source")
    if any(not Path(root).is_absolute() or os.pathsep in root or "\0" in root
           for root in roots):
        raise ValueError("Capture roots must be absolute, unambiguous paths")

    current = _read(entry)
    old = _digest(current)
    state = target / ".skillhub-daily"
    backup = state / "daily.py.original"
    if state.is_symlink():
        raise ValueError("Unsafe adapter state directory")
    known = STANDALONE_SHA256 | {LEGACY_SHA256}
    previous = state / f"{old}.json"
    if old in known or (not previous.exists() and _installer_wrapper(current, target)):
        original = current
    else:
        record = json.loads(_read(previous))
        if (record.get("sha256") != old or
                _wrapper(record["source"], record["roots"]) != current):
            raise ValueError("Unrecognized or modified daily.py")
        original = _read(backup)
        if (_digest(original) != record.get("original_sha256") or
                (_digest(original) not in known and not _installer_wrapper(original, target))):
            raise ValueError("Invalid original backup")

    data = _wrapper(str(source), roots)
    digest = _digest(data)
    manifest = state / f"{digest}.json"
    summary = dict(source=str(source), roots=roots, sha256=digest,
                   original_sha256=_digest(original))
    state.mkdir(mode=0o700, exist_ok=True)
    if state.stat().st_mode & 0o077:
        raise ValueError("Adapter state directory must be private")
    _private_write(backup, original)
    _private_write(manifest, json.dumps(summary, sort_keys=True).encode())
    if current != data:
        _private_write(entry, data, expected=current)
    return dict(summary, changed=current != data, entry=str(entry),
                backup=str(backup), manifest=str(manifest))
