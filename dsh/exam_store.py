#!/usr/bin/env python3
"""口试对话数据库：把每场考试的一问一答、逐条判定、最后的报告存进 SQLite。

为什么在 JSONL 之外再加一份：
  JSONL（Transcript.open）是**一场一个文件**，适合事后逐条核实一场；
  可是「这道题全班答成什么样」「哪个知识点判 ungradable 最多」「某个学生考过几次」
  这种**跨场次**的问题，要把几百个文件挨个读一遍。数据库一条 SQL 就够。

分工：
  - **JSONL 仍是原始记录**，数据库是它的索引副本。数据库坏了、删了，
    `import` 一遍目录就能从 JSONL 重建（幂等，同一场导两次不会重复）。
  - 写数据库失败**绝不影响考试**：Transcript 里只打一行警告，JSONL 照写。
  - 只用标准库 sqlite3；多线程服务器下每次操作单独开连接 + WAL。

库里存的是学生的作答，**数据库文件不要放进仓库**（默认放在对话记录目录下）。

表：
  sessions   一场考试：学生、范围、开始/结束时间、JSONL 路径、报告(JSON)
  exchanges  一问一答：题目、作答、是否追问、得分/满分、时间
  judgements 一条要点的判定：要点、权重、covered / missed / ungradable、备注

适用范围：
  与学科、题库无关 —— 只认 dsh.scoring 的 Transcript / Exchange 结构，任何用它记录的
  口试（或别的一问一答式考核）都能接。表里没有任何课程专用的字段。

接入（三步）：
    from dsh.exam_store import ExamStore
    from dsh.scoring import Transcript

    store = ExamStore("transcripts/exams.db")             # 库文件不存在会自动建
    t = Transcript(student="s01", scope="第3章", store=store).open("transcripts/s01.jsonl")
    t.append(exchange)        # 每答一题：JSONL 落盘 + 写一行进库
    t.finish(report_dict)     # 出报告时：记结束时间和报告
  不传 store 时 Transcript 的行为与原来完全一样。已有的历史 JSONL 用 import 补进库。

  查询也可以直接在 Python 里调：store.sessions(student=...)、store.session(id)、
  store.search("关键词")、store.topic_stats()，返回的都是 dict 列表。

命令行：
  python -m dsh.exam_store DB import DIR       把目录下所有 *.jsonl 导进来（可重复跑）
  python -m dsh.exam_store DB list [--student S] [--limit N]
  python -m dsh.exam_store DB show SESSION_ID
  python -m dsh.exam_store DB search 关键词     在题目和作答里搜
  python -m dsh.exam_store DB stats            按知识点统计判定分布
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id  TEXT PRIMARY KEY,
    student     TEXT NOT NULL DEFAULT '',
    scope       TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL DEFAULT '',
    finished_at TEXT,
    jsonl_path  TEXT,
    report_json TEXT,
    meta_json   TEXT
);
CREATE TABLE IF NOT EXISTS exchanges (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    topic       TEXT NOT NULL DEFAULT '',
    question    TEXT NOT NULL DEFAULT '',
    answer      TEXT NOT NULL DEFAULT '',
    is_probe    INTEGER NOT NULL DEFAULT 0,
    withheld    INTEGER NOT NULL DEFAULT 0,
    asked_at    TEXT NOT NULL DEFAULT '',
    earned      REAL NOT NULL DEFAULT 0,
    possible    REAL NOT NULL DEFAULT 0,
    UNIQUE (session_id, seq)
);
CREATE TABLE IF NOT EXISTS judgements (
    exchange_id INTEGER NOT NULL REFERENCES exchanges(id) ON DELETE CASCADE,
    point       TEXT NOT NULL DEFAULT '',
    weight      REAL NOT NULL DEFAULT 1,
    source      TEXT NOT NULL DEFAULT '',
    verdict     TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_sessions_student ON sessions(student);
CREATE INDEX IF NOT EXISTS ix_exchanges_topic ON exchanges(topic);
CREATE INDEX IF NOT EXISTS ix_judgements_ex ON judgements(exchange_id);
"""


class ExamStore:
    """线程安全：每次操作单独开连接，写操作再加一把进程内锁。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """开连接 → 成功提交 / 出错回滚 → **一定关掉**。
        sqlite3 自己的 `with conn:` 只管提交不管关，连接会一直挂着 ——
        Windows 上文件被占着删不掉，服务器长跑还会漏连接。"""
        c = sqlite3.connect(self.path, timeout=30)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            with c:
                yield c
        finally:
            c.close()

    # ── 写 ──

    def start(self, transcript: Any, jsonl_path: str | Path | None = None,
              meta: dict | None = None) -> None:
        """登记一场考试。同一 session_id 再登记一次只更新表头，不清掉已有的问答。"""
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO sessions(session_id, student, scope, started_at, jsonl_path, meta_json)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET"
                " student=excluded.student, scope=excluded.scope, started_at=excluded.started_at,"
                " jsonl_path=COALESCE(excluded.jsonl_path, sessions.jsonl_path),"
                " meta_json=COALESCE(excluded.meta_json, sessions.meta_json)",
                (transcript.session_id, transcript.student, transcript.scope,
                 transcript.started_at, str(jsonl_path) if jsonl_path else None,
                 json.dumps(meta, ensure_ascii=False) if meta else None))

    def add(self, session_id: str, seq: int, ex: Any) -> int:
        """写一问一答（连同逐条判定）。同一 (场次, 序号) 再写一次会覆盖，不会重复。"""
        with self._lock, self._conn() as c:
            return self._add(c, session_id, seq, ex)

    @staticmethod
    def _add(c: sqlite3.Connection, session_id: str, seq: int, ex: Any) -> int:
        c.execute("DELETE FROM exchanges WHERE session_id=? AND seq=?", (session_id, seq))
        cur = c.execute(
            "INSERT INTO exchanges(session_id, seq, topic, question, answer, is_probe, withheld,"
            " asked_at, earned, possible) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (session_id, seq, ex.topic, ex.question, ex.answer, int(bool(ex.is_probe)),
             int(bool(ex.withheld)), ex.asked_at, float(ex.earned), float(ex.possible)))
        eid = cur.lastrowid
        c.executemany(
            "INSERT INTO judgements(exchange_id, point, weight, source, verdict, note) VALUES (?,?,?,?,?,?)",
            [(eid, j.point.text, float(j.point.weight), j.point.source or "", j.verdict, j.note or "")
             for j in ex.judgements])
        return eid

    def finish(self, session_id: str, report: dict | None = None) -> None:
        """考完出报告时调用：记结束时间和报告。报告里不能 JSON 化的值转成字符串。"""
        with self._lock, self._conn() as c:
            c.execute("UPDATE sessions SET finished_at=?, report_json=? WHERE session_id=?",
                      (time.strftime("%Y-%m-%dT%H:%M:%S"),
                       json.dumps(report, ensure_ascii=False, default=str) if report is not None else None,
                       session_id))

    def import_jsonl(self, path: str | Path) -> tuple[str, int]:
        """从一个 JSONL 记录导入（或重新导入）一场。返回 (session_id, 问答条数)。幂等。"""
        from dsh.scoring import Transcript                    # 延迟导入，避免循环
        t = Transcript.load(path)
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO sessions(session_id, student, scope, started_at, jsonl_path)"
                " VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET"
                " student=excluded.student, scope=excluded.scope, started_at=excluded.started_at,"
                " jsonl_path=excluded.jsonl_path",
                (t.session_id, t.student, t.scope, t.started_at, str(path)))
            c.execute("DELETE FROM exchanges WHERE session_id=? AND seq>=?",
                      (t.session_id, len(t.exchanges)))
            for i, ex in enumerate(t.exchanges):
                self._add(c, t.session_id, i, ex)
        return t.session_id, len(t.exchanges)

    def import_dir(self, folder: str | Path, pattern: str = "*.jsonl") -> tuple[int, int]:
        n_s = n_e = 0
        for p in sorted(Path(folder).glob(pattern)):
            try:
                _, n = self.import_jsonl(p)
            except Exception as exc:                          # noqa: BLE001
                print(f"  跳过 {p.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            n_s += 1
            n_e += n
        return n_s, n_e

    # ── 读 ──

    def sessions(self, student: str | None = None, limit: int = 50) -> list[dict]:
        q = ("SELECT s.*, COUNT(e.id) AS n, SUM(CASE WHEN e.is_probe=0 THEN e.earned END) AS earned,"
             " SUM(CASE WHEN e.is_probe=0 THEN e.possible END) AS possible"
             " FROM sessions s LEFT JOIN exchanges e USING(session_id)")
        args: list = []
        if student:
            q += " WHERE s.student LIKE ?"
            args.append(f"%{student}%")
        q += " GROUP BY s.session_id ORDER BY s.started_at DESC LIMIT ?"
        args.append(limit)
        with self._conn() as c:
            return [dict(r) for r in c.execute(q, args)]

    def session(self, session_id: str) -> dict | None:
        """一场的完整内容：表头、报告、每一问一答和逐条判定。session_id 可以只给前缀。"""
        with self._conn() as c:
            s = c.execute("SELECT * FROM sessions WHERE session_id LIKE ? ORDER BY started_at DESC",
                          (session_id + "%",)).fetchone()
            if not s:
                return None
            out = dict(s)
            out["report"] = json.loads(s["report_json"]) if s["report_json"] else None
            out["meta"] = json.loads(s["meta_json"]) if s["meta_json"] else None
            out["exchanges"] = []
            for e in c.execute("SELECT * FROM exchanges WHERE session_id=? ORDER BY seq",
                               (s["session_id"],)):
                d = dict(e)
                d["judgements"] = [dict(j) for j in c.execute(
                    "SELECT point, weight, source, verdict, note FROM judgements WHERE exchange_id=?",
                    (e["id"],))]
                out["exchanges"].append(d)
            return out

    def search(self, text: str, limit: int = 50) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT s.student, s.started_at, e.session_id, e.seq, e.topic, e.question, e.answer,"
                " e.earned, e.possible FROM exchanges e JOIN sessions s USING(session_id)"
                " WHERE e.question LIKE ? OR e.answer LIKE ? ORDER BY s.started_at DESC LIMIT ?",
                (f"%{text}%", f"%{text}%", limit))]

    def topic_stats(self) -> list[dict]:
        """每个知识点：被问了几次、covered / missed / ungradable 各占多少（只算正题）。"""
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT e.topic, COUNT(DISTINCT e.id) AS asked,"
                " SUM(j.verdict='covered') AS covered, SUM(j.verdict='missed') AS missed,"
                " SUM(j.verdict='ungradable') AS ungradable"
                " FROM exchanges e JOIN judgements j ON j.exchange_id=e.id"
                " WHERE e.is_probe=0 GROUP BY e.topic ORDER BY asked DESC")]


# ── 命令行 ──

def _print_rows(rows: Iterable[dict], cols: list[str]) -> None:
    for r in rows:
        print("  ".join(str(r.get(c, "") if r.get(c) is not None else "")[:40] for c in cols))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dsh.exam_store", description="口试对话数据库")
    ap.add_argument("db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import"); p.add_argument("folder"); p.add_argument("--pattern", default="*.jsonl")
    p = sub.add_parser("list"); p.add_argument("--student"); p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("show"); p.add_argument("session_id")
    p = sub.add_parser("search"); p.add_argument("text"); p.add_argument("--limit", type=int, default=50)
    sub.add_parser("stats")
    a = ap.parse_args(argv)
    st = ExamStore(a.db)
    if a.cmd == "import":
        n_s, n_e = st.import_dir(a.folder, a.pattern)
        print(f"导入 {n_s} 场、{n_e} 条问答 -> {st.path}")
    elif a.cmd == "list":
        _print_rows(st.sessions(a.student, a.limit),
                    ["session_id", "started_at", "student", "n", "earned", "possible", "finished_at"])
    elif a.cmd == "show":
        s = st.session(a.session_id)
        if not s:
            print("没有这一场")
            return 1
        print(f"{s['student']} · {s['scope']} · {s['started_at']} → {s['finished_at'] or '未出报告'}")
        for e in s["exchanges"]:
            tag = "追问" if e["is_probe"] else "正题"
            print(f"\n[{e['seq'] + 1}·{tag}] {e['topic']}\n  问：{e['question']}\n  答：{e['answer']}")
            for j in e["judgements"]:
                print(f"    {j['verdict']:<10} {j['point']}" + (f"（{j['note']}）" if j["note"] else ""))
    elif a.cmd == "search":
        _print_rows(st.search(a.text, a.limit), ["started_at", "student", "topic", "question", "answer"])
    elif a.cmd == "stats":
        _print_rows(st.topic_stats(), ["topic", "asked", "covered", "missed", "ungradable"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
