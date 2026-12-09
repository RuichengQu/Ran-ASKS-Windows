#!/usr/bin/env python3
"""口试专用知识图谱（dsh.exam_graph）回归测试。不依赖任何课程数据。

验证点：
- 考试只读 approved；pending / rejected 不影响 prereq_map
- 重新起草不会覆盖已审的结论（propose 对已有边不动）
- 审核留痕：状态、审核人、时间、变更记录
- 体检：环、指向不存在的点、先修在更后面的章、孤点、没题的点、没证据的边
- 自环 / 非法状态直接报错
- 命令行 add / approve / reject / list / check / export
"""
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from dsh.exam_graph import APPROVED, PENDING, REJECTED, ExamGraph, main


def graph(d):
    g = ExamGraph(Path(d) / "g.db")
    for s, ch, n in [("a", 1, 3), ("b", 1, 2), ("c", 2, 1), ("d", 2, 0), ("e", 3, 1)]:
        g.upsert_topic(s, title=s.upper(), chapter=ch, n_questions=n)
    return g


def test_exam_reads_only_approved():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        g.propose("a", "b", "手写", evidence="b 要用 a", status=APPROVED, by="迁移")
        g.propose("b", "c", "挖掘")                             # pending
        g.propose("a", "c", "挖掘")
        g.review("a", "c", REJECTED, by="老师")
        assert g.prereq_map() == {"b": ["a"]}
        g.review("b", "c", APPROVED, by="老师", note="对")
        assert g.prereq_map() == {"b": ["a"], "c": ["b"]}


def test_propose_never_overwrites_review():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        g.propose("a", "b", "挖掘")
        g.review("a", "b", REJECTED, by="老师", note="不对")
        assert g.propose("a", "b", "云端起草", status=PENDING) is False
        e = g.edges(topic="b")[0]
        assert e["status"] == REJECTED and e["reviewed_by"] == "老师" and e["note"] == "不对"


def test_review_is_logged():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        g.propose("a", "b", "挖掘")
        g.review("a", "b", APPROVED, by="张老师")
        ch = g.changes()
        assert [(c["old_status"], c["new_status"], c["by"]) for c in ch] == [
            (PENDING, APPROVED, "张老师"), (None, PENDING, "挖掘")]
        assert g.edges()[0]["reviewed_at"]
        try:
            g.review("a", "e", APPROVED, by="x")
            raise AssertionError("不存在的边应报错")
        except KeyError:
            pass


def test_bad_input_rejected():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        for args in [("a", "a", "x"), ("a", "b", "x", "", "", "maybe")]:
            try:
                g.propose(*args)
                raise AssertionError("应报错")
            except ValueError:
                pass


def test_set_evidence_only_fills_blank():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        g.propose("a", "b", "手写", status=APPROVED, by="x")
        g.set_evidence("a", "b", "第一次", "p1")
        g.set_evidence("a", "b", "第二次", "p2")
        e = g.edges()[0]
        assert (e["evidence"], e["evidence_src"]) == ("第一次", "p1")


def test_check_finds_exam_breaking_problems():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        g.propose("a", "b", "x", evidence="q", status=APPROVED, by="x")
        g.propose("b", "a", "x", status=APPROVED, by="x")         # 环
        g.propose("e", "c", "x", status=APPROVED, by="x")         # 第 3 章是第 2 章的先修
        r = g.check()
        assert r["cycles"] and set(r["cycles"][0]) == {"a", "b"}
        assert [(e["pre"], e["topic"]) for e in r["backward"]] == [("e", "c")]
        assert r["isolated"] == ["d"] and r["no_questions"] == ["d"]
        assert {(e["pre"], e["topic"]) for e in r["no_evidence"]} == {("b", "a"), ("e", "c")}
        assert r["dangling"] == []


def test_cli():
    with tempfile.TemporaryDirectory() as d:
        g = graph(d)
        db = str(g.path)
        assert main([db, "add", "a", "b", "--by", "老师"]) == 0
        assert main([db, "add", "a", "zz"]) == 1                    # 没有这个知识点
        g.propose("b", "c", "挖掘")
        assert main([db, "approve", "b", "c"]) == 0
        assert main([db, "reject", "c", "e"]) == 1                  # 没有这条边
        assert main([db, "list", "--status", "approved"]) == 0
        assert main([db, "check"]) == 0
        out = Path(d) / "pm.json"
        assert main([db, "export", str(out)]) == 0
        assert json.loads(out.read_text(encoding="utf-8")) == {"b": ["a"], "c": ["b"]}


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        t()
        passed += 1
        print(f"  {t.__name__}: PASS")
    print(f"exam-graph regression: {passed}/{len(tests)} PASS")
