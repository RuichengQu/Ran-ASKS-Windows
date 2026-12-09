#!/usr/bin/env python3
"""口试对话数据库（dsh.exam_store）回归测试。不调模型，判定器用假的。

验证点：
- Transcript 挂上 store 后：表头、每条问答、逐条判定、报告都进库，且和 JSONL 一致
- 数据库写失败不影响考试：JSONL 照写，append 不抛
- 从 JSONL 导入是幂等的：同一场导两次不重复；崩在半路的半截行不进库
- 查询：列表（含得分汇总、追问不计分）、按前缀取一场、全文搜索、知识点统计
- 多线程同时写不丢条目
- 命令行 import / list / show / search / stats
"""
import json
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from dsh.exam_store import ExamStore, main
from dsh.scoring import COVERED, MISSED, UNGRADABLE, Exchange, PointJudgement, RubricPoint, Transcript


def ex(topic="t/a", q="共轭复数有什么性质？", a="虚部取反", verdicts=(COVERED, MISSED), probe=False):
    pts = [RubricPoint(f"要点{i}", 1.0, topic) for i in range(len(verdicts))]
    return Exchange(topic=topic, question=q, answer=a, is_probe=probe,
                    judgements=[PointJudgement(p, v, "备注" if v == MISSED else "") for p, v in zip(pts, verdicts)])


def test_transcript_writes_through_to_store():
    with tempfile.TemporaryDirectory() as d:
        st = ExamStore(Path(d) / "exams.db")
        t = Transcript(student="张三", scope="第一章", store=st).open(Path(d) / "a.jsonl")
        t.append(ex())
        t.append(ex(q="追问", a="不知道", verdicts=(MISSED,), probe=True))
        t.finish({"score": 1, "full": 2, "passed": False})
        s = st.session(t.session_id)
        assert s["student"] == "张三" and s["scope"] == "第一章"
        assert s["jsonl_path"].endswith("a.jsonl")
        assert [e["question"] for e in s["exchanges"]] == ["共轭复数有什么性质？", "追问"]
        assert [j["verdict"] for j in s["exchanges"][0]["judgements"]] == [COVERED, MISSED]
        assert s["exchanges"][0]["judgements"][1]["note"] == "备注"
        assert s["exchanges"][1]["is_probe"] == 1
        assert s["report"] == {"score": 1, "full": 2, "passed": False} and s["finished_at"]
        # 和 JSONL 读回来的一致
        back = Transcript.load(t.path)
        assert [e.answer for e in back.exchanges] == [e["answer"] for e in s["exchanges"]]


def test_store_failure_does_not_break_exam():
    class Broken:
        def start(self, *a): raise RuntimeError("disk full")
        def add(self, *a): raise RuntimeError("disk full")
        def finish(self, *a): raise RuntimeError("disk full")
    with tempfile.TemporaryDirectory() as d:
        t = Transcript(student="李四", store=Broken()).open(Path(d) / "b.jsonl")
        t.append(ex())
        t.finish({})
        assert len(Transcript.load(t.path).exchanges) == 1


def test_no_store_is_unchanged_behaviour():
    with tempfile.TemporaryDirectory() as d:
        t = Transcript().open(Path(d) / "c.jsonl")
        t.append(ex())
        t.finish({"x": 1})                     # 没配库：什么都不做、不报错
        assert len(Transcript.load(t.path).exchanges) == 1


def test_import_is_idempotent_and_skips_damaged_line():
    with tempfile.TemporaryDirectory() as d:
        t = Transcript(student="王五").open(Path(d) / "w.jsonl")
        t.append(ex())
        t.append(ex(topic="t/b", a="不会", verdicts=(MISSED, UNGRADABLE)))
        with t.path.open("a", encoding="utf-8") as f:
            f.write('{"type": "exchange", "topic": "t/c", "quest')        # 崩在半路
        st = ExamStore(Path(d) / "exams.db")
        assert st.import_dir(d) == (1, 2)
        assert st.import_dir(d) == (1, 2)
        s = st.session(t.session_id[:6])                                   # 前缀也能取
        assert len(s["exchanges"]) == 2
        assert len(st.sessions()) == 1


def test_queries():
    with tempfile.TemporaryDirectory() as d:
        st = ExamStore(Path(d) / "exams.db")
        for name in ("赵一", "钱二"):
            t = Transcript(student=name, store=st).open(Path(d) / f"{name}.jsonl")
            t.append(ex())                                                 # 1 / 2
            t.append(ex(topic="t/b", q="留数怎么算", a="用洛朗展开", verdicts=(COVERED,)))
            t.append(ex(q="追问", verdicts=(MISSED, MISSED), probe=True))   # 追问不计分
        rows = st.sessions(student="赵")
        assert len(rows) == 1 and rows[0]["n"] == 3
        assert rows[0]["earned"] == 2 and rows[0]["possible"] == 3
        hits = st.search("洛朗")
        assert len(hits) == 2 and {h["student"] for h in hits} == {"赵一", "钱二"}
        stats = {r["topic"]: r for r in st.topic_stats()}
        assert stats["t/a"]["asked"] == 2 and stats["t/a"]["covered"] == 2 and stats["t/a"]["missed"] == 2
        assert stats["t/b"]["covered"] == 2


def test_concurrent_writes():
    with tempfile.TemporaryDirectory() as d:
        st = ExamStore(Path(d) / "exams.db")
        ts = [Transcript(student=f"s{i}", store=st).open(Path(d) / f"{i}.jsonl") for i in range(6)]

        def run(t):
            for _ in range(10):
                t.append(ex())
        th = [threading.Thread(target=run, args=(t,)) for t in ts]
        [x.start() for x in th]
        [x.join() for x in th]
        assert sum(r["n"] for r in st.sessions()) == 60


def test_cli():
    with tempfile.TemporaryDirectory() as d:
        t = Transcript(student="孙三").open(Path(d) / "s.jsonl")
        t.append(ex())
        db = str(Path(d) / "exams.db")
        assert main([db, "import", d]) == 0
        assert main([db, "list"]) == 0
        assert main([db, "show", t.session_id]) == 0
        assert main([db, "show", "nope"]) == 1
        assert main([db, "search", "共轭"]) == 0
        assert main([db, "stats"]) == 0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        t()
        passed += 1
        print(f"  {t.__name__}: PASS")
    print(f"exam-store regression: {passed}/{len(tests)} PASS")
