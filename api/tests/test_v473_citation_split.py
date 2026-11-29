"""docs/36 §22: citation markers placed AFTER the full stop stay with their sentence.

Real /v1/answer output (2026-11-29, "BERT vs RoBERTa pretraining differences") wrote
"... (NSP). [2]" and was graded ``ungrounded``: the splitter cut "[2]" into its own
unit, so the claim sentence carried no marker (never claim-checked) and the next
sentence could inherit the previous one's marker (checked against the wrong source).
"""

from __future__ import annotations

from app.extraction.chunker import Chunk
from app.llm.citations import ClaimCheck, check_claims, grounding_summary, split_sentences

ANSWER = (
    "RoBERTa keeps BERT's encoder architecture but changes its pretraining recipe: it uses "
    "dynamic masking, more data and larger batches, and removes next-sentence prediction "
    "(NSP). [2]\n\n"
    "These changes aim to produce more robust contextual representations; in one "
    "summarization study, RoBERTa scored higher than BERT on ROUGE. [1]"
)


def _chunk(n: int, text: str) -> tuple[int, Chunk]:
    return (
        n,
        Chunk(
            id=str(n),
            document_url=f"https://example.org/{n}",
            position=n,
            heading_path="",
            content=text,
            word_count=len(text.split()),
        ),
    )


def test_marker_after_full_stop_stays_with_its_sentence():
    parts = split_sentences("Claim one is here. [2] Claim two is here [3].")
    assert parts == ["Claim one is here. [2]", "Claim two is here [3]."]
    assert split_sentences("Claim on its own line.\n[4]") == ["Claim on its own line. [4]"]
    assert split_sentences("Two sources back this. [1][3]") == ["Two sources back this. [1][3]"]


def test_real_answer_is_grounded_not_ungrounded():
    g = grounding_summary(
        ANSWER,
        ClaimCheck(unsupported_markers=[], flagged_sentences=[], numeric_fidelity=1.0),
    )
    assert g["cited_sentences"] == g["prose_sentences"] == 2
    assert g["status"] == "grounded"


def test_claim_check_now_sees_the_claim_sentence():
    # Source [1] supports the ROUGE sentence, source [2] is unrelated: the marker [2]
    # must be flagged. Before the fix "[2]" was checked alone (no words -> "supported").
    included = [
        _chunk(1, "In one summarization study RoBERTa scored higher than BERT on ROUGE."),
        _chunk(2, "Weather in Hanoi is mild in November with light rain."),
    ]
    claims = check_claims(ANSWER, included)
    assert claims.unsupported_markers == [2]
