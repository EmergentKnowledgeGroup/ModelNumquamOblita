import json
from contextlib import closing
from datetime import datetime, timezone

from engine.contracts import AtomType, CandidateAtom, NormalizedTurn, SourceRef
from engine.ingest import run_sqlite_import_job
from engine.memory import SqliteAtomStore


def test_reimport_keeps_v030_multiline_full_atom_and_adds_only_new_evidence(tmp_path):
    history = tmp_path / "archive.json"
    db = tmp_path / "store.sqlite"
    first = "I always keep the rehearsal score inside the green violin case."
    second = "I prefer bringing my blue notebook to every Thursday rehearsal."
    text = first + "\n" + second
    canonical = first + " " + second
    timestamp = datetime(2026, 4, 10, tzinfo=timezone.utc)
    original_ref = SourceRef("history", "m1", timestamp, 0, len(canonical))

    # These fields and coordinates are the actual public v0.3.0 import shape.
    with closing(SqliteAtomStore(db)) as store:
        store.record_raw_turn(NormalizedTurn("history", "user", text, message_id="m1", timestamp=timestamp))
        original = store.add_candidate(
            CandidateAtom("legacy", AtomType.ATOMIC_FACT, canonical, [original_ref], entities=["user"], topics=["general"])
        )

    message = {"id": "m1", "time": timestamp.isoformat(), "role": "user", "text": text}
    messages = [message]

    def reimport():
        history.write_text(json.dumps([{"id": "history", "messages": messages}]), encoding="utf-8")
        report = run_sqlite_import_job(input_path=history, sqlite_path=db)
        assert report.ok, report.error_message
        return report.counters.persisted_add_or_update

    assert reimport() == 2
    with closing(SqliteAtomStore(db)) as store:
        atoms = store.list_atoms()
        assert {a.canonical_text for a in atoms} == {canonical, first, second}
        assert store.get_atom(original.atom_id) == original
        assert store.fetch_literal_turn("history", "m1", sequence_index=0).quote_text == text
        for atom in atoms:
            if atom.atom_id != original.atom_id:
                ref, = atom.source_refs
                assert text[ref.span_start:ref.span_end] == atom.canonical_text
    assert reimport() == 0

    messages.append(dict(message, id="m2"))
    assert reimport() == 3
    with closing(SqliteAtomStore(db)) as store:
        new_full, = [a for a in store.list_atoms() if a.canonical_text == text]
        assert new_full.source_refs == [SourceRef("history", "m2", timestamp, 0, len(text))]

