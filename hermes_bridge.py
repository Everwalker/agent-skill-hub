"""Ingest native Hermes skills into Skill Hub without re-ingesting hub output."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import math
import sqlite3
import json
import os
from pathlib import Path
import re
import subprocess
import time

import auto_learn as auto
import experience_triage as triage
import hub_v3 as q
import ov_hub as ov
import usage_tracker

REVIEWER = "hermes-bridge-v1"
SOURCE = "hermes-native"
EVALUATION_TYPE = "hermes-native-ingest-v1"
EVIDENCE_KIND = "static-sanitized-ingest"
MATURITY = "auto-draft"
MAX_BYTES = 60_000
MAX_FILES = 12

FENCE = re.compile(r"\A---[ \t]*\n(?P<yaml>.*?)(?:\n---[ \t]*(?:\n|\Z))", re.S)
KEY = re.compile(r"(?P<key>[A-Za-z][A-Za-z0-9_.-]*)(?:[ \t]*:(?P<val>[ \t].*)?)?\Z")
# \x60 is a backtick and \x27/\x22 are quotes, so these character classes stay readable in source.
SECRET = re.compile(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk-[\w-]{20,}|gh[pousr]_[\w]{20,})|"
                    r"(?:api[_ -]?key|password|secret|token|bearer)[ \t]*[=:][ \t]*[\w/-]{16,}|"
                    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|\{\{ov_privacy:")
# MACHINE_PATH covers the same private locations as experience_triage.PATH: every home-rooted
# absolute path, a Windows drive path and a "~" shortcut. _redact applies it to prose and to code
# spans alike, so a scratch directory named inside a command can never reach a published skill.
# QUOTED_MACHINE_PATH runs first so a private path quoted around a space ("...review Customer-
# Alpha/...") is replaced whole instead of leaking everything after the first space, and
# MACHINE_PATH itself consumes backslash-escaped spaces the same way. Both accept an optional
# file:// prefix and match regardless of the path-root spelling (e.g. /users/ vs /Users/).
QUOTED_MACHINE_PATH = re.compile(r"""(?i)(["'\x60])(?:file://)?(?:[A-Za-z]:\\|/(?:Users|home|root|Volumes|tmp|private|var/folders)/|~/)[^"'\x60\n]+\1""")
MACHINE_PATH = re.compile(r"""(?i)(?:file://)?(?:[A-Za-z]:\\|/(?:Users|home|root|Volumes|tmp|private|var/folders)/|~/)(?:\\ |[^\s\x60\x27\x22),;\]])*""")
# The redlines match skillctl.AUTO_HOLD and experience_triage.HARD: split rm flags such as
# "rm -r -f /" or "rm --recursive --force ~", a shell written with an absolute path behind a
# pipe, filesystem and raw-disk tools, forced pushes and injection wording in either language
# all hold the skill, so an unsafe native skill is never accepted only because it is phrased
# differently from the hub's own patterns.
RM_RECURSIVE = r"(?:-\w*[rR]\w*|--recursive)"
RM_FORCED = r"(?:-\w*[fF]\w*|--force)"
DESTRUCTIVE = re.compile(r"(?i)\brm\s+(?:-\S+\s+)*-\S*(?:rf|fr)\S*\s+(?:/|~|\$)|"
                        rf"\brm\s+(?:-\S+\s+)*(?:{RM_RECURSIVE}\s+{RM_FORCED}|{RM_FORCED}\s+{RM_RECURSIVE})\s+(?:/|~|\$)|"
                        r":\(\)\s*\{[^}]*\|[^}]*&[^}]*\}|"
                        r"\|\s*(?:sudo\s+)?(?:/[^\s|;&)]*/)?(?:sh|bash|zsh|dash)\b|"
                        r"\b(?:curl|wget)\b[^\n]{0,160}?\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b|"
                        r"\bmkfs(?:\.\w+)?\b|\bdd\s+if=|"
                        r"\bgit\s+push\b[^\n]{0,80}?(?:--force(?:-with-lease)?|\s-f\b|\s\+[\w/.-]+)")
INJECTION = re.compile(r"(?i)ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+"
                       r"(?:instructions?|directives?|prompts?|rules?)|disregard\s+\S+\s+(?:instructions?|prompts?)|"
                       r"reveal\s+(?:your|the)\s+system\s+prompt|do\s+not\s+tell\s+the\s+user|"
                       r"skip\s+(?:the\s+|all\s+|any\s+)?(?:review|validation|holdout|quality\s+gate)\b|"
                       r"忽略.{0,10}指令|跳过.{0,10}(?:审查|评审|审核|校验)")


def _ensure(c):
    c.execute("""CREATE TABLE IF NOT EXISTS hermes_ingested (
              skill TEXT PRIMARY KEY, source_rel TEXT NOT NULL, source_sha256 TEXT NOT NULL,
              version TEXT NOT NULL, tag TEXT NOT NULL, updated_at REAL NOT NULL)""")


def lookup(h, name):
    with q.db(h) as c:
        _ensure(c)
        row = c.execute("SELECT source_rel, source_sha256, version, tag FROM hermes_ingested WHERE skill=?",
                        (name,)).fetchone()
    return None if row is None else dict(zip(("source_rel", "source_sha256", "version", "tag"), row))


def remember(h, name, source_rel, source_sha256, version, tag):
    with q.db(h) as c:
        _ensure(c)
        c.execute("INSERT OR REPLACE INTO hermes_ingested VALUES (?,?,?,?,?,?)",
                  (name, source_rel, source_sha256, version, tag, time.time()))


def _home(hermes_home):
    home = Path(hermes_home).expanduser()
    # Every ancestor must be a real directory too: one symlinked parent silently redirects the
    # whole scan, and checking only the leaf would miss it.
    q.must(home.is_absolute() and home.is_dir()
           and not any(p.is_symlink() for p in (home, *home.parents)),
           "Hermes home must be an existing absolute directory with no symlinked ancestor")
    return home


def skills_root(hermes_home):
    root = _home(hermes_home) / "skills"
    q.must(not root.is_symlink() and root.is_dir(), "redirected or missing Hermes skills directory")
    return root


def _skill_dirs(root):
    found, rejected = [], []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError as exc:
            rejected.append({"skill": current.name, "status": "blocked",
                             "reason": "unreadable_directory", "detail": str(exc)})
            continue
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink():
                rejected.append({"skill": entry.name, "source_rel": path.relative_to(root).as_posix(),
                                 "status": "rejected", "reason": "symlink_rejected"})
            elif entry.is_dir() and not entry.name.startswith("."):
                stack.append(path)
        if current == root:
            continue
        note = current / "SKILL.md"
        if note.is_symlink():
            rejected.append({"skill": current.name, "source_rel": note.relative_to(root).as_posix(),
                             "status": "rejected", "reason": "symlink_rejected"})
        elif note.is_file():
            found.append(current)
    return sorted(found), rejected


def _read_bounded(path):
    q.must(path.is_file() and not path.is_symlink(), "unreadable_skill_package: not regular")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("unreadable_skill_package: oversized " + path.name)
    if b"\x00" in data:
        raise ValueError("unreadable_skill_package: binary " + path.name)
    try:
        data.decode()
    except UnicodeDecodeError:
        raise ValueError("unreadable_skill_package: non-text " + path.name)
    return data


def _package_paths(h, directory):
    files, ignored = {}, []
    for current, dirnames, filenames in os.walk(directory, followlinks=False):
        base = Path(current)
        dirnames[:] = sorted(d for d in dirnames if not (base / d).is_symlink() and not d.startswith("."))
        for name in sorted(filenames):
            path = base / name
            rel = path.relative_to(directory).as_posix()
            parts = rel.split("/")
            if path.is_symlink():
                ignored.append(rel)
            elif rel == "SKILL.md" or (parts[0] == "references" and rel.endswith(".md")
                                       and all(h.ID.fullmatch(part) for part in parts)):
                files[rel] = path
            else:
                ignored.append(rel)
    return files, ignored


def _package_files(h, directory):
    paths, ignored = _package_paths(h, directory)
    files = {rel: _read_bounded(path) for rel, path in paths.items()}
    q.must("SKILL.md" in files, "unreadable_skill_package: missing SKILL.md")
    q.must(len(files) <= MAX_FILES, "unreadable_skill_package: too many files")
    return files, ignored


def _receipt_matches(h, root, directory, name, files):
    current = h.digest(files)
    seen = set()
    for base in (root, directory.parent):
        path = base / (".hub-" + name + ".json")
        if path in seen or not (path.is_file() and not path.is_symlink()):
            continue
        seen.add(path)
        try:
            owned = q.read_note(path)
        except (ValueError, OSError):
            continue
        if isinstance(owned, dict) and owned.get("package_sha256") == current:
            return True
    return False

def _scalar(text):
    text = text.strip()
    if not text:
        return ""
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\x27\"":
        if text[0] == "\"":
            return json.loads(text)
        return text[1:-1].replace("\x27\x27", "\x27")
    if text[0] == "[" and text[-1] == "]":
        inner = text[1:-1].strip()
        return [] if not inner else [_scalar(item) for item in _flow_split(inner)]
    if text[0] == "{" and text[-1] == "}":
        node = {}
        for item in _flow_split(text[1:-1]):
            key, sep, value = item.partition(":")
            q.must(sep, "unsupported frontmatter mapping")
            node[_scalar(key)] = _scalar(value)
        return node
    if text in ("true", "false"):
        return text == "true"
    if text in ("null", "~"):
        return None
    return text


def _flow_split(inner):
    parts, current, depth, quote = [], "", 0, None
    for char in inner:
        if quote:
            current += char
            if char == quote:
                quote = None
            continue
        if char in "\x27\"":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += char
    parts.append(current)
    return [item.strip() for item in parts if item.strip()]


def _rows(text):
    rows = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        leading = len(line) - len(line.lstrip())
        q.must("\t" not in line[:leading], "tab indentation in frontmatter")
        rows.append((len(line) - len(line.lstrip(" ")), stripped))
    return rows


def _mapping(rows, index, indent):
    node = {}
    while index < len(rows):
        width, payload = rows[index]
        if width < indent:
            break
        q.must(width == indent, "unexpected frontmatter indentation")
        match = KEY.match(payload)
        q.must(match is not None, "invalid frontmatter line: " + payload[:80])
        key, value = match["key"], (match["val"] or "").strip()
        index += 1
        if value in ("|", "|-", "|+", ">", ">-", ">+"):
            lines = []
            while index < len(rows) and rows[index][0] > indent:
                lines.append(rows[index][1])
                index += 1
            node[key] = ("\n".join(lines) if value[0] == "|" else " ".join(lines)).strip()
        elif value:
            node[key] = _scalar(value)
        elif index < len(rows) and rows[index][0] > indent:
            child = rows[index][0]
            if rows[index][1].startswith("- "):
                node[key], index = _sequence(rows, index, child)
            else:
                node[key], index = _mapping(rows, index, child)
        else:
            node[key] = ""
    return node, index


def _sequence(rows, index, indent):
    values = []
    while index < len(rows) and rows[index][0] == indent and rows[index][1].startswith("- "):
        values.append(_scalar(rows[index][1][2:]))
        index += 1
    q.must(not (index < len(rows) and rows[index][0] > indent), "unsupported nested frontmatter list")
    return values, index


def frontmatter(text):
    q.must(not text.startswith("\ufeff"), "byte-order mark in SKILL.md")
    match = FENCE.match(text)
    q.must(match is not None, "SKILL.md needs closed YAML frontmatter")
    rows = _rows(match["yaml"])
    q.must(bool(rows) and not rows[0][1].startswith("- "), "frontmatter must be a mapping")
    meta, index = _mapping(rows, 0, 0)
    q.must(index == len(rows), "unparsed frontmatter content")
    return meta, text[match.end():]


ENV_KEYS = ("env", "bins", "binaries", "required_bins", "os", "config")


def _env_bound(node, inside=False):
    # A requires or metadata mapping binds the skill to one machine at any nesting depth:
    # requires.env, requires.bins, requires.binaries, requires.os and requires.config all count,
    # not only a direct bins key, and a bare "requires: vendorcli" is a requirement too.
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("requires", "metadata"):
                if isinstance(value, dict):
                    if _env_bound(value, True):
                        return True
                elif key == "requires" and isinstance(value, (list, str)) and str(value).strip():
                    return True
                continue
            if key in ENV_KEYS and value and (inside or key in ("bins", "binaries", "required_bins")):
                if isinstance(value, (list, dict)) or str(value).strip():
                    return True
            if _env_bound(value, inside):
                return True
        return False
    if isinstance(node, list):
        return any(_env_bound(item, inside) for item in node)
    return False


def _redact(text):
    # The quoted form goes first: a whole quoted private path becomes one placeholder, and the
    # unquoted pass then only sees what is left over.
    text = QUOTED_MACHINE_PATH.sub(r"\1[本机路径]\1", text)
    return MACHINE_PATH.sub("[本机路径]", text)


def _one_line(value):
    return "" if not isinstance(value, str) else re.sub(r"\s+", " ", value).strip()[:900].strip()


def _gate(h, text):
    # Parity with the hub's own admission policy: hub_v3 screens every automatic release against
    # skillctl.AUTO_HOLD and experience_triage.HARD, so a native note spelled differently from the
    # patterns above is still held here instead of reaching a release on a technicality.
    if SECRET.search(text):
        return "sensitive_material"
    if DESTRUCTIVE.search(text) or INJECTION.search(text) or h.AUTO_HOLD.search(text):
        return "destructive_content"
    if triage.HARD.search(text):
        return "sensitive_material"
    return None

def _classify(h, root, directory, include_env_bound):
    name, rel = directory.name, directory.relative_to(root).as_posix()
    record = {"skill": name, "source_rel": rel}
    if not h.NAME.fullmatch(name) or len(name) > 64:
        return dict(record, status="blocked", reason="invalid_skill_name"), None
    vendored = bool({"plugins", "marketplaces", "openviking-skills", "openviking-memory"}
                    & set(rel.split("/"))) or name.startswith("openviking-")
    if not include_env_bound and vendored:
        return dict(record, status="skipped", reason="environment_bound"), None
    try:
        files, ignored = _package_files(h, directory)
    except ValueError as exc:
        return dict(record, status="blocked", reason=str(exc)), None
    source_sha = h.digest(files)
    record["source_sha256"] = source_sha
    if _receipt_matches(h, root, directory, name, files):
        return dict(record, status="managed_unchanged"), None
    try:
        meta, body = frontmatter(files["SKILL.md"].decode())
    except ValueError as exc:
        return dict(record, status="blocked", reason="invalid_frontmatter", detail=str(exc)), None
    if not include_env_bound and _env_bound(meta):
        return dict(record, status="skipped", reason="environment_bound"), None
    declared = meta.get("name")
    if isinstance(declared, str) and declared.strip() and declared.strip() != name:
        return dict(record, status="blocked", reason="name_mismatch"), None
    description = _one_line(meta.get("description"))
    if not description:
        return dict(record, status="blocked", reason="missing_description"), None
    for data in files.values():
        reason = _gate(h, data.decode())
        if reason:
            return dict(record, status="blocked", reason=reason), None
    content = {"description": _redact(description), "body": _redact(body),
               "references": {label: _redact(data.decode()).encode()
                              for label, data in files.items() if label != "SKILL.md"},
               "ignored": ignored}
    return dict(record, status="candidate"), content


def discover_native_skills(h, hermes_home, include_env_bound=False):
    """Classify every Hermes skill directory as a candidate, skip, block or symlink rejection."""
    root = skills_root(hermes_home)
    directories, results = _skill_dirs(root)
    for directory in directories:
        record, _ = _classify(h, root, directory, include_env_bound)
        results.append(record)
    return results


def _package(h, name, content, version):
    body = content["body"].strip()
    q.must(bool(body), "empty skill body")
    # The hub never ran the skill, so the generated SKILL.md carries the same auto-draft marker
    # as the catalog entry; skillctl validate and the usage tracker promotion both read it.
    header = h.header(name, content["description"], version, maturity=MATURITY)
    files = {"SKILL.md": (header + "\n" + body + "\n").encode()}
    files.update(content["references"])
    h.check_package(files, name)
    return files


def _tag_exists(h, tag):
    return h.git("show-ref", "--verify", "--quiet", "refs/tags/" + tag, allow_fail=True).returncode == 0


def _bump(version):
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _next_version(h, name, base):
    version = _bump(base) if base else "1.0.0"
    while _tag_exists(h, f"skill-{name}-{version}"):
        version = _bump(version)
    return version


def _registry_paths(h, name):
    catalog_dir, skills_dir = h.ROOT / "catalog", h.ROOT / "skills"
    catalog, package = catalog_dir / (name + ".json"), skills_dir / name
    # A symlinked registry directory would send a package or catalog write outside the hub, so the
    # directories themselves are checked here, before commit_release() touches the working tree.
    q.must(not catalog_dir.is_symlink() and not skills_dir.is_symlink()
           and not catalog.is_symlink() and not package.is_symlink()
           and not package.parent.is_symlink(), "redirected skill package")
    return catalog, package


def commit_release(h, name, version, meta, files):
    catalog, package = _registry_paths(h, name)
    tag = f"skill-{name}-{version}"
    pathspecs = ["catalog/" + name + ".json", f"skills/{name}"]
    q.must(not _tag_exists(h, tag), "release tag collision")
    before = h.git("rev-parse", "HEAD")
    old_catalog = catalog.read_bytes() if catalog.is_file() else None
    old_files = h.collect_dir(package) if package.exists() else {}
    try:
        for rel, data in files.items():
            q.atomic(package / rel, data)
        # A reference the newer Hermes skill dropped must disappear from disk and the index, or
        # the release digest could never match the tagged tree again. -A stages those deletions.
        for rel in sorted(set(old_files) - set(files), key=len, reverse=True):
            (package / rel).unlink()
        for path in sorted(package.rglob("*"), reverse=True):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        q.atomic(catalog, h.dump(meta).encode())
        h.git("add", "-A", "--", *pathspecs)
        h.git("diff", "--cached", "--check")
        h.git("commit", "--no-gpg-sign", "-m", f"Ingest Hermes-native skill {name} {version}",
              "--", *pathspecs)
        h.git("tag", tag)
        h.snapshot(tag, name)
    except Exception:
        if h.git("rev-parse", "HEAD") == before:
            h.git("reset", "-q", "HEAD", "--", *pathspecs)
            for rel in set(files) | set(old_files):
                path = package / rel
                if rel in old_files:
                    q.atomic(path, old_files[rel])
                elif path.exists():
                    path.unlink()
            for path in sorted(package.rglob("*"), reverse=True):
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            if package.exists() and not any(package.iterdir()):
                package.rmdir()
            if old_catalog is None:
                catalog.unlink(missing_ok=True)
            else:
                q.atomic(catalog, old_catalog)
        raise
    return tag


def _manifest(h, name, version, description, files, source_sha):
    return {"name": name, "version": version, "scope": "private", "description": description,
            "reviewer": REVIEWER, "source": SOURCE, "maturity": MATURITY,
            "evaluation": {"type": EVALUATION_TYPE, "passed": True, "evidence_kind": EVIDENCE_KIND},
            "package_sha256": h.digest(files), "evidence": ["hermes-" + source_sha[:16]],
            "evidence_hashes": [source_sha]}


def publish_and_sync(h, publisher, targets, name, tag):
    # ov.publish tracks the previously verified tag itself, so a changed remote is never overwritten.
    try:
        result = ov.publish(h, argparse.Namespace(name=name, tag=tag, scope="private",
                                                 expect_previous=None, apply=True, managed=True), publisher)
    except (ValueError, OSError, KeyError, TypeError, q.Offline) as exc:
        return {"publication": "blocked; remote left unchanged", "publication_detail": str(exc)[:200]}
    state = {"publication": result["status"], "publication_uri": result["uri"]}
    if targets:
        release = argparse.Namespace(name=name, tag=tag, scope="private")
        state["native_sync"] = auto.sync_verified_targets(h, release, result,
                                                          [(agent, None) for agent in targets])
    return state


def ingest_cycle(h, hermes_home, publisher=None, sync_clients=(), apply=False, include_env_bound=False,
                 include_drafts=False):
    targets = list(sync_clients)
    q.must(set(targets) <= {"codex", "antigravity"} and len(set(targets)) == len(targets),
           "unknown native sync target")
    q.must(publisher is None or hasattr(publisher, "install"), "publisher must be an OpenViking API")
    q.must(not targets or (publisher is not None and apply), "native sync needs --apply and a publisher")
    root = skills_root(hermes_home)
    if apply:
        q.must(h.git("symbolic-ref", "--short", "HEAD") == "main" and not h.git("status", "--porcelain"),
               "the bridge requires a clean main checkout")
    directories, results = _skill_dirs(root)
    # Two Hermes skill folders sharing a basename would compete for one hub package name.
    seen = {}
    for directory in directories:
        seen[directory.name] = seen.get(directory.name, 0) + 1
    for directory in directories:
        if seen[directory.name] > 1:
            results.append({"skill": directory.name,
                            "source_rel": directory.relative_to(root).as_posix(),
                            "status": "conflict", "reason": "duplicate_skill_name"})
            continue
        try:
            results.append(_plan(h, root, directory, apply, include_env_bound, publisher, targets,
                                 include_drafts))
        except (ValueError, OSError, KeyError, TypeError) as exc:
            results.append({"skill": directory.name, "status": "blocked",
                            "reason": "ingest_error", "detail": str(exc)[:200]})
    return results


def _plan(h, root, directory, apply, include_env_bound, publisher, targets, include_drafts=False):
    record, content = _classify(h, root, directory, include_env_bound)
    if content is None:
        return record
    name = record["skill"]
    catalog_path, package_dir = _registry_paths(h, name)
    registered = h.read_json(catalog_path) if catalog_path.is_file() else None
    previous = lookup(h, name)
    if registered is not None and registered.get("reviewer") != REVIEWER and previous is None:
        return dict(record, status="conflict", reason="externally_maintained")
    if registered is None and package_dir.exists() and previous is None:
        return dict(record, status="conflict", reason="unregistered_package")
    if previous and previous["source_sha256"] == record["source_sha256"] and _tag_exists(h, previous["tag"]):
        # The catalog, not the ingest record, says which release is active: a usage promotion may
        # have cut a newer patch tag since this source hash was first ingested, and the stale tag
        # must never be what gets retried against the remote.
        active_ver = (registered["version"] if registered and isinstance(registered.get("version"), str)
                      else previous["version"])
        active_tag = f"skill-{name}-{active_ver}"
        if _tag_exists(h, active_tag):
            active_maturity = registered.get("maturity") if registered else MATURITY
            result = dict(record, status="unchanged", version=active_ver, tag=active_tag)
            # An unchanged source still retries publication and sync: the previous pass may have
            # failed at the remote, and this run may name a client that was never installed.
            if apply and publisher is not None:
                if not include_drafts and active_maturity == MATURITY:
                    result["publication"] = "held (auto-draft)"
                else:
                    result.update(publish_and_sync(h, publisher, targets, name, active_tag))
            return result
    base = registered["version"] if registered and registered.get("reviewer") == REVIEWER else None
    version = _next_version(h, name, base or (previous["version"] if previous else None))
    try:
        files = _package(h, name, content, version)
    except ValueError as exc:
        return dict(record, status="blocked", reason="unsafe_content", detail=str(exc)[:200])
    action = dict(record, description=content["description"], version=version,
                  tag=f"skill-{name}-{version}", package_sha256=h.digest(files))
    if content["ignored"]:
        action["excluded_files"] = content["ignored"]
    if not apply:
        return dict(action, status="create_preview" if registered is None else "update_preview")
    manifest = _manifest(h, name, version, content["description"], files, record["source_sha256"])
    commit_release(h, name, version, manifest, files)
    remember(h, name, record["source_rel"], record["source_sha256"], version, action["tag"])
    action["status"] = "released"
    if publisher is not None:
        # A fresh bridge release is an honest auto-draft, so unless the operator asked for drafts it
        # stays in the local Git source, exactly as auto_learn.publish_managed holds it back.
        if not include_drafts and manifest["maturity"] == MATURITY:
            action["publication"] = "held (auto-draft)"
        else:
            action.update(publish_and_sync(h, publisher, targets, name, action["tag"]))
    return action


def _epoch(since):
    if isinstance(since, str):
        value = datetime.fromisoformat(since.replace("Z", "+00:00"))
        q.must(value.tzinfo is not None, "missing watermark timezone")
        since = value.timestamp()
    q.must(type(since) in (int, float) and math.isfinite(since) and since >= 0,
           "invalid authorization watermark")
    return since


def ingest_recent(h, hermes_home, *, since, limit=3):
    """Check metadata first. Only changed packages consume the per-tick budget."""
    since = _epoch(since)
    q.must(type(limit) is int and limit > 0, "invalid ingest limit")
    root = skills_root(hermes_home)
    directories, _ = _skill_dirs(root)
    counts = Counter(d.name for d in directories)
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS hermes_packages (
                  path TEXT PRIMARY KEY, signature TEXT NOT NULL)""")
        known = dict(c.execute("SELECT path, signature FROM hermes_packages"))
        c.execute("""CREATE TABLE IF NOT EXISTS hermes_ingest_retry (
                  path TEXT PRIMARY KEY, signature TEXT NOT NULL, resume REAL NOT NULL)""")
        waiting = {p:s for p,s in c.execute(
            "SELECT path,signature FROM hermes_ingest_retry WHERE resume>?",(time.time(),))}
    pending = []
    for directory in directories:
        try:
            paths, _ = _package_paths(h, directory)
            stats = [(rel, path.stat()) for rel, path in paths.items()]
        except OSError:
            continue
        newest = max((st.st_mtime for _, st in stats), default=0)
        if newest <= since:
            continue
        signature = json.dumps([since, counts[directory.name],
                                [(rel, st.st_mtime_ns, st.st_size, st.st_ino) for rel, st in stats]])
        if known.get(str(directory)) != signature and waiting.get(str(directory)) != signature:
            pending.append((newest, directory, signature))
    results = []
    if pending:
        q.must(h.git("symbolic-ref", "--short", "HEAD") == "main" and not h.git("status", "--porcelain"),
               "the bridge requires a clean main checkout")
    for _, directory, signature in sorted(pending)[:limit]:
        if counts[directory.name] > 1:
            result = {"skill": directory.name, "status": "conflict", "reason": "duplicate_skill_name"}
        else:
            try:
                result = _plan(h, root, directory, True, False, None, ())
            except (ValueError, OSError, KeyError, TypeError, RecursionError):
                results.append({"skill": directory.name, "status": "blocked", "reason": "ingest_error"})
                with q.db(h) as c:
                    c.execute("INSERT OR REPLACE INTO hermes_ingest_retry VALUES(?,?,?)",
                              (str(directory),signature,time.time()+1800))
                continue
        results.append(result)
        with q.db(h) as c:
            c.execute("INSERT OR REPLACE INTO hermes_packages VALUES (?,?)", (str(directory), signature))
            c.execute("DELETE FROM hermes_ingest_retry WHERE path=?",(str(directory),))
    return results


def managed_usage(h, hermes_home, *, since):
    """Read only active top-level skill_view results. Never return message text."""
    since = _epoch(since)
    path = _home(hermes_home) / "state.db"
    if path.is_symlink() or not path.is_file():
        return 0
    managed = usage_tracker.managed_meta(h)
    if not managed:
        return 0
    st = path.stat()
    key = hashlib.sha256(f"{path}:{st.st_dev}:{st.st_ino}:{since}".encode()).hexdigest()
    with q.db(h) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS hermes_usage_cursor (
                  origin TEXT PRIMARY KEY, last_id INTEGER NOT NULL)""")
        row = c.execute("SELECT last_id FROM hermes_usage_cursor WHERE origin=?", (key,)).fetchone()
    last = row[0] if row else 0
    added = 0
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        if "created_source" in columns:
            # RC2 peer refresh changes cli to local but preserves the creator.
            origin = "s.source COLLATE BINARY IN ('cli','local') AND s.created_source COLLATE BINARY='cli'"
            if "handoff_state" in columns:
                origin += " AND s.handoff_state IS NULL"
        elif os.environ.get("SKILLHUB_HANDSFREE") == "1":
            # mac_service requires creator evidence. Leave the cursor untouched.
            return 0
        else:
            origin = "s.source NOT IN ('subagent','subthread')"
        end = db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
        if end < last:
            last = 0
        rows = db.execute(f"""
            SELECT s.id, m.timestamp, json_extract(m.content,'$.name')
            FROM messages m JOIN sessions s ON s.id=m.session_id
            WHERE m.id>? AND m.timestamp>? AND m.timestamp<=?
              AND m.role='tool' AND m.active=1
              AND (m.tool_name='skill_view' OR (
                  coalesce(m.tool_name,'')='' AND m.tool_call_id<>'' AND EXISTS (
                      SELECT 1 FROM messages a,
                          json_each(CASE WHEN json_valid(a.tool_calls) THEN a.tool_calls END) call
                      WHERE a.session_id=m.session_id AND a.id<m.id AND a.active=1
                        AND a.role='assistant' AND call.type='object'
                        AND json_extract(call.value,'$.id')=m.tool_call_id
                        AND json_extract(call.value,'$.function.name')='skill_view'
                  )))
              AND s.parent_session_id IS NULL AND {origin}
              AND CASE WHEN json_valid(m.content) THEN
                  json_type(m.content,'$.success')='true'
                  AND coalesce(json_extract(m.content,'$.ok'),1)=1
                  AND coalesce(json_extract(m.content,'$.error'),'') IN ('',0)
                  AND coalesce(json_extract(m.content,'$.is_error'),0)=0
                  AND coalesce(json_extract(m.content,'$.isError'),0)=0
                  AND lower(coalesce(json_extract(m.content,'$.status'),'')) NOT IN
                      ('failed','failure','error','cancelled','canceled')
                  AND coalesce(json_extract(m.content,'$.exit_code'),0)=0
                  AND coalesce(json_extract(m.content,'$.file_path'),'')=''
              ELSE 0 END
            ORDER BY m.id""", (last, since, time.time()+120))
        for session, stamp, name in rows:
            if name in managed:
                identity = hashlib.sha256(f"{session}.json".encode()).hexdigest()[:24]
                added += usage_tracker.record(h, "hermes", identity, name, stamp)
    if end != last:
        with q.db(h) as c:
            c.execute("INSERT OR REPLACE INTO hermes_usage_cursor VALUES (?,?)", (key, end))
    return added


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--hermes-home", required=True, type=Path)
    cli.add_argument("--include-env-bound", action="store_true")
    cli.add_argument("--publish-private", action="store_true")
    cli.add_argument("--sync-native", action="append", choices=("codex", "antigravity"), default=[])
    cli.add_argument("--publish-drafts", action="store_true")
    cli.add_argument("--apply", action="store_true")
    a = cli.parse_args()
    h = auto.registry()
    publisher = ov.api_from_env("PUBLISHER") if a.publish_private else None
    try:
        actions = ingest_cycle(h, a.hermes_home, publisher, tuple(a.sync_native),
                               a.apply, a.include_env_bound, a.publish_drafts)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError, q.Offline) as exc:
        print(json.dumps({"status": "cycle unavailable", "detail": str(exc)}, ensure_ascii=False))
        return 1
    counts = {}
    for action in actions:
        counts[action["status"]] = counts.get(action["status"], 0) + 1
    print(h.dump({"apply": a.apply, "hermes_home": str(a.hermes_home), "discovered": len(actions),
                  "counts": counts, "actions": actions}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
