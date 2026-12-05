"""Prepare neutral LongMemEval-S reader requests through the public MNO engine."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.request import Request, urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.config import default_config
from engine.continuity import ContinuityBuilder, ContinuityStore
from engine.ingest import ConversationIngestor, run_sqlite_import_job
from engine.memory import SqliteAtomStore
from engine.retrieval import MemoryRetriever
from engine.retrieval.source_reference_selector import digest, encoded


READER_MODEL = "claude-haiku-5-5"
ENCODER_SHA256 = {
    "model_quantized.onnx": "6c9c6101a956d62dfb5e7190c538226c0c5bb9cb27b651234b6df063ee7dbfe4",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
}
INSTRUCTION = ("Answer the user's question using the provided past conversations. "
               "If the information is insufficient, say you do not know. Be concise.")


def benchmark_date(value):
    return datetime.strptime(value, "%Y/%m/%d (%a) %H:%M").replace(tzinfo=timezone.utc)


def sanitized_export(row):
    """Only dates, question, roles and content enter the benchmark import."""
    conversations = []
    for i, (raw_date, session) in enumerate(zip(row["haystack_dates"], row["haystack_sessions"], strict=True)):
        date = benchmark_date(raw_date)
        source = f"conversation_{i:04d}"
        messages = []
        for j, turn in enumerate(t for t in session if isinstance(t, dict)):
            role = str(turn.get("role") or "").strip().lower()
            content = turn.get("content")
            if isinstance(content, list):
                content = "\n".join(str(item).strip() for item in content if str(item).strip())
            text = str(content or "").strip()
            if role in ("user", "assistant") and text:
                messages.append({"id": f"case:{source}:m{j:04d}", "role": role, "text": text,
                                 "time_iso": (date + timedelta(seconds=j)).isoformat()})
        if messages:
            source_id = f"case::{source}"
            conversations.append({"id": source_id, "conversation_id": source_id,
                                  "create_time_iso": date.isoformat(), "messages": messages})
    return {"generated_at": benchmark_date(row["question_date"]).isoformat(), "source": "LongMemEval",
            "question_id": "case", "question": str(row["question"]), "conversations": conversations}


def reader_request(export, blocks):
    history = "\n\n".join(blocks) if blocks else "(none retrieved)"
    body = {"model": READER_MODEL, "output_config": {"effort": "high"}, "max_tokens": 8192,
            "system": INSTRUCTION + "\n\nPast conversations:\n\n" + history,
            "messages": [{"role": "user", "content": f"As of {export['generated_at']}: {export['question']}"}]}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def anthropic_text(body):
    """Explicit network transport for the optional source companion or external reader."""
    request = Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "x-api-key": os.environ["ANTHROPIC_API_KEY"],
    })
    with urlopen(request, timeout=240) as response:
        message = json.load(response)
    text = "\n".join(b["text"] for b in message["content"] if b["type"] == "text").strip()
    if message["model"] != json.loads(body)["model"] or message["stop_reason"] != "end_turn" or not text:
        raise ValueError("Unexpected model or incomplete Messages API response")
    return text


def anthropic_source(envelope):
    return json.loads(anthropic_text(encoded(envelope["request"])))


def cached_companion(case_dir, companion):
    def respond(envelope):
        key = digest(encoded(envelope))
        path = case_dir / "source-v2" / "handles" / envelope["stage"] / "cache" / (key + ".json")
        if path.exists():
            item = json.loads(path.read_bytes())
            if item["key"] != key:
                raise ValueError("Mismatched source cache key")
            return item["answer"]
        path.parent.mkdir(parents=True, exist_ok=True)
        answer = companion(envelope)
        partial = path.with_suffix(".tmp")
        partial.write_bytes(encoded({"key": key, "answer": answer}))
        partial.replace(path)
        return answer
    return respond


def stored_block(store, conversation, number):
    admitted_ids = {turn.message_id for turn, _ in ConversationIngestor().iter_turns_from_conversation(conversation)
                    if turn is not None}
    messages = [m for m in conversation["messages"] if m["id"] in admitted_ids]
    if not messages:
        raise ValueError("The selected conversation has no admitted messages")
    turns = store.fetch_raw_context_slice(
        conversation["id"], message_id=messages[0]["id"], before=0, after=len(messages),
        max_turns=len(messages), max_chars=sys.maxsize, literal_source=True,
    )
    if [(t.message_id, t.role, t.quote_text) for t in turns] != [
        (m["id"], m["role"], m["text"]) for m in messages
    ]:
        raise ValueError("The selected conversation did not round-trip through SQLite")
    header = f"Conversation {number} (date: {conversation['create_time_iso']}):"
    return "\n".join([header] + [f"{t.role}: {t.quote_text}" for t in turns])


def prepare_case(row, workspace, case_cache, companion):
    export = sanitized_export(row)
    path = workspace / "export.json"
    path.write_text(json.dumps(export, ensure_ascii=False, indent=2), encoding="utf-8")
    db = workspace / "atoms.sqlite3"
    report = run_sqlite_import_job(input_path=path, sqlite_path=db, skip_unsafe_conversations=True)
    if not report.ok and report.error_code != "CONTENT_SAFETY_REJECTED":
        raise RuntimeError(f"Import failed: {report.error_code}")
    ranks, blocks, packets = [], [], []
    status = "import_rejected"
    if report.ok:
        with closing(SqliteAtomStore(db)) as store:
            continuity = ContinuityStore()
            continuity.set_snapshot(ContinuityBuilder().build(store.list_atoms(),
                                    shared_language_keys=store.list_shared_language_keys()))
            os.environ["MNO_SOURCE_REFERENCE_DIR"] = str(case_cache)
            callback = cached_companion(case_cache, companion) if companion else None
            retriever = MemoryRetriever(store, config=default_config(), source_reference_companion=callback)
            result = retriever.retrieve(export["question"], continuity_store=continuity,
                                        now=datetime.fromisoformat(export["generated_at"]))
            trace = retriever.precap.trace
            status = trace.get("status", "no_packets")
            packets = [{k: p[k] for k in ("stage", "key", "status")} for p in trace.get("packets", [])]
            for packet in packets:
                if packet["status"] in ("missing", "error"):
                    raise RuntimeError(f"Unresolved {packet['stage']} source packet {packet['key']} ({packet['status']})")
            if status == "unavailable":
                raise RuntimeError("Native source selection unavailable")
            ranks = list(dict.fromkeys(ref.source_id for scored in result.scored_atoms
                                       for ref in scored.atom.source_refs if ref.source_id))
            conversations = {c["id"]: c for c in export["conversations"]}
            blocks = [stored_block(store, conversations[s], i) for i, s in enumerate(ranks[:5], 1)]
    # Join reference annotations only after import, product retrieval and source readback.
    gold_ids = set(row["answer_session_ids"])
    gold = {f"case::conversation_{i:04d}" for i, sid in enumerate(row["haystack_session_ids"]) if sid in gold_ids}
    if not gold or len(gold) != len(gold_ids):
        raise ValueError("Cannot resolve the reference session IDs for scoring")
    body = reader_request(export, blocks)
    return body, {"ranked_source_ids": ranks, "skipped_ordinals": report.counters.rejected_conversation_ordinals,
                  "selection_status": status, "source_packets": packets, "reader_sha256": digest(body),
                  "all_gold_at_5": gold.issubset(ranks[:5]), "all_gold_at_10": gold.issubset(ranks[:10])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-file", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True, help="New or empty output directory")
    parser.add_argument("--encoder-dir", type=Path, required=True, help="Local BGE ONNX and tokenizer directory")
    parser.add_argument("--source-cache", type=Path, required=True, help="Per-case native source-v2 cache root")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--source-companion", metavar="MODULE:FUNCTION", help="Trusted callback for uncached envelopes")
    mode.add_argument("--anthropic-source", action="store_true", help="Send uncached source packets to Anthropic (paid)")
    parser.add_argument("--limit", type=int, help="Prepare the first N cases")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    for filename, expected in ENCODER_SHA256.items():
        asset = args.encoder_dir / filename
        if not asset.is_file() or digest(asset.read_bytes()) != expected:
            parser.error(f"--encoder-dir needs the pinned {filename} (SHA-256 {expected})")
    if args.out_dir.exists() and any(args.out_dir.iterdir()):
        parser.error("--out-dir must be new or empty")
    companion = anthropic_source if args.anthropic_source else None
    if args.anthropic_source and not os.environ.get("ANTHROPIC_API_KEY"):
        parser.error("--anthropic-source requires ANTHROPIC_API_KEY")
    if args.source_companion:
        module, name = args.source_companion.split(":", 1)
        companion = getattr(import_module(module), name)
        if not callable(companion):
            parser.error("--source-companion must resolve to a callable")
    os.environ.update(MNO_DENSE_MODEL=str(args.encoder_dir.resolve()), MNO_SOURCE_REFERENCE_VERSION="source-v2")
    rows = json.loads(args.data_file.read_bytes())[:args.limit]
    ids = [r["question_id"] for r in rows]
    if not ids or len(set(ids)) != len(ids) or any(not re.fullmatch(r"[A-Za-z0-9_-]+", q) for q in ids):
        parser.error("Expected unique alphanumeric, hyphen or underscore question IDs")
    requests = args.out_dir / "requests"
    requests.mkdir(parents=True)
    with (args.out_dir / "retrieval.jsonl").open("x", encoding="utf-8") as results:
        for i, (qid, row) in enumerate(zip(ids, rows), 1):
            with tempfile.TemporaryDirectory(dir=args.out_dir) as scratch:
                body, summary = prepare_case(row, Path(scratch), args.source_cache / qid, companion)
            (requests / (qid + ".json")).write_bytes(body)
            print(json.dumps({"question_id": qid, **summary}), file=results, flush=True)
            print(f"Prepared {i}/{len(rows)}", flush=True)


if __name__ == "__main__":
    main()
