"""Live sentiment measurement harness for docs/37 §3 (S1-S5).

    python scripts/eval_sentiment_live.py capture --symbols HQC,SSI,VNM,HPG,FPT --out before.json
    python scripts/eval_sentiment_live.py replay  --in before.json --out after.json
    python scripts/eval_sentiment_live.py flows   --symbols HQC,SSI,VNM,HPG,FPT

``capture`` drives the REAL ``POST /v1/market/sentiment`` fan-out in-process against a
throw-away SQLite DB (never the Lite :8000 DB, AGENTS.md §2 eval rule) and stores, per
symbol, the analyzer INPUTS (hits + quant context + ``now``) next to the analyzer output.
``replay`` re-runs ``analyze_omni_channel_sentiment`` on those exact inputs, so BEFORE and
AFTER numbers are computed on identical evidence (live sources drift within minutes).
``flows`` only calls the institutional-flow fetchers (S3), whose output is produced before
the analyzer and therefore is not replayable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

API_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(API_ROOT))

DEFAULT_SYMBOLS = "HQC,SSI,VNM,HPG,FPT"


def _prepare_env(tmp_dir: Path) -> None:
    """Point every persistent store at a throw-away location BEFORE ``app`` is imported."""
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{(tmp_dir / 'eval.db').as_posix()}"
    for key, value in (
        ("CACHE_ENABLED", "false"),
        ("AUTH_ENABLED", "false"),
        ("SCHEDULER_ENABLED", "false"),
        ("SERVE_UI", "false"),
        ("LOG_LEVEL", "ERROR"),
    ):
        os.environ.setdefault(key, value)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt else None


def _dt(text: str | None) -> datetime | None:
    if not text:
        return None
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _git_head() -> str:
    try:
        proc = subprocess.run(  # nosec B603 B607 - fixed read-only git invocation
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            cwd=API_ROOT,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip()


def _dump_kw(kw: dict[str, Any]) -> dict[str, Any]:
    out = dict(kw)
    out["ohlcv_bars"] = [asdict(b) for b in kw["ohlcv_bars"]] if kw.get("ohlcv_bars") else None
    out["market_proxies"] = asdict(kw["market_proxies"]) if kw.get("market_proxies") else None
    out["fundamentals"] = asdict(kw["fundamentals"]) if kw.get("fundamentals") else None
    return out


def _load_kw(raw: dict[str, Any]) -> dict[str, Any]:
    from app.retrieval.sentiment_quant import (
        FundamentalSnapshotInput,
        MarketProxiesInput,
        OhlcvBarInput,
    )

    kw: dict[str, Any] = dict(raw)
    bars = raw.get("ohlcv_bars")
    kw["ohlcv_bars"] = [OhlcvBarInput(**b) for b in bars] if bars else None
    mp = raw.get("market_proxies")
    kw["market_proxies"] = (
        MarketProxiesInput(
            **{**mp, "rana_series": tuple(mp["rana_series"]) if mp.get("rana_series") else None}
        )
        if mp
        else None
    )
    fa = raw.get("fundamentals")
    kw["fundamentals"] = FundamentalSnapshotInput(**fa) if fa else None
    return kw


def _hose_sample(count: int, seed: int, exclude: set[str]) -> list[str]:
    from app.retrieval.vn_tickers import load_vn_tickers

    hose = sorted(s for s, v in load_vn_tickers().items() if v.get("exchange") == "HOSE")
    pool = [s for s in hose if s not in exclude]
    return random.Random(seed).sample(pool, min(count, len(pool)))


async def _capture(args: argparse.Namespace) -> dict[str, Any]:
    import httpx

    from app.main import app
    from app.retrieval import sentiment as sent

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    random_syms: list[str] = []
    if args.hose_random:
        random_syms = _hose_sample(args.hose_random, args.seed, set(symbols))
        symbols += random_syms

    inputs: dict[str, Any] = {}
    outputs: dict[str, Any] = {}
    original = sent.analyze_omni_channel_sentiment

    def _spy(entity: Any, hits: list[Any], **kw: Any) -> dict[str, Any]:
        payload = original(entity, hits, **kw)
        inputs[entity.ticker] = {
            "entity": asdict(entity),
            "hits": [{**asdict(h), "published_at": _iso(h.published_at)} for h in hits],
            "kw": _dump_kw(kw),
            # The analyzer defaults to wall-clock now(); freezing it makes the replay exact.
            "now": datetime.now(UTC).isoformat(),
        }
        outputs[entity.ticker] = payload
        return payload

    sent.analyze_omni_channel_sentiment = _spy  # type: ignore[assignment]
    results: dict[str, Any] = {}
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8000", timeout=120.0
            ) as client:
                for sym in symbols:
                    t0 = time.perf_counter()
                    resp = await client.post(
                        "/v1/market/sentiment",
                        json={
                            "ticker": sym,
                            "fetch_market_data": True,
                            "use_llm_judge": False,
                            "k": args.k,
                            "max_queries": args.max_queries,
                        },
                    )
                    elapsed = round(time.perf_counter() - t0, 2)
                    try:
                        body: Any = resp.json()
                    except ValueError:
                        body = {"raw": resp.text[:500]}
                    results[sym] = {
                        "status": resp.status_code,
                        "elapsed_s": elapsed,
                        "analyzer_input": inputs.get(sym),
                        "analyzer_output": outputs.get(sym),
                        "response": body if resp.status_code == 200 else None,
                        "error": None if resp.status_code == 200 else body,
                    }
                    print(f"captured {sym}: http={resp.status_code} {elapsed}s", flush=True)
    finally:
        sent.analyze_omni_channel_sentiment = original  # type: ignore[assignment]

    data = {
        "meta": {
            "captured_at": datetime.now(UTC).isoformat(),
            "git_head": _git_head(),
            "k": args.k,
            "max_queries": args.max_queries,
            "symbols": symbols,
            "hose_random": random_syms,
            "seed": args.seed,
        },
        "symbols": results,
    }
    _print_table(data)
    return data


def _write(path: str, data: dict[str, Any]) -> None:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {out_path} ({len(data.get('symbols', {}))} symbols)")


def _load_capture(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _replay(args: argparse.Namespace) -> int:
    from app.retrieval import sentiment as sent

    cap = _load_capture(args.in_file)
    out: dict[str, Any] = {
        "meta": {**cap.get("meta", {}), "replayed_at": datetime.now(UTC).isoformat()},
        "symbols": {},
    }
    for sym, rec in cap["symbols"].items():
        inp = rec.get("analyzer_input")
        if not inp:
            continue
        entity = sent.EquityEntity(**inp["entity"])
        hits = [
            sent.RawSentimentHit(**{**h, "published_at": _dt(h.get("published_at"))})
            for h in inp["hits"]
        ]
        payload = sent.analyze_omni_channel_sentiment(
            entity, hits, now=_dt(inp["now"]), **_load_kw(inp["kw"])
        )
        out["symbols"][sym] = {"analyzer_input": inp, "analyzer_output": payload}
    out["meta"]["git_head"] = _git_head()
    if args.out:
        _write(args.out, out)
    _print_table(out)
    return 0


async def _flows(args: argparse.Namespace) -> dict[str, Any]:
    from app.retrieval.sentiment_quant import fetch_institutional_sentiment_extras

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    out: dict[str, Any] = {"meta": {"measured_at": datetime.now(UTC).isoformat()}, "symbols": {}}
    for sym in symbols:
        t0 = time.perf_counter()
        res = await fetch_institutional_sentiment_extras(
            sym, is_vietnam=True, spot_price=None, timeout_s=args.timeout
        )
        flows = (res or {}).get("institutional_flows")
        out["symbols"][sym] = {
            "institutional_flows": flows,
            "elapsed_s": round(time.perf_counter() - t0, 2),
        }
        print(f"{sym}: {json.dumps(flows, ensure_ascii=False)}", flush=True)
    return out


def _title_has_target(title: str, entity: dict[str, Any]) -> bool:
    from app.retrieval.aliases import resolve_alias_tickers

    low = title.lower()
    ticker = str(entity["ticker"])
    if re.search(rf"(?<![a-z0-9]){re.escape(ticker.lower())}(?![a-z0-9])", low):
        return True
    name = str(entity.get("resolved_name") or "").lower()
    if len(name) > 3 and name in low:
        return True
    return ticker in resolve_alias_tickers(title)


def _print_table(data: dict[str, Any]) -> None:
    n_binary = n_total = n_neutral_overconf = 0
    for sym, rec in data["symbols"].items():
        inp = rec.get("analyzer_input") or {}
        out = rec.get("analyzer_output") or {}
        ss = out.get("sentiment_summary") or {}
        drivers = out.get("top_verified_drivers") or []
        entity = inp.get("entity") or {}
        n_total += 1
        is_binary = ss.get("market_regime") == "EVENT_DRIVEN_BINARY"
        n_binary += is_binary
        comp = ss.get("composite_score")
        overconf = (
            ss.get("label") == "NEUTRAL"
            and comp is not None
            and abs(comp) < 0.15
            and (ss.get("confidence") or 0) > 0.6
        )
        n_neutral_overconf += overconf
        without = [
            d for d in drivers if not _title_has_target(d["headline_or_post_summary"], entity)
        ]
        print(
            f"{sym}: {ss.get('label')} comp={comp} text={ss.get('text_score')} "
            f"quant={ss.get('quant_score')} conf={ss.get('confidence')} "
            f"regime={ss.get('market_regime')} hits={out.get('hits_retrieved')}/"
            f"{out.get('hits_after_collision_filter')} drivers={len(drivers)} "
            f"drivers_title_without_target={len(without)}"
            + (" [NEUTRAL-near-zero conf>0.6]" if overconf else "")
        )
        for d in drivers:
            mark = "Y" if _title_has_target(d["headline_or_post_summary"], entity) else "N"
            print(
                f"   #{d['rank']} {d['polarity']:<8} {d['tier']} w={d['effective_weight']} "
                f"title_target={mark} | {d['headline_or_post_summary'][:90]}"
            )
    print(
        f"SUMMARY symbols={n_total} EVENT_DRIVEN_BINARY={n_binary} "
        f"({(100.0 * n_binary / n_total) if n_total else 0:.0f}%) "
        f"NEUTRAL_near_zero_conf>0.6={n_neutral_overconf}"
    )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_cap = sub.add_parser("capture", help="live fan-out in-process; save analyzer inputs")
    p_cap.add_argument("--symbols", default=DEFAULT_SYMBOLS)
    p_cap.add_argument("--hose-random", type=int, default=0, help="add N random HOSE symbols")
    p_cap.add_argument("--seed", type=int, default=37)
    p_cap.add_argument("--k", type=int, default=5)
    p_cap.add_argument("--max-queries", type=int, default=10)
    p_cap.add_argument("--out", required=True)
    p_rep = sub.add_parser("replay", help="re-run the analyzer on a capture")
    p_rep.add_argument("--in", dest="in_file", required=True)
    p_rep.add_argument("--out", default="")
    p_flw = sub.add_parser("flows", help="live institutional-flow fetchers only (S3)")
    p_flw.add_argument("--symbols", default=DEFAULT_SYMBOLS)
    p_flw.add_argument("--timeout", type=float, default=6.0)
    p_flw.add_argument("--out", default="")
    args = parser.parse_args()
    if args.cmd == "capture":
        tmp_dir = Path(tempfile.mkdtemp(prefix="metasearch-sentiment-eval-"))
        _prepare_env(tmp_dir)
        try:
            data = asyncio.run(_capture(args))
        finally:
            # Only files this run created, inside the private temp dir (WAL/SHM sidecars
            # included) - the throw-away DB never outlives the measurement.
            for stale in sorted(tmp_dir.iterdir()):
                with suppress(OSError):
                    stale.unlink()
            with suppress(OSError):
                tmp_dir.rmdir()
        _write(args.out, data)
        return 0
    if args.cmd == "replay":
        return _replay(args)
    data = asyncio.run(_flows(args))
    if args.out:
        _write(args.out, data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
