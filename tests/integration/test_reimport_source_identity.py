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


def anonymous_mapping(*texts):
    return {"id": "chat", "mapping": {
        str(i): {"message": {"author": {"role": "user"}, "text": text, "time": WHEN}}
        for i, text in enumerate(texts)
    }}


def test_anonymous_append_preserves_cited_rows_across_imports(tmp_path):
    archive, db = tmp_path / "archive.json", tmp_path / "store.sqlite"
    second = "I prefer bringing my blue notebook to every Thursday rehearsal."
    assert import_records(archive, db, [anonymous_mapping(EVIDENCE)]).ok
    with closing(SqliteAtomStore(db)) as store:
        original, = store.list_atoms()
        assert original.source_refs[0].message_id is None

    appended = import_records(archive, db, [anonymous_mapping(EVIDENCE, second, "OK")])
    assert appended.ok, appended.error_message
    with closing(SqliteAtomStore(db)) as store:
        assert store.get_atom(original.atom_id) == original
        assert {a.canonical_text for a in store.list_atoms()} == {EVIDENCE, second}
        for i, text in enumerate((EVIDENCE, second)):
            raw = store.fetch_literal_turn("chat", None, sequence_index=i)
            assert raw.message_id is None and raw.quote_text == text

    uncited_edit = import_records(archive, db, [anonymous_mapping(EVIDENCE, second, "Sure")])
    assert uncited_edit.ok, uncited_edit.error_message
    with closing(SqliteAtomStore(db)) as store:
        assert store.fetch_literal_turn("chat", None, sequence_index=2).quote_text == "Sure"

    for edited in [(EDITED, second), (EVIDENCE, "  " + second)]:
        before = db.read_bytes()
        rejected = import_records(archive, db, [anonymous_mapping(*edited)])
        assert rejected.error_code == "INGEST_FAILURE"
        assert rejected.counters.conversations_imported == 0
        assert db.read_bytes() == before


def test_anonymous_missing_raw_citation_rejects_unrelated_backfill(tmp_path):
    archive, db = tmp_path / "archive.json", tmp_path / "store.sqlite"
    config = default_config()
    sidecar = replace(config.retrieval.raw_context_sidecar, write_enabled=False)
    config = replace(config, retrieval=replace(config.retrieval, raw_context_sidecar=sidecar))
    assert import_records(archive, db, [anonymous_mapping(EVIDENCE)], config=config).ok
    before = db.read_bytes()
    rejected = import_records(archive, db, [anonymous_mapping("", EDITED)])
    assert rejected.error_code == "INGEST_FAILURE"
    assert rejected.counters.conversations_imported == 0
    assert db.read_bytes() == before


def test_timestamp_replay_keeps_each_possible_anonymous_passage_protected(tmp_path):
    archive, db = tmp_path / "archive.json", tmp_path / "store.sqlite"
    assert import_records(archive, db, [anonymous_mapping(EVIDENCE)]).ok
    replay = anonymous_mapping(EVIDENCE, EVIDENCE)
    first = replay["mapping"]["0"]["message"]
    first["time"] = "2026-04-09T00:00:00Z"
    assert import_records(archive, db, [replay]).ok
    with closing(SqliteAtomStore(db)) as store:
        old = store.fetch_literal_turn("chat", None, sequence_index=0)
        duplicate = store.fetch_literal_turn("chat", None, sequence_index=1)
        assert old.quote_text == duplicate.quote_text == EVIDENCE
        assert old.timestamp < duplicate.timestamp

    before = db.read_bytes()
    first["text"] = EDITED
    report = import_records(archive, db, [replay])
    assert report.error_code == "INGEST_FAILURE"
    assert db.read_bytes() == before


@pytest.mark.parametrize("replacement", ["ale", "tea"])
def test_anonymous_case_variant_citation_remains_protected_after_reinforcement(tmp_path, replacement):
    archive, db = tmp_path / "archive.json", tmp_path / "store.sqlite"
    variant = EVIDENCE.replace("tea", "Tea")
    first = anonymous_mapping(EVIDENCE)
    first["id"] = "other"
    assert import_records(archive, db, [first]).ok
    records = anonymous_mapping("OK", variant)
    records["mapping"]["1"]["message"]["time"] = "2026-04-11T00:00:00Z"
    replay = anonymous_mapping(EVIDENCE, variant)
    replay["mapping"]["1"]["message"]["time"] = "2026-04-11T00:00:00Z"
    assert import_records(archive, db, [records, replay]).ok
    with closing(SqliteAtomStore(db)) as store:
        atom, = store.list_atoms()
        assert atom.canonical_text == EVIDENCE
        assert len(atom.source_refs) == 2
        assert store.fetch_literal_turn("chat", None, sequence_index=1).quote_text == variant

    before = db.read_bytes()
    replay["mapping"]["1"]["message"]["text"] = variant.replace("Tea", replacement)
    report = import_records(archive, db, [replay])
    assert report.error_code == "INGEST_FAILURE"
    assert db.read_bytes() == before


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
