"""Anonymous client reports only. Never use these counts as verification evidence."""
import json
import re

from hub_v3 import db, must, sha


def _ensure(c):
    c.execute("""CREATE TABLE IF NOT EXISTS task_metrics (
        task_key TEXT PRIMARY KEY, agent TEXT NOT NULL, category_hash TEXT NOT NULL,
        skill_hash TEXT, version TEXT, mode TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reminded TEXT, outcome TEXT, finished_at TEXT,
        selection TEXT NOT NULL DEFAULT 'unknown', used INTEGER)""")
    def columns():
        return {row[1] for row in c.execute("PRAGMA table_info(task_metrics)")}

    if not {"selection", "used"} <= columns():
        c.execute("BEGIN IMMEDIATE")
        existing = columns()  # Another connection may have migrated while we waited.
        if "selection" not in existing:
            c.execute("ALTER TABLE task_metrics ADD COLUMN selection TEXT NOT NULL DEFAULT 'unknown'")
        if "used" not in existing:
            c.execute("ALTER TABLE task_metrics ADD COLUMN used INTEGER")


def _digest(kind, *values):
    return sha(json.dumps([kind, *values], ensure_ascii=True).encode())


def _short(value):
    must(isinstance(value, str) and 0 < len(value) <= 128 and value.strip()
         and value.isprintable(), "invalid task metadata")
    return value


def _key(agent, sid, task_id):
    must(agent in ("codex", "hermes", "antigravity"), "invalid agent")
    return _digest("task", agent, _short(sid), _short(task_id))


def begin(h, agent, sid, task_id, category, skill=None, version=None, mode=None,
          selection="automatic"):
    must(selection in ("automatic", "named", "synthetic"), "invalid selection")
    key = _key(agent, sid, task_id)
    if mode is None:
        mode = "unknown"
    must(mode in ("none", "trial", "verified", "conflict", "hint", "blocked", "unknown"),
         "invalid mode")
    if version is not None:
        must(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", _short(version)), "invalid version")
    fields = (_digest("category", _short(category)),
              None if skill is None else _digest("skill", _short(skill)), version, mode, selection)
    with db(h) as c:
        _ensure(c)
        changed = c.execute("""INSERT INTO task_metrics
            (task_key, agent, category_hash, skill_hash, version, mode, selection)
            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(task_key) DO UPDATE SET
                skill_hash=excluded.skill_hash, version=excluded.version,
                mode=excluded.mode, selection=excluded.selection
            WHERE finished_at IS NULL AND category_hash=excluded.category_hash
              AND mode IN ('conflict','blocked','none','hint')
              AND excluded.mode IN ('trial','verified') AND excluded.skill_hash IS NOT NULL
              AND (selection='synthetic')=(excluded.selection='synthetic')""",
            (key, agent, *fields)).rowcount
        if not changed:
            row = c.execute("""SELECT category_hash, skill_hash, version, mode, selection
                               FROM task_metrics WHERE task_key=?""", (key,)).fetchone()
            must(row == fields or (row[-1] == "unknown" and selection == "automatic"
                                   and row[:-1] == fields[:-1]), "conflicting task start")
    return {"ok": True, "replayed": not changed, "source": "client_report"}


def finish(h, agent, sid, task_id, reminded, outcome, used=None):
    must(used is None or isinstance(used, bool), "invalid used")
    key = _key(agent, sid, task_id)
    must(reminded in ("yes", "no", "unknown", "not_applicable"), "invalid reminded")
    must(outcome in ("success", "failure", "unknown", "skipped"), "invalid outcome")
    with db(h) as c:
        _ensure(c)
        updated = c.execute("""UPDATE task_metrics SET reminded=?, outcome=?, used=?,
            finished_at=CURRENT_TIMESTAMP WHERE task_key=? AND finished_at IS NULL""",
            (reminded, outcome, used, key)).rowcount
        if not updated:
            row = c.execute("SELECT reminded, outcome, used FROM task_metrics WHERE task_key=?",
                            (key,)).fetchone()
            must(row is not None, "task not started")
            must(row == (reminded, outcome, used), "conflicting task finish")
    return {"ok": True, "replayed": not updated, "source": "client_report"}


def _counts():
    return dict(tasks=0, finished=0, reminded=0, eligible=0, unknown=0, not_applicable=0,
                success=0, failure=0, skipped=0, outcome_unknown=0,
                used=0, unused=0, usage_unknown=0, usage_inconsistent=0,
                matched=0, matched_used=0, matched_unused=0, matched_unknown=0,
                no_match=0, hint_only=0, blocked_match=0, selection_unknown=0, stale_open=0)


def _rates(counts):
    eligible = counts["eligible"]
    applicable = eligible + counts["unknown"]
    counts["reminder_rate"] = counts["reminded"] / eligible if eligible else None
    counts["coverage"] = eligible / applicable if applicable else None
    known = counts["used"] + counts["unused"]
    counts["usage_rate"] = counts["used"] / known if known else None
    known_matched=counts["matched_used"]+counts["matched_unused"]
    counts["matched_usage_rate"]=counts["matched_used"]/known_matched if known_matched else None
    return counts


def summary(h):
    """Natural starts only, with synthetic reports isolated in by_selection."""
    total = _counts()
    groups = {name: {} for name in ("by_agent", "by_category", "by_version", "by_mode", "by_selection")}
    first = last = None
    with db(h) as c:
        _ensure(c)
        for agent, category, skill, version, mode, selection, used, reminder, outcome, n, start, end, stale in c.execute("""
            SELECT agent, category_hash, skill_hash, version, mode, selection, used, reminded, outcome,
                   count(*), min(started_at), max(coalesce(finished_at, started_at)),
                   sum(CASE WHEN finished_at IS NULL AND started_at<datetime('now', '-2 days') THEN 1 ELSE 0 END)
            FROM task_metrics GROUP BY 1,2,3,4,5,6,7,8,9 ORDER BY 1,2,3,4,5,6,7,8,9"""):
            # Clients occasionally report "used" for their own method even
            # when no skill was returned. Keep the raw row, flag it, and do
            # not count it as Skill Hub reuse in any breakdown.
            impossible = bool(used and (mode not in {"trial", "verified"} or not skill or not version))
            if impossible:
                used = None
            buckets = [groups["by_selection"].setdefault(selection, _counts())]
            version_counts = None
            if selection != "synthetic":
                first = min(first or start, start)
                last = max(last or end, end)
                version_counts = groups["by_version"].setdefault((skill, version), _counts())
                buckets.extend([total, version_counts,
                                groups["by_agent"].setdefault(agent, _counts()),
                                groups["by_category"].setdefault(category, _counts()),
                                groups["by_mode"].setdefault(mode, _counts())])
            for counts in buckets:
                counts["tasks"] += n
                counts["stale_open"] += stale or 0
                if mode in ("trial","verified") and skill and version:
                    counts["matched"] += n
                    counts[{None:"matched_unknown",0:"matched_unused",1:"matched_used"}[used]] += n
                elif mode=="none":
                    counts["no_match"] += n
                elif mode=="hint":
                    counts["hint_only"] += n
                elif mode in ("blocked","conflict"):
                    counts["blocked_match"] += n
                else:
                    counts["selection_unknown"] += n
                if impossible:
                    counts["usage_inconsistent"] += n
                counts[{None: "usage_unknown", 0: "unused", 1: "used"}[used]] += n
                if outcome is not None:
                    counts["finished"] += n
                    if counts is not version_counts or used:
                        counts["outcome_unknown" if outcome == "unknown" else outcome] += n
                if reminder in ("yes", "no"):
                    counts["eligible"] += n
                    if reminder == "yes":
                        counts["reminded"] += n
                elif reminder == "not_applicable":
                    counts["not_applicable"] += n
                else:
                    counts["unknown"] += n
    versions = groups.pop("by_version")
    return {**_rates(total), "source": "client_report", "independent_evidence": False,
            "first_start_utc": first, "last_event_utc": last,
            "usage_basis": "used / (used + unused)",
            "matched_usage_basis": "matched_used / (matched_used + matched_unused)",
            "stale_open_basis": "unfinished for 2 days, observational only; late reports remain accepted",
            "coverage_basis": "eligible / (eligible + unknown)",
            "by_version": [dict(_rates(v), skill_hash=s, version=r)
                           for (s, r), v in versions.items()],
            **{name: {k: _rates(v) for k, v in group.items()} for name, group in groups.items()}}
