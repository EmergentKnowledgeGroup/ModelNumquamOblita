"""Optional local-cache source reference selection. No provider or network client."""

from datetime import datetime
from types import SimpleNamespace
from itertools import groupby
from pathlib import Path
import json
import os
from .precap_source import SYSTEM, LIMIT_BYTES, records, request, encoded, digest
from ..memory import AtomStatus


def partition(recs, fits):
    packets = []
    current = []
    for _, source in groupby(recs, key=lambda r: r["source"]):
        group = list(source)
        if fits(current + group):
            current.extend(group)
            continue
        if current:
            packets.append(current)
        current = []
        if fits(group):
            current = group
            continue
        for record in group:
            if not fits([record]):
                return None
            if current and not fits(current + [record]):
                packets.append(current)
                current = []
            current.append(record)
    if current:
        packets.append(current)
    assert [r for packet in packets for r in packet] == recs
    return packets


TAIL = 'Return only a JSON object with "picks", an ordered list of at most five objects, each with integer "n" and "quote" copied verbatim in full from that numbered passage. Do not answer the question.'
assert SYSTEM.endswith(TAIL)
HANDLE_SYSTEM = (
    SYSTEM[: -len(TAIL)]
    + 'Return only a JSON object with "picks", an ordered list of at most five original passage handles copied exactly from the given "h" fields. Do not echo, shorten, rewrite, or generate evidence text. Do not answer the question.'
)
FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {"picks": {"type": "array", "items": {"type": "string"}}},
        "required": ["picks"],
        "additionalProperties": False,
    },
}


def eligible(store, when):
    fresh = SimpleNamespace(
        prepared=[SimpleNamespace(atom=a) for a in store.list_atoms()]
    )
    return [
        r
        for r in records(fresh, store)
        if r["date"] and datetime.fromisoformat(r["date"]) <= when
    ]


def bindings(question, when, full, group, stage, part):
    archive = digest(encoded(full))
    packet = digest(encoded(group))
    identity = dict(
        archive=archive,
        packet=packet,
        question=question,
        as_of=when.isoformat(),
        stage=stage,
        part=part,
    )
    handles = [
        "h" + digest(encoded(dict(context=identity, record=r)))[:20] for r in group
    ]
    if len(handles) != len(set(handles)):
        raise ValueError("handle collision")
    return identity, dict(zip(handles, group))


def wire(arm, question, when, full, group, stage, part):
    body = request(question, when, group)
    if arm == "verbatim":
        return body
    assert arm == "handles"
    _, mapping = bindings(question, when, full, group, stage, part)
    data = json.loads(body["messages"][0]["content"])
    ids = list(mapping)
    for conversation in data["conversations"]:
        for r in conversation:
            r["h"] = ids[r.pop("n") - 1]
    body["messages"][0]["content"] = encoded(data).decode()
    body["system"] = HANDLE_SYSTEM
    body["output_config"]["format"] = FORMAT
    return body


def source_manifest(rows):
    """Keep store-local atom identifiers out of original-source cache material."""
    originals = []
    owners = {}
    for row in rows:
        original = {field: value for field, value in row.items() if field != "atom"}
        key = encoded(original)
        if key in owners:
            if owners[key] != row["atom"]:
                raise ValueError("original has multiple active atom owners")
            continue
        originals.append(original)
        owners[key] = row["atom"]
    return originals, owners


def resolve_original(answer, question, when, full, group, stage, part, store, owners):
    if not isinstance(answer, dict) or set(answer) != {"picks"}:
        return None
    picks = answer["picks"]
    if (
        not isinstance(picks, list)
        or len(picks) > 5
        or any(type(h) is not str for h in picks)
    ):
        return None
    _, mapping = bindings(question, when, full, group, stage, part)
    if len(set(picks)) != len(picks) or any(h not in mapping for h in picks):
        return None
    # Re-read all active original spans from this store, including raw attribution
    # and exact quote bytes. Reject a local owner change during this operation.
    atoms = store.list_atoms()
    current = SimpleNamespace(prepared=[SimpleNamespace(atom=atom) for atom in atoms])
    fresh, fresh_owners = source_manifest(
        [
            row
            for row in records(current, store)
            if row["date"] and datetime.fromisoformat(row["date"]) <= when
        ]
    )
    if fresh != full or fresh_owners != owners:
        return None
    chosen = [mapping[h] for h in picks]
    coordinates = {
        (r["source"], r["msg"], r["start"], r["end"], r["date"]) for r in chosen
    }
    for atom in atoms:
        if atom.status is AtomStatus.ACTIVE:
            continue
        for ref in atom.source_refs:
            coordinate = (
                ref.source_id,
                ref.message_id,
                ref.span_start,
                ref.span_end,
                ref.timestamp.isoformat() if ref.timestamp else None,
            )
            if coordinate in coordinates:
                return None
    return chosen


class Selector:
    def __init__(self, folder=None, *, companion=None):
        if companion is not None and not callable(companion):
            raise TypeError(
                "source reference companion must be an explicitly supplied callable"
            )
        self.version = os.environ.get("MNO_SOURCE_REFERENCE_VERSION", "source-v2")
        if self.version != "source-v2":
            raise ValueError("source reference version must be source-v2")
        self.folder = (
            Path(folder) / self.version / "handles" if folder is not None else None
        )
        self.trace = {}
        self.companion = companion

    def nominate(self, question, when, native_cache, store, protected):
        self.trace = dict(status="protected", selected=[], packets=[])
        if protected:
            return []
        try:
            full = records(native_cache, store)
            recs = [
                r
                for r in full
                if r["date"] and datetime.fromisoformat(r["date"]) <= when
            ]
            self.trace["unavailable_at_clock"] = len(full) - len(recs)
            if not recs:
                self.trace["status"] = "empty_archive"
                return []
            recs, owners = source_manifest(recs)
            archive = digest(encoded(recs))
            self.trace.update(
                manifest=archive,
                records=len(recs),
                sources=len({r["source"] for r in recs}),
            )

            def fits(group):
                return all(
                    len(encoded(wire(a, question, when, recs, group, "first", 0)))
                    <= LIMIT_BYTES
                    for a in ("verbatim", "handles")
                )

            packets = partition(recs, fits)
            if packets is None:
                self.trace["status"] = "oversize_record"
                return []

            def ask(stage, group, part):
                body = wire("handles", question, when, recs, group, stage, part)
                envelope = dict(
                    archive_sha=archive,
                    manifest_sha=digest(encoded(group)),
                    stage=stage,
                    part=part,
                    arm="handles",
                    request=body,
                    reference_version=self.version,
                )
                key = digest(encoded(envelope))
                item = dict(
                    stage=stage,
                    part=part,
                    key=key,
                    records=len(group),
                    wire_bytes=len(encoded(body)),
                )
                self.trace["packets"].append(item)
                if len(encoded(body)) > LIMIT_BYTES:
                    item["status"] = "oversize"
                    return None
                if self.companion is not None:
                    try:
                        # Detached envelope: the callback cannot mutate the live binding.
                        answer = self.companion(json.loads(encoded(envelope)))
                    except Exception:
                        item["status"] = "error"
                        return None
                    cached = dict(key=key, answer=answer)
                else:
                    cache = self.folder / stage / "cache" / (key + ".json")
                    if not cache.exists():
                        item["status"] = "missing"
                        return None
                    cached = json.loads(cache.read_bytes())
                if not isinstance(cached, dict) or cached.get("key") != key:
                    item["status"] = "invalid"
                    return None
                picks = resolve_original(
                    cached.get("answer"),
                    question,
                    when,
                    recs,
                    group,
                    stage,
                    part,
                    store,
                    owners,
                )
                item["status"] = "invalid" if picks is None else "valid"
                if picks is not None:
                    item["picks"] = picks
                return picks

            first = [ask("first", g, i) for i, g in enumerate(packets)]
            if any(p is None for p in first):
                self.trace["status"] = "first_fallback"
                return []
            selected = [r for p in first for r in p]
            if len(selected) > 5:
                chosen = {encoded(r) for r in selected}
                group = [r for r in recs if encoded(r) in chosen]
                selected = ask("reduce", group, 0)
                if selected is None:
                    self.trace["status"] = "reduce_fallback"
                    return []
            self.trace.update(
                status="applied" if selected else "abstain", selected=selected
            )
            return list(dict.fromkeys(owners[encoded(r)] for r in selected))
        except (ValueError, KeyError, TypeError, OSError):
            self.trace["status"] = "unavailable"
            return []

    @classmethod
    def environment(cls):
        folder = os.environ.get("MNO_SOURCE_REFERENCE_DIR")
        if not folder:
            return None
        return cls(folder)
