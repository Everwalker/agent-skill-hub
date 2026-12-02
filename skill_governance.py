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
           and meta.get("reviewer") == "automatic-heldout-v1"
           and isinstance(meta.get("version"), str) and VERSION.fullmatch(meta["version"]),
           "expected a held-out-tested private skill")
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


def hints(h, api, record, catalog):
    """Search only the private skills root using a normalized description, never raw Experience."""
    if not catalog or not getattr(api, "user", None):
        return {}
    try:
        data = api.search(h.PRIVATE, record["description"])
    except (AttributeError, OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        return {}
    roots = {h.PRIVATE, "viking://user/" + str(api.user) + "/skills"}
    if data.get("root_uri") not in roots:
        return {}
    out = {}
    for item in data["skills"][:10]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name,str) or name not in catalog or name == record["skill"]:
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
    if reviewer is None:
        return None
    candidates = hints(h, api, record, catalog)
    candidates = {n:text for n,text in candidates.items() if _same_procedure(h,record,n,text)}
    if not candidates:
        return None
    procedure = {k:record[k] for k in ("description","steps","verification","applies_when","does_not_apply")}
    verdict = reviewer({"proposed":procedure,"existing":candidates})
    if (isinstance(verdict,dict) and set(verdict)=={"exact_duplicate"}
            and isinstance(verdict["exact_duplicate"],str)
            and verdict["exact_duplicate"] in candidates):
        return verdict["exact_duplicate"]
    return None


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
