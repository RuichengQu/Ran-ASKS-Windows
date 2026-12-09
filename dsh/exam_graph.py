#!/usr/bin/env python3
"""口试专用知识图谱：知识点 + 「先学 A 才能学 B」的先修边，每条边带出处、证据和审核状态。

为什么不直接用 cross-domain/graph.db（ASKS 通用图谱）：
  通用图谱是给「读文献、建知识库」设计的，节点是页面和实体，谓词是自由字符串。
  口试只要一件事 —— **知识点之间的先修关系** —— 而它在通用图谱里有三个毛病：
    1. 边上没有证据：「前置」边 164 条，edge_evidence 里一条都没有，老师没法核对；
    2. 两头的名字不统一：有的写 slug、有的写中文标题、有的标题入库时被改坏，
       使用方得自己写一堆兜底去认（见口试项目 exam_core.prereq_map 的注释）；
    3. 没有「待审 / 已审」之分：模型起草的边和老师认可的边混在一起。
  这里把口试要的那一小块单独存一份，结构为口试而定：
    topics     知识点（slug 是唯一键）、标题、章节、概述、别名、题目数
    prereqs    先修边 (pre → topic)：来源、证据原文、证据出处、状态、审核人、备注
    changes    每次增删改都记一笔，谁在什么时候把哪条边从什么状态改成什么

状态：approved（考试用）/ pending（起草的，等老师审）/ rejected（审过不要，留着防止重复起草）。
**考试只读 approved。** pending 再多也不改变考试行为。

只用标准库。库文件里有课件原文（证据），**不要放进公开仓库**。

适用范围：
  这里只有**框架**（表结构、审核流程、体检），不带任何课程的内容，换一门课可以直接用。
  知识点和先修边要用各自课程的材料去建 —— 本仓库不附带建库脚本，因为数据从哪来
  （课件、题库、已有图谱）每门课都不一样。唯一和课程结构相关的是 topics.chapter：
  体检时拿它查「先修排在更后面的章」；不分章的课程留空即可，这一项体检自动跳过。

接入：
    from dsh.exam_graph import ExamGraph, PENDING

    g = ExamGraph("graph/exam_graph.db")                  # 库文件不存在会自动建
    g.upsert_topic("residue-theorem", title="留数定理", chapter=5, section="5.1")
    g.propose("laurent-series", "residue-theorem", origin="model-draft",
              evidence="课件原句……", evidence_src="第5章 第2页")      # 默认 pending
    g.review("laurent-series", "residue-theorem", "approved", by="老师")  # 人工批准
    prereq = g.prereq_map()   # {topic: [pre, ...]}，只含 approved —— 出题/诊断就读这个
  propose 不会覆盖已有的边（审过的不会被重新起草冲掉）；每次状态变化都记在 changes 表。

命令行：
  python -m dsh.exam_graph DB check                  体检：环、孤点、没题的点、没证据的边……
  python -m dsh.exam_graph DB list [--status S] [--topic T]
  python -m dsh.exam_graph DB approve PRE TOPIC [--by 名字] [--note ...]
  python -m dsh.exam_graph DB reject  PRE TOPIC [--by 名字] [--note ...]
  python -m dsh.exam_graph DB add     PRE TOPIC [--by 名字] [--note ...]   老师直接加一条（即 approved）
  python -m dsh.exam_graph DB export FILE.json       导出 approved 的先修表（topic -> [pre...]）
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
from typing import Iterator

APPROVED, PENDING, REJECTED = "approved", "pending", "rejected"
STATUSES = (APPROVED, PENDING, REJECTED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    slug        TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    chapter     INTEGER,
    section     TEXT NOT NULL DEFAULT '',
    summary     TEXT NOT NULL DEFAULT '',
    aliases     TEXT NOT NULL DEFAULT '[]',
    n_questions INTEGER NOT NULL DEFAULT 0,
    n_concept   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS prereqs (
    pre         TEXT NOT NULL REFERENCES topics(slug),
    topic       TEXT NOT NULL REFERENCES topics(slug),
    status      TEXT NOT NULL CHECK (status IN ('approved','pending','rejected')),
    origin      TEXT NOT NULL DEFAULT '',
    evidence    TEXT NOT NULL DEFAULT '',
    evidence_src TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (pre, topic),
    CHECK (pre <> topic)
);
CREATE TABLE IF NOT EXISTS changes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    pre         TEXT NOT NULL,
    topic       TEXT NOT NULL,
    old_status  TEXT,
    new_status  TEXT,
    by          TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_prereqs_topic ON prereqs(topic, status);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class ExamGraph:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            with c:
                yield c
        finally:
            c.close()

    # ── 知识点 ──

    def upsert_topic(self, slug: str, title: str = "", chapter: int | None = None, section: str = "",
                     summary: str = "", aliases: list[str] | None = None,
                     n_questions: int = 0, n_concept: int = 0) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO topics VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET"
                " title=excluded.title, chapter=excluded.chapter, section=excluded.section,"
                " summary=excluded.summary, aliases=excluded.aliases,"
                " n_questions=excluded.n_questions, n_concept=excluded.n_concept",
                (slug, title, chapter, section, summary,
                 json.dumps(aliases or [], ensure_ascii=False), n_questions, n_concept))

    def topics(self) -> dict[str, dict]:
        with self._conn() as c:
            out = {}
            for r in c.execute("SELECT * FROM topics ORDER BY chapter, section, slug"):
                d = dict(r)
                d["aliases"] = json.loads(d["aliases"] or "[]")
                out[d["slug"]] = d
            return out

    # ── 先修边 ──

    def propose(self, pre: str, topic: str, origin: str, evidence: str = "", evidence_src: str = "",
                status: str = PENDING, note: str = "", by: str = "") -> bool:
        """加一条边。**已经有的不动**（审过的结论不能被重新起草覆盖掉）；返回是否新加了。"""
        if status not in STATUSES:
            raise ValueError(f"status 只能是 {STATUSES}")
        if pre == topic:
            raise ValueError("先修不能是自己")
        with self._lock, self._conn() as c:
            if c.execute("SELECT 1 FROM prereqs WHERE pre=? AND topic=?", (pre, topic)).fetchone():
                return False
            c.execute("INSERT INTO prereqs(pre, topic, status, origin, evidence, evidence_src, note,"
                      " reviewed_by, reviewed_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (pre, topic, status, origin, evidence, evidence_src, note, by,
                       _now() if status != PENDING and by else None, _now()))
            c.execute("INSERT INTO changes(at, pre, topic, old_status, new_status, by, note)"
                      " VALUES (?,?,?,?,?,?,?)", (_now(), pre, topic, None, status, by or origin, note))
            return True

    def set_evidence(self, pre: str, topic: str, evidence: str, evidence_src: str) -> None:
        """补证据（不改状态）。只在原来没有证据时才写。"""
        with self._lock, self._conn() as c:
            c.execute("UPDATE prereqs SET evidence=?, evidence_src=? WHERE pre=? AND topic=? AND evidence=''",
                      (evidence, evidence_src, pre, topic))

    def review(self, pre: str, topic: str, status: str, by: str, note: str = "") -> None:
        """老师审一条：改状态、记审核人和时间，并留一笔变更记录。没有这条边就报错。"""
        if status not in STATUSES:
            raise ValueError(f"status 只能是 {STATUSES}")
        with self._lock, self._conn() as c:
            r = c.execute("SELECT status FROM prereqs WHERE pre=? AND topic=?", (pre, topic)).fetchone()
            if not r:
                raise KeyError(f"没有这条边：{pre} -> {topic}")
            c.execute("UPDATE prereqs SET status=?, reviewed_by=?, reviewed_at=?,"
                      " note=CASE WHEN ?<>'' THEN ? ELSE note END WHERE pre=? AND topic=?",
                      (status, by, _now(), note, note, pre, topic))
            c.execute("INSERT INTO changes(at, pre, topic, old_status, new_status, by, note)"
                      " VALUES (?,?,?,?,?,?,?)", (_now(), pre, topic, r["status"], status, by, note))

    def edges(self, status: str | None = None, topic: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM prereqs WHERE 1=1", []
        if status:
            q += " AND status=?"; args.append(status)
        if topic:
            q += " AND (topic=? OR pre=?)"; args += [topic, topic]
        with self._conn() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY topic, pre", args)]

    def prereq_map(self) -> dict[str, list[str]]:
        """考试用：topic -> [先修...]，**只含 approved**。"""
        out: dict[str, list[str]] = {}
        for e in self.edges(APPROVED):
            out.setdefault(e["topic"], []).append(e["pre"])
        return out

    def changes(self, limit: int = 100) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM changes ORDER BY id DESC LIMIT ?", (limit,))]

    # ── 体检 ──

    def check(self) -> dict:
        """为口试体检。每一项都是「考试会因此出问题」的情况，不是风格问题。"""
        tp = self.topics()
        app = self.edges(APPROVED)
        pm: dict[str, list[str]] = {}
        for e in app:
            pm.setdefault(e["topic"], []).append(e["pre"])
        # 环：有环时回溯追问会兜圈子
        cycles, color = [], {}

        def dfs(u, stack):
            color[u] = 1
            stack.append(u)
            for v in pm.get(u, []):
                if color.get(v) == 1:
                    cycles.append(stack[stack.index(v):] + [v])
                elif not color.get(v):
                    dfs(v, stack)
            stack.pop()
            color[u] = 2
        for u in list(pm):
            if not color.get(u):
                dfs(u, [])
        has_pre = set(pm)
        is_pre = {p for v in pm.values() for p in v}
        rep = {
            "topics": len(tp), "approved": len(app),
            "pending": len(self.edges(PENDING)), "rejected": len(self.edges(REJECTED)),
            # 边指向图里不存在的知识点 —— 考试会静默跳过这个先修
            "dangling": [e for e in app if e["pre"] not in tp or e["topic"] not in tp],
            "cycles": cycles,
            # 和谁都不连的点 —— 答错了没有可回溯的先修，答对了也推不出别的
            "isolated": [s for s in tp if s not in has_pre and s not in is_pre],
            # 没有题的点 —— 图上有，可考试问不到
            "no_questions": [s for s, t in tp.items() if not t["n_questions"]],
            # 先修出现在**更后面**的章 —— 多半画反了
            "backward": [e for e in app if tp.get(e["pre"], {}).get("chapter") and tp.get(e["topic"], {}).get("chapter")
                         and tp[e["pre"]]["chapter"] > tp[e["topic"]]["chapter"]],
            # 没证据的边 —— 老师没法核对
            "no_evidence": [e for e in app if not e["evidence"]],
        }
        return rep


# ── 命令行 ──

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dsh.exam_graph", description="口试专用知识图谱")
    ap.add_argument("db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    p = sub.add_parser("list"); p.add_argument("--status"); p.add_argument("--topic")
    for name in ("approve", "reject", "add"):
        p = sub.add_parser(name); p.add_argument("pre"); p.add_argument("topic")
        p.add_argument("--by", default="老师"); p.add_argument("--note", default="")
    p = sub.add_parser("export"); p.add_argument("file")
    a = ap.parse_args(argv)
    g = ExamGraph(a.db)
    tp = g.topics()
    name = lambda s: f"{tp[s]['title']}({s})" if s in tp else f"?{s}"   # noqa: E731
    if a.cmd == "check":
        r = g.check()
        print(f"知识点 {r['topics']} · 先修边 已审 {r['approved']} / 待审 {r['pending']} / 不要 {r['rejected']}")
        for k, label in [("dangling", "指向不存在的知识点"), ("cycles", "环"), ("backward", "先修在更后面的章"),
                         ("isolated", "孤立的知识点"), ("no_questions", "没有题的知识点"),
                         ("no_evidence", "没有证据的边")]:
            v = r[k]
            print(f"  {label}: {len(v)}")
            for x in v[:8]:
                if isinstance(x, dict):
                    print(f"      {name(x['pre'])} -> {name(x['topic'])}")
                elif isinstance(x, list):
                    print("      " + " -> ".join(name(s) for s in x))
                else:
                    print(f"      {name(x)}")
        return 1 if (r["dangling"] or r["cycles"]) else 0
    if a.cmd == "list":
        for e in g.edges(a.status, a.topic):
            print(f"[{e['status']}] {name(e['pre'])} -> {name(e['topic'])}  ·{e['origin']}"
                  + (f"\n     证据（{e['evidence_src']}）：{e['evidence'][:80]}" if e["evidence"] else ""))
        return 0
    if a.cmd in ("approve", "reject"):
        try:
            g.review(a.pre, a.topic, APPROVED if a.cmd == "approve" else REJECTED, a.by, a.note)
        except KeyError as exc:
            print(exc)
            return 1
        return 0
    if a.cmd == "add":
        for s in (a.pre, a.topic):
            if s not in tp:
                print(f"没有这个知识点：{s}")
                return 1
        if not g.propose(a.pre, a.topic, origin="老师手加", status=APPROVED, by=a.by, note=a.note):
            g.review(a.pre, a.topic, APPROVED, a.by, a.note)
        return 0
    if a.cmd == "export":
        Path(a.file).write_text(json.dumps(g.prereq_map(), ensure_ascii=False, indent=1), encoding="utf-8")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
