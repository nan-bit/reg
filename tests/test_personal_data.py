"""Tests that disclosure keys/vocabulary and the cold-read row claim no compliance."""

from __future__ import annotations

import re

import pytest

from reg import graph, query
from reg.identity import DPIA_NONE, OperatorIdKind, WorkerNoticeStatus

META_DISCLOSURES = (
    graph.META_WORKER_NOTICE,
    graph.META_DPIA_REFERENCE,
    graph.META_OPERATOR_ID_KIND,
)

CLAIM_TERMS = re.compile(
    r"(compliant|compliance|complies|lawful|legal|permitted|authoris|authoriz|"
    r"approved|certified|exempt|waived|discharged|satisfied|anonymous|anonymis|"
    r"anonymiz|pseudonymis|pseudonymiz|consent)",
    re.IGNORECASE,
)

_COMPLIANCE_CLAIMS = (
    re.compile(r"\bis\s+compliant\b", re.I),
    re.compile(r"\bcomplies\s+with\b", re.I),
    re.compile(r"\bis\s+lawful\b", re.I),
    re.compile(r"\bgdpr[- ]compliant\b", re.I),
    re.compile(r"\bdischarges?\s+(the\s+)?obligation", re.I),
)


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _disclosure_vocabulary() -> tuple[str, ...]:
    return (
        *META_DISCLOSURES,
        *(m.value for m in WorkerNoticeStatus),
        *(m.value for m in OperatorIdKind),
        DPIA_NONE,
    )


def _has_compliance_claim(text: str) -> list[str]:
    flat = _normalise(text)
    hits: list[str] = []
    for pat in _COMPLIANCE_CLAIMS:
        match = pat.search(flat)
        if not match:
            continue
        prefix = flat[max(0, match.start() - 24) : match.start()].lower()
        if any(neg in prefix for neg in ("not ", "no ", "never ", "neither ")):
            continue
        hits.append(match.group(0))
    return hits


def _disclosure_details() -> dict[str, str]:
    stated = {
        graph.META_WORKER_NOTICE: WorkerNoticeStatus.NOT_GIVEN.value,
        graph.META_DPIA_REFERENCE: DPIA_NONE,
        graph.META_OPERATOR_ID_KIND: OperatorIdKind.PSEUDONYM.value,
    }
    partial = {graph.META_WORKER_NOTICE: stated[graph.META_WORKER_NOTICE]}
    refused = {**stated, graph.META_WORKER_NOTICE: "yes probably"}
    return {
        condition: query._disclosures_claim(meta).detail
        for condition, meta in (
            ("stated negatives", stated),
            ("absent", {}),
            ("partial", partial),
            ("invalid value", refused),
        )
    }


def test_no_disclosure_key_or_value_reads_as_a_legal_conclusion() -> None:
    vocab = _disclosure_vocabulary()
    assert vocab
    bad = [token for token in vocab if CLAIM_TERMS.search(token)]
    assert not bad, f"disclosure tokens read as legal conclusions: {bad}"


def test_the_vocabulary_covers_all_enum_values_and_meta_keys() -> None:
    vocab = set(_disclosure_vocabulary())
    for member in (*WorkerNoticeStatus, *OperatorIdKind):
        assert member.value in vocab
    for key in META_DISCLOSURES:
        assert key in vocab
    assert DPIA_NONE in vocab


@pytest.mark.parametrize("bad_term", ["compliant", "lawful", "pseudonymised", "consent"])
def test_claim_term_scanner_catches_legal_conclusions(bad_term: str) -> None:
    assert CLAIM_TERMS.search(bad_term) is not None


@pytest.mark.parametrize(
    "condition", ["stated negatives", "absent", "partial", "invalid value"]
)
def test_the_cold_read_row_claims_no_compliance(condition: str) -> None:
    detail = _disclosure_details()[condition]
    assert not _has_compliance_claim(detail), f"{condition}: {detail}"


def test_the_cold_read_row_still_says_recording_is_not_discharging() -> None:
    for condition, detail in _disclosure_details().items():
        flat = _normalise(detail).lower()
        assert "recording is not discharging" in flat, condition
        assert "retention basis" in flat, condition
        assert "gap" in flat, condition
        assert "legal determination" in flat, condition
