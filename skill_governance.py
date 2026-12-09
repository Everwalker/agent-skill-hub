"""Private-only, conservative governance for automatically learned skills."""
from pathlib import Path
import re

MANAGED = re.compile(r"learned-[a-z0-9]+(?:-[a-z0-9]+)*")
VERSION = re.compile(r"\d+\.\d+\.\d+")


def managed(h, name, version=None):
    h.skill_name(name)
    h.check(MANAGED.fullmatch(name), "only managed learned skills are supported")
    path = h.ROOT / "catalog" / (name + ".json")
    h.check(path.is_file() and not path.is_symlink() and not path.parent.is_symlink(),
           "expected an active local private skill")
    meta = h.read_json(path)
    h.check(meta.get("name") == name and meta.get("scope") == "private"
           and meta.get("reviewer") in ("automatic-heldout-v1", "automatic-quality-gate-v1")
           and isinstance(meta.get("version"), str) and VERSION.fullmatch(meta["version"]),
           "expected a governed private skill")
    h.check(version is None or version == meta["version"], "stale skill correction base")
    return meta


def alias_target(c, name):
    c.execute("""CREATE TABLE IF NOT EXISTS skill_alias (
              alias TEXT PRIMARY KEY, canonical TEXT NOT NULL)""")
    row = c.execute("SELECT canonical FROM skill_alias WHERE alias=?", (name,)).fetchone()
    return row[0] if row else None


def resolve(h, name):
    import hub_v3 as q
    with q.db(h) as c:
        target = alias_target(c, name)
    if target is None:
        return name
    managed(h, target)
    return target


def merge_alias(h, alias, canonical):
    """Reserve an alternate name; never retire or delete a released copy."""
    import hub_v3 as q
    h.skill_name(alias)
    h.check(MANAGED.fullmatch(alias) and alias != canonical, "invalid private alias")
    managed(h, canonical)
    with q.db(h) as c:
        c.execute("BEGIN IMMEDIATE")
        old = alias_target(c, alias)
        h.check(old in (None, canonical) and alias_target(c, canonical) is None,
               "aliases are immutable and must point directly to a release")
        targets = (h.ROOT / "catalog" / (alias+".json"), h.ROOT / "skills" / alias)
        h.check(not any(p.exists() or p.is_symlink() for p in targets),
               "cannot turn an existing package into an alias")
        pending = c.execute("SELECT 1 FROM q WHERE json_extract(note,'$.skill')=? "
                            "AND status IN ('pending','waiting','released')", (alias,)).fetchone()
        h.check(not pending, "alias conflicts with queued or released skill")
        c.execute("INSERT OR IGNORE INTO skill_alias VALUES (?,?)", (alias, canonical))
    return {"alias": alias, "canonical": canonical}


def _searched(h, api, query, catalog, exclude, limit):
    """Managed private skill text for a normalized query, never raw Experience."""
    if not catalog or not getattr(api, "user", None) or not isinstance(query, str) or not query.strip():
        return {}
    try:
        data = api.search(h.PRIVATE, query)
    except (AttributeError, OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        return {}
    roots = {h.PRIVATE, "viking://user/" + str(api.user) + "/skills"}
    if data.get("root_uri") not in roots:
        return {}
    out = {}
    for item in data["skills"][:limit]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name,str) or name not in catalog or name == exclude:
            continue
        if any(item.get("uri")==root+"/"+name and
               item.get("skill_md_uri")==root+"/"+name+"/SKILL.md" for root in roots):
            try:
                meta = managed(h,name)
                snap, files, _ = h.snapshot(f"skill-{name}-{meta['version']}",name)
                text = files["SKILL.md"].decode()
                if snap == meta and set(files)=={"SKILL.md"} and len(text.encode()) <= 16000:
                    out[name] = text
            except (KeyError, OSError, ValueError):
                pass
    return out

def hints(h, api, record, catalog):
    """Candidates for one proposal, keyed by managed private skill name."""
    return _searched(h, api, record["description"], catalog, record["skill"], 10)


def find_similar(h, api, query, catalog, limit=3):
    """{name: SKILL.md text} for the closest managed private skills, to inspect before writing a new one."""
    return _searched(h, api, query, catalog, None, max(1, min(int(limit), 10)))


def _same_procedure(h, record, name, existing):
    # A search score or model judgment never suffices to drop an experience.
    # Require the same ordered procedure, conditions and verification, ignoring
    # only layout whitespace and permitting alternate titles/descriptions.
    _, body = h.portable_body(existing)
    expected = h.render(name, record["description"], "1.0.0", [record])
    _, other = h.portable_body(expected)
    # Keep case and punctuation: they can be semantically meaningful.
    def sections(text):
        return tuple(line.strip() for line in text.splitlines() if line.strip() and not line.startswith("# "))
    return sections(body)==sections(other)


def duplicate(h, api, record, catalog, reviewer):
    """Name of the managed private skill that already covers, or should absorb, this proposal."""
    return deduplicate_or_merge(h, api, record, catalog, reviewer)[1]


def deduplicate_or_merge(h, api, record, catalog, reviewer):
    """Return ("duplicate", name), ("merge", name) or (None, None) for a proposed private skill.

    Identical procedure text is settled locally and immediately. Anything short of that goes to
    the reviewer with the full candidate skill text, because a search score alone is not proof that
    an Experience is already covered; the reviewer may report an exact duplicate or name the
    canonical skill whose procedure this proposal should be folded into.
    """
    candidates = hints(h, api, record, catalog)
    if not candidates:
        return (None, None)
    for name in sorted(candidates):
        if _same_procedure(h, record, name, candidates[name]):
            return ("duplicate", name)
    if reviewer is None:
        return (None, None)
    procedure = {k: record[k] for k in ("description", "steps", "verification",
                                        "applies_when", "does_not_apply")}
    verdict = reviewer({"proposed": procedure, "existing": candidates})
    if not isinstance(verdict, dict):
        return (None, None)
    for key, action in (("exact_duplicate", "duplicate"), ("merge_into", "merge")):
        name = verdict.get(key)
        if name is None:
            continue
        return (action, name) if isinstance(name, str) and name in candidates else (None, None)
    return (None, None)


def queue_correction(h, record, base):
    import hub_v3 as q
    r = q.normalize(h, record)
    managed(h, r["skill"], base)
    h.check(r["scope"]=="private" and r["result"]=="verified",
           "correction requires verified private evidence")
    return q.enqueue(h, r, correction_base=base)


def register(sub,h):
    import hub_v3 as q
    p=sub.add_parser("correct",help="queue a verified full private skill replacement for replay")
    p.add_argument("input",type=Path)
    p.add_argument("--base-version",required=True)
    p.set_defaults(fn=lambda a:h.dump(queue_correction(h,q.read_note(a.input),a.base_version)).strip())
    p=sub.add_parser("alias",help="reserve an alternate name for a managed private skill")
    p.add_argument("alternate"); p.add_argument("canonical")
    p.set_defaults(fn=lambda a:h.dump(merge_alias(h,a.alternate,a.canonical)).strip())
    p=sub.add_parser("resolve-skill",help="resolve a local private learned skill alias")
    p.add_argument("name")
    p.set_defaults(fn=lambda a:resolve(h,h.skill_name(a.name)))
