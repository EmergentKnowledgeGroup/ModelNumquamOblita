from engine.contracts import NormalizedTurn
from engine.ingest.parser import ConversationIngestor
from engine.memory.store import AtomStore


def test_parser_keeps_literal_source_and_legacy_part_separator():
    message = {
        "id": "m",
        "author": {"role": "user"},
        "content": {"parts": ["  First\r", "Second.\r\n  End.  "]},
    }
    conversation = {"id": "chat", "mapping": {"m": {"message": message}}}
    ((turn, reason),) = ConversationIngestor().iter_turns_from_conversation(
        conversation
    )
    assert reason is None
    assert turn.text == "First\nSecond.\n  End."
    assert turn.quote_text == "  First\n\nSecond.\n  End.  "
    assert turn.source_text == "  First\r\nSecond.\r\n  End.  "
    assert AtomStore().record_raw_turn(turn).quote_text == turn.source_text


def test_constructed_turn_uses_supplied_quote_or_text():
    for quote, expected in [
        (None, "Body"),
        ("  Historical\r\nquote  ", "  Historical\r\nquote  "),
    ]:
        turn = NormalizedTurn("chat", "user", "Body", quote_text=quote)
        assert turn.source_text == expected
        assert AtomStore().record_raw_turn(turn).quote_text == expected


def test_returned_citation_uses_original_crlf_coordinates(tmp_path):
    from contextlib import closing
    from datetime import datetime, timezone
    import json

    from engine.ingest.orchestrator import run_sqlite_import_job
    from engine.memory import SqliteAtomStore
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
