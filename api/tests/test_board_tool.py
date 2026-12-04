"""Multi-agent board (scripts/board.py — port of TextVN G21/G25/G26)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("board", REPO / "scripts" / "board.py")
assert _spec and _spec.loader
board = importlib.util.module_from_spec(_spec)
sys.modules["board"] = board  # dataclasses resolve their module
_spec.loader.exec_module(board)

T0 = 1_800_000_000
PLAN = """
**B1 · Host allowlist (Dep: —)**
**B2 · admin key (Dep: B1)**
**S1 · sentiment (Dep: —)**
**S2 · symbol filter (Dep: —)**
**S3 · flows (Dep: —)**
"""


def _apply(events, ev, now, plan=PLAN):
    st = board.derive(events)
    events.append(board.validate(st, dict(ev), now, plan))
    return board.derive(events)


def _report(agent, task):
    return {
        "kind": "report",
        "agent": agent,
        "task": task,
        "doing": "viết test cho B1",
        "where": "api/tests/x.py",
        "state": "xong 2/3 ca",
    }


def test_claim_is_exclusive_until_the_holder_goes_quiet():
    events: list = []
    _apply(events, {"kind": "claim", "agent": "a", "task": "B1", "msg": "plan"}, T0)
    with pytest.raises(board.BoardError, match="đang do `a` giữ"):
        _apply(events, {"kind": "claim", "agent": "b", "task": "B1"}, T0 + 60)
    # 31 minutes without a report -> takeover allowed, recorded for the old holder
    st = _apply(events, {"kind": "claim", "agent": "b", "task": "B1"}, T0 + 31 * 60)
    assert st.claims["B1"].agent == "b"
    assert events[-1]["takeover_from"] == "a"
    assert board.needs_reply(events[-1], "a")


def test_reports_keep_the_claim_and_blocks_cap_at_three():
    events: list = []
    _apply(events, {"kind": "claim", "agent": "a", "task": "S1"}, T0)
    st = _apply(events, _report("a", "S1"), T0 + 20 * 60)
    # A report never outlives the granted block (hard 30' window); going past it needs
    # `extend` (G25) - exactly TextVN's semantics.
    assert st.claims["S1"].expires == T0 + 30 * 60
    with pytest.raises(board.BoardError, match="--doing"):
        _apply(events, {"kind": "report", "agent": "a", "task": "S1"}, T0 + 25 * 60)
    ext = {**_report("a", "S1"), "kind": "extend", "msg": "còn 2 test"}
    st = _apply(events, ext, T0 + 28 * 60)
    assert st.claims["S1"].blocks == 2 and st.claims["S1"].expires == T0 + 58 * 60
    _apply(events, ext, T0 + 55 * 60)
    with pytest.raises(board.BoardError, match="hết 3 block"):
        _apply(events, ext, T0 + 80 * 60)


def test_dependencies_and_two_task_limit():
    events: list = []
    with pytest.raises(board.BoardError, match="phụ thuộc chưa done: B1"):
        _apply(events, {"kind": "claim", "agent": "a", "task": "B2"}, T0)
    with pytest.raises(board.BoardError, match="không có thẻ"):
        _apply(events, {"kind": "claim", "agent": "a", "task": "ZZ"}, T0)
    _apply(events, {"kind": "claim", "agent": "a", "task": "B1"}, T0)
    _apply(events, {"kind": "claim", "agent": "a", "task": "S1"}, T0)
    with pytest.raises(board.BoardError, match="tối đa 2 task"):
        _apply(events, {"kind": "claim", "agent": "a", "task": "S2"}, T0)
    _apply(events, {"kind": "release", "agent": "a", "task": "B1", "status": "done"}, T0 + 60)
    st = _apply(events, {"kind": "claim", "agent": "a", "task": "B2"}, T0 + 120)
    assert st.claims["B2"].agent == "a"


def test_reservations_guard_commits_and_die_with_the_task():
    events: list = []
    _apply(events, {"kind": "claim", "agent": "a", "task": "S1"}, T0)
    st = _apply(
        events,
        {"kind": "reserve", "agent": "a", "task": "S1", "paths": "api/app/retrieval/;evals/x.json"},
        T0,
    )
    clash = board.guard_conflicts(st, "b", ["api/app/retrieval/sentiment.py", "README.md"], T0)
    assert [p for p, _ in clash] == ["api/app/retrieval/sentiment.py"]
    assert board.guard_conflicts(st, "a", ["api/app/retrieval/sentiment.py"], T0) == []
    with pytest.raises(board.BoardError, match="giữ chỗ"):
        _apply(events, {"kind": "reserve", "agent": "b", "task": "S2", "paths": "evals/x.json"}, T0)
    # holder silent past the block -> files are free again (G25)
    assert board.guard_conflicts(st, "b", ["evals/x.json"], T0 + 40 * 60) == []
    st = _apply(events, {"kind": "release", "agent": "a", "task": "S1", "status": "done"}, T0 + 60)
    assert board.guard_conflicts(st, "b", ["evals/x.json"], T0 + 61) == []


def test_inbox_ack_and_release_lock():
    events: list = []
    _apply(events, {"kind": "notify", "agent": "a", "to": "*", "msg": "chia việc docs/37"}, T0)
    _apply(events, {"kind": "notify", "agent": "a", "to": "c", "msg": "chỉ cho c"}, T0)
    st = board.derive(events)
    assert [e["msg"] for e in board.inbox(st, "b")] == ["chia việc docs/37"]
    st = _apply(events, {"kind": "ack", "agent": "b"}, T0 + 5)
    assert board.inbox(st, "b") == []
    _apply(events, {"kind": "rm-lock", "agent": "a", "msg": "v4.8.0", "to": "*"}, T0)
    with pytest.raises(board.BoardError, match="khoá phát hành"):
        _apply(events, {"kind": "rm-lock", "agent": "b", "msg": "v4.8.1"}, T0 + 60)
    st = _apply(events, {"kind": "rm-unlock", "agent": "a", "to": "*"}, T0 + 120)
    assert st.rm_lock is None


def test_cli_roundtrip_on_a_temp_board(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(board, "BOARD", tmp_path / "board.jsonl")
    tasks = tmp_path / "TASKS.md"
    tasks.write_text(PLAN, encoding="utf-8")
    monkeypatch.setattr(board, "TASKS", tasks)
    assert board.cli(["claim", "S1", "--agent", "a", "--msg", "đo lại 5 mã"]) == 0
    assert (
        board.cli(["reserve", "api/app/retrieval/sentiment.py", "--task", "S1", "--agent", "a"])
        == 0
    )
    assert board.cli(["guard", "api/app/retrieval/sentiment.py", "--agent", "b"]) == 1
    assert board.cli(["guard", "api/app/retrieval/sentiment.py", "--agent", "a"]) == 0
    with pytest.raises(board.BoardError, match="cờ lạ"):
        board.cli(["claim", "S2", "--agent", "a", "--bogus", "x"])
    lines = (tmp_path / "board.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # the rejected command wrote nothing
    board.cli(["status"])
    assert "S1: a" in capsys.readouterr().out
