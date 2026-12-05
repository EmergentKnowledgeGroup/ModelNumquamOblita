"""Optional fixed local passage encoder for ranking already-admitted evidence."""

from functools import lru_cache
from pathlib import Path
import logging
import os

from ..memory import AtomStatus


class PassageEncoder:
    def __init__(self, folder):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.model = ort.InferenceSession(
            str(folder / "model_quantized.onnx"),
            options,
            providers=["CPUExecutionProvider"],
        )

    def encode(self, text):
        encoded = self.tokenizer.encode(text)
        feeds = {
            k: self.np.asarray([values], dtype=self.np.int64)
            for k, values in (
                ("input_ids", encoded.ids),
                ("attention_mask", encoded.attention_mask),
                ("token_type_ids", encoded.type_ids),
            )
        }
        vec = self.model.run(["last_hidden_state"], feeds)[0][0, 0].copy()
        return vec / max(float(self.np.linalg.norm(vec)), 1e-12)


@lru_cache(maxsize=1)
def _encoder(root):
    return PassageEncoder(Path(root))


def _passages(root, encoder, cache, vectors):
    passages = []
    for item in cache.prepared:
        atom = item.atom
        if atom.status is not AtomStatus.ACTIVE or not atom.source_refs:
            continue
        key = (root, atom.canonical_text)
        vector = vectors.get(key)
        if vector is None:
            vector = encoder.encode(atom.canonical_text)
            vectors[key] = vector
        passages.append((atom, vector))
    return passages


def retain_dense_vectors(vectors, atoms):
    if vectors:
        root = os.environ.get("MNO_DENSE_MODEL")
        active = {(root, atom.canonical_text) for atom in atoms if atom.status is AtomStatus.ACTIVE and atom.source_refs}
        for stale in vectors.keys() - active:
            del vectors[stale]


def prewarm_dense(cache, vectors):
    root = os.environ.get("MNO_DENSE_MODEL")
    if root:
        try:
            _passages(root, _encoder(root), cache, vectors)
        except Exception as exc:
            logging.getLogger(__name__).warning("Dense prewarm unavailable (%s)", type(exc).__name__)


def dense_ranks(query, cache, vectors, limit, stable_key):
    root = os.environ.get("MNO_DENSE_MODEL")
    if not root:
        return []
    try:
        encoder = _encoder(root)
        query_vector = encoder.encode("Represent this sentence for searching relevant passages: " + query)
        scores = [
            (float(query_vector @ vector), stable_key(atom, atom.atom_id), atom.atom_id)
            for atom, vector in _passages(root, encoder, cache, vectors)
        ]
    except Exception as exc:
        # Optional runtimes have their own exception types. Report the class
        # without logging a query, a passage, or a model-specific error payload.
        logging.getLogger(__name__).warning("Dense retrieval unavailable (%s)", type(exc).__name__)
        return []
    scores.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in scores[:limit]]


def fuse_ranks(primary, secondary, constant):
    """Equal-vote reciprocal rank fusion; relevance ordering does not certify claims."""
    if not secondary:
        return primary
    combined = {atom_id: 1 / (constant + i) for i, atom_id in enumerate(primary, 1)}
    for i, atom_id in enumerate(secondary, 1):
        combined[atom_id] = combined.get(atom_id, 0) + 1 / (constant + i)
    return sorted(combined, key=combined.get, reverse=True)
