"""Local workbench/learner bridge. Owner guidance is not validation evidence."""
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import experience_triage as triage

OPTIONS = [
    {"id": "workflow", "label": "只适用于原工作流"},
    {"id": "general", "label": "可用于同类任务"},
    {"id": "skip", "label": "不收录这条经验"},
]
GUIDANCE = {
    "workflow": "Limit this lesson to its original workflow; do not generalize.",
    "general": "Consider reuse for tasks of the same class only if source observations support it.",
}
REASONS = {
    "mixed_scope": "这条经验可能混入了项目专用步骤，需要确认哪些做法可以复用。",
    "unconfirmed_boundary": "这条经验的适用范围不明确，需要确认它适合哪些同类任务。",
}
ID = re.compile(r"[a-f0-9]{64}:[0-9]+(?:\.[0-9]+)?\Z")
SAFE_NAME = re.compile(r"learned-[a-z0-9]+(?:-[a-z0-9]+)*\Z")
SCHEMA = """CREATE TABLE IF NOT EXISTS owner_feedback (
 id TEXT PRIMARY KEY, skill TEXT NOT NULL, reason TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
 choice TEXT, answer TEXT, created_at REAL NOT NULL, answered_at REAL
)"""

def path():
    return Path(os.environ.get("SKILLHUB_FEEDBACK_DB") or str(Path.home() /
        "Library/Application Support/AgentSkillHub/OpenViking/registry/.skillhub-state/queue.sqlite3"))

def ask(db, key, skill, reason, now=None):
    """One question per real ambiguous job; unrelated learning continues."""
    if reason not in REASONS or not SAFE_NAME.fullmatch(skill) or not ID.fullmatch(key):
        return False
    now = time.time() if now is None else now
    db.execute(SCHEMA)
    row = db.execute("SELECT status FROM owner_feedback WHERE id=?", (key,)).fetchone()
    if row:
        return row[0] == "pending"
    if db.execute("SELECT count(*) FROM owner_feedback WHERE status='pending'").fetchone()[0] >= 8:
        return False
    opened=db.execute("""INSERT OR IGNORE INTO owner_feedback
        (id,skill,reason,created_at) VALUES (?,?,?,?)""", (key,skill,reason,now)).rowcount == 1
    if opened:
        db.execute("UPDATE auto_jobs SET status='awaiting_feedback' WHERE id=?",(key,))
    return opened

def guidance(db,key):
    db.execute(SCHEMA)
    row=db.execute("SELECT choice,answer FROM owner_feedback WHERE id=? AND status='answered'",(key,)).fetchone()
    if not row:
        return None
    choice,answer=row
    return choice, GUIDANCE.get(choice, answer)

def list_questions(db):
    try:
        rows=db.execute("""SELECT id,skill,reason,revision,status,choice,answer,created_at,answered_at
            FROM owner_feedback ORDER BY (status='pending') DESC, created_at DESC LIMIT 50""")
        return {"questions":[{
           "id":key,"title":"确认技能适用范围："+skill,"context":REASONS[reason],
           "options":OPTIONS,"revision":revision,"status":status,"choice":choice,"answer":answer,
           "created_at":created,"answered_at":answered
        } for key,skill,reason,revision,status,choice,answer,created,answered in rows]}
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return {"questions":[]}

def answer_question(db,payload):
    if not isinstance(payload,dict) or set(payload) - {"id","revision","choice","text"}:
        raise ValueError("问题格式不正确")
    key, revision, choice = (payload.get(x) for x in ("id","revision","choice"))
    text=payload.get("text")
    if not isinstance(key,str) or not ID.fullmatch(key) or type(revision) is not int or not isinstance(choice,str):
        raise ValueError("问题或版本无效")
    if choice=="custom":
        if not isinstance(text,str) or not text.strip() or len(text.encode())>1200 or re.search(r"[\x00-\x1f\x7f]", text):
            raise ValueError("请用一行简短文字说明适用范围")
        text=text.strip()
        if triage.HARD.search(text) or triage.PATH.search(text) or triage.PRIVATE_LINE.search(text) or triage.MUTATING.search(text):
            raise ValueError("请去掉路径、敏感信息或操作指令，只描述适用范围")
    elif choice in (*GUIDANCE,"skip") and text in (None,""):
        text=None
    else:
        raise ValueError("请选择有效选项")
    db.execute("BEGIN IMMEDIATE")
    try:
        row=db.execute("SELECT status,revision FROM owner_feedback WHERE id=?",(key,)).fetchone()
        if row!=("pending",revision):
            raise ValueError("问题已回答或页面已过期，请刷新")
        cur=db.execute("""UPDATE auto_jobs SET status=?, attempts=0, retry_at=0, error_code=''
           WHERE id=? AND status='awaiting_feedback'""", ("skipped" if choice=="skip" else "retry",key))
        if cur.rowcount!=1:
            raise ValueError("对应经验已不再等待反馈")
        db.execute("DELETE FROM auto_seen WHERE id=? AND status='needs_evidence'",(key,))
        db.execute("""UPDATE owner_feedback SET status=?, revision=revision+1, choice=?,answer=?,answered_at=?
            WHERE id=?""",("dismissed" if choice=="skip" else "answered",choice,text,time.time(),key))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"ok":True}

def main(argv=None):
    argv=sys.argv[1:] if argv is None else argv
    try:
        if argv not in (["list"],["answer"]):
            raise ValueError("命令无效")
        p=path()
        if not p.is_absolute() or p.is_symlink() or any(d.is_symlink() for d in p.parents):
            raise ValueError("反馈数据库路径无效")
        if not p.is_file() and argv==["list"]:
            result={"questions":[]}
        else:
            con=sqlite3.connect(p.as_uri()+"?mode="+("ro" if argv==["list"] else "rw"), uri=True,timeout=4)
            try:
                if argv==["list"]:
                    result=list_questions(con)
                else:
                    raw=sys.stdin.buffer.read(4097)
                    if len(raw)>4096:
                        raise ValueError("回答太长")
                    result=answer_question(con,json.loads(raw))
            finally:
                con.close()
    except (ValueError,sqlite3.Error,OSError) as exc:
        result={"ok":False,"error":str(exc) if type(exc) is ValueError else "反馈暂时不可用，请刷新后再试"}
    print(json.dumps(result,ensure_ascii=False))
if __name__=="__main__":
    main()
