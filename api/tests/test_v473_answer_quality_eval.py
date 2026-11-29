"""docs/36 §22: definition-stable answer-quality metrics (scripts/eval_answer_quality.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_answer_quality", ROOT / "scripts" / "eval_answer_quality.py"
)
assert _spec and _spec.loader
eaq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eaq)


def _row(text, *, lang="en", status=200, unsupported=(), cites=None, grounding="grounded"):
    return {
        "query": "q",
        "lang": lang,
        "status": status,
        "answer_md": text,
        "unsupported_markers": list(unsupported),
        "citations": cites
        or [
            {"n": 1, "url": "https://www.postgresql.org/docs/"},
            {"n": 2, "url": "https://pgdash.io/blog"},
            {"n": 3, "url": "https://www.postgresql.org/about/"},
        ],
        "grounding": {"status": grounding},
    }


def test_marker_support_counts_only_markers_used_in_the_text():
    rows = [
        _row(
            "Logical replication copies changes [1]. It differs from physical [2].",
            unsupported=[2, 3],
        ),
        _row("MVCC keeps versions [1][3].", unsupported=[]),
    ]
    s = eaq.summarize(rows)
    # used markers: {1,2} + {1,3} = 4; flagged among used: {2} -> 1
    assert s["marker_support"] == 0.75
    assert s["avg_cited_sources"] == 2.0
    assert s["avg_cited_domains"] == 1.5  # {postgresql, pgdash}, {postgresql}


def test_lack_info_wrong_language_and_failures():
    rows = [
        _row("The source does not provide enough detail [1]."),
        _row(
            "FastAPI cho phép ghi đè dependency bằng cách gán một hàm thay thế vào "
            "dependency_overrides; trong kiểm thử, hãy dùng dependency giả lập rồi xóa "
            "override sau đó để tránh ảnh hưởng tới các bài kiểm thử khác [1]."
        ),
        _row("Nguồn chưa được đề cập chi tiết [1].", lang="vi"),
        _row(None, status=503),
    ]
    s = eaq.summarize(rows)
    assert s["n"] == 4 and s["answered"] == 3
    assert s["statuses"] == {"200": 3, "503": 1}
    assert s["lack_info_rate"] == round(2 / 3, 3)
    assert s["wrong_language"] == 1  # the vi-lang row is not counted


def test_empty_run_has_no_rates():
    s = eaq.summarize([_row(None, status=504)])
    assert s["answered"] == 0 and s["marker_support"] is None and s["lack_info_rate"] is None
