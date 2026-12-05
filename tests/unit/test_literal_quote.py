import json
from contextlib import closing
from hashlib import sha256

import pytest

from engine.contracts import NormalizedTurn
from engine.ingest.orchestrator import run_sqlite_import_job
from engine.ingest.parser import ConversationIngestor
from engine.memory import SqliteAtomStore
from engine.memory.store import AtomStore


def _multipart_conversation():
    message = {
        "id": "m",
        "author": {"role": "user"},
        "content": {"parts": ["  First\r", "Second.\r\n  End.  "]},
    }
    return {"id": "chat", "mapping": {"m": {"message": message}}}


def _read_quote(store, *, literal=False, max_chars=1200):
    (row,) = store.fetch_raw_context_slice(
        "chat", message_id="m", before=0, after=0,
        max_chars=max_chars, literal_source=literal,
    )
    return row.quote_text


@pytest.mark.parametrize("sqlite", [False, True])
def test_raw_context_preserves_literal_source_and_legacy_part_separator(tmp_path, sqlite):
    conversation = _multipart_conversation()
    ((turn, reason),) = ConversationIngestor().iter_turns_from_conversation(
        conversation
    )
    assert reason is None
    assert turn.text == "First\nSecond.\n  End."
    assert turn.quote_text == "  First\n\nSecond.\n  End.  "
    assert turn.source_text == "  First\r\nSecond.\r\n  End.  "
    assert AtomStore().record_raw_turn(turn).quote_text == turn.source_text

    def check(store):
        assert _read_quote(store) == turn.quote_text
        assert _read_quote(store, literal=True) == turn.source_text
        budget = 14
        assert _read_quote(store, max_chars=budget) == "  First\n\nSeco…"
        assert _read_quote(store, literal=True, max_chars=budget) == "  First\r\nSeco…"

    if sqlite:
        export = tmp_path / "history.json"
        export.write_text(json.dumps([conversation]), encoding="utf-8")
        db = tmp_path / "store.sqlite3"
        report = run_sqlite_import_job(input_path=export, sqlite_path=db)
        assert report.ok, report.error_message
        with closing(SqliteAtomStore(db)) as store:
            check(store)
    else:
        store = AtomStore()
        store.record_raw_turn(turn)
        check(store)


@pytest.mark.parametrize("sqlite", [False, True])
def test_replacement_constructed_turn_uses_supplied_quote_or_text(tmp_path, sqlite):
    ((multipart, _),) = ConversationIngestor().iter_turns_from_conversation(
        _multipart_conversation()
    )
    db = tmp_path / "store.sqlite3"

    def replace_and_check(store):
        store.record_raw_turn(multipart)
        assert _read_quote(store) == multipart.quote_text
        for quote, expected in [
            ("  Historical\r\nquote  ", "  Historical\r\nquote  "),
            (None, "Body"),
        ]:
            turn = NormalizedTurn(
                "chat", "user", "Body", message_id="m", quote_text=quote,
                sequence_index=multipart.sequence_index,
            )
            assert turn.source_text == expected
            assert store.record_raw_turn(turn).quote_text == expected
            assert _read_quote(store) == expected
            assert _read_quote(store, literal=True) == expected

    if sqlite:
        with closing(SqliteAtomStore(db)) as store:
            replace_and_check(store)
        with closing(SqliteAtomStore(db)) as store:
            assert _read_quote(store) == "Body"
    else:
        replace_and_check(AtomStore())


def test_denied_reimport_rolls_back_new_public_quote_storage(tmp_path):
    db = tmp_path / "store.sqlite3"
    baseline = "I always keep my rehearsal score in the green violin case."
    export = tmp_path / "history.json"
    export.write_text(json.dumps([{
        "id": "chat", "messages": [{"id": "m", "role": "user", "text": baseline}],
    }]), encoding="utf-8")
    assert run_sqlite_import_job(input_path=export, sqlite_path=db).ok
    before = sha256(db.read_bytes()).digest()

    export.write_text(json.dumps([_multipart_conversation(), {
        "id": "unsafe", "messages": [{"id": "u", "role": "user", "text": "password=example-canary"}],
    }]), encoding="utf-8")
    report = run_sqlite_import_job(input_path=export, sqlite_path=db)
    assert not report.ok
    assert report.counters.turns_emitted == 1
    assert sha256(db.read_bytes()).digest() == before
    with closing(SqliteAtomStore(db)) as store:
        assert _read_quote(store) == baseline
        assert _read_quote(store, literal=True) == baseline


def test_returned_citation_uses_original_crlf_coordinates(tmp_path):
    from datetime import datetime, timezone

    from engine.retrieval import MemoryRetriever

    fragment = "I always pack my  ochre lantern for camping trips."
    original = (
        "  I like to keep my camping equipment organised before we leave.\r\n"
        + fragment
        + "  "
    )
    instant = datetime(2026, 6, 10, 9, 30, tzinfo=timezone.utc)
    message = {"id": "m", "role": "user", "time": instant.isoformat(), "text": original}
    export = tmp_path / "history.json"
    export.write_text(
        json.dumps([{"id": "chat", "messages": [message]}]), encoding="utf-8"
    )
    (turn,) = ConversationIngestor().ingest_export(export).turns
    assert turn.quote_text == original.replace("\r\n", "\n")
    assert turn.text == turn.quote_text.strip()
    db = tmp_path / "store.sqlite3"
    report = run_sqlite_import_job(input_path=export, sqlite_path=db)
    assert report.ok, report.error_message

    def items(store):
        pack = (
            MemoryRetriever(store)
            .retrieve("What do I always pack for camping trips?")
            .memory_pack
        )
        return (*pack.core, *pack.context, *pack.conflict, *pack.continuity)

    with closing(SqliteAtomStore(db)) as store:
        yielded = [(item, ref) for item in items(store) for ref in item.source_refs]
        item, ref = next(
            (item, ref)
            for item, ref in yielded
            if ref.span_start == original.index(fragment)
        )
        assert (ref.source_id, ref.message_id, ref.timestamp) == ("chat", "m", instant)
        (row,) = store.fetch_raw_context_slice(
            ref.source_id, message_id=ref.message_id, before=0, after=0, literal_source=True
        )
        assert (row.role, row.timestamp, row.quote_text) == ("user", instant, original)
        assert (ref.span_start, ref.span_end) == (66, 116)
        assert row.quote_text[ref.span_start : ref.span_end].encode(
            "utf-8"
        ) == fragment.encode("utf-8")
        store.tombstone_atom(item.atom_id, reason="source owner withdrew the atom")
        assert all(active.atom_id != item.atom_id for active in items(store))
