"""docs/37 §3 — sentiment fixes S1-S5 plus finding E1 (reference pages).

Every upstream fixture below is a payload the live endpoint returned on 04/12/2026
(CafeF DataHistory, SSI iBoard); the older suites were written against invented key
names, which is why the broken parsers stayed green.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from typing import Any

import httpx
import pytest

from app.api.v1.schemas import MarketSentimentResponse
from app.eval_sentiment import DEFAULT_SENTIMENT_GOLDEN, evaluate_sentiment_golden
from app.retrieval import sentiment as S
from app.retrieval.sentiment import (
    RawSentimentHit,
    _is_reference_page,
    _label_confidence,
    _score_lexicon,
    _score_lexicon_segment,
    _title_attribution,
    analyze_omni_channel_sentiment,
    is_entity_collision,
    resolve_equity_entity,
)
from app.retrieval.sentiment_quant import (
    _FLOW_EXPECTED_FIELDS,
    _extract_cafef_rows,
    _foreign_room_pct,
    _sum_window,
    _vnd_to_bil,
    fetch_cafef_vn_flows,
    fetch_institutional_sentiment_extras,
    fetch_ssi_iboard_orderflow,
    flows_have_data,
    vn_market_session,
)

_NOW = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)  # 10:00 ICT, Friday, inside the session
_HQC_SEIZURE = (
    "Địa ốc Hoàng Quân (HQC) bị xiết nợ 26 thửa đất và một dự án",
    "HDBank thông báo thu giữ và xử lý 27 tài sản đảm bảo của Địa ốc Hoàng Quân (HQC), bao "
    "gồm 26 thửa đất và một dự án bất động sản tại TP.HCM. Về kết quả kinh doanh, HQC ghi "
    "nhận doanh thu quý II/2026 đạt 64,84 tỷ đồng và lợi nhuận sau thuế 7,41 tỷ đồng, tăng "
    "trưởng so với cùng kỳ nhưng còn xa kế hoạch.",
)


def _entity(ticker: str):
    return resolve_equity_entity(ticker, now=_NOW)


def _hit(
    title: str,
    snippet: str = "",
    *,
    url: str = "https://cafef.vn/tin.chn",
    published_at: datetime | None = _NOW,
) -> RawSentimentHit:
    return RawSentimentHit(
        url=url,
        title=title,
        snippet=snippet,
        published_at=published_at,
        lang="VI",
        source_url=url,
    )


def _mock(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- S1: polarity of adverse events ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        _HQC_SEIZURE[0],
        "HQC bị phát mại 26 thửa đất",
        "Tài sản của Công ty Địa ốc Hoàng Quân (HQC) bị kê biên",
        "HQC chậm trả trái phiếu và bị phạt vì chậm công bố thông tin",
        "Cơ quan thuế truy thu HQC hơn 18 tỷ đồng",
        "HQC nợ xấu và nợ quá hạn tăng vọt",
        "HQC bị đình chỉ giao dịch, mất khả năng thanh toán",
    ],
)
def test_s1_missing_adverse_events_score_negative(text: str) -> None:
    score, polarity, _tags = _score_lexicon(text, "VI")
    assert score < 0, (text, score)
    assert polarity == "NEGATIVE", (text, score)


def test_s1_real_seizure_article_is_negative_through_the_engine() -> None:
    """Measured 01/12: this real article came out POSITIVE (+0.20 from the generic
    "tăng trưởng" fallback) because nothing negative matched."""
    out = analyze_omni_channel_sentiment(_entity("HQC"), [_hit(*_HQC_SEIZURE)], now=_NOW)
    assert out["sentiment_summary"]["label"] in ("BEARISH", "STRONG_BEARISH")
    assert out["top_verified_drivers"][0]["polarity"] == "NEGATIVE"


def test_s1_adverse_event_is_not_outvoted_by_generic_positives() -> None:
    score, polarity, _ = _score_lexicon(
        "HQC bị khởi tố, doanh thu tăng trưởng mạnh và lãi kỷ lục", "VI"
    )
    assert polarity == "NEGATIVE"
    assert score <= S._ADVERSE_EVENT_FLOOR


def test_s1_floor_yields_to_an_explicit_recovery() -> None:
    score, _tags = _score_lexicon_segment("HAG thoát lỗ sau 3 năm thua lỗ", "VI")
    # "thoát lỗ" is the recovery of the very adversity named next to it: no floor
    assert score > S._ADVERSE_EVENT_FLOOR


def test_s1_reversal_cue_never_flips_a_positive_phrase() -> None:
    # golden en_bull_06 used to be BEARISH: "lifted" after "blowout quarter" flipped it
    score, tags = _score_lexicon_segment(
        "META posts blowout quarter and upbeat outlook. Ad monetization gains lifted net "
        "income and operating margin.",
        "EN",
    )
    assert score > 0 and "negated: blowout quarter" not in tags
    score_vi, _ = _score_lexicon_segment("FPT vượt đỉnh sau khi hạn chế được gỡ bỏ", "VI")
    assert score_vi > 0


def test_s1_reversal_cue_stays_in_its_clause() -> None:
    # a real headline that scored BULLISH: "không còn" belongs to the next clause
    _score, polarity, _ = _score_lexicon(
        "Quỹ Leadvisors thoái vốn sau 3 tháng, không còn cổ đông lớn tại VSC", "VI"
    )
    assert polarity == "NEGATIVE"
    # a reversal in the next sentence says nothing about the phrase either
    after_sentence, _ = _score_lexicon_segment("Bán tháo mạnh. HĐQT đã hoàn thành mua lại", "VI")
    assert after_sentence < 0
    # ...while a same-clause reversal still lifts the adverse phrase
    same_clause, _ = _score_lexicon_segment("Hạn chế giao dịch đã được gỡ bỏ", "VI")
    assert same_clause > 0
    opening, _ = _score_lexicon_segment("Thanh tra đã được hoàn thành", "VI")
    assert opening > 0  # phrase at offset 0 still gets its reversal
    lifted_before, _ = _score_lexicon_segment("Gỡ bỏ hạn chế giao dịch với cổ phiếu ABC", "VI")
    assert lifted_before > 0


def test_s1_negation_cue_does_not_cross_a_clause_boundary() -> None:
    # golden en_bear_09: "fails to" negates "sustain margin", not the next clause
    score, polarity, _ = _score_lexicon(
        "NVDA fails to sustain margin and faces export ban headwind", "EN"
    )
    assert polarity == "NEGATIVE", score
    vi, polarity_vi, _ = _score_lexicon("FPT không đạt kỳ vọng và gặp suy giảm đơn hàng", "VI")
    assert polarity_vi == "NEGATIVE", vi


def test_s1_not_only_is_emphatic_not_a_negation() -> None:
    score, _ = _score_lexicon_segment(
        "Cổ phiếu ABC không những lãi ròng tăng mà còn khắc phục được sự cố", "VI"
    )
    assert score > 0
    double, _ = _score_lexicon_segment(
        "ABC không những không lãi ròng tăng mà còn mất thị phần", "VI"
    )
    assert double < 0
    en, _ = _score_lexicon_segment("ACME not only beats estimates but also raises guidance", "EN")
    assert en > 0


def test_s1_golden_cohort_of_real_negative_headlines() -> None:
    """docs/37 S1 acceptance: >= 20 real VI negative headlines, accuracy >= 0.95 on the
    added part, the 64 pre-existing cases do not get worse (they were 0.9688)."""
    report = evaluate_sentiment_golden(DEFAULT_SENTIMENT_GOLDEN, now=_NOW)
    cohort = report["cohorts"]["s1_negative_vi"]
    assert cohort["n"] >= 20
    assert cohort["accuracy"] >= 0.95
    legacy = report["cohorts"]["legacy"]
    assert legacy["n"] == 64
    assert legacy["accuracy"] >= 0.9688
    payload = json.loads(DEFAULT_SENTIMENT_GOLDEN.read_text(encoding="utf-8"))
    added = [c for c in payload["cases"] if c.get("cohort") == "s1_negative_vi"]
    assert any("bị xiết nợ 26 thửa đất" in c["hits"][0]["title"] for c in added)
    # every added case is a real capture: it names its source and the date when known
    assert all(c["origin"]["domain"] for c in added)
    assert sum(1 for c in added if c["origin"]["published_at"]) >= 15


# --- S2: headline attribution ------------------------------------------------------------


def test_s2_title_attribution_uses_the_news_wire_tagger() -> None:
    hqc = _entity("HQC")
    assert _title_attribution("Địa ốc Hoàng Quân (HQC) bị xiết nợ 26 thửa đất", hqc) == (
        True,
        False,
    )
    assert _title_attribution("Thanh khoản tụt đáy, FPT, NVL 'tái sinh'", hqc) == (False, True)
    assert _title_attribution("Đà giảm của VN-Index chưa kết thúc", hqc) == (False, False)
    # the company name counts, the ticker inside a longer word does not
    assert _title_attribution("Hòa Phát được miễn tiền thuê đất 15 năm", _entity("HPG"))[0]
    assert not _title_attribution("HQCXYZ công bố kết quả", hqc)[0]
    # another company found through its name is still "about another ticker"
    assert _title_attribution("Hòa Phát được miễn tiền thuê đất 15 năm", _entity("VNM")) == (
        False,
        True,
    )
    # the tagger skips <=3-letter tokens in ALL-CAPS headlines; the target must still count
    assert _title_attribution("HQC BỊ XIẾT NỢ 26 THỬA ĐẤT VÀ MỘT DỰ ÁN", hqc) == (True, False)
    # ...but only there: on ordinary headlines the tagger's guards are the point, so the
    # bare-token fallback must not run ("gas" is not GAS)
    assert _title_attribution("Giá gas bán lẻ hôm nay tăng 5%", _entity("GAS")) == (
        False,
        False,
    )


def test_s2_cboe_vix_index_is_a_collision_for_vix_securities() -> None:
    vix = _entity("VIX")
    index_page = _hit(
        "VIX Index | CBOE Volatility (indexcboe: vix) - Investing.com",
        url="https://www.investing.com/indices/volatility-s-p-500",
    )
    assert is_entity_collision(vix, index_page)
    own = _hit("VIX: Công ty cổ phần Chứng khoán VIX (HOSE) - CafeF")
    assert not is_entity_collision(vix, own)
    out = analyze_omni_channel_sentiment(vix, [index_page, own], now=_NOW)
    assert out["hits_after_collision_filter"] == 1
    assert [d["headline_or_post_summary"] for d in out["top_verified_drivers"]] == [own.title]


def test_s2_headline_about_other_tickers_is_downweighted_and_not_a_driver() -> None:
    hqc = _entity("HQC")
    own = _hit("Địa ốc Hoàng Quân (HQC) miễn nhiệm Giám đốc Tài chính")
    other_title = "Thanh khoản tụt đáy, FPT, NVL 'tái sinh' sau cú sốc"
    other_snippet = "HQC cùng FPT nhận dòng tiền mạnh nhờ khối ngoại mua ròng"
    # both hits on the same Tier-1 domain: the headline attribution is the ONLY difference
    other = _hit(other_title, other_snippet, url="https://cafef.vn/tin-tuc/2.chn")
    out = analyze_omni_channel_sentiment(hqc, [own, other], now=_NOW)
    audit = out["attribution_audit"]
    assert audit["hits_headline_about_other_tickers"] == 1
    assert audit["hits_headline_without_ticker"] == 0  # other tickers, not "no ticker"
    assert [d["headline_or_post_summary"] for d in out["top_verified_drivers"]] == [own.title]
    # the weight factor is 0.15 (<= the 0.2x the task demands), so the text score is the
    # other-ticker polarity diluted by exactly that factor against the full-weight own hit
    assert S._ATTRIBUTION_OTHER_TICKER <= 0.2
    polarity_other = _score_lexicon(f"{other_title}. {other_snippet}", "VI", target_entity=hqc)[0]
    assert polarity_other > 0.3
    expected = round(
        polarity_other * S._ATTRIBUTION_OTHER_TICKER / (1 + S._ATTRIBUTION_OTHER_TICKER), 4
    )
    assert out["sentiment_summary"]["text_score"] == pytest.approx(expected, abs=1e-4)

    # control: the very same article with the target named in its headline weighs 1.0
    named = _hit(f"HQC: {other_title}", other_snippet, url="https://cafef.vn/tin-tuc/2.chn")
    control = analyze_omni_channel_sentiment(hqc, [own, named], now=_NOW)
    assert control["attribution_audit"]["hits_headline_about_other_tickers"] == 0
    polarity_named = _score_lexicon(f"{named.title}. {other_snippet}", "VI", target_entity=hqc)[0]
    assert control["sentiment_summary"]["text_score"] == pytest.approx(polarity_named / 2, abs=1e-4)


def test_s2_market_roundup_without_a_ticker_weighs_half() -> None:
    hqc = _entity("HQC")
    own = _hit("Địa ốc Hoàng Quân (HQC) miễn nhiệm Giám đốc Tài chính")
    title = "Đà giảm của VN-Index chưa kết thúc, khuyến nghị giữ 80% tiền mặt"
    snippet = "Dù vậy khối ngoại mua ròng mạnh nhóm bất động sản nhỏ, trong đó có HQC"
    out = analyze_omni_channel_sentiment(hqc, [own, _hit(title, snippet)], now=_NOW)
    assert out["attribution_audit"]["hits_headline_without_ticker"] == 1
    assert [d["headline_or_post_summary"] for d in out["top_verified_drivers"]] == [own.title]
    polarity = _score_lexicon(f"{title}. {snippet}", "VI", target_entity=hqc)[0]
    expected = round(polarity * S._ATTRIBUTION_NO_TICKER / 1.5, 4)
    assert out["sentiment_summary"]["text_score"] == pytest.approx(expected, abs=1e-4)


def test_s2_us_sec_filing_is_a_collision_for_a_vietnamese_ticker() -> None:
    tdg = _entity("TDG")
    assert is_entity_collision(
        tdg,
        _hit(
            "TransDigm Group INC (TDG) (CIK 0001260221) - Form 8-K (2017-05-22)",
            url="https://www.sec.gov/Archives/edgar/data/1260221/000126022117000009/form8k.htm",
        ),
    )
    assert not is_entity_collision(
        tdg, _hit("TDG kinh doanh ảm đạm, nửa năm chưa đạt 20% kế hoạch")
    )


def test_s2_caller_documents_without_a_title_still_attribute_and_drive() -> None:
    """Review (claude-opus): ``retrieved_documents[].title`` defaults to "" - body-only
    documents must not all weigh 0.5x and leave ``top_verified_drivers`` empty."""
    hqc = _entity("HQC")
    body_only = _hit("", _HQC_SEIZURE[0] + ". " + _HQC_SEIZURE[1])
    out = analyze_omni_channel_sentiment(hqc, [body_only], now=_NOW)
    assert out["attribution_audit"]["hits_headline_without_ticker"] == 0
    assert len(out["top_verified_drivers"]) == 1
    assert out["top_verified_drivers"][0]["polarity"] == "NEGATIVE"
    # the stand-in headline is the opening sentence only: a ticker named later in the body
    # of a market roundup does not promote it to "about the target"
    roundup = _hit("", "Đà giảm của VN-Index chưa kết thúc. Trong nhóm nhỏ có HQC tăng trần.")
    audit = analyze_omni_channel_sentiment(hqc, [body_only, roundup], now=_NOW)
    assert audit["attribution_audit"]["hits_headline_without_ticker"] == 1
    assert S._attribution_headline(roundup) == "Đà giảm của VN-Index chưa kết thúc."


# --- E1: reference pages carry no sentiment -----------------------------------------------

_REFERENCE_TITLES = (
    "HQC - Phân Tích Kỹ Thuật Nâng Cao, Fibonacci, Mây Ichimoku & Mẫu Hình Hình Học (VNDIRECT)",
    "[HOSE:HQC] CTCP Tư vấn Thương mại Dịch vụ Địa Ốc Hoàng Quân"
    " - Báo Cáo Phân Tích Cơ Bản (FA) & Chỉ Số Định Giá",
    "HQC.VN - Hoang Quan Consulting - Trading - Service Real Estate Corporation (VSE)",
    "Giá Cổ Phiếu HPG Hôm Nay + Biểu Đồ & Lịch Trả Cổ Tức",
    "VIX: CTCP Chứng khoán VIX - VIX | VietstockFinance",
    "HPG: CTCP Tập đoàn Hòa Phát - Hoa Phat Group | VietstockFinance",
)
_NEWS_TITLES = (
    "Địa ốc Hoàng Quân (HQC) bị xiết nợ 26 thửa đất và một dự án",
    "Công ty công bố báo cáo tài chính quý 3 với lợi nhuận kỷ lục",
    "Taseco Land (TAL) điều chỉnh kế hoạch kinh doanh",
    "NNC bị phạt và truy thu thuế hơn 18 tỷ đồng trong 10 ngày",
    # vietstock.vn NEWS carries " - Vietstock"; only finance.vietstock.vn profiles end in
    # "VietstockFinance"
    "NNC bị phạt và truy thu thuế hơn 18 tỷ đồng trong 10 ngày - Vietstock",
)


@pytest.mark.parametrize("title", _REFERENCE_TITLES)
def test_e1_reference_titles_are_recognised(title: str) -> None:
    assert _is_reference_page(title)


@pytest.mark.parametrize("title", _NEWS_TITLES)
def test_e1_news_titles_are_not_reference_pages(title: str) -> None:
    assert not _is_reference_page(title)


def test_e1_reference_page_is_neither_scored_nor_a_driver() -> None:
    hqc = _entity("HQC")
    # the real VNDIRECT snippet is a wall of technical wording that scored -0.25 (fallback
    # "bearish") with the top weight for almost every ticker in the 25-ticker baseline
    technical = _hit(
        _REFERENCE_TITLES[0],
        "[HQC KỸ THUẬT NÂNG CAO & FIBONACCI · Real VNDIRECT TradingView EOD · 2026-12-04] · "
        "Mây Ichimoku: Bearish Cloud (Giá nằm dưới Mây Kumo) (Bearish TK Cross - Tín hiệu "
        "Bán) · RSI(14): 20.9 · ATR Stop: 1,604 đ",
        url="https://dchart.vndirect.com.vn/ta/phankythuat/HQC",
    )
    assert _score_lexicon(f"{technical.title}. {technical.snippet}", "VI")[1] == "NEGATIVE"
    own = _hit("Địa ốc Hoàng Quân (HQC) miễn nhiệm Giám đốc Tài chính")
    out = analyze_omni_channel_sentiment(hqc, [technical, own], now=_NOW)
    assert out["sentiment_summary"]["text_score"] == 0.0  # only the neutral news counts
    assert out["attribution_audit"]["reference_pages_excluded"] == 1
    assert out["attribution_audit"]["factual_news_hits"] == 1
    assert [d["headline_or_post_summary"] for d in out["top_verified_drivers"]] == [own.title]


def test_e1_reference_pages_alone_leave_no_text_signal() -> None:
    hqc = _entity("HQC")
    technical = _hit(
        _REFERENCE_TITLES[0], "Bearish Cloud - Tín hiệu Bán", url="https://dchart.vndirect.com.vn/x"
    )
    out = analyze_omni_channel_sentiment(hqc, [technical], now=_NOW)
    assert "ZERO_EVIDENCE_DEFAULT_PAYLOAD" in out["risk_circuit_breakers"]


# --- S4: the "binary event" regime label ---------------------------------------------------


def test_s4_routine_governance_wording_is_not_a_binary_catalyst() -> None:
    ssi = _entity("SSI")
    out = analyze_omni_channel_sentiment(
        ssi,
        [
            _hit("SSI: Nghị quyết HĐQT về việc chấm dứt hoạt động Phòng GD Vạn Phúc"),
            _hit("SSI tổ chức Đại hội đồng cổ đông thường niên 2026", url="https://vietstock.vn/2"),
        ],
        now=_NOW,
    )
    assert out["sentiment_summary"]["market_regime"] != "EVENT_DRIVEN_BINARY"


def test_s4_binary_outcome_in_a_headline_is_still_reachable() -> None:
    itd = _entity("ITD")
    verdict = _hit("ITD: Tòa án đưa ra phán quyết sơ thẩm trong vụ tranh chấp hợp đồng")
    routine = _hit("ITD công bố báo cáo tài chính quý 3", url="https://vietstock.vn/2")
    out = analyze_omni_channel_sentiment(itd, [verdict, routine], now=_NOW)
    assert out["sentiment_summary"]["market_regime"] == "EVENT_DRIVEN_BINARY"
    # ...but once Tier 1/2 news points one way, that is the regime
    strong = _hit("ITD lãi ròng tăng, doanh thu lập kỷ lục", url="https://vietstock.vn/3")
    directional = analyze_omni_channel_sentiment(itd, [verdict, strong], now=_NOW)
    assert directional["sentiment_summary"]["market_regime"] == "MOMENTUM_MARKUP"


def test_s4_material_polarization_is_still_binary() -> None:
    itd = _entity("ITD")
    up = _hit("ITD lãi ròng tăng và doanh thu lập kỷ lục")
    down = _hit("ITD bị khởi tố", url="https://vietstock.vn/2")
    out = analyze_omni_channel_sentiment(itd, [up, down], now=_NOW)
    assert out["sentiment_summary"]["market_regime"] == "EVENT_DRIVEN_BINARY"


# --- S5: evidence strength apart from label confidence -----------------------------------


def test_s5_neutral_confidence_is_capped_and_evidence_is_reported() -> None:
    hqc = _entity("HQC")
    out = analyze_omni_channel_sentiment(
        hqc, [_hit("Địa ốc Hoàng Quân miễn nhiệm Giám đốc Tài chính")], now=_NOW
    )
    summary = out["sentiment_summary"]
    assert summary["label"] == "NEUTRAL"
    assert summary["confidence"] <= S._NEUTRAL_CONFIDENCE_CAP <= 0.6
    assert 0.0 <= summary["evidence_strength"] <= 1.0


def test_s5_label_confidence_scales_with_margin_evidence_and_agreement() -> None:
    base: dict[str, Any] = {
        "label": "BULLISH",
        "composite_score": 0.20,
        "evidence_strength": 0.5,
        "pol_index": 0.2,
        "text_score": 0.3,
        "quant_score": 0.1,
    }
    low = _label_confidence(**base)
    assert low < _label_confidence(**{**base, "composite_score": 0.40})
    assert low < _label_confidence(**{**base, "evidence_strength": 0.95})
    assert low < _label_confidence(**{**base, "pol_index": 0.0})
    # text and quant pointing opposite ways lowers every label
    disagree = _label_confidence(**{**base, "quant_score": -0.3})
    assert disagree < low
    for strength in (0.1, 0.5, 1.0):
        neutral = _label_confidence(
            **{**base, "label": "NEUTRAL", "composite_score": 0.02, "evidence_strength": strength}
        )
        assert neutral <= S._NEUTRAL_CONFIDENCE_CAP
    strong = _label_confidence(
        **{**base, "composite_score": 0.70, "evidence_strength": 1.0, "pol_index": 0.0}
    )
    assert strong > 0.85


def test_s5_every_payload_shape_reports_evidence_strength() -> None:
    hqc = _entity("HQC")
    measured = analyze_omni_channel_sentiment(
        hqc, [_hit("Địa ốc Hoàng Quân miễn nhiệm Giám đốc Tài chính")], now=_NOW
    )
    bars = [
        S.OhlcvBarInput(
            time=1_700_000_000 + i * 86_400,
            open=10.0,
            high=10.5,
            low=9.8,
            close=10.1 + i * 0.05,
            volume=1_000,
        )
        for i in range(30)
    ]
    quant_only = analyze_omni_channel_sentiment(hqc, [], ohlcv_bars=bars, now=_NOW)
    insufficient = analyze_omni_channel_sentiment(hqc, [], now=_NOW)
    diag_only_flows = {"session_state": "in_session", "missing_reason": {"insider_mspr": "no_data"}}
    # a flows object that only explains missing values is NOT a quant pillar
    still_insufficient = analyze_omni_channel_sentiment(
        hqc, [], institutional_flows=diag_only_flows, now=_NOW
    )
    for payload in (measured, quant_only, insufficient, still_insufficient):
        assert "evidence_strength" in payload["sentiment_summary"]
        MarketSentimentResponse.model_validate(payload)  # contract accepts every shape
    assert still_insufficient["risk_circuit_breakers"] == insufficient["risk_circuit_breakers"]
    assert quant_only["sentiment_summary"]["evidence_strength"] > 0
    assert insufficient["sentiment_summary"]["evidence_strength"] == 0.0
    assert measured["attribution_audit"]["driver_hits_headline_names_target"] == 1


def test_s5_calibration_on_the_golden_set() -> None:
    report = evaluate_sentiment_golden(DEFAULT_SENTIMENT_GOLDEN, now=_NOW)
    calibration = report["confidence_calibration"]
    if calibration["mean_when_wrong"] is not None:
        assert calibration["mean_when_correct"] > calibration["mean_when_wrong"]
    for case in json.loads(DEFAULT_SENTIMENT_GOLDEN.read_text(encoding="utf-8"))["cases"]:
        if case["expected_label"] != "NEUTRAL":
            continue
        out = analyze_omni_channel_sentiment(
            resolve_equity_entity(case["ticker"], now=_NOW),
            [
                RawSentimentHit(
                    url=str(h["url"]),
                    title=str(h.get("title") or ""),
                    snippet=str(h.get("snippet") or ""),
                    published_at=_NOW,
                    lang=str(case.get("lang") or "VI").upper(),
                )
                for h in case.get("hits") or []
            ],
            now=_NOW,
        )
        if out["sentiment_summary"]["label"] == "NEUTRAL":
            assert out["sentiment_summary"]["confidence"] <= 0.6


def test_route_exposes_the_new_sentiment_fields(client: Any) -> None:
    body = {
        "ticker": "HQC",
        "fetch_market_data": False,
        "retrieved_documents": [
            {
                "url": "https://simplize.vn/tin-tuc/dia-oc-hoang-quan-hqc-bi-xiet-no",
                "title": _HQC_SEIZURE[0],
                "snippet": _HQC_SEIZURE[1],
                "lang": "VI",
            }
        ],
    }
    resp = client.post("/v1/market/sentiment", json=body)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["sentiment_summary"]["label"] in ("BEARISH", "STRONG_BEARISH")
    assert out["sentiment_summary"]["evidence_strength"] > 0
    assert out["attribution_audit"]["factual_news_hits"] == 1
    assert out["top_verified_drivers"][0]["polarity"] == "NEGATIVE"

    neutral = client.post(
        "/v1/market/sentiment",
        json={
            "ticker": "HQC",
            "fetch_market_data": False,
            "retrieved_documents": [
                {
                    "url": "https://cafef.vn/hqc-q3.chn",
                    "title": "Địa ốc Hoàng Quân (HQC) công bố báo cáo tài chính quý 3",
                    "snippet": "Công ty gửi báo cáo theo quy định.",
                    "lang": "VI",
                }
            ],
        },
    )
    assert neutral.status_code == 200, neutral.text
    summary = neutral.json()["sentiment_summary"]
    assert summary["label"] == "NEUTRAL"
    assert summary["confidence"] <= 0.6


# --- S3: institutional flows against the real upstream payloads --------------------------

# CafeF DataHistory/GDKhoiNgoai.ashx?Symbol=HQC - 04/12/2026 (money in raw VND)
_CAFEF_FOREIGN_ROWS = [
    {
        "Symbol": "HQC",
        "Ngay": "04/12/2026",
        "KLGDRong": -17700,
        "GTDGRong": -29718000,
        "ThayDoi": "1,67 (-1,18%)",
        "KLMua": 0,
        "GtMua": 0,
        "KLBan": 17700,
        "GtBan": 29718000,
        "RoomConLai": 305557529,
        "DangSoHuu": 1.24,
    },
    {
        "Symbol": "HQC",
        "Ngay": "03/12/2026",
        "KLGDRong": -3300,
        "GTDGRong": -5668000,
        "ThayDoi": "1,69 (-1,17%)",
        "KLMua": 5800,
        "GtMua": 9802000,
        "KLBan": 9100,
        "GtBan": 15470000,
        "RoomConLai": 305557529,
        "DangSoHuu": 1.24,
    },
    {
        "Symbol": "HQC",
        "Ngay": "02/12/2026",
        "KLGDRong": -19600,
        "GTDGRong": -33712000,
        "ThayDoi": "1,71 (-0,58%)",
        "KLMua": 0,
        "GtMua": 0,
        "KLBan": 19600,
        "GtBan": 33712000,
        "RoomConLai": 305557529,
        "DangSoHuu": 1.24,
    },
]
# CafeF DataHistory/GDTuDoanh.ashx?Symbol=HQC - the rows sit one level deeper
_CAFEF_PROP = {
    "Data": {
        "TotalCount": 1,
        "Index": "HQC",
        "TradingReport": None,
        "Data": {
            "ListDataTudoanh": [
                {
                    "Symbol": "HQC",
                    "Date": "23/06/2026",
                    "KLcpMua": 0,
                    "KlcpBan": 147,
                    "GtMua": 0,
                    "GtBan": 378000,
                }
            ]
        },
    },
    "Message": None,
    "Success": True,
}
# /Date(1774803600000)/ = 2026-03-30 ICT
_CAFEF_INSIDER = {
    "Data": [
        {
            "Stock": "HQC",
            "TransactionMan": "Trương Anh Tuấn",
            "TransactionManPosition": "Chủ tịch HĐQT",
            "PlanBuyVolume": 23600000,
            "PlanSellVolume": 0,
            "RealBuyVolume": 23600000,
            "RealSellVolume": 0,
            "PublishedDate": "/Date(1774803600000)/",
            "TransactionNote": "Nhận cp để hóan đổi nợ",
        },
        {
            "Stock": "HQC",
            "TransactionMan": "Nguyễn Thị Diệu Phương",
            "PlanBuyVolume": 3300000,
            "RealBuyVolume": 3300000,
            "RealSellVolume": 0,
            "PublishedDate": "/Date(1774803600000)/",
        },
    ]
}
# iboard-query.ssi.com.vn/stock/HQC - 04/12/2026 after the close
_SSI_HQC = {
    "stockBUVol": 613600,
    "stockSDVol": 1125100,
    "buyForeignQtty": 0,
    "buyForeignValue": 0,
    "sellForeignQtty": 17700,
    "sellForeignValue": 29718000,
    "remainForeignQtty": 305557529,
    "listedShare": 626600000,
    "matchedPrice": 1670,
    "matchedVolume": 500,
    "tradingDate": "20261204",
    "session": "PRE",
    "stockSymbol": "HQC",
}


def _cafef_handler(request: httpx.Request) -> httpx.Response:
    endpoint = str(request.url.path).rsplit("/", 1)[-1].split(".")[0]
    if endpoint == "GDKhoiNgoai":
        return httpx.Response(
            200, json={"Data": {"Data": [dict(r) for r in reversed(_CAFEF_FOREIGN_ROWS)]}}
        )
    if endpoint == "GDTuDoanh":
        return httpx.Response(200, json=_CAFEF_PROP)
    return httpx.Response(200, json=_CAFEF_INSIDER)


@pytest.mark.asyncio
async def test_s3_real_cafef_foreign_payload_is_parsed_oldest_row_first() -> None:
    diag: dict[str, str] = {}
    async with _mock(_cafef_handler) as cli:
        flows = await fetch_cafef_vn_flows("HQC", client=cli, now=_NOW, diag=diag)
    assert diag["cafef_foreign"] == "ok"
    # exact to 6 decimals: 3 decimals collapsed every flow under VND 0.5 million to -0.0
    assert flows["foreign_net_val_5d_bil"] == -0.069098
    assert flows["foreign_net_vol_5d"] == -40600.0
    assert flows["foreign_net_val_20d_bil"] == -0.069098
    assert flows["foreign_as_of"] == "04/12/2026"  # newest row, wherever it was listed
    assert flows["foreign_ownership_pct"] == 1.24
    assert flows["foreign_room_remaining_shares"] == 305557529.0


@pytest.mark.asyncio
async def test_s3_proprietary_list_is_found_and_stale_disclosure_is_not_a_5d_flow() -> None:
    assert _extract_cafef_rows(_CAFEF_PROP) == _CAFEF_PROP["Data"]["Data"]["ListDataTudoanh"]
    stale: dict[str, str] = {}
    async with _mock(_cafef_handler) as cli:
        flows = await fetch_cafef_vn_flows("HQC", client=cli, now=_NOW, diag=stale)
    assert "prop_net_val_5d_bil" not in flows  # newest record is 164 days old
    assert flows["prop_as_of"] == "2026-06-23"
    assert stale["cafef_prop"] == "stale_data"

    fresh: dict[str, str] = {}
    async with _mock(_cafef_handler) as cli:
        flows = await fetch_cafef_vn_flows(
            "HQC", client=cli, now=datetime(2026, 6, 24, 3, tzinfo=UTC), diag=fresh
        )
    # 147 shares sold for VND 378,000: raw VND below one million is NOT 0.378 billion
    assert flows["prop_net_val_5d_bil"] == -0.000378
    assert _vnd_to_bil(378000) == pytest.approx(0.000378)
    assert _vnd_to_bil(2.5e10) == 25.0


@pytest.mark.asyncio
async def test_s3_real_insider_payload_uses_executed_volumes() -> None:
    async with _mock(_cafef_handler) as cli:
        fresh = await fetch_cafef_vn_flows(
            "HQC", client=cli, now=datetime(2026, 4, 2, 3, tzinfo=UTC)
        )
    assert fresh["insider_buy_shares"] == 26_900_000
    assert fresh["insider_sell_shares"] == 0
    assert fresh["insider_mspr"] == 100.0
    assert fresh["insider_as_of"] == "2026-03-30"
    async with _mock(_cafef_handler) as cli:
        stale: dict[str, str] = {}
        flows = await fetch_cafef_vn_flows("HQC", client=cli, now=_NOW, diag=stale)
    assert "insider_mspr" not in flows  # nothing executed in the last 90 days
    assert stale["cafef_insider"] == "stale_data"


@pytest.mark.asyncio
async def test_s3_real_ssi_payload_keys_are_read() -> None:
    async with _mock(lambda r: httpx.Response(200, json={"data": _SSI_HQC})) as cli:
        flow = await fetch_ssi_iboard_orderflow("HQC", client=cli)
    assert flow["active_buy_vol"] == 613600.0
    assert flow["active_sell_vol"] == 1125100.0
    assert flow["active_buy_ratio"] == pytest.approx(613600 / 1738700, abs=1e-4)
    assert flow["foreign_buy_vol_session"] == 0.0  # a real zero, not a missing value
    assert flow["foreign_sell_vol_session"] == 17700.0
    assert flow["matched_price"] == 1670.0
    assert flow["foreign_remaining_room_shares"] == 305557529.0
    assert flow["listed_share"] == 626600000.0
    assert flow["trading_date"] == "2026-12-04"
    assert flow["foreign_remaining_room_pct"] is None  # derived later, needs CafeF too


def test_s3_remaining_foreign_room_percentage() -> None:
    # HQC: 305,557,529 shares left, 1.24 % of 626.6 m held by foreigners -> a 49 % room
    assert (
        _foreign_room_pct(
            {
                "foreign_remaining_room_shares": 305557529.0,
                "listed_share": 626600000.0,
                "foreign_ownership_pct": 1.24,
            }
        )
        == 97.52
    )
    # iBoard reports listedShare = 0 for SSI and HPG: the held block is unknown
    assert (
        _foreign_room_pct(
            {
                "foreign_remaining_room_shares": 2118986284.0,
                "listed_share": 0.0,
                "foreign_ownership_pct": 29.41,
            }
        )
        is None
    )
    # physically impossible (the allowed room exceeds the listed shares) -> None
    assert (
        _foreign_room_pct(
            {
                "foreign_remaining_room_shares": 2118986284.0,
                "listed_share": 1506831350.0,
                "foreign_ownership_pct": 29.41,
            }
        )
        is None
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 4, 2, 0, tzinfo=UTC), "pre_session"),  # 09:00 ICT
        (datetime(2026, 12, 4, 2, 15, tzinfo=UTC), "in_session"),  # 09:15 ICT
        (datetime(2026, 12, 4, 7, 30, tzinfo=UTC), "in_session"),  # 14:30 ICT
        (datetime(2026, 12, 4, 7, 31, tzinfo=UTC), "post_session"),  # 14:31 ICT
        (datetime(2026, 12, 5, 3, 0, tzinfo=UTC), "weekend"),  # Saturday 10:00 ICT
        (datetime(2026, 12, 4, 17, 8, tzinfo=UTC), "weekend"),  # Saturday 00:08 ICT
    ],
)
def test_s3_vietnamese_session_clock(now: datetime, expected: str) -> None:
    assert vn_market_session(now) == expected


def _extras_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "cafef.vn" in url:
        return _cafef_handler(request)
    if "iboard-query.ssi.com.vn/stock/" in url:
        return httpx.Response(200, json={"data": _SSI_HQC})
    return httpx.Response(503)


@pytest.mark.asyncio
async def test_s3_in_session_values_are_reported() -> None:
    async with _mock(_extras_handler) as cli:
        extras = await fetch_institutional_sentiment_extras(
            "HQC", is_vietnam=True, client=cli, now=_NOW
        )
    flows = extras["institutional_flows"]
    assert flows_have_data(flows) is True
    assert flows["session_state"] == "in_session"
    assert flows["active_buy_vol"] == 613600.0
    assert flows["active_buy_ratio"] == pytest.approx(0.3529, abs=1e-4)
    assert flows["foreign_buy_vol_session"] == 0.0
    assert flows["foreign_sell_vol_session"] == 17700.0
    assert flows["foreign_net_val_5d_bil"] == -0.069098
    assert flows["foreign_remaining_room_pct"] == 97.52
    assert flows["matched_price"] == 1670.0
    assert flows["trading_date"] == "2026-12-04"
    assert flows["missing_reason"] == {
        "prop_net_val_5d_bil": "stale_data",
        "insider_mspr": "stale_data",
    }


@pytest.mark.asyncio
async def test_s3_out_of_session_order_book_is_null_with_a_reason() -> None:
    saturday = datetime(2026, 12, 4, 17, 8, tzinfo=UTC)  # Saturday 00:08 ICT
    async with _mock(_extras_handler) as cli:
        extras = await fetch_institutional_sentiment_extras(
            "HQC", is_vietnam=True, client=cli, now=saturday
        )
    flows = extras["institutional_flows"]
    assert flows["session_state"] == "weekend"
    # iBoard still serves the frozen / next pre-open book - never reported as live flow
    assert flows["active_buy_vol"] is None and flows["active_buy_ratio"] is None
    # the totals of the last session stay, dated by the session they belong to
    assert flows["foreign_sell_vol_session"] == 17700.0
    assert flows["matched_price"] == 1670.0
    assert flows["trading_date"] == "2026-12-04"
    reasons = flows["missing_reason"]
    assert set(reasons) == {
        "active_buy_vol",
        "active_sell_vol",
        "active_buy_ratio",
        "prop_net_val_5d_bil",
        "insider_mspr",
    }
    assert all(
        reasons[f] == "off_session"
        for f in ("active_buy_vol", "active_sell_vol", "active_buy_ratio")
    )


@pytest.mark.asyncio
async def test_s3_pre_session_null_totals_are_off_session() -> None:
    before_bell = {
        **_SSI_HQC,
        "stockBUVol": None,
        "stockSDVol": None,
        "buyForeignQtty": None,
        "sellForeignQtty": None,
        "matchedPrice": None,
        "remainForeignQtty": None,
        "tradingDate": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if "cafef.vn" in str(request.url):
            return _cafef_handler(request)
        if "iboard-query.ssi.com.vn/stock/" in str(request.url):
            return httpx.Response(200, json={"data": before_bell})
        return httpx.Response(503)

    async with _mock(handler) as cli:
        extras = await fetch_institutional_sentiment_extras(
            "HQC", is_vietnam=True, client=cli, now=datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
        )
    flows = extras["institutional_flows"]
    assert flows["session_state"] == "pre_session"
    reasons = flows["missing_reason"]
    for field in (*_FLOW_SESSION_FIELDS(), "active_buy_ratio"):
        assert reasons[field] == "off_session", field
    assert reasons["foreign_remaining_room_pct"] == "no_data"  # SSI gave no room either
    assert flows["foreign_net_val_5d_bil"] == -0.069098  # daily history is known


def _FLOW_SESSION_FIELDS() -> tuple[str, ...]:
    from app.retrieval.sentiment_quant import _FLOW_SESSION_FIELDS

    return _FLOW_SESSION_FIELDS


@pytest.mark.asyncio
async def test_s3_dead_sources_explain_every_null() -> None:
    async with _mock(lambda r: httpx.Response(503)) as cli:
        extras = await fetch_institutional_sentiment_extras(
            "HQC", is_vietnam=True, client=cli, now=_NOW
        )
    flows = extras["institutional_flows"]
    assert flows_have_data(flows) is False
    assert set(flows["missing_reason"]) == set(_FLOW_EXPECTED_FIELDS)
    assert set(flows["missing_reason"].values()) == {"source_error"}


@pytest.mark.asyncio
async def test_s3_a_null_field_never_carries_reason_ok() -> None:
    """A healthy source that answers WITHOUT a value (an empty order book in session, rows
    without the money column) must still say why the field is null - "ok" is not a reason."""
    empty_book = {**_SSI_HQC, "stockBUVol": 0, "stockSDVol": 0, "matchedPrice": None}
    volume_only = [{k: v for k, v in row.items() if k != "GTDGRong"} for row in _CAFEF_FOREIGN_ROWS]

    def handler(request: httpx.Request) -> httpx.Response:
        if "GDKhoiNgoai" in str(request.url):
            return httpx.Response(200, json={"Data": [dict(r) for r in reversed(volume_only)]})
        if "cafef.vn" in str(request.url):
            return _cafef_handler(request)
        if "iboard-query.ssi.com.vn/stock/" in str(request.url):
            return httpx.Response(200, json={"data": empty_book})
        return httpx.Response(503)

    async with _mock(handler) as cli:
        flows = (
            await fetch_institutional_sentiment_extras("HQC", is_vietnam=True, client=cli, now=_NOW)
        )["institutional_flows"]
    assert flows["session_state"] == "in_session"
    assert flows["active_buy_vol"] is None and flows["matched_price"] is None
    assert flows["foreign_net_val_5d_bil"] is None and flows["foreign_net_vol_5d"] is not None
    reasons = flows["missing_reason"]
    for field in ("active_buy_vol", "active_buy_ratio", "active_sell_vol", "matched_price"):
        assert reasons[field] == "no_data", field
    assert reasons["foreign_net_val_5d_bil"] == "no_data"
    assert "ok" not in reasons.values()
    assert "SSI iBoard" in flows["sources"]  # the source that answered is named


@pytest.mark.asyncio
async def test_s3_unreadable_upstream_is_parse_error_not_source_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "cafef.vn" in str(request.url):
            return httpx.Response(200, json={"Data": "not a shape we know"})
        return httpx.Response(200, json={"data": {"stockSymbol": "HQC"}})  # no key we read

    async with _mock(handler) as cli:
        extras = await fetch_institutional_sentiment_extras(
            "HQC", is_vietnam=True, client=cli, now=_NOW
        )
    flows = extras["institutional_flows"]
    reasons = flows["missing_reason"]
    assert reasons["foreign_net_val_5d_bil"] == "parse_error"
    assert reasons["matched_price"] == "parse_error"
    assert reasons["insider_mspr"] == "parse_error"
    assert flows_have_data(flows) is False


@pytest.mark.asyncio
async def test_s3_empty_lists_are_no_data_but_unreadable_bodies_are_parse_errors() -> None:
    empty: dict[str, str] = {}
    async with _mock(lambda r: httpx.Response(200, json={"Data": {"Data": []}})) as cli:
        flows = await fetch_cafef_vn_flows("HQC", client=cli, now=_NOW, diag=empty)
    assert flows == {"sources": []}
    assert set(empty.values()) == {"no_data"}  # upstream answered: no record

    broken: dict[str, str] = {}
    async with _mock(lambda r: httpx.Response(200, text="<html>maintenance</html>")) as cli:
        flows = await fetch_cafef_vn_flows("HQC", client=cli, now=_NOW, diag=broken)
    assert flows == {"sources": []}
    assert set(broken.values()) == {"parse_error"}  # HTTP 200, body is not the contract


def test_s3_window_sums_count_rows_not_values() -> None:
    rows = [{"v": v} for v in (1.0, None, 2.0, 4.0, 8.0, 16.0, 5.0)]  # newest first
    value_of = itemgetter("v")
    # newest 5 rows = 1 + 2 + 4 + 8; the value-less row still occupies the window (dropping
    # it first would make "5 sessions" span 6 rows and add the 16)
    assert _sum_window(rows, 5, value_of) == 15.0
    assert _sum_window(rows, 20, value_of) == 36.0
    assert _sum_window([{"v": None}], 5, value_of) is None
    assert _sum_window([], 5, value_of) is None


@pytest.mark.asyncio
async def test_s3_unknown_symbol_on_ssi_is_no_data_not_a_parse_error() -> None:
    # probed 04/12/2026: {"code":"SUCCESS","message":"Call API /stock/ZZZZZZ successful",
    # "data":null} - the upstream has no record, the body is perfectly readable
    def answer(code: str) -> Any:
        return lambda r: httpx.Response(200, json={"code": code, "data": None})

    diag: dict[str, str] = {}
    async with _mock(answer("SUCCESS")) as cli:
        assert await fetch_ssi_iboard_orderflow("HQC", client=cli, diag=diag) == {}
    assert diag["ssi"] == "no_data"

    failed: dict[str, str] = {}
    async with _mock(answer("ERROR")) as cli:
        assert await fetch_ssi_iboard_orderflow("HQC", client=cli, diag=failed) == {}
    assert failed["ssi"] == "source_error"  # the upstream itself reported a failure


def test_s3_flows_have_data_ignores_bookkeeping_keys() -> None:
    assert flows_have_data(None) is False
    assert flows_have_data({}) is False
    bookkeeping = {
        "sources": ["CafeF GDKhoiNgoai"],
        "session_state": "in_session",
        "missing_reason": {"insider_mspr": "no_data"},
        "foreign_as_of": "04/12/2026",
    }
    assert flows_have_data(bookkeeping) is False
    assert flows_have_data({**bookkeeping, "matched_price": 1670.0}) is True


@pytest.mark.asyncio
async def test_s3_every_expected_field_has_a_reason_whenever_it_is_null() -> None:
    async with _mock(_extras_handler) as cli:
        for now in (_NOW, _NOW + timedelta(days=1), _NOW - timedelta(hours=2)):
            flows = (
                await fetch_institutional_sentiment_extras(
                    "HQC", is_vietnam=True, client=cli, now=now
                )
            )["institutional_flows"]
            for field in _FLOW_EXPECTED_FIELDS:
                if flows.get(field) is None:
                    assert flows["missing_reason"][field], (now, field)
                else:
                    assert field not in flows["missing_reason"], (now, field)
