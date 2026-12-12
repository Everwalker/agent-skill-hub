"""Upgrade an existing macOS DailyAdapter without editing host configuration."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

LEGACY_SHA256 = "80810476b35900fab60db5ef0250d86c5e5866b76a4cbeb0c308e79927c49517"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _wrapper(source, roots):
    return f"""#!/usr/bin/env python3
import os, sys
os.environ["SKILLHUB_HANDSFREE"] = "1"
os.environ["SKILLHUB_CAPTURE_ROOTS"] = {os.pathsep.join(roots)!r}
os.execv(sys.executable, [sys.executable, {source!r}, *sys.argv[1:]])
""".encode()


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
    if old != LEGACY_SHA256:
        record = json.loads(_read(state / f"{old}.json"))
        if (record.get("sha256") != old or
                _wrapper(record["source"], record["roots"]) != current):
            raise ValueError("Unrecognized or modified daily.py")
        original = _read(backup)
        if _digest(original) != LEGACY_SHA256:
            raise ValueError("Invalid original backup")
    else:
        original = current

    data = _wrapper(str(source), roots)
    digest = _digest(data)
    manifest = state / f"{digest}.json"
    summary = dict(source=str(source), roots=roots, sha256=digest,
                   original_sha256=LEGACY_SHA256)
    state.mkdir(mode=0o700, exist_ok=True)
    if state.stat().st_mode & 0o077:
        raise ValueError("Adapter state directory must be private")
    _private_write(backup, original)
    _private_write(manifest, json.dumps(summary, sort_keys=True).encode())
    if current != data:
        _private_write(entry, data, expected=current)
    return dict(summary, changed=current != data, entry=str(entry),
                backup=str(backup), manifest=str(manifest))
