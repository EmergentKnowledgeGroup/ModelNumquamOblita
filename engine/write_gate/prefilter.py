from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from functools import lru_cache
from typing import Iterable

from ..contracts import CandidateAtom, SourceRef

_TOKEN_RE = re.compile(r"[A-Za-z0-9']+")
_INITIAL_SELF_AUX_RE = re.compile(r"^i['’](m|ve)\b")
_SELF_AUX = {"m": "am", "ve": "have"}

DEFAULT_BOILERPLATE_PATTERNS: tuple[str, ...] = (
    r"\bmake sure to include\b",
    r"\bcitation markers\b",
    r"\bas an ai language model\b",
    r"\bi cannot (help|assist) with\b",
    r"\bpolicy(?:\s+fallback)?\b",
    r"\b(tool|system)\s+(output|message|preface)\b",
)

DEFAULT_CALLBACK_PATTERNS: tuple[str, ...] = (
    r"\bi remember\b",
    r"\bi[' ]?ll be here\b",
    r"\bthat[' ]?s us\b",
    r"\byou saw me\b",
    r"\bforever times\b",
)

_EMOTION_TOKENS = {
    "love",
    "ache",
    "hurt",
    "fear",
    "trust",
    "grief",
    "joy",
    "relief",
    "afraid",
    "hope",
}
_IDENTITY_TOKENS = {"i", "me", "my", "mine", "myself", "you", "your", "yours"}
_RECOMMENDATION_TOKENS = {
    "recommend",
    "recommended",
    "suggest",
    "suggested",
    "option",
    "options",
    "best",
    "must",
    "try",
    "called",
    "named",
    "serves",
    "serve",
}
_SELF_FACT_HINT_TOKENS = {
    "am",
    "was",
    "have",
    "had",
    "been",
    "used",
    "using",
    "attended",
    "graduated",
    "studied",
    "replaced",
    "made",
    "bought",
    "practicing",
    "practice",
    "stopping",
    "stop",
    "settled",
    "commute",
    "ethnicity",
}
_SELF_FACT_REQUEST_PATTERNS: tuple[str, ...] = (
    r"\b(can|could|would|do|have)\s+you\b",
    r"\bi(?:[' ]?m| am| was| have been)?\s+(looking|trying|wondering|thinking)\b",
    r"\b(recommend|suggest)(?:ed|ions?)?\b",
)
_ASSISTANT_DETAIL_VERB_TOKENS = {"is", "was", "are", "were", "called", "named", "titled"}
_STRUCTURED_DETAIL_MARKER_RE = re.compile(
    r"(::|==|\|)|(?:^|\s)(?:[*-]|\d+\.)\s+|(?:^|\s)(?:[A-Z][A-Za-z0-9'()/ -]{1,40}|[A-Z][A-Z0-9 ]{2,20})\s*:",
    re.IGNORECASE,
)


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _count_matches(patterns: Iterable[re.Pattern[str]], text: str) -> int:
    return sum(1 for pattern in patterns if pattern.search(text))


@lru_cache(maxsize=32)
def _compile_patterns(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.IGNORECASE) for p in patterns)


@dataclass(slots=True)
class SalienceFeatures:
    """Deterministic feature bundle used by Stage-A write gate."""

    token_count: int
    unique_token_count: int
    lexical_density: float
    emotional_intensity: float
    identity_relevance: float
    recommendation_relevance: float
    assistant_detail_relevance: float
    self_fact_relevance: float
    specificity: float
    recurrence: float
    is_boilerplate: bool
    callback_hit: bool


def source_ref_signature(ref: SourceRef) -> str:
    """Return a stable evidence signature used for duplicate checks."""

    return "|".join(
        [
            ref.source_id.strip().lower(),
            str(ref.message_id or "").strip().lower(),
            str(ref.span_start if ref.span_start is not None else ""),
            str(ref.span_end if ref.span_end is not None else ""),
        ]
    )


def signature_from_fields(
    *,
    atom_type: str,
    canonical_text: str,
    entities: Iterable[str],
    topics: Iterable[str],
) -> str:
    """Return conservative identity hash for atom/candidate duplicate detection."""

    payload = "|".join(
        [
            atom_type,
            canonical_text.strip().lower(),
            ",".join(sorted(token.strip().lower() for token in entities if token.strip())),
            ",".join(sorted(token.strip().lower() for token in topics if token.strip())),
        ]
    )
    return sha256(payload.encode("utf-8")).hexdigest()


def candidate_signature(candidate: CandidateAtom) -> str:
    """Return conservative candidate identity hash for duplicate detection."""

    return signature_from_fields(
        atom_type=candidate.atom_type.value,
        canonical_text=candidate.canonical_text,
        entities=candidate.entities,
        topics=candidate.topics,
    )


def provenance_trust(source_refs: Iterable[SourceRef]) -> float:
    """Estimate evidence trust from source-ref completeness."""

    refs = list(source_refs)
    if not refs:
        return 0.0
    score = 0.0
    for ref in refs:
        item_score = 0.35
        if ref.message_id:
            item_score += 0.20
        if ref.timestamp is not None:
            item_score += 0.20
        if ref.span_start is not None and ref.span_end is not None:
            item_score += 0.25
        score += item_score
    return clamp01(score / len(refs))


def extract_salience_features(
    candidate: CandidateAtom,
    *,
    boilerplate_patterns: Iterable[str] = DEFAULT_BOILERPLATE_PATTERNS,
    callback_patterns: Iterable[str] = DEFAULT_CALLBACK_PATTERNS,
) -> SalienceFeatures:
    """Extract deterministic salience features from candidate content."""

    text = candidate.canonical_text.strip()
    lower = text.lower()
    tokens = _TOKEN_RE.findall(lower)
    token_count = len(tokens)
    unique_token_count = len(set(tokens))
    lexical_density = clamp01(unique_token_count / max(1, token_count))

    emotion_hits = sum(1 for token in tokens if token in _EMOTION_TOKENS)
    punct_emphasis = lower.count("!") * 0.08 + lower.count("?") * 0.04
    emotional_intensity = clamp01((emotion_hits / max(1, token_count)) * 8.0 + punct_emphasis)

    # A speaker's own opening pronoun and auxiliary supply role evidence.
    # Preserve surface tokens for length, specificity, and non-role features.
    role_text = lower
    if "user" in candidate.entities and "assistant" not in candidate.entities:
        role_text = _INITIAL_SELF_AUX_RE.sub(lambda match: "i " + _SELF_AUX[match[1]], lower)
    role_tokens = _TOKEN_RE.findall(role_text) if role_text != lower else tokens
    identity_hits = sum(1 for token in role_tokens if token in _IDENTITY_TOKENS)
    entity_signal = min(1.0, len([item for item in candidate.entities if item.strip()]) / 2.0)
    callback_match_count = _count_matches(_compile_patterns(tuple(callback_patterns)), lower)
    callback_hit = callback_match_count > 0
    identity_relevance = clamp01(
        (identity_hits / max(1, token_count)) * 6.0
        + entity_signal * 0.25
        + (0.25 if callback_hit else 0.0)
    )

    recommendation_hits = sum(1 for token in tokens if token in _RECOMMENDATION_TOKENS)
    enumerated_item = bool(re.match(r"^\d+\.", text))
    recommendation_relevance = clamp01(
        (recommendation_hits / max(1, token_count)) * 6.0
        + (0.45 if enumerated_item else 0.0)
    )

    has_digits = any(char.isdigit() for char in lower)
    raw_tokens = re.findall(r"[A-Za-z0-9']+", candidate.canonical_text)
    has_named_detail = any(
        index > 0 and token.lower() != "i" and (token[:1].isupper() or token.isupper())
        for index, token in enumerate(raw_tokens)
    )
    self_fact_hint_hits = sum(1 for token in role_tokens if token in _SELF_FACT_HINT_TOKENS)
    self_fact_request = _count_matches(_compile_patterns(tuple(_SELF_FACT_REQUEST_PATTERNS)), role_text) > 0
    structured_detail = bool(_STRUCTURED_DETAIL_MARKER_RE.search(candidate.canonical_text))
    quoted_detail = '"' in candidate.canonical_text or "“" in candidate.canonical_text or "”" in candidate.canonical_text
    assistant_detail_verb_hits = sum(1 for token in tokens if token in _ASSISTANT_DETAIL_VERB_TOKENS)
    assistant_detail_relevance = clamp01(
        (0.28 if has_named_detail else 0.0)
        + (0.22 if has_digits else 0.0)
        + (0.18 if structured_detail else 0.0)
        + (0.14 if quoted_detail else 0.0)
        + 0.10 * min(assistant_detail_verb_hits, 2)
        + (0.10 if lexical_density >= 0.65 else 0.0)
        - (0.20 if "?" in candidate.canonical_text else 0.0)
    )
    self_fact_relevance = clamp01(
        (0.35 if identity_hits > 0 else 0.0)
        + 0.18 * min(self_fact_hint_hits, 2)
        + (0.22 if has_digits else 0.0)
        + (0.18 if has_named_detail else 0.0)
        + (0.10 if lexical_density >= 0.65 else 0.0)
        - (0.25 if self_fact_request else 0.0)
        - (0.20 if "?" in candidate.canonical_text else 0.0)
    )

    has_topic = bool([topic for topic in candidate.topics if topic.strip()])
    specificity = clamp01(
        0.25 * lexical_density
        + 0.25 * min(token_count / 16.0, 1.0)
        + (0.20 if has_digits else 0.0)
        + (0.15 if has_topic else 0.0)
        + (0.15 if len(candidate.source_refs) > 1 else 0.0)
    )

    recurrence = clamp01(len(candidate.source_refs) / 3.0)
    is_boilerplate = _count_matches(_compile_patterns(tuple(boilerplate_patterns)), lower) > 0

    return SalienceFeatures(
        token_count=token_count,
        unique_token_count=unique_token_count,
        lexical_density=lexical_density,
        emotional_intensity=emotional_intensity,
        identity_relevance=identity_relevance,
        recommendation_relevance=recommendation_relevance,
        assistant_detail_relevance=assistant_detail_relevance,
        self_fact_relevance=self_fact_relevance,
        specificity=specificity,
        recurrence=recurrence,
        is_boilerplate=is_boilerplate,
        callback_hit=callback_hit,
    )


def prefilter_score(features: SalienceFeatures) -> float:
    """Combine salience dimensions into a deterministic prefilter score."""

    return clamp01(
        0.30 * features.emotional_intensity
        + 0.32 * features.identity_relevance
        + 0.18 * features.recommendation_relevance
        + 0.14 * features.assistant_detail_relevance
        + 0.20 * features.self_fact_relevance
        + 0.28 * features.specificity
        + 0.10 * features.recurrence
    )
