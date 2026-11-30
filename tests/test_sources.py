"""URL rules, quote checks and citation checks in src/sources.py."""

import pytest

from models import Finding, SourceRecord, SourceStatus
from sources import (
    PolicyResult,
    SourcePolicy,
    canonicalize_url,
    domain_of,
    passage_in_text,
    reference_lines,
    split_sentences,
    uncited_sentences,
    validate_citations,
    weak_support_ids,
)


def record(url: str, status: SourceStatus = SourceStatus.SUCCESS) -> SourceRecord:
    canonical = canonicalize_url(url)
    return SourceRecord(canonical_url=canonical, domain=domain_of(canonical), status=status, sub_question_id="SQ-1")


def finding(fid: str, claim: str, snippet: str = "", title: str = "Some Title", url: str = "") -> Finding:
    return Finding(
        finding_id=fid,
        sub_question_id="SQ-1",
        claim=claim,
        snippet=snippet or claim,
        source_url=url or f"https://example.org/{fid.lower()}",
        source_title=title,
    )


# ── canonicalize_url / domain_of ─────────────────────────────────────────


def test_lowercases_host_but_not_path():
    assert canonicalize_url("https://Example.ORG/Some/Path") == "https://example.org/Some/Path"


def test_removes_fragment():
    assert canonicalize_url("https://example.org/a#section-2") == "https://example.org/a"


@pytest.mark.parametrize("param", ["fbclid", "gclid", "ref", "mc_cid", "mc_eid", "igshid", "utm_source", "utm_campaign"])
def test_removes_tracking_parameter(param):
    assert canonicalize_url(f"https://example.org/a?{param}=xyz") == "https://example.org/a"


def test_keeps_real_parameters_and_their_order():
    url = "https://example.org/search?q=redis&fbclid=abc&page=2&gclid=def"
    assert canonicalize_url(url) == "https://example.org/search?q=redis&page=2"


def test_strips_trailing_slash():
    assert canonicalize_url("https://example.org/docs/") == "https://example.org/docs"
    assert canonicalize_url("https://example.org/") == "https://example.org"


def test_different_spellings_of_same_page_match():
    spellings = [
        "https://example.org/docs/persistence",
        "https://EXAMPLE.org/docs/persistence/",
        "https://example.org/docs/persistence#aof",
        "https://example.org/docs/persistence?utm_source=news&fbclid=1",
        "https://example.org:443/docs/persistence",
        "  https://example.org/docs/persistence/?ref=twitter#top  ",
    ]
    assert {canonicalize_url(u) for u in spellings} == {"https://example.org/docs/persistence"}


def test_real_parameter_values_still_distinguish_pages():
    assert canonicalize_url("https://example.org/a?id=1") != canonicalize_url("https://example.org/a?id=2")


def test_domain_of_returns_host():
    assert domain_of(canonicalize_url("https://Docs.Example.org/a/b?x=1")) == "docs.example.org"


def test_domain_of_drops_leading_www():
    # Source behaviour: www.example.org and example.org count as one domain for the per-domain cap.
    assert domain_of("https://www.example.org/a") == "example.org"


# ── SourcePolicy.evaluate ────────────────────────────────────────────────


def test_evaluate_returns_policy_result_fields():
    result = SourcePolicy(2).evaluate("https://Example.org/a/?utm_source=x#f", [])
    assert isinstance(result, PolicyResult)
    assert result.allowed is True
    assert result.canonical_url == "https://example.org/a"
    assert result.domain == "example.org"
    assert result.status is None  # no status when allowed


def test_duplicate_canonical_url_rejected():
    existing = [record("https://example.org/a")]
    result = SourcePolicy(5).evaluate("https://EXAMPLE.org/a/#again", existing)
    assert result.allowed is False
    assert result.status is SourceStatus.DUPLICATE_SKIPPED
    assert result.canonical_url == "https://example.org/a"
    assert result.domain == "example.org"


def test_domain_cap_two_then_reject_third():
    policy = SourcePolicy(2)
    existing: list[SourceRecord] = []
    for path in ["a", "b"]:
        result = policy.evaluate(f"https://example.org/{path}", existing)
        assert result.allowed is True
        existing.append(record(f"https://example.org/{path}"))
    third = policy.evaluate("https://example.org/c", existing)
    assert third.allowed is False
    assert third.status is SourceStatus.DOMAIN_CAP_SKIPPED
    assert third.canonical_url == "https://example.org/c"
    assert third.domain == "example.org"


def test_domains_are_independent():
    existing = [record("https://example.org/a"), record("https://example.org/b")]
    result = SourcePolicy(2).evaluate("https://other.net/a", existing)
    assert result.allowed is True
    assert result.domain == "other.net"


def test_skipped_records_do_not_count_toward_caps():
    # Source behaviour: records that were never fetched (skipped or blocked) are ignored.
    existing = [
        record("https://example.org/a", SourceStatus.DOMAIN_CAP_SKIPPED),
        record("https://example.org/b", SourceStatus.BLOCKED),
    ]
    assert SourcePolicy(1).evaluate("https://example.org/a", existing).allowed is True


# ── passage_in_text ──────────────────────────────────────────────────────


PAGE = 'Redis offers two persistence options.\nThe AOF log records "every write operation"   received by the server.'


def test_passage_found():
    assert passage_in_text("two persistence options", PAGE) is True


@pytest.mark.parametrize(
    "passage",
    [
        "the aof log records",  # case
        "persistence   options. The AOF",  # spaces and the line break
        "options.\n\nThe AOF log",  # extra line breaks
        "records “every write operation” received",  # curly double quotes
        "RECORDS 'every write operation' RECEIVED".replace("'", '"'),  # case and straight quotes
    ],
)
def test_passage_found_despite_formatting(passage):
    assert passage_in_text(passage, PAGE) is True


def test_curly_single_quotes_match_straight():
    assert passage_in_text("Redis’s log", "Redis's log is durable") is True


def test_missing_passage():
    assert passage_in_text("Redis is written in Rust", PAGE) is False


@pytest.mark.parametrize("passage", ["", "   ", "\n"])
def test_empty_passage(passage):
    assert passage_in_text(passage, PAGE) is False


# ── validate_citations ───────────────────────────────────────────────────


VALID = ["F-001", "F-002", "F-003"]


def test_keeps_valid_citation():
    text, cited, stripped = validate_citations("Redis persists data [F-001].", VALID)
    assert text == "Redis persists data [F-001]."
    assert cited == ["F-001"]
    assert stripped == []


def test_group_form():
    text, cited, stripped = validate_citations("Both agree [F-001, F-002].", VALID)
    assert text == "Both agree [F-001, F-002]."
    assert cited == ["F-001", "F-002"]
    assert stripped == []


def test_unknown_id_removed_and_listed():
    text, cited, stripped = validate_citations("Made up claim [F-099].", VALID)
    assert "F-099" not in text
    assert text == "Made up claim."
    assert cited == []
    assert stripped == ["F-099"]


def test_group_with_one_invalid_keeps_valid():
    text, cited, stripped = validate_citations("Mixed [F-002, F-099].", VALID)
    assert text == "Mixed [F-002]."
    assert cited == ["F-002"]
    assert stripped == ["F-099"]


def test_cited_ids_in_order_without_duplicates():
    text = "First [F-003]. Second [F-001, F-003]. Third [F-002]. Again [F-001]."
    _, cited, _ = validate_citations(text, VALID)
    assert cited == ["F-003", "F-001", "F-002"]


def test_no_citations():
    text, cited, stripped = validate_citations("Plain text with no citations.", VALID)
    assert text == "Plain text with no citations."
    assert cited == []
    assert stripped == []


# ── split_sentences / uncited_sentences ──────────────────────────────────


def test_split_sentences_ordinary_prose():
    text = "Redis is fast. It keeps data in memory! Does it persist? Yes, with AOF."
    assert split_sentences(text) == ["Redis is fast.", "It keeps data in memory!", "Does it persist?", "Yes, with AOF."]


def test_split_sentences_splits_on_new_lines_and_skips_headings():
    assert split_sentences("## Heading\nFirst line.\n\nSecond line.") == ["First line.", "Second line."]


def test_uncited_sentences():
    text = (
        "Short one. "
        "This sentence has well over eight words but cites nothing at all. "
        "This sentence also has more than eight words and is cited [F-001]. "
        "Seven words only here in this one."
    )
    assert uncited_sentences(text) == ["This sentence has well over eight words but cites nothing at all."]


def test_uncited_sentence_of_exactly_8_words_counts():
    assert uncited_sentences("One two three four five six seven eight.") == ["One two three four five six seven eight."]


# ── weak_support_ids ─────────────────────────────────────────────────────


FINDINGS = {
    "F-001": finding("F-001", "Redis append-only file logs every write operation for durability."),
    "F-002": finding("F-002", "PostgreSQL uses write-ahead logging.", snippet="WAL guarantees crash recovery in PostgreSQL."),
}


def test_well_supported_sentence_not_flagged():
    text = "The Redis append-only file logs every write operation [F-001]."
    assert weak_support_ids(text, FINDINGS) == []


def test_unrelated_sentence_flagged():
    text = "Bananas ripen faster beside apples in warm kitchens [F-001]."
    assert weak_support_ids(text, FINDINGS) == ["F-001"]


def test_snippet_counts_as_support():
    text = "WAL guarantees crash recovery [F-002]."
    assert weak_support_ids(text, FINDINGS) == []


def test_missing_finding_id_does_not_crash():
    text = "Redis logs every write operation [F-404]. Bananas ripen near apples [F-001]."
    assert weak_support_ids(text, FINDINGS) == ["F-001"]


def test_accepts_list_of_findings_too():
    text = "Bananas ripen faster beside apples in warm kitchens [F-001]."
    assert weak_support_ids(text, list(FINDINGS.values())) == ["F-001"]


# ── reference_lines ──────────────────────────────────────────────────────


def test_reference_lines_only_for_cited():
    findings = {
        "F-001": finding("F-001", "c1", title="Redis Persistence", url="https://redis.io/docs/persistence"),
        "F-002": finding("F-002", "c2", title="Uncited Page", url="https://example.org/uncited"),
        "F-003": finding("F-003", "c3", title="Postgres WAL", url="https://postgresql.org/docs/wal"),
    }
    lines = reference_lines(findings, ["F-003", "F-001"])
    assert len(lines) == 2
    assert "[F-003]" in lines[0] and "Postgres WAL" in lines[0] and "https://postgresql.org/docs/wal" in lines[0]
    assert "[F-001]" in lines[1] and "Redis Persistence" in lines[1] and "https://redis.io/docs/persistence" in lines[1]
    assert not any("Uncited Page" in line for line in lines)


def test_reference_lines_skip_unknown_and_duplicate_ids():
    findings = {"F-001": finding("F-001", "c1", title="Only")}
    assert len(reference_lines(findings, ["F-001", "F-001", "F-777"])) == 1
