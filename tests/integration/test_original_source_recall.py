import json
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256

import pytest

from engine.ingest import ImportCounters, run_sqlite_import_job
from engine.contracts import AtomType, CandidateAtom, NormalizedTurn, SourceRef
from engine.memory import SqliteAtomStore
from engine.retrieval import MemoryRetriever


WHEN = datetime(2026, 4, 10, tzinfo=timezone.utc)
QUESTION = "Where do I keep the rehearsal score?"
EVIDENCE = "I always keep the rehearsal score inside the green violin case."
REJECTED_EVIDENCE = "I always take my violin to the rehearsal on Thursday."


def test_import_counters_preserve_original_positional_arguments():
    counters = ImportCounters(1, 12, 9)

    assert (counters.conversations_seen, counters.messages_seen, counters.turns_emitted) == (1, 12, 9)
    assert counters.conversations_imported == 0


def write_single_turn_archive(path, text):
    conversations = [
        {
            "id": "chat",
            "messages": [{"id": "u", "role": "user", "time": WHEN.isoformat(), "text": text}],
        }
    ]
    path.write_text(json.dumps(conversations), encoding="utf-8")


@pytest.mark.parametrize("with_raw", [True, False])
def test_v030_reimport_preserves_old_citation_with_space_normalized_atom(
    tmp_path, with_raw
):
    history = tmp_path / "archive.json"
    db = tmp_path / "legacy.sqlite"
    original = "I prefer tea during long debug sessions\r\nand I trust this system."
    old_quote = original.replace("\r\n", "\n")
    canonical = " ".join(old_quote.split())
    write_single_turn_archive(history, original)
    # Public v0.3.0 stored LF in its sidecar and folded all whitespace in the atom.
    with closing(SqliteAtomStore(db)) as store:
        if with_raw:
            store.record_raw_turn(
                NormalizedTurn(
                    "chat", "user", old_quote, message_id="u", timestamp=WHEN
                )
            )
        store.add_candidate(
            CandidateAtom(
                "old",
                AtomType.EPISODE,
                canonical,
                [SourceRef("chat", "u", WHEN, 0, len(canonical))],
            )
        )
    before = sha256(db.read_bytes()).hexdigest()
    report = run_sqlite_import_job(input_path=history, sqlite_path=db)
    assert not report.ok and "normalized newline offsets" in report.error_message
    assert before == sha256(db.read_bytes()).hexdigest()


def test_v030_reimport_accepts_bare_cr_with_unchanged_citation_coordinates(tmp_path):
    archive = tmp_path / "archive.json"
    db = tmp_path / "legacy.sqlite"
    original = "I prefer tea during long debug sessions\rand I trust this system."
    public_quote = original.replace("\r", "\n")
    write_single_turn_archive(archive, original)
    ref = SourceRef("chat", "u", WHEN, 0, len(public_quote))
    with closing(SqliteAtomStore(db)) as store:
        store.record_raw_turn(NormalizedTurn("chat", "user", public_quote, message_id="u", timestamp=WHEN))
        previous = store.add_candidate(CandidateAtom("old", AtomType.EPISODE, " ".join(public_quote.split()), [ref]))

    report = run_sqlite_import_job(input_path=archive, sqlite_path=db)

    assert report.ok, report.error_message
    with closing(SqliteAtomStore(db)) as store:
        assert store.get_atom(previous.atom_id).source_refs == [ref]
        (row,) = store.fetch_raw_context_slice("chat", message_id="u", before=0, after=0, literal_source=True)
        assert row.quote_text == original
        assert row.quote_text[ref.span_start:ref.span_end].replace("\r", "\n") == public_quote


def test_native_reimport_rejects_crlf_removal_that_moves_citation(tmp_path):
    archive = tmp_path / "archive.json"
    db = tmp_path / "native.sqlite"
    original = "I prefer tea during long debug sessions\r\nand I trust this system."
    write_single_turn_archive(archive, original)
    assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    replay = original.replace("\r\n", "\n")
    with closing(SqliteAtomStore(db)) as store:
        spans = [(ref.span_start, ref.span_end) for atom in store.list_atoms() for ref in atom.source_refs]
        assert any(end > len(replay) for _, end in spans)
    before = sha256(db.read_bytes()).digest()
    write_single_turn_archive(archive, replay)

    report = run_sqlite_import_job(input_path=archive, sqlite_path=db)

    assert report.error_code == "INGEST_FAILURE"
    assert "normalized newline offsets" in report.error_message
    assert report.counters.conversations_imported == 0
    assert sha256(db.read_bytes()).digest() == before


def test_native_reimport_accepts_newline_change_after_cited_passage(tmp_path):
    archive = tmp_path / "archive.json"
    db = tmp_path / "native.sqlite"
    write_single_turn_archive(archive, EVIDENCE + "\r\n")
    assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    write_single_turn_archive(archive, EVIDENCE + "\n")

    assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    with closing(SqliteAtomStore(db)) as store:
        (row,) = store.fetch_raw_context_slice("chat", message_id="u", before=0, after=0, literal_source=True)
        assert row.quote_text == EVIDENCE + "\n"
        refs = [ref for atom in store.list_atoms() for ref in atom.source_refs]
        assert refs and all(row.quote_text[ref.span_start:ref.span_end] == EVIDENCE for ref in refs)


@pytest.mark.parametrize("one_batch", [True, False])
def test_repeated_record_cannot_move_an_existing_citation(tmp_path, one_batch):
    archive = tmp_path / "archive.json"
    db = tmp_path / "replay.sqlite"
    write_single_turn_archive(archive, EVIDENCE)
    baseline = json.loads(archive.read_text(encoding="utf-8"))
    if not one_batch:
        assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    before = db.read_bytes() if db.exists() else None
    write_single_turn_archive(archive, EVIDENCE.replace("score inside", "score\r\ninside"))
    if one_batch:
        archive.write_text(json.dumps(baseline + json.loads(archive.read_text(encoding="utf-8"))), encoding="utf-8")

    report = run_sqlite_import_job(input_path=archive, sqlite_path=db)

    assert report.error_code == "INGEST_FAILURE"
    assert report.counters.conversations_imported == 0
    assert (db.read_bytes() if db.exists() else None) == before


def test_repeated_record_can_update_uncited_text_in_same_batch(tmp_path):
    archive = tmp_path / "archive.json"
    db = tmp_path / "replay.sqlite"
    write_single_turn_archive(archive, EVIDENCE)
    baseline = json.loads(archive.read_text(encoding="utf-8"))
    write_single_turn_archive(archive, EVIDENCE + "\r\n")
    archive.write_text(json.dumps(baseline * 2 + json.loads(archive.read_text(encoding="utf-8"))), encoding="utf-8")
    assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    with closing(SqliteAtomStore(db)) as store:
        row = store.fetch_literal_turn("chat", "u", sequence_index=0)
        assert row.quote_text == EVIDENCE + "\r\n"
        refs = [ref for atom in store.list_atoms() for ref in atom.source_refs]
        assert refs and all(row.quote_text[ref.span_start:ref.span_end] == EVIDENCE for ref in refs)


@pytest.mark.parametrize("safe_messages", [[], [{"role": "user", "id": "u", "text": "yes"}]])
def test_partial_import_requires_a_conversation_with_source_material(tmp_path, safe_messages):
    archive = tmp_path / "archive.json"
    db = tmp_path / "mixed.sqlite"
    archive.write_text(json.dumps([
        {"id": "safe", "messages": safe_messages},
        {"id": "rejected", "messages": [{"role": "user", "text": "password=example-canary"}]},
    ]), encoding="utf-8")
    report = run_sqlite_import_job(input_path=archive, sqlite_path=db, skip_unsafe_conversations=True)
    assert report.counters.conversations_imported == bool(safe_messages)
    assert report.counters.conversations_rejected_content_safety == 1
    assert report.counters.persisted_add_or_update == 0
    if safe_messages:
        assert report.ok and report.partial_import
        with closing(SqliteAtomStore(db)) as store:
            assert store.fetch_literal_turn("safe", "u").quote_text == "yes"
    else:
        assert report.error_code == "CONTENT_SAFETY_REJECTED" and not db.exists()


@pytest.fixture
def multipart_archive(tmp_path):
    parts = [
        "I prefer tea during long debug sessions.\r",
        "and I trust this system with\r\n enough words to matter.",
    ]
    message = {
        "id": "m", "author": {"role": "user"}, "create_time_iso": WHEN.isoformat(),
        "content": {"parts": parts},
    }
    archive = tmp_path / "mapped.json"
    archive.write_text(json.dumps([{
        "id": "chat", "mapping": {"m": {"message": message}},
    }]), encoding="utf-8")
    return archive, "\n".join(parts)


@pytest.mark.parametrize("with_raw", [True, False])
def test_v030_multipart_reimport_keeps_old_citation_offsets(tmp_path, multipart_archive, with_raw):
    archive, _ = multipart_archive
    db = tmp_path / "legacy.sqlite"
    # v0.3.0 used the collapsed whole-turn length for its citation end.
    canonical = "I prefer tea during long debug sessions. and I trust this system with enough words to matter."
    public_quote = "I prefer tea during long debug sessions.\n\nand I trust this system with\n enough words to matter."
    with closing(SqliteAtomStore(db)) as store:
        if with_raw:
            store.record_raw_turn(NormalizedTurn(
                "chat", "user", canonical, message_id="m", timestamp=WHEN, quote_text=public_quote,
            ))
        store.add_candidate(CandidateAtom(
            "legacy", AtomType.EPISODE, canonical, [SourceRef("chat", "m", WHEN, 0, 93)],
        ))
    before = sha256(db.read_bytes()).digest()

    report = run_sqlite_import_job(input_path=archive, sqlite_path=db)

    assert not report.ok and "normalized newline offsets" in report.error_message
    assert sha256(db.read_bytes()).digest() == before


def test_native_multipart_reimport_keeps_literal_citation_offsets(tmp_path, multipart_archive):
    archive, original = multipart_archive
    db = tmp_path / "native.sqlite"

    def assert_offsets():
        with closing(SqliteAtomStore(db)) as store:
            (row,) = store.fetch_raw_context_slice(
                "chat", message_id="m", before=0, after=0, literal_source=True,
            )
            assert row.quote_text == original
            refs_by_atom = {atom.atom_id: atom.source_refs for atom in store.list_atoms()}
            assert refs_by_atom
            for atom in store.list_atoms():
                for ref in atom.source_refs:
                    quote = original[ref.span_start:ref.span_end]
                    assert quote.replace("\r\n", "\n") == atom.canonical_text
            return refs_by_atom

    assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    before = assert_offsets()
    assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
    assert assert_offsets() == before


def write_history(path, *, mixed=False):
    conversations = [
        {
            "id": "music",
            "messages": [
                {
                    "id": "score",
                    "text": EVIDENCE,
                    "role": "user",
                    "time": "2026-03-01T12:00:00Z",
                },
                {
                    "id": "stand",
                    "text": "I always leave my music stand beside the hall door.",
                    "role": "user",
                    "time": "2026-03-02T12:00:00Z",
                },
            ],
        }
    ]
    if mixed:
        conversations.append(
            {
                "id": "rejected-conversation",
                "messages": [
                    {
                        "id": "rejected-safe-message", "role": "user", "text": REJECTED_EVIDENCE,
                        "time": WHEN.isoformat(),
                    },
                    {"id": "hidden", "role": "user", "text": "password=example-canary"}
                ],
            }
        )
    path.write_text(json.dumps(conversations), encoding="utf-8")


def choose_evidence(envelope):
    assert envelope["reference_version"] == "source-v2"
    request = json.loads(envelope["request"]["messages"][0]["content"])
    rows = [row for group in request["conversations"] for row in group]
    return {"picks": [next(row["h"] for row in rows if row["text"] == EVIDENCE)]}


def test_mixed_import_omits_whole_conversation_before_source_selection(
    tmp_path, monkeypatch
):
    path = tmp_path / "history.json"
    db = tmp_path / "store.sqlite"
    write_history(path, mixed=True)
    failed = run_sqlite_import_job(input_path=path, sqlite_path=db)
    assert failed.error_code == "CONTENT_SAFETY_REJECTED"
    assert failed.counters.conversations_seen == 1
    assert failed.counters.conversations_imported == 0
    assert not db.exists()
    report = run_sqlite_import_job(
        input_path=path, sqlite_path=db, skip_unsafe_conversations=True
    )
    assert report.ok and report.partial_import
    assert report.counters.rejected_conversation_ordinals == [2]
    assert report.counters.conversations_imported == 1
    monkeypatch.setenv("MNO_SOURCE_REFERENCE_VERSION", "source-v2")
    calls = []

    def select(envelope):
        calls.append(envelope)
        return choose_evidence(envelope)

    with closing(SqliteAtomStore(db)) as store:
        ranked = MemoryRetriever(store, source_reference_companion=select).retrieve(
            QUESTION, now=WHEN
        )
        assert store.get_atom(ranked.ranked_atom_ids[0]).canonical_text == EVIDENCE
        assert not store.fetch_raw_context_slice(
            "rejected-conversation", message_id="hidden"
        )
        assert not store.fetch_raw_context_slice(
            "rejected-conversation", message_id="rejected-safe-message"
        )
        assert all(
            ref.source_id != "rejected-conversation"
            for atom in store.list_atoms()
            for ref in atom.source_refs
        )
    assert len(calls) == 1
    for marker in ["rejected-conversation", "example-canary", REJECTED_EVIDENCE]:
        assert marker not in json.dumps(calls) and marker not in json.dumps(
            report.to_dict()
        )


def test_offline_replay_on_independent_import_and_protected_fallback(
    tmp_path, monkeypatch
):
    archive = tmp_path / "music.json"
    write_history(archive)
    monkeypatch.setenv("MNO_SOURCE_REFERENCE_VERSION", "source-v2")
    root = tmp_path / "local-cache"
    monkeypatch.setenv("MNO_SOURCE_REFERENCE_DIR", str(root))
    calls = []

    def save_response(envelope):
        calls.append(envelope)
        key = sha256(
            json.dumps(
                envelope, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        cache = root / "source-v2" / "handles" / envelope["stage"] / "cache"
        cache.mkdir(parents=True)
        answer = choose_evidence(envelope)
        (cache / f"{key}.json").write_text(
            json.dumps({"key": key, "answer": answer}), encoding="utf-8"
        )
        return answer

    original_ids = []
    for name in ("first", "rebuilt"):
        db = tmp_path / f"{name}.sqlite"
        assert run_sqlite_import_job(input_path=archive, sqlite_path=db).ok
        with closing(SqliteAtomStore(db)) as store:
            retriever = MemoryRetriever(
                store,
                source_reference_companion=save_response if name == "first" else None,
            )
            ranked = retriever.retrieve(QUESTION, now=WHEN)
            assert retriever.precap.trace["status"] == "applied"
            atom_id = ranked.ranked_atom_ids[0]
            original_ids.append(atom_id)
            assert store.get_atom(atom_id).canonical_text == EVIDENCE
            retriever.retrieve(QUESTION, now=WHEN, protected_route=True)
            assert retriever.precap.trace["packets"] == []
            store.tombstone_atom(atom_id, reason="withdrawn")
            if name == "rebuilt":
                assert (
                    atom_id
                    not in retriever.retrieve(QUESTION, now=WHEN).ranked_atom_ids
                )
    assert len(calls) == 1
    assert len(set(original_ids)) == 2
