from __future__ import annotations

from datetime import datetime, timezone
import tracemalloc

from engine.contracts import NormalizedTurn
from engine.ingest import DeterministicCandidateExtractor
from engine.ingest.parser import ConversationIngestor


def _turn(role: str, text: str, message_id: str = "m1") -> NormalizedTurn:
    return NormalizedTurn(
        source_id="conv_1",
        conversation_id="conv_1",
        message_id=message_id,
        role=role,
        text=text,
        timestamp=datetime.now(timezone.utc),
    )


def test_extractor_emits_candidate_for_explicit_memory_cue_turn() -> None:
    extractor = DeterministicCandidateExtractor()

    candidates = extractor.extract_turn(
        _turn("user", "Please remember the launch rollback drill and keep the orange binder with the checklist.")
    )

    assert len(candidates) == 1
    assert candidates[0].confidence >= 0.52
    assert candidates[0].canonical_text.startswith("Please remember the launch rollback drill")


def test_extractor_skips_structured_payload_and_short_text() -> None:
    extractor = DeterministicCandidateExtractor()

    assert extractor.extract_turn(_turn("assistant", '{"updates":[{"pattern":"."}]}')) == []
    assert extractor.extract_turn(_turn("assistant", "ok")) == []
    assert extractor.extract_turn(_turn("tool", "I remember this")) == []


def test_large_text_document_keeps_only_selected_source_offsets(tmp_path):
    document = tmp_path / "journal.txt"
    original = "I always keep my journal in the drawer. " + "x" * 200_000
    document.write_text(original, encoding="utf-8")
    (turn,) = ConversationIngestor().ingest_export(document).turns
    tracemalloc.start()
    try:
        (candidate,) = DeterministicCandidateExtractor().extract_turn(turn)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    (ref,) = candidate.source_refs
    assert turn.source_text == original
    assert (ref.span_start, ref.span_end, candidate.canonical_text) == (0, 1600, original[:1600])
    # Allow for full text and tokenization, while excluding a tuple per source character.
    assert peak < 32 * len(original)
