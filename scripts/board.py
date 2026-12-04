#!/usr/bin/env python3
"""Multi-agent coordination board for MetaSearch (port of TextVN's `cargo board`, G21-G26).

One source of truth: ``coordination/board.jsonl`` — append-only, one flat JSON event per
line, ``merge=union`` in git. Every write takes an OS file lock while it reads, validates
and appends, so two agents can never claim the same task.

stdlib only on purpose: coordination must keep working when the API venv or the product
build is broken (TextVN E83).

    python scripts/board.py help
    set METASEARCH_AGENT=claude-opus-cdb51eb6   (or pass --agent)

Rules (R1-R22) live in coordination/README.md; tasks + Dep in coordination/TASKS.md.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOARD = Path(os.environ.get("METASEARCH_BOARD") or ROOT / "coordination" / "board.jsonl")
TASKS = Path(os.environ.get("METASEARCH_TASKS") or ROOT / "coordination" / "TASKS.md")
RESERVE_LEASE_S = 4 * 3600
RM_LEASE_S = 6 * 3600
BLOCK_S = 30 * 60
MAX_BLOCKS = 3
MAX_TASKS_PER_AGENT = 2
REPORT_MIN_CHARS = 8
WATCH_TIMEOUT_S = 1500
REPLY_KINDS = ("notify", "handoff", "review-request", "rm-lock", "rm-unlock")
RELEASE_STATUSES = ("done", "abandoned", "blocked", "partial")

Event = dict[str, str]


class BoardError(Exception):
    pass


# --------------------------------------------------------------------------------------
# Pure state machine (tested in api/tests/test_board_tool.py)
# --------------------------------------------------------------------------------------


@dataclass
class Claim:
    agent: str
    since: int
    msg: str = ""
    window_start: int = 0
    blocks: int = 1
    last_report: int = 0
    report: str = ""

    @property
    def deadline(self) -> int:
        return self.window_start + self.blocks * BLOCK_S

    @property
    def expires(self) -> int:
        return min(self.last_report + BLOCK_S, self.deadline)

    @classmethod
    def new(cls, agent: str, t: int, msg: str) -> Claim:
        return cls(agent=agent, since=t, msg=msg, window_start=t, blocks=1, last_report=t)


@dataclass
class Reservation:
    agent: str
    path: str
    task: str
    expires: int


@dataclass
class RmLock:
    agent: str
    since: int
    expires: int
    msg: str


@dataclass
class State:
    claims: dict[str, Claim] = field(default_factory=dict)
    finished: dict[str, tuple[str, str]] = field(default_factory=dict)
    reservations: list[Reservation] = field(default_factory=list)
    rm_lock: RmLock | None = None
    last_ack: dict[str, int] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)


def _epoch(ev: Event) -> int:
    try:
        return int(ev.get("epoch", "0"))
    except ValueError:
        return 0


def norm_path(p: str) -> str:
    p = p.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def path_matches(pattern: str, path: str) -> bool:
    """A reservation of ``dir/`` covers everything under it; otherwise exact file."""
    pattern, path = norm_path(pattern), norm_path(path)
    if pattern.endswith("/"):
        return path.startswith(pattern) or path == pattern.rstrip("/")
    return path == pattern


def iso_utc(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def derive(events: list[Event]) -> State:
    """Replay events (stable-sorted by epoch: union merges can interleave machines)."""
    events = sorted(events, key=_epoch)
    st = State()
    for idx, ev in enumerate(events):
        t, kind = _epoch(ev), ev.get("kind", "")
        agent, task = ev.get("agent", ""), ev.get("task", "")
        if kind == "claim":
            st.finished.pop(task, None)
            prev = st.claims.get(task)
            if prev is not None and prev.agent != agent:  # takeover: old holder's files go
                st.reservations = [
                    r for r in st.reservations if not (r.agent == prev.agent and r.task == task)
                ]
            st.claims[task] = Claim.new(agent, t, ev.get("msg", ""))
        elif kind in ("heartbeat", "report", "extend"):
            c = st.claims.get(task)
            if c is not None and c.agent == agent:
                c.last_report = max(t, c.window_start)
                if kind == "extend":
                    c.blocks = min(c.blocks + 1, MAX_BLOCKS)
                parts = [ev.get("doing", ""), ev.get("where", ""), ev.get("state", "")]
                if any(parts):
                    c.report = " · ".join(parts)
            for r in st.reservations:
                if r.agent == agent:
                    r.expires = max(r.expires, t + RESERVE_LEASE_S)
        elif kind == "handoff":
            if task in st.claims:
                st.claims[task] = Claim.new(ev.get("to", ""), t, ev.get("msg", ""))
        elif kind == "release":
            st.claims.pop(task, None)
            st.finished[task] = (ev.get("status", ""), ev.get("commit", ""))
            st.reservations = [r for r in st.reservations if r.task != task]
        elif kind == "reserve":
            for p in filter(None, ev.get("paths", "").split(";")):
                np = norm_path(p)
                st.reservations = [
                    r for r in st.reservations if not (r.agent == agent and r.path == np)
                ]
                st.reservations.append(Reservation(agent, np, task, t + RESERVE_LEASE_S))
        elif kind == "unreserve":
            paths = [norm_path(p) for p in ev.get("paths", "").split(";") if p]
            st.reservations = [
                r
                for r in st.reservations
                if not (r.agent == agent and (not paths or r.path in paths))
            ]
        elif kind == "rm-lock":
            st.rm_lock = RmLock(agent, t, t + RM_LEASE_S, ev.get("msg", ""))
        elif kind == "rm-unlock":
            if st.rm_lock is not None and st.rm_lock.agent == agent:
                st.rm_lock = None
        elif kind == "ack":
            st.last_ack[agent] = idx
    st.events = events
    return st


def reservation_live(st: State, r: Reservation, now: int) -> bool:
    """A reservation lives with its task: overdue holder or taken-over task frees it."""
    if r.expires <= now:
        return False
    c = st.claims.get(r.task)
    if c is None:
        return True
    return c.agent == r.agent and c.expires > now


def guard_conflicts(
    st: State, agent: str, paths: list[str], now: int
) -> list[tuple[str, Reservation]]:
    out = []
    for p in paths:
        for r in st.reservations:
            if r.agent != agent and reservation_live(st, r, now) and path_matches(r.path, p):
                out.append((norm_path(p), r))
    return out


def needs_reply(ev: Event, agent: str) -> bool:
    if ev.get("agent") == agent:
        return False
    to = ev.get("to", "")
    addressed = to in (agent, "*", "")
    kind = ev.get("kind", "")
    return (kind in REPLY_KINDS and addressed) or (
        kind == "claim" and ev.get("takeover_from") == agent
    )


def inbox(st: State, agent: str) -> list[Event]:
    after = st.last_ack.get(agent, -1) + 1
    return [e for e in st.events[after:] if needs_reply(e, agent)]


def task_deps(plan: str, task: str) -> list[str] | None:
    """Deps from a card line ``**<TASK> · … Dep: A, B)**``; None = task not in the plan."""
    head = f"**{task} · "
    for line in plan.splitlines():
        if line.strip().startswith(head):
            if "Dep:" not in line:
                return []
            rest = line.split("Dep:", 1)[1].split(")", 1)[0]
            return [
                t.strip()
                for t in rest.split(",")
                if t.strip()
                and t.strip()[0].isupper()
                and all(c.isalnum() or c == "-" for c in t.strip())
            ]
    return None


def _check_report(ev: Event) -> None:
    for key, what in (
        ("doing", "đang làm gì"),
        ("where", "ở đâu (tệp/commit)"),
        ("state", "tình hình"),
    ):
        if len(ev.get(key, "").strip()) < REPORT_MIN_CHARS:
            raise BoardError(
                f'G25: báo cáo cần --{key} "<{what}>" (>= {REPORT_MIN_CHARS} ký tự) — '
                "board.py report <TASK> --doing .. --where .. --state .."
            )


def validate(st: State, ev: Event, now: int, plan: str | None = None) -> Event:
    agent, task, kind = ev.get("agent", ""), ev.get("task", ""), ev.get("kind", "")
    if not agent:
        raise BoardError("thiếu --agent (hoặc biến METASEARCH_AGENT)")
    if kind == "claim":
        if not task:
            raise BoardError("claim cần mã task")
        c = st.claims.get(task)
        if c is not None:
            if c.agent == agent:
                raise BoardError(
                    f"task {task} đang do chính `{agent}` giữ (block {c.blocks}/{MAX_BLOCKS}) — "
                    "dùng report/extend; hết block thì release rồi mới claim lại"
                )
            if c.expires > now:
                raise BoardError(
                    f"task {task} đang do `{c.agent}` giữ (hạn báo cáo {iso_utc(c.expires)}) — "
                    f"chỉ tiếp quản khi quá hạn; hoặc notify --to {c.agent} xin giao lại"
                )
            ev["takeover_from"] = c.agent
            ev["takeover_since"] = iso_utc(c.since)
            ev["to"] = c.agent
        mine = [t for t, c in st.claims.items() if c.agent == agent and c.expires > now]
        if len(mine) >= MAX_TASKS_PER_AGENT:
            raise BoardError(
                f"R2: tối đa {MAX_TASKS_PER_AGENT} task mỗi agent (đang giữ: {', '.join(mine)})"
            )
        if plan is not None and ev.get("dor_override") != "1":
            deps = task_deps(plan, task)
            if deps is None:
                raise BoardError(f"task {task} không có thẻ trong coordination/TASKS.md (DoR)")
            missing = [d for d in deps if st.finished.get(d, ("", ""))[0] != "done"]
            if missing:
                raise BoardError(f"DoR: task {task} còn phụ thuộc chưa done: {', '.join(missing)}")
    elif kind in ("heartbeat", "report", "extend", "release", "handoff"):
        c = st.claims.get(task)
        if c is None:
            raise BoardError(f"task {task} chưa ai nhận")
        if c.agent != agent:
            raise BoardError(f"task {task} do `{c.agent}` giữ, không phải `{agent}`")
        if kind == "handoff" and not ev.get("to"):
            raise BoardError("handoff cần --to <agent>")
        if kind == "release" and ev.get("status") not in RELEASE_STATUSES:
            raise BoardError(f"release cần --status {'|'.join(RELEASE_STATUSES)}")
        if kind in ("heartbeat", "report", "extend"):
            _check_report(ev)
            if kind == "extend":
                if c.blocks >= MAX_BLOCKS:
                    raise BoardError(
                        f"G25: task {task} đã dùng hết {MAX_BLOCKS} block — "
                        "release --status partial|blocked"
                    )
                if not ev.get("msg", "").strip():
                    raise BoardError('G25: extend cần --msg "<vì sao cần thêm thời gian>"')
            elif now > c.deadline:
                raise BoardError(
                    f"G25: task {task} đã hết block ({iso_utc(c.deadline)}) — extend hoặc release"
                )
    elif kind == "reserve":
        paths = [p for p in ev.get("paths", "").split(";") if p]
        if not paths:
            raise BoardError("reserve cần ít nhất một đường dẫn")
        clash = guard_conflicts(st, agent, paths, now)
        if clash:
            p, r = clash[0]
            raise BoardError(
                f"`{p}` đang được `{r.agent}` giữ chỗ (task {r.task}) tới {iso_utc(r.expires)}"
            )
    elif kind == "rm-lock":
        lk = st.rm_lock
        if lk is not None and lk.agent != agent and lk.expires > now:
            raise BoardError(
                f"khoá phát hành đang do `{lk.agent}` giữ tới {iso_utc(lk.expires)} ({lk.msg})"
            )
    elif kind in ("notify", "review-request", "note"):
        if not ev.get("msg", "").strip():
            raise BoardError("cần --msg")
    elif kind not in ("unreserve", "ack", "rm-unlock"):
        raise BoardError(f"loại sự kiện lạ `{kind}`")
    ev["epoch"] = str(now)
    ev["ts"] = iso_utc(now)
    return ev


# --------------------------------------------------------------------------------------
# File I/O with an OS lock
# --------------------------------------------------------------------------------------


def parse_lines(text: str) -> list[Event]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            out.append({str(k): str(v) for k, v in ev.items()})
    return out


def read_state() -> State:
    text = BOARD.read_text(encoding="utf-8") if BOARD.exists() else ""
    return derive(parse_lines(text))


class _Locked:
    """Exclusive OS lock on a sidecar file for the read-validate-append critical section."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+b")  # held for the critical section
        deadline = time.monotonic() + 30
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > deadline:
                    raise BoardError("không lấy được khoá board sau 30 s") from None
                time.sleep(0.1)

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()


def append(ev: Event, *, check_deps: bool = True) -> Event:
    with _Locked(BOARD.with_suffix(".lock")):
        st = read_state()
        plan = TASKS.read_text(encoding="utf-8") if (check_deps and TASKS.exists()) else None
        ev = validate(st, ev, int(time.time()), plan)
        line = json.dumps(dict(sorted(ev.items())), ensure_ascii=False, separators=(",", ":"))
        BOARD.parent.mkdir(parents=True, exist_ok=True)
        with open(BOARD, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
    return ev


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

USAGE = """board.py — điều phối nhiều agent (coordination/README.md)

  status                         ai giữ task nào, block, hạn báo cáo, giữ chỗ, khoá phát hành
  inbox | ack                    thư cần phản hồi / đánh dấu đã đọc
  log [N]                        N sự kiện cuối (mặc định 30)
  claim TASK --msg ".."          nhận task (block 1/3 = 30'; Dep trong TASKS.md phải done)
  report TASK --doing .. --where .. --state ..   báo cáo <= 30' (G25)
  extend TASK --doing .. --where .. --state .. --msg ".."   xin block kế (tối đa 3)
  release TASK --status done|partial|blocked|abandoned [--commit SHA] [--msg ..]
  handoff TASK --to AGENT --msg ".."
  reserve PATH... --task TASK    giữ chỗ tệp/thư mục (lease 4 h, sống theo task)
  unreserve [PATH...]            nhả giữ chỗ của mình (không PATH = tất cả)
  guard [PATH...]                kiểm tệp sắp commit không bị agent khác giữ
                                 (mặc định: tệp đã stage)
  notify --to AGENT|* --msg ".." | review-request --to AGENT --task T --msg ".."
  note --msg ".."                ghi chú (cấp mã finding/lỗi: "alloc E12 ...")
  rm-lock --msg vX.Y.Z | rm-unlock   khoá phát hành (một agent)
  watch [--inbox] [--timeout S] [--from-now]   chờ sự kiện mới của agent khác (G26)

Định danh: --agent <công-cụ>-<model>-<8 ký tự phiên> hoặc biến METASEARCH_AGENT.
"""

_FLAGS = {
    "--msg",
    "--to",
    "--task",
    "--status",
    "--commit",
    "--doing",
    "--where",
    "--state",
    "--agent",
    "--timeout",
}
_SWITCHES = {"--inbox", "--from-now", "--dor-override"}


def _parse(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    pos: list[str] = []
    opts: dict[str, str] = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _SWITCHES:
            opts[a[2:]] = "1"
        elif a in _FLAGS:
            if i + 1 >= len(argv):
                raise BoardError(f"{a} cần giá trị")
            opts[a[2:]] = argv[i + 1]
            i += 1
        elif a.startswith("--"):
            raise BoardError(f"cờ lạ {a} (không ghi gì)")
        else:
            pos.append(a)
        i += 1
    return pos, opts


def _agent(opts: dict[str, str]) -> str:
    return (opts.get("agent") or os.environ.get("METASEARCH_AGENT", "")).strip()


def _line(ev: Event) -> str:
    bits = [ev.get("ts", "?"), ev.get("agent", "?"), ev.get("kind", "?")]
    for k in ("task", "to", "status", "commit", "paths", "takeover_from"):
        if ev.get(k):
            bits.append(f"{k}={ev[k]}")
    for k in ("msg", "doing", "where", "state"):
        if ev.get(k):
            bits.append(f'{k}="{ev[k]}"')
    return " | ".join(bits)


def _print_status(st: State, now: int) -> None:
    print("== Task đang giữ")
    if not st.claims:
        print("  (không)")
    for task, c in sorted(st.claims.items()):
        flag = "" if c.expires > now else "  [QUÁ HẠN BÁO CÁO — được tiếp quản]"
        print(
            f"  {task}: {c.agent} · block {c.blocks}/{MAX_BLOCKS} · "
            f"hạn báo cáo {iso_utc(c.expires)}{flag}"
        )
        if c.report:
            print(f"      báo cáo cuối: {c.report}")
        elif c.msg:
            print(f"      kế hoạch: {c.msg}")
    print("== Giữ chỗ tệp còn hiệu lực")
    live = [r for r in st.reservations if reservation_live(st, r, now)]
    for r in live:
        print(f"  {r.path}: {r.agent} (task {r.task}) tới {iso_utc(r.expires)}")
    if not live:
        print("  (không)")
    print("== Khoá phát hành")
    lk = st.rm_lock
    print(
        f"  {lk.agent}: {lk.msg} tới {iso_utc(lk.expires)}"
        if lk and lk.expires > now
        else "  (trống)"
    )
    if st.finished:
        print("== Task đã nhả (gần nhất)")
        for task, (status, commit) in list(st.finished.items())[-10:]:
            print(f"  {task}: {status}{' @' + commit if commit else ''}")


def _staged() -> list[str]:
    import subprocess  # nosec B404 - fixed git invocation only

    out = subprocess.run(  # nosec B603 B607 - fixed git command
        ["git", "diff", "--cached", "--name-only"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    return [p for p in out.stdout.splitlines() if p.strip()]


def _watch_cursor(agent: str) -> Path:
    return Path(tempfile.gettempdir()) / "metasearch-board-watch" / f"{agent or 'anon'}.cursor"


def _watch(agent: str, opts: dict[str, str]) -> int:
    cur_path = _watch_cursor(agent)
    lines = BOARD.read_text(encoding="utf-8").splitlines() if BOARD.exists() else []
    seen = len(lines)
    if cur_path.exists() and opts.get("from-now") != "1":
        with contextlib.suppress(ValueError, IndexError):
            seen = min(int(cur_path.read_text(encoding="utf-8").split()[0]), len(lines))
    deadline = time.monotonic() + float(opts.get("timeout") or WATCH_TIMEOUT_S)
    while True:
        lines = BOARD.read_text(encoding="utf-8").splitlines() if BOARD.exists() else []
        fresh = [e for e in parse_lines("\n".join(lines[seen:])) if e.get("agent") != agent]
        if opts.get("inbox") == "1":
            fresh = [e for e in fresh if needs_reply(e, agent)]
        if fresh:
            for e in fresh:
                mark = "[CẦN PHẢN HỒI] " if needs_reply(e, agent) else ""
                print(mark + _line(e))
            cur_path.parent.mkdir(parents=True, exist_ok=True)
            cur_path.write_text(f"{len(lines)}\n", encoding="utf-8")
            return 0
        if time.monotonic() > deadline:
            cur_path.parent.mkdir(parents=True, exist_ok=True)
            cur_path.write_text(f"{len(lines)}\n", encoding="utf-8")
            print(
                "watch: hết thời gian, không có sự kiện mới "
                "(báo cáo G25 nếu đang giữ task, rồi chạy lại)"
            )
            return 0
        time.sleep(2)


def cli(argv: list[str]) -> int:
    if not argv or argv[0] in ("help", "-h", "--help"):
        print(USAGE)
        return 0
    sub, rest = argv[0], argv[1:]
    pos, opts = _parse(rest)
    agent = _agent(opts)
    now = int(time.time())
    if sub == "status":
        _print_status(read_state(), now)
        return 0
    if sub == "log":
        n = int(pos[0]) if pos else 30
        for e in read_state().events[-n:]:
            print(_line(e))
        return 0
    if sub == "inbox":
        msgs = inbox(read_state(), agent)
        for e in msgs:
            print("[CẦN PHẢN HỒI] " + _line(e))
        if not msgs:
            print("(hộp thư trống)")
        return 0
    if sub == "guard":
        paths = pos or _staged()
        clash = guard_conflicts(read_state(), agent, paths, now)
        for p, r in clash:
            print(
                f"CHẶN: `{p}` đang được `{r.agent}` giữ chỗ "
                f"(task {r.task}) tới {iso_utc(r.expires)}"
            )
        if clash:
            return 1
        print(f"guard OK ({len(paths)} tệp)")
        return 0
    if sub == "watch":
        return _watch(agent, opts)

    ev: Event = {"kind": "heartbeat" if sub == "heartbeat" else sub, "agent": agent}
    if sub in ("claim", "report", "heartbeat", "extend", "release", "handoff"):
        if not pos:
            raise BoardError(f"{sub} cần mã task")
        ev["task"] = pos[0]
    elif sub in ("reserve", "unreserve"):
        if sub == "reserve" and not opts.get("task"):
            raise BoardError("reserve cần --task <TASK>")
        ev["paths"] = ";".join(norm_path(p) for p in pos)
    elif sub == "note" and pos and not opts.get("msg"):
        opts["msg"] = " ".join(pos)
    elif sub not in ("notify", "review-request", "note", "ack", "rm-lock", "rm-unlock"):
        raise BoardError(f"lệnh con lạ `{sub}` — board.py help")
    for k in ("msg", "to", "task", "status", "commit", "doing", "where", "state"):
        if opts.get(k):
            ev[k] = opts[k]
    if opts.get("dor-override") == "1":
        if not opts.get("msg"):
            raise BoardError("--dor-override cần --msg <lý do chủ repo cho phép>")
        ev["dor_override"] = "1"
    if sub in ("rm-lock", "rm-unlock") and not ev.get("to"):
        ev["to"] = "*"
    written = append(ev)
    print(_line(written))
    if sub in ("claim", "release", "notify", "rm-lock", "rm-unlock", "handoff"):
        print(
            "→ R20: commit + push board ngay: "
            'git commit -m "board: ..." -- coordination/board.jsonl'
        )
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return cli(sys.argv[1:])
    except BoardError as exc:
        print(f"board: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
