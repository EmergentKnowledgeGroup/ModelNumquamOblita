import json
from pathlib import Path

from tools.run_longmemeval_source_recall import cached_companion, reader_request, sanitized_export
from engine.retrieval.source_reference_selector import digest, encoded


def test_sanitized_export_and_reader_wire():
    original = {
        "question": "Which color?", "question_date": "2024/01/03 (Wed) 15:30",
        "haystack_dates": ["2024/01/01 (Mon) 09:00"],
        "haystack_sessions": [[{"role": "user", "content": "  Café blue.  ", "has_answer": True}]],
        "answer": "private-label", "haystack_session_ids": ["private-id"],
    }
    export = sanitized_export(original)
    assert "private" not in json.dumps(export) and "has_answer" not in json.dumps(export)
    [conversation] = export["conversations"]
    [turn] = conversation["messages"]
    assert conversation["id"] == "case::conversation_0000"
    assert turn["id"] == "case:conversation_0000:m0000" and turn["text"] == "Café blue."
    wire = reader_request(export, ["Conversation 1 (date: 2024-01-01T09:00:00+00:00):\nuser: Café blue."])
    assert "Café blue.".encode() in wire
    body = json.loads(wire)
    assert body["messages"] == [{"role": "user", "content": "As of 2024-01-03T15:30:00+00:00: Which color?"}]
    assert body["system"].endswith("user: Café blue.")
    assert body["model"] == "claude-haiku-5-5" and body["max_tokens"] == 8192


def test_callback_reuses_native_cache_shape(tmp_path: Path):
    envelope = {"stage": "reduce", "request": {"example": "synthetic"}}
    calls = []

    def responder(request):
        calls.append(request)
        return {"picks": []}

    callback = cached_companion(tmp_path, responder)
    assert callback(envelope) == callback(envelope) == {"picks": []}
    assert calls == [envelope]
    key = digest(encoded(envelope))
    path = tmp_path / "source-v2" / "handles" / "reduce" / "cache" / (key + ".json")
    assert json.loads(path.read_bytes()) == {"key": key, "answer": {"picks": []}}
