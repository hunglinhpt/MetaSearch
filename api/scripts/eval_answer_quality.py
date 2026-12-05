"""Answer-quality eval on a running instance (docs/36 §20/§22).

Calls /v1/answer for every golden query, sequentially and spaced (keyless LLM
quotas: pollinations = 1 reply / 45 s / IP and 100 replies / day / IP — the quota
is shared with any local Lite instance on the same IP, so run this at most once a
day on keyless providers). Records the full payload per query (JSONL) and prints
definition-stable metrics that do not depend on the server's own ``grounding``
heuristic, so two versions can be compared even when that heuristic changes:

- ``marker_support``: share of [n] markers used in the text that the server's
  claim check did NOT flag (``unsupported_markers``) — checked against the real
  chunks the LLM read, not search snippets;
- ``lack_info_rate``: answers that say the sources do not cover the question;
- ``lack_info_rate_v2``: the same, ignoring the closing "Not covered" section the
  prompt asks for (W7 MS-4) - compare v2 with v2 (``--summarize-only`` re-scores an
  old run); ``not_covered_section_rate`` counts answers that carry that section;
- ``wrong_language``: questions sent with lang=en answered in Vietnamese;
- ``avg_cited_sources`` / ``avg_cited_domains``.

Never run this against the integrated Lite :8000 (it writes query history to that
DB); start a separate instance with CACHE_ENABLED=false.

    python scripts/eval_answer_quality.py --base-url http://127.0.0.1:8061 \\
        --golden evals/golden_v2.json --out answers.jsonl --gap-s 47
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

_CITE = re.compile(r"\[(\d{1,3})\]")
_VI_LETTERS = re.compile(
    "[ạảãâầấậẩẫăằắặẳẵẹẻẽêềếệểễịỉĩọỏõôồốộổỗơờớợởỡụủũưừứựửữỳýỵỷỹđ]", re.IGNORECASE
)
# Kept byte-identical to the pattern behind the v4.7.1 numbers (docs/36 §20.3) so runs
# stay comparable; widening it (e.g. "do not") changes the metric — rebaseline then.
_LACK_INFO = re.compile(
    r"(does not (provide|include|explain|describe|cover|contain|mention)|"
    r"doesn.t (include|provide|explain)|not (covered|found|provided)|could not find|"
    r"cannot (verify|substantiate)|can.t (verify|substantiate)|"
    r"không (đề cập|cung cấp|nêu|có thông tin|tìm thấy)|chưa được đề cập|chưa (nêu|có))",
    re.IGNORECASE,
)
# W7 MS-4 (05/12): the answer prompt (prompts.py rule 6) asks for a closing
# "Chưa được đề cập / Not covered" section when PART of the question is not covered.
# Models that follow it (the LBS gateway did, 15/16 matches) were counted as "the
# sources do not cover the question" - 0.64 instead of ~0.04. ``lack_info_rate_v2``
# drops that closing section (a heading line in the last 80 % of the answer) before
# matching; ``lack_info_rate`` stays byte-identical for comparison with older runs.
_NOT_COVERED_HEADING = re.compile(
    r"^[ \t>]*(?:#{1,6}[ \t]*|[-*+][ \t]+)?[*_]{0,2}[ \t]*"
    r"(?:chưa được đề cập|not covered)\b.*$",
    re.IGNORECASE | re.MULTILINE,
)
_NOT_COVERED_MIN_POS = 0.2


def strip_not_covered_section(text: str) -> str:
    """The answer without its closing "Not covered" section (see ``lack_info_rate_v2``)."""
    for m in _NOT_COVERED_HEADING.finditer(text):
        if m.start() >= _NOT_COVERED_MIN_POS * len(text):
            return text[: m.start()]
    return text


def lacks_info_v2(text: str) -> bool:
    return bool(_LACK_INFO.search(strip_not_covered_section(text)))


def _answered(row: dict) -> bool:
    return row.get("status") == 200 and bool(row.get("answer_md"))


def summarize(rows: list[dict]) -> dict:
    ok = [r for r in rows if _answered(r)]
    n_used = n_flagged = lack = lack_v2 = not_covered = wrong_lang = 0
    cites: list[int] = []
    domains: list[int] = []
    for r in ok:
        text = r["answer_md"]
        used = {int(m) for m in _CITE.findall(text)}
        n_used += len(used)
        n_flagged += len(set(r.get("unsupported_markers") or []) & used)
        urls = [c.get("url") or "" for c in (r.get("citations") or []) if c.get("n") in used]
        cites.append(len(used))
        domains.append(len({urlsplit(u).hostname for u in urls if u}))
        lack += 1 if _LACK_INFO.search(text) else 0
        lack_v2 += 1 if lacks_info_v2(text) else 0
        not_covered += 1 if strip_not_covered_section(text) != text else 0
        if r.get("lang") == "en" and len(_VI_LETTERS.findall(text)) > 15:
            wrong_lang += 1
    k = len(ok) or 1
    return {
        "n": len(rows),
        "answered": len(ok),
        "statuses": dict(Counter(str(r.get("status")) for r in rows)),
        "marker_support": round(1 - n_flagged / n_used, 3) if n_used else None,
        "lack_info_rate": round(lack / k, 3) if ok else None,
        "lack_info_rate_v2": round(lack_v2 / k, 3) if ok else None,
        "not_covered_section_rate": round(not_covered / k, 3) if ok else None,
        "wrong_language": wrong_lang,
        "avg_cited_sources": round(sum(cites) / k, 2) if ok else None,
        "avg_cited_domains": round(sum(domains) / k, 2) if ok else None,
        "grounding": dict(Counter((r.get("grounding") or {}).get("status") for r in ok)),
    }


def collect(base_url: str, golden: Path, out: Path, gap_s: float, limit: int | None) -> list[dict]:
    import httpx

    items = json.loads(golden.read_text(encoding="utf-8"))["queries"][:limit]
    rows: list[dict] = []
    with out.open("w", encoding="utf-8") as fh:
        for i, it in enumerate(items):
            started = time.time()
            body: dict = {}
            status: int | None = None
            try:
                resp = httpx.post(
                    f"{base_url.rstrip('/')}/v1/answer",
                    json={"query": it["query"], "lang": it.get("lang")},
                    timeout=180,
                )
                status, body = resp.status_code, resp.json()
            except Exception as exc:  # report, never abort the run
                body = {"error": {"code": type(exc).__name__}}
            row = {
                "query": it["query"],
                "lang": it.get("lang"),
                "status": status,
                "s": round(time.time() - started, 1),
                "answer_md": body.get("answer_md"),
                "citations": body.get("citations"),
                "grounding": body.get("grounding"),
                "unsupported_markers": body.get("unsupported_markers"),
                "error": body.get("error"),
            }
            rows.append(row)
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            print(i, status, (row["grounding"] or {}).get("status"), flush=True)
            if i < len(items) - 1:
                time.sleep(max(0.0, gap_s - (time.time() - started)))
    return rows


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="answer-quality eval (docs/36 §22)")
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--golden", type=Path, default=Path("evals/golden_v2.json"))
    ap.add_argument("--out", type=Path, required=True, help="JSONL with every payload")
    ap.add_argument("--gap-s", type=float, default=47.0)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--summarize-only", action="store_true", help="re-read --out, no calls")
    args = ap.parse_args(argv)
    if args.summarize_only:
        rows = [json.loads(line) for line in args.out.read_text(encoding="utf-8").splitlines()]
    else:
        rows = collect(args.base_url, args.golden, args.out, args.gap_s, args.limit)
    print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
