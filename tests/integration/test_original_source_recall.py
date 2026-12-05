import json
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256

import pytest

from engine.ingest import run_sqlite_import_job
from engine.contracts import AtomType, CandidateAtom, NormalizedTurn, SourceRef
from engine.memory import SqliteAtomStore
from engine.retrieval import MemoryRetriever


WHEN = datetime(2026, 4, 10, tzinfo=timezone.utc)
QUESTION = "Where do I keep the rehearsal score?"
EVIDENCE = "I always keep the rehearsal score inside the green violin case."


@pytest.mark.parametrize("with_raw", [True, False])
def test_v030_reimport_preserves_old_citation_with_space_normalized_atom(
    tmp_path, with_raw
):
    history = tmp_path / "archive.json"
    db = tmp_path / "legacy.sqlite"
    original = "I prefer tea during long debug sessions\r\nand I trust this system."
    old_quote = original.replace("\r\n", "\n")
    canonical = " ".join(old_quote.split())
    history.write_text(
        json.dumps(
            [
                {
                    "id": "chat",
                    "messages": [
                        {
                            "id": "u",
                            "role": "user",
                            "time": WHEN.isoformat(),
                            "text": original,
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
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
    assert not run_sqlite_import_job(input_path=path, sqlite_path=db).ok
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
    assert len(calls) == 1
    for marker in ["rejected-conversation", "example-canary"]:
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
