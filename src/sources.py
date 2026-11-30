# URL rules, quote checks and citation checks. Pure functions, no network.

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Union
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from models import Finding, SourceRecord, SourceStatus

Findings = Union[Mapping[str, Finding], Iterable[Finding]]


def _by_id(findings: Findings) -> dict[str, Finding]:
    """Accept a {finding_id: Finding} dict or any iterable of findings."""
    if isinstance(findings, Mapping):
        return dict(findings)
    return {f.finding_id: f for f in findings}

# ── URLs ─────────────────────────────────────────────────────────────────

TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "twclid",
    "igshid", "mc_cid", "mc_eid", "_ga", "_gl", "_hsenc", "_hsmi", "mkt_tok",
    "ref", "ref_src", "ref_url", "spm", "si", "oly_anon_id", "oly_enc_id", "vero_id",
}
TRACKING_PREFIXES = ("utm_", "pk_", "hsa_")
DEFAULT_PORTS = {"http": 80, "https": 443}


def _is_tracking(name: str) -> bool:
    n = name.lower()
    return n in TRACKING_PARAMS or n.startswith(TRACKING_PREFIXES)


def canonicalize_url(url: str) -> str:
    """Same page, same string: lowercase scheme and host, no fragment, no tracking params, no trailing slash."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    netloc = f"[{host}]" if ":" in host else host  # IPv6 literals keep their brackets
    if parts.port and DEFAULT_PORTS.get(scheme) != parts.port:
        netloc = f"{host}:{parts.port}"  # any user:password in the URL is dropped
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)]
    )
    path = parts.path or ""
    while path.endswith("/"):
        path = path[:-1]
    return urlunsplit((scheme, netloc, path, query, ""))


def domain_of(url: str) -> str:
    host = (urlsplit(url.strip()).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


@dataclass(frozen=True)
class PolicyResult:
    allowed: bool
    canonical_url: str
    domain: str
    status: Optional[SourceStatus]  # None when allowed


# Records with these statuses were never fetched, so they do not count toward caps.
_NOT_FETCHED = {SourceStatus.DOMAIN_CAP_SKIPPED, SourceStatus.DUPLICATE_SKIPPED, SourceStatus.BLOCKED}


class SourcePolicy:
    def __init__(self, max_results_per_domain: int):
        self.max_results_per_domain = max_results_per_domain

    def evaluate(self, url: str, existing: Iterable[SourceRecord]) -> PolicyResult:
        canonical = canonicalize_url(url)
        domain = domain_of(canonical)
        fetched = [r for r in existing if r.status not in _NOT_FETCHED]
        if any(r.canonical_url == canonical for r in fetched):
            return PolicyResult(False, canonical, domain, SourceStatus.DUPLICATE_SKIPPED)
        if sum(1 for r in fetched if r.domain == domain) >= self.max_results_per_domain:
            return PolicyResult(False, canonical, domain, SourceStatus.DOMAIN_CAP_SKIPPED)
        return PolicyResult(True, canonical, domain, None)


# ── Quotes ───────────────────────────────────────────────────────────────

_QUOTE_MAP = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "`": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "«": '"', "»": '"',
    "–": "-", "—": "-", "−": "-",
    " ": " ", " ": " ", "​": "",
    "…": "...",
})


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(_QUOTE_MAP)).strip().lower()


def passage_in_text(passage: str, page_text: str) -> bool:
    """True only if the quoted passage really appears in the page. Stops invented quotes."""
    p = _normalise(passage)
    return bool(p) and p in _normalise(page_text)


# ── Citations ────────────────────────────────────────────────────────────

ID_RE = re.compile(r"F-\d+")
CITE_RE = re.compile(r"\s?\[\s*F-\d+(?:\s*,\s*F-\d+)*\s*\]")


def validate_citations(text: str, valid_ids: Iterable[str]) -> tuple[str, list[str], list[str]]:
    """Keep citations to known findings, strip the rest. Returns (text, kept ids, stripped ids)."""
    valid = set(valid_ids)
    kept: list[str] = []
    stripped: list[str] = []

    def fix(match: re.Match) -> str:
        lead = " " if match.group(0).startswith(" ") else ""
        ids = ID_RE.findall(match.group(0))
        good = [i for i in dict.fromkeys(ids) if i in valid]
        for i in ids:
            target = kept if i in valid else stripped
            if i not in target:
                target.append(i)
        return f"{lead}[{', '.join(good)}]" if good else ""

    return CITE_RE.sub(fix, text), kept, stripped


_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[\"'(\[]?[A-Z0-9])|\n+")


def split_sentences(text: str) -> list[str]:
    out = []
    for chunk in _SENT_RE.split(text):
        s = chunk.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'\-]*")


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(CITE_RE.sub(" ", text).lower())


def uncited_sentences(text: str, min_words: int = 8) -> list[str]:
    """Sentences long enough to be a claim but carrying no citation."""
    return [s for s in split_sentences(text) if not ID_RE.search(s) and len(_words(s)) >= min_words]


STOPWORDS = set("""
a about above after again against all also am an and any are as at be because been before being below
between both but by can could did do does doing down during each few for from further had has have having
he her here hers him his how i if in into is it its itself just may might more most must my no nor not of
off on once only or other our ours out over own same she should so some such than that the their theirs
them then there these they this those through to too under until up very was we were what when where which
while who whom why will with would you your yours however therefore thus according per via since among
""".split())


def _content_words(text: str) -> set[str]:
    return {w for w in _words(text) if len(w) > 2 and w not in STOPWORDS}


def weak_support_ids(text: str, findings: Findings, threshold: float = 0.2) -> list[str]:
    """Cited ids whose sentence shares under `threshold` of its content words with the finding."""
    by_id = _by_id(findings)
    weak: list[str] = []
    for sentence in split_sentences(text):
        ids = ID_RE.findall(sentence)
        words = _content_words(sentence)
        if not ids or not words:
            continue
        for fid in ids:
            f = by_id.get(fid)
            if f is None or fid in weak:
                continue
            overlap = len(words & _content_words(f"{f.claim} {f.snippet}")) / len(words)
            if overlap < threshold:
                weak.append(fid)
    return weak


def reference_lines(findings: Findings, cited: Iterable[str]) -> list[str]:
    """One reference line per cited finding, in citation order."""
    by_id = _by_id(findings)
    lines = []
    for fid in dict.fromkeys(cited):
        f = by_id.get(fid)
        if f is None:
            continue
        title = f.source_title or domain_of(f.source_url)
        origin = " (graphrag)" if f.origin == "graphrag" else ""
        lines.append(f"[{fid}] {title}{origin}. {f.source_url} (retrieved {f.retrieved_at:%Y-%m-%d})")
    return lines
