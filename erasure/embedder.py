"""Text embedder.

EMBEDDER=hash (default): deterministic hashed unigrams + bigrams, 256 dimensions, L2-normalised.
    Needs no model download; used by the zero-setup demo.
EMBEDDER=minilm: the neural sentence-embedding model all-MiniLM-L6-v2 (sentence-transformers,
    384 dimensions, normalised), loaded from the local Hugging Face cache (offline).

DIM is fixed when this module is imported, so set EMBEDDER before importing the package.
"""
import hashlib
import os
import re

import numpy as np

MODEL = os.getenv("EMBEDDER", "hash").lower()
DIM = 384 if MODEL == "minilm" else 256
_model = None


def _hash_embed(text):
    toks = re.findall(r"[a-z0-9]+", text.lower())
    feats = toks + [a + "_" + b for a, b in zip(toks, toks[1:])]
    v = np.zeros(256, dtype=np.float32)
    for f in feats:
        h = int(hashlib.md5(f.encode()).hexdigest(), 16)
        v[h % 256] += 1.0 if (h >> 8) & 1 else -1.0
    n = np.linalg.norm(v)
    return v / n if n else v


def _minilm():
    global _model
    if _model is None:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")      # use the cached model, no network
        import torch
        from sentence_transformers import SentenceTransformer
        dev = "mps" if torch.backends.mps.is_available() else "cpu"
        _model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2", device=dev)
    return _model


def embed_many(texts):
    """Embeddings for a list of texts, as a float32 array of shape (len(texts), DIM)."""
    texts = list(texts)
    if MODEL == "minilm":
        return _minilm().encode(texts, batch_size=256, normalize_embeddings=True,
                                convert_to_numpy=True, show_progress_bar=False).astype(np.float32)
    return np.stack([_hash_embed(t) for t in texts]) if texts else np.zeros((0, DIM), np.float32)


def embed(text):
    return embed_many([text])[0]
