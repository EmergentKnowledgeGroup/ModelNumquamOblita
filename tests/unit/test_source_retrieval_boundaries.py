import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from engine.contracts import AtomType, CandidateAtom, NormalizedTurn, SourceRef
from engine.memory import AtomStore, SqliteAtomStore
from engine.retrieval import MemoryRetriever, dense_channel, source_reference_selector


CLOCK = datetime(2026, 3, 20, tzinfo=timezone.utc)
QUESTION = "Where did I leave the music stand?"


def add_passage(store, source, message, text, *, date=CLOCK, sequence=0):
    turn = NormalizedTurn(source, "user", text, message_id=message, timestamp=date, sequence_index=sequence)
    store.record_raw_turn(turn)
    return store.add_candidate(CandidateAtom(
        message, AtomType.EPISODE, text, [SourceRef(source, message, date, 0, len(text))],
    ))


def passages(envelope):
    payload = json.loads(envelope["request"]["messages"][0]["content"])
    return [row for group in payload["conversations"] for row in group]


def add_withdrawn_owner(store, ref, words):
    other = store.add_candidate(CandidateAtom("other", AtomType.ATOMIC_FACT, words, [ref]))
    store.tombstone_atom(other.atom_id, reason="withdrawn")


def test_selected_reinforcement_anchors_result_and_keeps_original_store_order():
    store = AtomStore()
    words = "I left my music stand by the door."
    atom = add_passage(store, "a", "first", words, date=CLOCK - timedelta(days=1))
    add_passage(store, "b", "second", words)

    def select(envelope):
        chosen = next(p for p in passages(envelope) if p["date"] == CLOCK.isoformat())
        return {"picks": [chosen["h"]]}

    result = MemoryRetriever(store, source_reference_companion=select).retrieve(QUESTION, now=CLOCK)
    for item in (result.scored_atoms[0].atom, result.memory_pack.core[0]):
        assert [(r.source_id, r.message_id) for r in item.source_refs] == [("b", "second"), ("a", "first")]
        assert item.source_refs[0].timestamp == CLOCK
    assert [r.message_id for r in store.get_atom(atom.atom_id).source_refs] == ["first", "second"]


def test_incomparable_date_skips_only_its_passage():
    store = AtomStore()
    add_passage(store, "a", "bad-clock", "A recital without a time zone.", date=CLOCK.replace(tzinfo=None))
    add_passage(store, "b", "valid", "I left my music stand by the door.")
    seen = []

    def select(envelope):
        seen.extend(passages(envelope))
        return {"picks": [seen[0]["h"]]}

    retriever = MemoryRetriever(store, source_reference_companion=select)
    retriever.retrieve(QUESTION, now=CLOCK)
    assert retriever.precap.trace["status"] == "applied"
    assert retriever.precap.trace["unavailable_at_clock"] == 1
    assert [row["text"] for row in seen] == ["I left my music stand by the door."]


@pytest.mark.parametrize("failure", ["load", "inference"])
def test_optional_encoder_failure_preserves_native_results(monkeypatch, caplog, failure):
    store = AtomStore()
    add_passage(store, "a", "m", "I left my music stand by the door.")
    monkeypatch.delenv("MNO_DENSE_MODEL", raising=False)
    native = MemoryRetriever(store).retrieve(QUESTION, now=CLOCK)
    monkeypatch.setenv("MNO_DENSE_MODEL", "local-encoder")

    class BrokenEncoder:
        def encode(self, text):
            raise RuntimeError("inference unavailable")

    def load(root):
        if failure == "load":
            raise ImportError("encoder unavailable")
        return BrokenEncoder()

    monkeypatch.setattr(dense_channel, "_encoder", load)
    result = MemoryRetriever(store).retrieve(QUESTION, now=CLOCK)
    assert result.ranked_atom_ids == native.ranked_atom_ids
    assert result.memory_pack == native.memory_pack
    assert "dense" in caplog.text.lower()


def test_exact_sqlite_message_read_uses_existing_index_and_sequence(tmp_path):
    with closing(SqliteAtomStore(tmp_path / "history.sqlite")) as store:
        for n, text in [(0, "First\r\nline"), (2, "Later\r\nline")]:
            store.record_raw_turn(NormalizedTurn("chat", "user", text, message_id="m", sequence_index=n))
        queries = []
        store._conn.set_trace_callback(queries.append)
        assert store.fetch_literal_turn("chat", "m").quote_text == "First\r\nline"
        assert store.fetch_literal_turn("chat", "m", sequence_index=2).quote_text == "Later\r\nline"
        assert store.fetch_literal_turn("chat", "m", sequence_index=1) is None
        plan = store._conn.execute("EXPLAIN QUERY PLAN " + queries[0]).fetchall()
        assert any("idx_raw_context_source_msg" in row["detail"] for row in plan)


def test_dense_prewarm_preserves_cold_ranking_and_reuses_unchanged_vectors(monkeypatch):
    store = AtomStore()
    first = "The music stand stayed near the door."
    second = "My rehearsal score is in the case."
    add_passage(store, "chat", "one", first)
    add_passage(store, "chat", "two", second)
    calls = []

    class UnitVector:
        def __matmul__(self, other):
            return 1.0

    class Encoder:
        def encode(self, text):
            calls.append(text)
            return UnitVector()

    monkeypatch.setenv("MNO_DENSE_MODEL", "local-encoder")
    monkeypatch.setattr(dense_channel, "_encoder", lambda root: Encoder())
    cold = MemoryRetriever(store).retrieve(QUESTION, now=CLOCK)
    calls.clear()
    warm = MemoryRetriever(store)
    warm.prewarm()
    assert sorted(calls) == sorted([first, second])
    assert warm.retrieve(QUESTION, now=CLOCK).ranked_atom_ids == cold.ranked_atom_ids
    third = "I have a third note about practice."
    add_passage(store, "chat", "three", third)
    warm.retrieve(QUESTION, now=CLOCK)
    assert [calls.count(word) for word in (first, second, third)] == [1, 1, 1]


def test_multiple_packets_validate_archive_once_and_recheck_raw_replacement(monkeypatch):
    store = AtomStore()
    words = [f"Rehearsal passage {i} " + "X" * 1500 for i in range(4)]
    for i, word in enumerate(words):
        add_passage(store, str(i), "m", word)
    # Put each passage in its own valid packet without creating a large test archive.
    monkeypatch.setattr(source_reference_selector, "LIMIT_BYTES", 4500)
    original = source_reference_selector.records
    reads = []

    def count_records(*args):
        reads.append(1)
        return original(*args)

    monkeypatch.setattr(source_reference_selector, "records", count_records)
    calls = []

    def select(envelope):
        calls.append(envelope)
        return {"picks": [passages(envelope)[0]["h"]]}

    retriever = MemoryRetriever(store, source_reference_companion=select)
    retriever.retrieve(QUESTION, now=CLOCK)
    assert retriever.precap.trace["status"] == "applied"
    assert len(calls) > 2
    assert len(reads) == 2

    def replace_raw(envelope):
        if envelope["part"] == len(calls) - 1:
            store.record_raw_turn(NormalizedTurn(
                "0", "user", "The earlier note was replaced.", message_id="m", timestamp=CLOCK, sequence_index=0,
            ))
        return {"picks": [passages(envelope)[0]["h"]]}

    retriever = MemoryRetriever(store, source_reference_companion=replace_raw)
    retriever.retrieve(QUESTION, now=CLOCK)
    assert retriever.precap.trace["status"] == "first_fallback"
    assert retriever.precap.trace["selected"] == []


@pytest.mark.parametrize("offset_hours", [0, -4])
def test_inactive_owner_excludes_the_coordinate_before_dispatch(tmp_path, offset_hours):
    with closing(SqliteAtomStore(tmp_path / "owners.sqlite")) as store:
        words = "I left my music stand by the door."
        local_date = CLOCK.astimezone(timezone(timedelta(hours=offset_hours)))
        previous = add_passage(store, "chat", "m", words, date=local_date)
        store.tombstone_atom(previous.atom_id, reason="withdrawn")
        store.record_raw_turn(NormalizedTurn("chat", "user", words, message_id="m", timestamp=CLOCK, sequence_index=0))
        store.add_candidate(CandidateAtom(
            "second-owner", AtomType.ATOMIC_FACT, words, [SourceRef("chat", "m", CLOCK, 0, len(words))],
        ))
        sent = []
        def select(envelope):
            sent.extend(p["text"] for p in passages(envelope))
            return {"picks": [passages(envelope)[0]["h"]]}

        native = MemoryRetriever(store).retrieve(QUESTION, now=CLOCK)
        retriever = MemoryRetriever(store, source_reference_companion=select)
        result = retriever.retrieve(QUESTION, now=CLOCK)
        assert sent == []
        assert result.memory_pack == native.memory_pack
        assert not retriever.precap.trace["selected"]


def test_mixed_archive_preserves_active_first_and_reduce_envelopes(monkeypatch, tmp_path):
    monkeypatch.setattr(source_reference_selector, "LIMIT_BYTES", 4500)
    with closing(SqliteAtomStore(tmp_path / "mixed.sqlite")) as store:
        for i in range(6):
            add_passage(store, str(i), "short", f"My rehearsal note {i}.", sequence=0)
            add_passage(store, str(i), "long", f"Extra detail {i}: " + "X" * 1500, sequence=1)
        seen = []
        def select(envelope):
            seen.append(envelope)
            return {"picks": [p["h"] for p in passages(envelope) if p["text"].startswith("My rehearsal")][:5]}

        retriever = MemoryRetriever(store, source_reference_companion=select)
        retriever.retrieve(QUESTION, now=CLOCK)
        assert retriever.precap.trace["status"] == "applied"
        clean = seen[:]
        assert [e["stage"] for e in clean] == ["first"] * 6 + ["reduce"]

        withdrawn = add_passage(store, "private", "m", "I withdrew this rehearsal note.")
        add_withdrawn_owner(store, withdrawn.source_refs[0], withdrawn.canonical_text)
        seen.clear()
        retriever.retrieve(QUESTION, now=CLOCK)
        assert seen == clean
        assert retriever.precap.trace["status"] == "applied"
        assert len(retriever.precap.trace["selected"]) == 5

        build_wire = source_reference_selector.wire

        def withdraw_before_reduce(arm, question, when, archive, group, stage, part):
            body = build_wire(arm, question, when, archive, group, stage, part)
            if stage == "reduce":
                row = group[0]
                with closing(SqliteAtomStore(store.db_path)) as writer:
                    add_withdrawn_owner(writer, source_reference_selector.source_ref(row), row["quote"])
            return body

        monkeypatch.setattr(source_reference_selector, "wire", withdraw_before_reduce)
        seen.clear()
        retriever.retrieve(QUESTION, now=CLOCK)
        assert seen == clean[:-1]
        assert retriever.precap.trace["status"] == "reduce_fallback"
        assert retriever.precap.trace["selected"] == []


def test_protected_reentrant_retrieval_preserves_outer_receipts():
    store = AtomStore()
    add_passage(store, "chat", "m", "I left my music stand by the door.")

    def select(envelope):
        retriever.retrieve(QUESTION, now=CLOCK, protected_route=True)
        assert retriever.precap.trace["status"] == "protected"
        return {"picks": [passages(envelope)[0]["h"]]}

    retriever = MemoryRetriever(store, source_reference_companion=select)
    retriever.retrieve(QUESTION, now=CLOCK)
    trace = retriever.precap.trace
    assert trace["status"] == "applied"
    assert trace["records"] == len(trace["selected"]) == 1
    assert trace["manifest"]
    assert [item["status"] for item in trace["packets"]] == ["valid"]


def test_first_callback_rechecks_passages_after_packet_assembly(monkeypatch, tmp_path):
    with closing(SqliteAtomStore(tmp_path / "first.sqlite")) as store:
        atom = add_passage(store, "practice", "m", "I left my music stand by the door.")
        assemble = source_reference_selector.partition

        def assemble_then_withdraw(*args):
            packets = assemble(*args)
            store.tombstone_atom(atom.atom_id, reason="withdrawn")
            return packets

        monkeypatch.setattr(source_reference_selector, "partition", assemble_then_withdraw)
        calls = []
        def companion(envelope):
            calls.append(envelope)
            return {"picks": []}
        retriever = MemoryRetriever(store, source_reference_companion=companion)
        retriever.retrieve(QUESTION, now=CLOCK)
        assert calls == []


@pytest.mark.parametrize("change", ["tombstone", "replace_literal", "new_inactive_owner"])
def test_companion_does_not_receive_a_withdrawn_upcoming_packet(monkeypatch, tmp_path, change):
    monkeypatch.setattr(source_reference_selector, "LIMIT_BYTES", 4500)
    with closing(SqliteAtomStore(tmp_path / "dispatch.sqlite")) as store:
        words = [f"Rehearsal passage {i} " + "X" * 1500 for i in range(3)]
        atoms = [add_passage(store, str(i), "m", word) for i, word in enumerate(words)]
        sent = []

        def select(envelope):
            if not sent:
                if change == "tombstone":
                    store.tombstone_atom(atoms[1].atom_id, reason="withdrawn")
                elif change == "new_inactive_owner":
                    with closing(SqliteAtomStore(store.db_path)) as writer:
                        add_withdrawn_owner(writer, atoms[1].source_refs[0], words[1])
                else:
                    store.record_raw_turn(NormalizedTurn(
                        "1", "user", "Replacement statement.", message_id="m", timestamp=CLOCK, sequence_index=0,
                    ))
            sent.extend(row["text"] for row in passages(envelope))
            return {"picks": [passages(envelope)[0]["h"]]}

        retriever = MemoryRetriever(store, source_reference_companion=select)
        retriever.retrieve(QUESTION, now=CLOCK)
        assert sent == [words[0]]
        assert retriever.precap.trace["status"] == "first_fallback"
        assert retriever.precap.trace["selected"] == []
