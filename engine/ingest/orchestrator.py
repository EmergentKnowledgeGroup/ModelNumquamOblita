from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..config import NumquamOblitaConfig, default_config
from ..memory import MutationReviewQueue, SqliteAtomStore
from ..memory.content_safety import SecretDetectedError, assert_safe_content
from ..write_gate import (
    DeterministicJudgmentAdapter,
    StageAWriteGate,
    StageBContext,
    StageBWriteGate,
    candidate_signature,
    extract_salience_features,
    signature_from_fields,
    source_ref_signature,
)
from ..contracts import CandidateAtom, NormalizedTurn, SourceRef, WriteAction
from .extractor import DeterministicCandidateExtractor, _normalize_text
from .parser import ConversationIngestor, _canonicalize_quote_text

_CitedSpan = tuple[SourceRef, str]


@dataclass(slots=True)
class ImportCounters:
    conversations_seen: int = 0
    messages_seen: int = 0
    turns_emitted: int = 0
    candidates_extracted: int = 0
    persisted_add_or_update: int = 0
    proposals_created: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)
    stage_a_reasons: dict[str, int] = field(default_factory=dict)
    stage_b_reasons: dict[str, int] = field(default_factory=dict)
    rejected_reasons: dict[str, int] = field(default_factory=dict)
    conversations_imported: int = 0
    conversations_rejected_content_safety: int = 0
    rejected_conversation_ordinals: list[int] = field(default_factory=list)


@dataclass(slots=True)
class ImportReport:
    input_path: str
    run_id: str
    started_at: str
    finished_at: str
    ok: bool
    counters: ImportCounters
    store_path: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    partial_import: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_path": self.input_path,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "ok": self.ok,
            "partial_import": self.partial_import,
            "store_path": self.store_path,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "counters": {
                "conversations_seen": self.counters.conversations_seen,
                "conversations_imported": self.counters.conversations_imported,
                "conversations_rejected_content_safety": self.counters.conversations_rejected_content_safety,
                "rejected_conversation_ordinals": list(self.counters.rejected_conversation_ordinals),
                "messages_seen": self.counters.messages_seen,
                "turns_emitted": self.counters.turns_emitted,
                "candidates_extracted": self.counters.candidates_extracted,
                "persisted_add_or_update": self.counters.persisted_add_or_update,
                "proposals_created": self.counters.proposals_created,
                "skipped_reasons": dict(self.counters.skipped_reasons),
                "stage_a_reasons": dict(self.counters.stage_a_reasons),
                "stage_b_reasons": dict(self.counters.stage_b_reasons),
                "rejected_reasons": dict(self.counters.rejected_reasons),
            },
        }


class ImportOrchestrator:
    """Deterministic import pipeline: parse -> extract -> gate -> persist/propose."""

    def __init__(
        self,
        *,
        ingestor: ConversationIngestor | None = None,
        extractor: DeterministicCandidateExtractor | None = None,
        stage_a: StageAWriteGate | None = None,
        stage_b: StageBWriteGate | None = None,
        config: NumquamOblitaConfig | None = None,
    ) -> None:
        self.ingestor = ingestor or ConversationIngestor()
        self.stage_a = stage_a or StageAWriteGate()
        self.extractor = extractor or DeterministicCandidateExtractor(
            explicit_user_fact=getattr(self.stage_a, "qualifies_as_explicit_self_fact", None),
        )
        self.stage_b = stage_b or StageBWriteGate(adapter=DeterministicJudgmentAdapter())
        self.config = config or default_config()

    def run(
        self,
        *,
        input_path: str | Path,
        store: SqliteAtomStore,
        review_queue: MutationReviewQueue,
        skip_unsafe_conversations: bool = False,
    ) -> ImportReport:
        started = datetime.now(timezone.utc)
        counters = ImportCounters()
        refs_index, atom_index, existing_spans = self._seed_indexes(store)
        write_raw_context = self.config.retrieval.raw_context_sidecar.write_enabled
        batch_spans: dict[tuple[str, str | None, int | None], list[_CitedSpan]] = {}
        anonymous_spans: dict[str, dict[int | None, list[_CitedSpan]]] = {}
        imported_conversations = 0

        try:
            with store.write_batch():
                for ordinal, conversation in enumerate(self.ingestor.iter_export_conversations(input_path), start=1):
                    # Reject unsafe source material before normalization, hashing,
                    # raw-context recording, candidate extraction, or any other
                    # durable write.
                    try:
                        assert_safe_content(conversation)
                    except SecretDetectedError:
                        if not skip_unsafe_conversations:
                            raise
                        # Only the ordinal is safe to retain: IDs, messages and
                        # hashes from a rejected conversation never enter the
                        # normalizer, extractor, indexes, store or report.
                        counters.conversations_rejected_content_safety += 1
                        counters.rejected_conversation_ordinals.append(ordinal)
                        continue
                    counters.conversations_seen += 1
                    turns_before = counters.turns_emitted
                    for maybe_turn, maybe_reason in self.ingestor.iter_turns_from_conversation(conversation):
                        counters.messages_seen += 1
                        if maybe_turn is None:
                            self._inc(counters.skipped_reasons, maybe_reason or "unknown")
                            continue
                        counters.turns_emitted += 1

                        if write_raw_context:
                            source_key = (maybe_turn.source_id.strip(), (maybe_turn.message_id or "").strip() or None)
                            # Named citations follow the message when its sequence changes.
                            citation_key = (*source_key, None if source_key[1] else (maybe_turn.sequence_index or 0))
                            spans = existing_spans.get(source_key, [])
                            if spans and source_key[1] is None:
                                source_id = source_key[0]
                                if source_id not in anonymous_spans:
                                    anonymous_spans[source_id] = self._anonymous_spans_by_sequence(store, source_id, spans)
                                positions = anonymous_spans[source_id]
                                spans = positions.get(citation_key[2], []) + positions.get(None, [])
                            spans = spans + batch_spans.get(citation_key, [])
                            if spans:
                                self._check_source_offsets(store, maybe_turn, spans)
                            store.record_raw_turn(maybe_turn)

                        candidates = self.extractor.extract_turn(maybe_turn)
                        if not candidates:
                            for reason, value in self.extractor.stats.skip_reasons.items():
                                if value:
                                    self._inc(counters.skipped_reasons, reason)
                            self.extractor.stats.skip_reasons.clear()
                            continue

                        for candidate in candidates:
                            counters.candidates_extracted += 1
                            signature = candidate_signature(candidate)
                            gate_candidate = candidate
                            if candidate is candidates[0] and existing_spans:
                                gate_candidate = self._match_legacy_full_turn(candidate, existing_spans, refs_index)
                            decision_a = self.stage_a.evaluate(gate_candidate, known_signature_index=refs_index)
                            self._inc(counters.stage_a_reasons, decision_a.reason_code)
                            if decision_a.action is WriteAction.IGNORE:
                                self._inc(counters.rejected_reasons, decision_a.reason_code)
                                continue

                            stage_b_context = self._stage_b_context(candidate, signature, atom_index)
                            decision_b = self.stage_b.evaluate(candidate, context=stage_b_context)
                            self._inc(counters.stage_b_reasons, decision_b.reason_code)

                            if decision_b.action in {WriteAction.ADD, WriteAction.UPDATE}:
                                atom = store.add_candidate(candidate, reason=f"import:{decision_b.reason_code}")
                                if write_raw_context:
                                    for ref in candidate.source_refs:
                                        if ref.span_start is not None and ref.span_end is not None:
                                            batch_spans.setdefault(citation_key, []).append(
                                                (ref, candidate.canonical_text)
                                            )
                                counters.persisted_add_or_update += 1
                                refs_index.setdefault(signature, set()).update(
                                    {source_ref_signature(ref) for ref in candidate.source_refs}
                                )
                                atom_index[signature] = atom.atom_id
                                continue

                            if decision_b.action is WriteAction.PROPOSE_EDIT and stage_b_context.existing_atom_id:
                                review_queue.propose_edit(
                                    target_atom_id=stage_b_context.existing_atom_id,
                                    replacement_candidate=candidate,
                                    reason_code=decision_b.reason_code,
                                )
                                counters.proposals_created += 1
                                continue

                            if decision_b.action is WriteAction.PROPOSE_DELETE and stage_b_context.existing_atom_id:
                                review_queue.propose_delete(
                                    target_atom_id=stage_b_context.existing_atom_id,
                                    reason_code=decision_b.reason_code,
                                )
                                counters.proposals_created += 1
                                continue

                            self._inc(counters.rejected_reasons, decision_b.reason_code)

                    if counters.turns_emitted > turns_before:
                        imported_conversations += 1

                # An all-rejected archive is a failed import, so an existing
                # target is never replaced by a successful-looking empty run.
                if counters.conversations_rejected_content_safety and not imported_conversations:
                    raise SecretDetectedError()

            counters.conversations_imported = imported_conversations
            return ImportReport(
                input_path=str(input_path),
                run_id=f"import_{uuid4().hex[:10]}",
                started_at=started.isoformat(),
                finished_at=datetime.now(timezone.utc).isoformat(),
                ok=True,
                counters=counters,
                partial_import=bool(counters.conversations_rejected_content_safety),
            )
        except Exception as exc:
            is_content_safety_rejection = isinstance(exc, SecretDetectedError)
            return ImportReport(
                input_path=str(input_path),
                run_id=f"import_{uuid4().hex[:10]}",
                started_at=started.isoformat(),
                finished_at=datetime.now(timezone.utc).isoformat(),
                ok=False,
                counters=counters,
                error_code="CONTENT_SAFETY_REJECTED" if is_content_safety_rejection else "INGEST_FAILURE",
                error_message=SecretDetectedError.code if is_content_safety_rejection else str(exc),
            )

    @staticmethod
    def _anonymous_spans_by_sequence(
        store: SqliteAtomStore, source_id: str, spans: list[_CitedSpan],
    ) -> dict[int | None, list[_CitedSpan]]:
        # A replay can change a raw timestamp. Historical anonymous refs omit
        # the sequence, so every position matching the citation remains possible.
        turns = [(row, _normalize_text(row.quote_text))
                 for row in store.list_anonymous_literal_turns(source_id)]
        positions = defaultdict(list)
        for ref, canonical in spans:
            # Reinforcement retains the first spelling of a case-insensitive atom.
            identity_text = canonical.lower()
            matches = []
            for row, legacy_text in turns:
                if ref.span_end > len(row.quote_text):
                    continue
                passage = row.quote_text[ref.span_start:ref.span_end]
                if _canonicalize_quote_text(passage).lower() == identity_text or (
                    ref.span_start == 0 and ref.span_end == len(canonical)
                    and legacy_text.lower() == identity_text
                ):
                    matches.append(row.sequence_index)
            for sequence in matches or [None]:
                positions[sequence].append((ref, canonical))
        return positions

    @staticmethod
    def _check_source_offsets(
        store: SqliteAtomStore, turn: NormalizedTurn, spans: list[_CitedSpan]
    ) -> None:
        """Preserve the passage that retained citations address on a raw upsert."""
        original = turn.source_text
        source_id = turn.source_id.strip()
        message_id = (turn.message_id or "").strip() or None
        sequence = turn.sequence_index or 0
        previous = store.fetch_literal_turn(source_id, message_id, sequence_index=None if message_id else sequence)
        stored_quotes = []
        if previous is not None:
            stored_quotes.append(previous.quote_text)
            if previous.sequence_index != sequence:
                # This upsert may also replace a different physical row.
                target = store.fetch_literal_turn(source_id, message_id, sequence_index=sequence)
                if target is not None:
                    stored_quotes.append(target.quote_text)
        if stored_quotes and all(text == original for text in stored_quotes):
            return
        for ref, canonical in spans:
            start, end = ref.span_start, ref.span_end
            new = original[start:end]
            normalized = _canonicalize_quote_text(new)
            if stored_quotes:
                old_passages = (text[start:end] for text in stored_quotes)
                if all(
                    len(old) == len(new) and _canonicalize_quote_text(old) == normalized
                    for old in old_passages
                ):
                    continue
            elif end <= len(original):
                if normalized == canonical:
                    continue
                # v0.3 folded whitespace in the full-turn atom. Its complete
                # wording must still fit at the original coordinates.
                if (
                    start == 0 and end == len(canonical)
                    and _normalize_text(turn.text) == canonical and _normalize_text(new) == canonical
                ):
                    continue
            raise ValueError(
                "Repeated source record would change a cited passage at existing literal or normalized newline offsets. "
                "Use the original source for this record."
            )

    def _seed_indexes(self, store: SqliteAtomStore) -> tuple[
        dict[str, set[str]], dict[str, str], dict[tuple[str, str | None], list[_CitedSpan]]
    ]:
        existing_spans: dict[tuple[str, str | None], list[_CitedSpan]] = {}
        refs_index: dict[str, set[str]] = {}
        atom_index: dict[str, str] = {}
        for atom in store.list_atoms():
            signature = signature_from_fields(
                atom_type=atom.atom_type.value,
                canonical_text=atom.canonical_text,
                entities=atom.entities,
                topics=atom.topics,
            )
            refs_index.setdefault(signature, set()).update(source_ref_signature(ref) for ref in atom.source_refs)
            atom_index[signature] = atom.atom_id
            for ref in atom.source_refs:
                if ref.span_start is not None and ref.span_end is not None:
                    existing_spans.setdefault((ref.source_id.strip(), (ref.message_id or "").strip() or None), []).append(
                        (ref, atom.canonical_text)
                    )
        return refs_index, atom_index, existing_spans

    @staticmethod
    def _match_legacy_full_turn(
        candidate: CandidateAtom, existing_spans: dict[tuple[str, str | None], list[_CitedSpan]],
        refs_index: dict[str, set[str]],
    ) -> CandidateAtom:
        """Use the v0.3.0 identity for Stage A only when its original citation exists."""
        if len(candidate.source_refs) != 1:
            return candidate
        ref = candidate.source_refs[0]
        spans = existing_spans.get((ref.source_id.strip(), (ref.message_id or "").strip() or None))
        if not spans:
            return candidate
        legacy_text = _normalize_text(candidate.canonical_text)
        if legacy_text == candidate.canonical_text or not any(
            stored.span_start == 0 and stored.span_end == len(legacy_text) and text == legacy_text
            for stored, text in spans
        ):
            return candidate
        old_ref = replace(ref, span_start=0, span_end=len(legacy_text))
        old = replace(candidate, canonical_text=legacy_text, source_refs=[old_ref])
        return old if source_ref_signature(old_ref) in refs_index.get(candidate_signature(old), ()) else candidate

    def _stage_b_context(self, candidate: CandidateAtom, signature: str, atom_index: dict[str, str]) -> StageBContext:
        features = extract_salience_features(candidate)
        return StageBContext(
            existing_atom_id=atom_index.get(signature),
            conflict_risk=0.0,
            recurrence=min(1.0, len(candidate.source_refs) / 3.0),
            novelty=0.2 if signature in atom_index else 0.9,
            identity_relevance=features.identity_relevance,
        )

    @staticmethod
    def _inc(counter: dict[str, int], key: str) -> None:
        counter[key] = counter.get(key, 0) + 1


def run_sqlite_import_job(
    *,
    input_path: str | Path,
    sqlite_path: str | Path,
    orchestrator: ImportOrchestrator | None = None,
    retention_days: int = 30,
    config: NumquamOblitaConfig | None = None,
    skip_unsafe_conversations: bool = False,
) -> ImportReport:
    """Import atomically; optionally omit whole unsafe source conversations.

    The default remains archive-wide rejection. The opt-in reports safe loss
    counts/ordinals and never redacts or rewrites accepted source material.
    Existing stored history is copied as-is, not reprocessed or scrubbed.
    """

    target = Path(sqlite_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    shadow = target.with_name(f"{target.name}.tmp_{uuid4().hex}")
    if target.exists():
        _backup_sqlite_store(target, shadow)

    store = SqliteAtomStore(shadow)
    queue = MutationReviewQueue(store, default_retention_days=retention_days)
    runner = orchestrator or ImportOrchestrator(config=config)

    try:
        run_options = {"skip_unsafe_conversations": True} if skip_unsafe_conversations else {}
        report = runner.run(input_path=input_path, store=store, review_queue=queue, **run_options)
    finally:
        store.close()

    if report.ok:
        os.replace(shadow, target)
        report.store_path = str(target)
    else:
        try:
            shadow.unlink(missing_ok=True)
        except Exception:
            pass
    return report


def _backup_sqlite_store(source_path: str | Path, target_path: str | Path) -> Path:
    """Create a consistent SQLite snapshot, including committed WAL state."""

    source = Path(source_path).expanduser().resolve()
    target = Path(target_path).expanduser().resolve()
    if source == target:
        raise ValueError("SQLite snapshot target must differ from source")
    target.parent.mkdir(parents=True, exist_ok=True)
    source_uri = f"{source.as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(source_uri, uri=True)) as source_conn, closing(
            sqlite3.connect(str(target))
        ) as target_conn:
            source_conn.backup(target_conn)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return target


def write_import_report(report: ImportReport, *, json_path: str | Path, md_path: str | Path) -> tuple[Path, Path]:
    out_json = Path(json_path)
    out_md = Path(md_path)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)

    payload = report.to_dict()
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# Import Report",
        "",
        f"- input: `{report.input_path}`",
        f"- run_id: `{report.run_id}`",
        f"- ok: `{report.ok}`",
        f"- partial_import: `{report.partial_import}`",
        f"- started_at: `{report.started_at}`",
        f"- finished_at: `{report.finished_at}`",
    ]
    if report.store_path:
        lines.append(f"- store_path: `{report.store_path}`")
    if report.error_code:
        lines.append(f"- error_code: `{report.error_code}`")
    if report.error_message:
        lines.append(f"- error_message: `{report.error_message}`")

    counters = report.counters
    lines.extend(
        [
            "",
            "## Counters",
            f"- conversations_seen: {counters.conversations_seen}",
            f"- conversations_imported: {counters.conversations_imported}",
            f"- conversations_rejected_content_safety: {counters.conversations_rejected_content_safety}",
            f"- rejected_conversation_ordinals: {counters.rejected_conversation_ordinals}",
            f"- messages_seen: {counters.messages_seen}",
            f"- turns_emitted: {counters.turns_emitted}",
            f"- candidates_extracted: {counters.candidates_extracted}",
            f"- persisted_add_or_update: {counters.persisted_add_or_update}",
            f"- proposals_created: {counters.proposals_created}",
            "",
            "## Rejection Reasons",
        ]
    )
    if counters.rejected_reasons:
        for key, value in sorted(counters.rejected_reasons.items()):
            lines.append(f"- {key}: {value}")
    else:
        lines.append("- (none)")

    out_md.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return out_json, out_md
