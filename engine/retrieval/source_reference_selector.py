"""Optional local-cache source reference selection. No provider or network client."""

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from itertools import groupby
from pathlib import Path
import json
import os
from .precap_source import SYSTEM, LIMIT_BYTES, records, records_for_refs, request, encoded, digest
from ..contracts import SourceRef
from ..memory import AtomStatus, SqliteAtomStore


class _StalePacket(Exception):
    """The source of an outgoing companion packet changed."""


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


def eligible(row, when):
    timestamp = datetime.fromisoformat(row["date"]) if row["date"] else None
    return timestamp is not None and timestamp.utcoffset() is not None and timestamp <= when


def bindings(question, when, archive, group, stage, part):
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


def wire(arm, question, when, archive, group, stage, part):
    body = request(question, when, group)
    if arm == "verbatim":
        return body
    assert arm == "handles"
    _, mapping = bindings(question, when, archive, group, stage, part)
    data = json.loads(body["messages"][0]["content"])
    ids = list(mapping)
    for conversation in data["conversations"]:
        for r in conversation:
            r["h"] = ids[r.pop("n") - 1]
    body["messages"][0]["content"] = encoded(data).decode()
    body["system"] = HANDLE_SYSTEM
    body["output_config"]["format"] = FORMAT
    return body


def source_manifest(rows, withdrawn):
    """Keep store-local atom identifiers out of original-source cache material."""
    originals = []
    owners = {}
    for row in rows:
        if withdrawn and coordinate(source_ref(row)) in withdrawn:
            continue
        original = {field: value for field, value in row.items() if field != "atom"}
        key = encoded(original)
        if key in owners:
            if owners[key] != row["atom"]:
                raise ValueError("original has multiple active atom owners")
            continue
        originals.append(original)
        owners[key] = row["atom"]
    return originals, owners


def resolve_original(answer, question, when, archive, group, stage, part):
    if not isinstance(answer, dict) or set(answer) != {"picks"}:
        return None
    picks = answer["picks"]
    if (
        not isinstance(picks, list)
        or len(picks) > 5
        or any(type(h) is not str for h in picks)
    ):
        return None
    _, mapping = bindings(question, when, archive, group, stage, part)
    if len(set(picks)) != len(picks) or any(h not in mapping for h in picks):
        return None
    return [mapping[h] for h in picks]


def source_ref(row):
    return SourceRef(row["source"], row["msg"], datetime.fromisoformat(row["date"]), row["start"], row["end"])


def coordinate(ref):
    return ref.source_id, ref.message_id, ref.span_start, ref.span_end, ref.timestamp


def withdrawn_coordinates(store):
    if isinstance(store, SqliteAtomStore):
        refs = store.inactive_source_refs()
    else:
        refs = (
            ref for atom in store.list_atoms()
            if atom.status is not AtomStatus.ACTIVE
            for ref in atom.source_refs
        )
    return {coordinate(ref) for ref in refs}


def packet_current(group, store, owners):
    expected_owners = {}
    coordinates = {}
    for row in group:
        key = encoded(row)
        owner = owners[key]
        expected_owners[key] = owner
        coordinates.setdefault(owner, set()).add(coordinate(source_ref(row)))

    # Re-read this packet's owners and literal spans, including withdrawals
    # by a second owner that shares a coordinate with a passage in the packet.
    with store.write_batch() if isinstance(store, SqliteAtomStore) else nullcontext():
        atoms_and_refs = []
        for owner, wanted in coordinates.items():
            try:
                atom = store.get_atom(owner)
            except KeyError:
                return False
            atoms_and_refs.append((atom, [ref for ref in atom.source_refs if coordinate(ref) in wanted]))
        fresh, fresh_owners = source_manifest(
            records_for_refs(atoms_and_refs, store), withdrawn_coordinates(store)
        )
    return fresh == group and fresh_owners == expected_owners


def still_current(when, full, store, owners):
    # Check all replies together before using them or sending them to reduction.
    # Raw-only replacements need not change the native retriever's cache token.
    # SQLite's existing batch uses a deferred transaction. Only reads run in
    # this scope, so atoms and their raw turns share one snapshot in WAL mode.
    with store.write_batch() if isinstance(store, SqliteAtomStore) else nullcontext():
        atoms = store.list_atoms()
        current = SimpleNamespace(prepared=[SimpleNamespace(atom=atom) for atom in atoms])
        fresh, fresh_owners = source_manifest(
            (row for row in records(current, store) if eligible(row, when)), withdrawn_coordinates(store)
        )
    return fresh == full and fresh_owners == owners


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
        trace = dict(status="protected", selected=[], packets=[])
        try:
            if protected:
                return {}
            full = records(native_cache, store)
            recs = [r for r in full if eligible(r, when)]
            trace["unavailable_at_clock"] = len(full) - len(recs)
            recs, owners = source_manifest(recs, withdrawn_coordinates(store))
            if not recs:
                trace["status"] = "empty_archive"
                return {}
            archive = digest(encoded(recs))
            trace.update(
                manifest=archive,
                records=len(recs),
                sources=len({r["source"] for r in recs}),
            )

            def fits(group):
                return all(
                    len(encoded(wire(a, question, when, archive, group, "first", 0)))
                    <= LIMIT_BYTES
                    for a in ("verbatim", "handles")
                )

            packets = partition(recs, fits)
            if packets is None:
                trace["status"] = "oversize_record"
                return {}

            def ask(stage, group, part):
                body = wire("handles", question, when, archive, group, stage, part)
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
                trace["packets"].append(item)
                if len(encoded(body)) > LIMIT_BYTES:
                    item["status"] = "oversize"
                    return None
                if self.companion is not None:
                    if not packet_current(group, store, owners):
                        item["status"] = "stale"
                        raise _StalePacket(stage)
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
                    archive,
                    group,
                    stage,
                    part,
                )
                item["status"] = "invalid" if picks is None else "valid"
                if picks is not None:
                    item["picks"] = picks
                return picks

            first = []
            for i, group in enumerate(packets):
                first.append(ask("first", group, i))
            if any(p is None for p in first):
                trace["status"] = "first_fallback"
                return {}
            selected = [r for p in first for r in p]
            if selected and not still_current(when, recs, store, owners):
                trace["status"] = "first_fallback"
                return {}
            if len(selected) > 5:
                chosen = {encoded(r) for r in selected}
                group = [r for r in recs if encoded(r) in chosen]
                selected = ask("reduce", group, 0)
                if selected is None or (selected and not still_current(when, recs, store, owners)):
                    trace["status"] = "reduce_fallback"
                    return {}
            trace.update(
                status="applied" if selected else "abstain", selected=selected
            )
            nominations = {}
            for r in selected:
                nominations.setdefault(owners[encoded(r)], []).append(source_ref(r))
            return nominations
        except _StalePacket as exc:
            trace["status"] = f"{exc}_fallback"
            return {}
        except (ValueError, KeyError, TypeError, OSError):
            trace["status"] = "unavailable"
            return {}
        finally:
            self.trace = trace

    @classmethod
    def environment(cls):
        folder = os.environ.get("MNO_SOURCE_REFERENCE_DIR")
        if not folder:
            return None
        return cls(folder)
