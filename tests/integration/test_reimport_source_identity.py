import json
from contextlib import closing
from dataclasses import replace

import pytest

from engine.config import default_config
from engine.ingest import run_sqlite_import_job
from engine.memory import SqliteAtomStore


EVIDENCE = "I prefer tea during long debug sessions and I trust this system."
EDITED = EVIDENCE.replace("tea", "ale")
WHEN = "2026-04-10T00:00:00Z"


def conversation(text, *, preceding=False):
    messages = [{"id": "m", "role": "user", "text": text, "time": WHEN}]
    if preceding:
        messages.insert(0, {"id": "intro", "role": "user", "text": "OK", "time": WHEN})
    return {"id": "chat", "messages": messages}


def import_records(archive, db, records, **options):
    archive.write_text(json.dumps(records), encoding="utf-8")
    return run_sqlite_import_job(input_path=archive, sqlite_path=db, **options)


@pytest.mark.parametrize("incoming", [EDITED, EVIDENCE])
def test_citation_without_raw_turn_is_checked_before_backfill(tmp_path, incoming):
    archive, db = tmp_path / "archive.json", tmp_path / "store.sqlite"
    config = default_config()
    sidecar = replace(config.retrieval.raw_context_sidecar, write_enabled=False)
    config = replace(config, retrieval=replace(config.retrieval, raw_context_sidecar=sidecar))
    assert import_records(archive, db, [conversation(EVIDENCE)], config=config).ok
    with closing(SqliteAtomStore(db)) as store:
        assert store.fetch_literal_turn("chat", "m") is None
        old = store.list_atoms()[0]
        assert old.canonical_text == EVIDENCE
    before = db.read_bytes()

    report = import_records(archive, db, [conversation(incoming)])

    if incoming == EDITED:
        assert report.error_code == "INGEST_FAILURE"
        assert report.counters.conversations_imported == 0
        assert db.read_bytes() == before
    else:
        assert report.ok, report.error_message
        with closing(SqliteAtomStore(db)) as store:
            ref = store.get_atom(old.atom_id).source_refs[0]
            raw = store.fetch_literal_turn(ref.source_id, ref.message_id)
            assert raw.quote_text[ref.span_start:ref.span_end] == EVIDENCE


@pytest.mark.parametrize("same_batch", [False, True])
@pytest.mark.parametrize("incoming", [EDITED, EVIDENCE])
def test_citation_follows_message_id_when_sequence_changes(tmp_path, same_batch, incoming):
    archive, db = tmp_path / "archive.json", tmp_path / "store.sqlite"
    first = conversation(EVIDENCE, preceding=True)
    records = [conversation(incoming)]
    if same_batch:
        records.insert(0, first)
    else:
        assert import_records(archive, db, [first]).ok
        with closing(SqliteAtomStore(db)) as store:
            assert store.list_atoms()
            assert store.fetch_literal_turn("chat", "m").sequence_index == 1
    before = db.read_bytes() if db.exists() else None

    report = import_records(archive, db, records)

    if incoming == EDITED:
        assert report.error_code == "INGEST_FAILURE"
        assert report.counters.conversations_imported == 0
        assert (db.read_bytes() if db.exists() else None) == before
    else:
        assert report.ok, report.error_message
        with closing(SqliteAtomStore(db)) as store:
            raw = store.fetch_literal_turn("chat", "m")
            assert raw.sequence_index == 0
            atoms = store.list_atoms()
            assert atoms
            for atom in atoms:
                for ref in atom.source_refs:
                    assert raw.quote_text[ref.span_start:ref.span_end] == atom.canonical_text
