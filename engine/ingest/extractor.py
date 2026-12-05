from __future__ import annotations

import re
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Callable, Iterable

from ..contracts import AtomType, CandidateAtom, NormalizedTurn, SourceRef

_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_SPACE_RE = re.compile(r"\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_CLAUSE_SPLIT_RE = re.compile(r"\s*[;,]\s*")
_NUMBERED_ITEM_RE = re.compile(r"(?:^|\s)(\d+\.\s.*?)(?=(?:\s+\d+\.\s)|$)")

_EMOTION_TOKENS = {
    "love",
    "fear",
    "grief",
    "hurt",
    "trust",
    "ache",
    "joy",
    "hope",
    "afraid",
    "safe",
    "seen",
}

_PREFERENCE_TOKENS = {
    "prefer",
    "favorite",
    "always",
    "never",
    "usually",
    "often",
    "want",
    "need",
}

_RELATIONAL_TOKENS = {
    "we",
    "us",
    "together",
    "bond",
    "relationship",
    "you",
    "lyra",
}

_PROCEDURAL_TOKENS = {
    "step",
    "first",
    "then",
    "next",
    "plan",
    "workflow",
    "pipeline",
    "checklist",
}

_FOCUSED_DISCOURSE_PREFIXES = (
    "by the way",
    "actually",
    "also",
    "honestly",
    "anyway",
    "well",
    "so",
    "and",
    "but",
)
_ASSISTANT_DETAIL_VERB_TOKENS = {"is", "was", "are", "were", "called", "named", "titled"}
_ASSISTANT_STRUCTURED_MARKER_RE = re.compile(
    r"(::|==|\|)|(?:^|\s)(?:[*-]|\d+\.)\s+|(?:^|\s)(?:[A-Z][A-Za-z0-9'()/ -]{1,40}|[A-Z][A-Z0-9 ]{2,20})\s*:",
    re.IGNORECASE,
)

_FIRST_PERSON_MARKERS = {
    "i",
    "i'm",
    "ive",
    "i've",
    "me",
    "my",
    "mine",
    "we",
    "our",
    "ours",
}

_ASSISTANT_FOCUS_TOKENS = {
    "recommend",
    "recommended",
    "suggest",
    "suggested",
    "option",
    "options",
    "called",
    "named",
    "serves",
    "serve",
    "located",
    "founded",
    "best",
    "must",
    "try",
}

_USER_FACT_HINT_TOKENS = {
    "am",
    "was",
    "have",
    "had",
    "been",
    "used",
    "using",
    "attend",
    "attended",
    "graduated",
    "study",
    "studied",
    "replace",
    "replaced",
    "make",
    "made",
    "bought",
    "practice",
    "practicing",
    "stop",
    "stopping",
    "dedicate",
    "dedicating",
    "settled",
    "commute",
    "ethnicity",
}

_USER_REQUEST_PHRASES = (
    "can you",
    "could you",
    "would you",
    "do you",
    "have you",
    "i'm looking",
    "i am looking",
    "i'm trying",
    "i am trying",
    "i'm wondering",
    "i am wondering",
    "i was thinking",
    "i'm thinking",
    "i am thinking",
    "i'm interested",
    "i am interested",
    "recommend",
    "suggest",
)

_MEMORY_CUE_TOKENS = {
    "remember",
    "remind",
    "note",
    "important",
    "keep",
}

_TOPIC_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("memory", "memory"),
    ("remember", "memory"),
    ("continuity", "continuity"),
    ("identity", "identity"),
    ("anchor", "anchors"),
    ("train", "training"),
    ("fine-tune", "training"),
    ("dataset", "dataset"),
    ("pipeline", "pipeline"),
    ("eval", "evaluation"),
    ("test", "testing"),
    ("project", "project"),
    ("prompt", "prompting"),
)


@dataclass(slots=True)
class ExtractionStats:
    turns_seen: int = 0
    turns_skipped: int = 0
    candidates_emitted: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)


class DeterministicCandidateExtractor:
    """Deterministic candidate extractor for import pipeline v1."""

    def __init__(
        self, *, min_tokens: int = 6, min_confidence: float = 0.52, focused_min_tokens: int = 4,
        explicit_user_fact: Callable[[CandidateAtom], bool] | None = None,
    ) -> None:
        self.min_tokens = max(1, int(min_tokens))
        self.min_confidence = float(min_confidence)
        self.focused_min_tokens = max(1, int(focused_min_tokens))
        self.explicit_user_fact = explicit_user_fact
        self.stats = ExtractionStats()

    def extract_turn(self, turn: NormalizedTurn) -> list[CandidateAtom]:
        self.stats.turns_seen += 1
        if turn.role not in {"user", "assistant"}:
            self._skip("unsupported_role")
            return []

        raw_text = _normalize_text(turn.text, max_chars=None)
        if not raw_text:
            self._skip("empty_text")
            return []
        source_text = turn.source_text
        source_normalized, source_offsets = _normalize_with_offsets(source_text)
        if source_normalized != raw_text:
            # The stored raw quotation is the evidence authority. If the extraction
            # text does not align, emit nothing rather than claiming guessed spans.
            self._skip("unalignable_source_text")
            return []
        if raw_text.startswith("{") or raw_text.startswith("["):
            self._skip("structured_payload")
            return []

        full_tokens = _tokenize(raw_text)
        if len(full_tokens) < self.min_tokens:
            self._skip("too_short")
            return []

        confidence = self._confidence(full_tokens)
        below_floor = confidence < self.min_confidence
        if below_floor and (turn.role != "user" or self.explicit_user_fact is None):
            self._skip("low_confidence")
            return []

        text = _normalize_text(raw_text)
        base_tokens = _tokenize(text)
        full_turn = self._build_candidate(
            turn, text, tokens=base_tokens, confidence=confidence,
            source_span=(source_offsets[0][0], source_offsets[len(text) - 1][1]),
        )
        if below_floor:
            # A concise report can already qualify under the importer's explicit
            # fact policy. Forward only the quoted full turn at its original score.
            if not self.explicit_user_fact(full_turn):
                self._skip("low_confidence")
                return []
            self.stats.candidates_emitted += 1
            return [full_turn]

        candidates = [full_turn]
        for fragment in self._focused_fragments(turn, raw_text, full_tokens=full_tokens):
            start = raw_text.find(fragment)
            # A repeated normalized fragment has no uniquely attributable occurrence.
            # Keep the full-turn evidence rather than guessing or inflating recurrence.
            if start < 0 or raw_text.find(fragment, start + 1) >= 0:
                continue
            fragment_tokens = _tokenize(fragment)
            fragment_confidence = max(confidence, self._confidence(fragment_tokens))
            candidates.append(
                self._build_candidate(
                    turn,
                    fragment,
                    tokens=fragment_tokens,
                    confidence=fragment_confidence,
                    source_span=(source_offsets[start][0], source_offsets[start + len(fragment) - 1][1]),
                )
            )
        self.stats.candidates_emitted += len(candidates)
        return candidates

    def extract_many(self, turns: Iterable[NormalizedTurn]) -> list[CandidateAtom]:
        emitted: list[CandidateAtom] = []
        for turn in turns:
            emitted.extend(self.extract_turn(turn))
        return emitted

    def _skip(self, reason: str) -> None:
        self.stats.turns_skipped += 1
        self.stats.skip_reasons[reason] = self.stats.skip_reasons.get(reason, 0) + 1

    def _atom_type(self, tokens: list[str]) -> AtomType:
        tok = set(tokens)
        if tok & _EMOTION_TOKENS:
            return AtomType.AFFECTIVE
        if tok & _PREFERENCE_TOKENS:
            return AtomType.ATOMIC_FACT
        if tok & _RELATIONAL_TOKENS:
            return AtomType.RELATIONAL
        if tok & _PROCEDURAL_TOKENS:
            return AtomType.PROCEDURAL_STYLE
        return AtomType.EPISODE

    def _confidence(self, tokens: list[str]) -> float:
        tok = set(tokens)
        signals = 0
        if tok & _EMOTION_TOKENS:
            signals += 1
        if tok & _MEMORY_CUE_TOKENS:
            signals += 1
        if tok & _PREFERENCE_TOKENS:
            signals += 1
        if tok & _RELATIONAL_TOKENS:
            signals += 1
        if tok & _PROCEDURAL_TOKENS:
            signals += 1
        if len(tokens) >= 18:
            signals += 1
        return min(0.95, 0.44 + 0.1 * signals)

    def _salience(self, tokens: list[str], confidence: float) -> float:
        tok = set(tokens)
        bonus = 0.0
        if tok & _EMOTION_TOKENS:
            bonus += 0.12
        if tok & _RELATIONAL_TOKENS:
            bonus += 0.10
        if tok & _PREFERENCE_TOKENS:
            bonus += 0.08
        if len(tokens) > 24:
            bonus += 0.05
        return min(0.95, max(0.3, confidence * 0.78 + bonus))

    def _entities(self, turn: NormalizedTurn, tokens: list[str]) -> list[str]:
        entities = {turn.role}
        tok = set(tokens)
        if "lyra" in tok:
            entities.add("lyra")
        if "we" in tok or "us" in tok:
            entities.add("dyad")
        if "you" in tok:
            entities.add("user")
        return sorted(entities)

    def _topics(self, tokens: list[str]) -> list[str]:
        lower = set(tokens)
        topics: list[str] = []
        for keyword, topic in _TOPIC_KEYWORDS:
            if keyword in lower and topic not in topics:
                topics.append(topic)
            if len(topics) >= 4:
                break
        if not topics:
            topics.append("general")
        return topics

    def _build_candidate(
        self,
        turn: NormalizedTurn,
        text: str,
        *,
        tokens: list[str],
        confidence: float,
        source_span: tuple[int, int],
    ) -> CandidateAtom:
        # Keep the canonical newline convention and the original source coordinates.
        source_text = turn.source_text[source_span[0]:source_span[1]]
        return CandidateAtom(
            candidate_id=_candidate_id(turn, text),
            atom_type=self._atom_type(tokens),
            canonical_text=source_text.replace("\r\n", "\n").replace("\r", "\n"),
            source_refs=[
                SourceRef(
                    source_id=turn.source_id,
                    message_id=turn.message_id,
                    timestamp=turn.timestamp,
                    span_start=source_span[0],
                    span_end=source_span[1],
                )
            ],
            entities=self._entities(turn, tokens),
            topics=self._topics(tokens),
            confidence=confidence,
            salience=self._salience(tokens, confidence),
        )

    def _focused_fragments(self, turn: NormalizedTurn, text: str, *, full_tokens: list[str]) -> list[str]:
        if len(full_tokens) < max(self.min_tokens * 2, 12):
            return []

        if turn.role == "assistant":
            return self._focused_assistant_fragments(text, full_tokens=full_tokens)
        if turn.role != "user":
            return []

        scored_fragments: list[tuple[float, int, int, str]] = []
        seen = {text.lower()}
        order = 0
        for sentence in _sentence_like_fragments(text):
            for fragment in _subfragments(sentence):
                cleaned = _clean_fragment(fragment)
                if not cleaned or "?" in cleaned:
                    continue
                lowered = cleaned.lower()
                if lowered in seen:
                    continue
                fragment_tokens = _tokenize(cleaned)
                if len(fragment_tokens) < self.focused_min_tokens or len(fragment_tokens) >= len(full_tokens):
                    continue
                if not _contains_first_person(fragment_tokens):
                    continue
                seen.add(lowered)
                scored_fragments.append(
                    (
                        _user_fragment_score(cleaned, fragment_tokens),
                        len(fragment_tokens),
                        order,
                        cleaned,
                    )
                )
                order += 1
        scored_fragments.sort(key=lambda item: (-item[0], -min(item[1], 18), item[2]))
        return [item[3] for item in scored_fragments[:2]]

    def _focused_assistant_fragments(self, text: str, *, full_tokens: list[str]) -> list[str]:
        numbered_fragments: list[str] = []
        scored_fragments: list[tuple[float, int, int, str]] = []
        seen = {text.lower()}
        order = 0

        for item in _numbered_items(text):
            cleaned = _clean_fragment(item)
            if not cleaned:
                continue
            lowered = cleaned.lower()
            if lowered in seen:
                continue
            tokens = _tokenize(cleaned)
            if len(tokens) < self.focused_min_tokens:
                continue
            seen.add(lowered)
            numbered_fragments.append(cleaned)
            scored_fragments.append((_assistant_fragment_score(cleaned, tokens) + 0.25, len(tokens), order, cleaned))
            order += 1

        for sentence in _sentence_like_fragments(text):
            for fragment in _subfragments(sentence):
                cleaned = _clean_fragment(fragment)
                if not cleaned or "?" in cleaned:
                    continue
                lowered = cleaned.lower()
                if lowered in seen:
                    continue
                tokens = _tokenize(cleaned)
                if len(tokens) < self.focused_min_tokens or len(tokens) >= len(full_tokens):
                    continue
                score = _assistant_fragment_score(cleaned, tokens)
                if score < 0.45:
                    continue
                seen.add(lowered)
                scored_fragments.append((score, len(tokens), order, cleaned))
                order += 1
        scored_fragments.sort(key=lambda item: (-item[0], -min(item[1], 24), item[2]))
        preferred = numbered_fragments[:3]
        for _, _, _, cleaned in scored_fragments:
            if cleaned in preferred:
                continue
            preferred.append(cleaned)
            if len(preferred) >= 3:
                break
        return preferred[:3]


def _normalize_with_offsets(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Collapse whitespace while retaining the raw bounds of every character."""
    chars: list[str] = []
    offsets: list[tuple[int, int]] = []
    for match in re.finditer(r"\s+|\S", str(text or "")):
        value = match.group()
        if not chars and value.isspace():
            continue
        chars.append(" " if value.isspace() else value)
        offsets.append(match.span())
    if chars and chars[-1] == " ":
        chars.pop()
        offsets.pop()
    return "".join(chars), offsets


def _normalize_text(text: str, *, max_chars: int | None = 1600) -> str:
    normalized = _SPACE_RE.sub(" ", str(text or "")).strip()
    if max_chars is not None and len(normalized) > max_chars:
        return normalized[:max_chars].rstrip()
    return normalized


def _tokenize(text: str) -> list[str]:
    return [token.lower() for token in _WORD_RE.findall(text)]


def _sentence_like_fragments(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(text) if part.strip()]


def _subfragments(sentence: str) -> list[str]:
    parts = [sentence]
    if "," in sentence or ";" in sentence:
        parts.extend(part.strip() for part in _CLAUSE_SPLIT_RE.split(sentence) if part.strip())
    return parts


def _numbered_items(text: str) -> list[str]:
    return [match.group(1).strip() for match in _NUMBERED_ITEM_RE.finditer(text)]


def _clean_fragment(text: str) -> str:
    fragment = _normalize_text(text)
    lowered = fragment.lower()
    for prefix in _FOCUSED_DISCOURSE_PREFIXES:
        marker = f"{prefix} "
        if lowered.startswith(marker):
            fragment = fragment[len(marker) :].strip()
            lowered = fragment.lower()
    return fragment


def _contains_first_person(tokens: list[str]) -> bool:
    return any(token in _FIRST_PERSON_MARKERS for token in tokens)


def _contains_assistant_focus(tokens: list[str]) -> bool:
    return any(token in _ASSISTANT_FOCUS_TOKENS for token in tokens)


def _has_named_or_measured_detail(text: str) -> bool:
    tokens = re.findall(r"[A-Za-z0-9']+", text)
    if any(char.isdigit() for char in text):
        return True
    titled = [
        token
        for index, token in enumerate(tokens)
        if index > 0
        and token.lower() != "i"
        and (token[:1].isupper() or token.isupper())
    ]
    return len(titled) >= 1


def _user_fragment_score(text: str, tokens: list[str]) -> float:
    lowered = text.lower()
    score = 0.0
    if _contains_first_person(tokens):
        score += 0.35
    if any(token in _USER_FACT_HINT_TOKENS for token in tokens):
        score += 0.25
    if _has_named_or_measured_detail(text):
        score += 0.25
    if 5 <= len(tokens) <= 18:
        score += 0.10
    if any(phrase in lowered for phrase in _USER_REQUEST_PHRASES):
        score -= 0.20
    return score


def _assistant_fragment_score(text: str, tokens: list[str]) -> float:
    lowered = text.lower()
    score = 0.0
    if _contains_assistant_focus(tokens):
        score += 0.30
    if _has_named_or_measured_detail(text):
        score += 0.28
    if _ASSISTANT_STRUCTURED_MARKER_RE.search(text):
        score += 0.22
    if any(token in _ASSISTANT_DETAIL_VERB_TOKENS for token in tokens):
        score += 0.14
    if '"' in text or "“" in text or "”" in text:
        score += 0.12
    if 4 <= len(tokens) <= 28:
        score += 0.10
    if lowered.startswith(("here", "the ", "chapter ", "scene ", "chorus ", "verse ")):
        score += 0.08
    return score


def _candidate_id(turn: NormalizedTurn, text: str) -> str:
    payload = "|".join(
        [
            turn.source_id,
            str(turn.message_id or ""),
            turn.role,
            text.lower(),
        ]
    )
    digest = sha256(payload.encode("utf-8")).hexdigest()[:18]
    return f"cand_{digest}"
