"""
Vector RAG over the tarot meaning corpus.

What this module owns
---------------------
1. Loading the canonical corpus from ``data/tarot_corpus.json``.
2. Embedding each corpus entry through Ollama's ``nomic-embed-text`` and
   persisting the 768-dim float vectors as SQLite BLOBs in the
   ``corpus_embeddings`` table.
3. Retrieving the top-k most relevant entries for a given (card_id,
   orientation, optional question text) combination using cosine
   similarity over the on-disk vectors.

Design choices
--------------
- **No new pip deps.** The transport is stdlib ``urllib``. Vector math
  uses ``numpy`` when present (the conda env we already rely on ships
  with it) and falls back to a pure-Python dot product otherwise so the
  module stays importable in any minimal Python install.
- **Two-stage filter.** Retrieval first restricts to the exact
  ``(card_id, orientation)`` slice of the corpus, then ranks within
  those entries by cosine similarity with the user's question. This
  guarantees the model receives meanings for the *actual* cards in the
  spread, while letting the question steer the angle (career vs
  relationship vs growth, etc).
- **Embedding cache keyed by corpus_hash + entry_hash.** If the corpus
  file changes, the cache key changes and we re-embed. Otherwise
  startup is instant (SQLite read only).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import struct
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:  # numpy is optional but speeds retrieval ~30× for 156 entries
    import numpy as np  # type: ignore
    _HAS_NUMPY = True
except ImportError:  # pragma: no cover - exercised in stdlib-only envs
    _HAS_NUMPY = False


log = logging.getLogger("interpret_rag")


# ── Defaults & constants ──────────────────────────────────────────

DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_OLLAMA_URL = "http://localhost:11434"
EMBED_DIM = 768  # nomic-embed-text outputs 768 floats
EMBED_REQUEST_TIMEOUT_S = 30
DEFAULT_EMBED_BATCH_SIZE = 32
DEFAULT_CORPUS_PATH = Path(__file__).resolve().parent / "data" / "tarot_corpus.json"
_QUERY_EMBED_CACHE_MAX = 256


# ── Errors ────────────────────────────────────────────────────────


class RagError(Exception):
    """Base class for the RAG subsystem."""

    code = "rag_error"


class EmbedBackendDown(RagError):
    code = "embed_backend_down"


class EmbedModelMissing(RagError):
    code = "embed_model_missing"


# ── Data types ────────────────────────────────────────────────────


@dataclass(frozen=True)
class CorpusEntry:
    card_id: int
    zh: str
    en: str
    orientation: str  # 'upright' | 'reversed'
    themes: list[str]
    imagery: str
    situations: dict[str, str]
    keywords: list[str]

    @property
    def entry_key(self) -> str:
        """Stable identifier — survives reordering of the JSON."""
        return f"{self.card_id}:{self.orientation}"

    def embeddable_text(self) -> str:
        """Concatenated text fed to the embedder. Designed so the same
        entry produces a deterministic embedding regardless of insertion
        order in the source JSON.
        """
        parts = [
            f"{self.zh} ({self.en}) {self.orientation}",
            "themes: " + ", ".join(self.themes),
            "imagery: " + self.imagery,
        ]
        for slot, text in self.situations.items():
            parts.append(f"{slot}: {text}")
        parts.append("keywords: " + ", ".join(self.keywords))
        return "\n".join(parts)


@dataclass(frozen=True)
class RetrievedChunk:
    entry: CorpusEntry
    score: float


# ── Corpus loader ─────────────────────────────────────────────────


_CACHE_LOCK = threading.Lock()
_CORPUS_CACHE: dict[
    tuple[Path, int, int], tuple[list[CorpusEntry], dict[str, CorpusEntry], str]
] = {}
_QUERY_EMBED_CACHE: OrderedDict[tuple[str, str, str], list[float]] = OrderedDict()


def clear_caches() -> None:
    """Clear in-memory corpus and query embedding caches."""
    with _CACHE_LOCK:
        _CORPUS_CACHE.clear()
        _QUERY_EMBED_CACHE.clear()


def _load_corpus_bundle(
    path: Path = DEFAULT_CORPUS_PATH,
) -> tuple[list[CorpusEntry], dict[str, CorpusEntry], str]:
    """Load corpus entries, pre-indexed entry_key map, and content signature (cached)."""
    resolved = Path(path).resolve()
    stat = resolved.stat()
    cache_key = (resolved, stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        cached = _CORPUS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise RagError("corpus JSON must be a list")
    entries: list[CorpusEntry] = []
    for row in raw:
        try:
            entries.append(
                CorpusEntry(
                    card_id=int(row["card_id"]),
                    zh=str(row["zh"]),
                    en=str(row["en"]),
                    orientation=str(row["orientation"]),
                    themes=list(row.get("themes") or []),
                    imagery=str(row.get("imagery") or ""),
                    situations=dict(row.get("situations") or {}),
                    keywords=list(row.get("keywords") or []),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RagError(f"invalid corpus row: {row!r}") from exc
    by_key = {e.entry_key: e for e in entries}
    sig = corpus_signature(entries)
    bundle = (entries, by_key, sig)
    with _CACHE_LOCK:
        _CORPUS_CACHE.clear()
        _CORPUS_CACHE[cache_key] = bundle
    return bundle


def load_corpus(path: Path = DEFAULT_CORPUS_PATH) -> list[CorpusEntry]:
    """Load and validate the canonical corpus JSON (cached by path + mtime + size)."""
    entries, _, _ = _load_corpus_bundle(path)
    return list(entries)


def corpus_signature(entries: Iterable[CorpusEntry]) -> str:
    """Stable hash of the corpus content. Used to invalidate the
    embeddings cache if the corpus is regenerated.
    """
    blob = json.dumps(
        [
            [
                e.card_id, e.orientation, e.zh, e.en,
                e.imagery, e.themes, e.situations, e.keywords,
            ]
            for e in entries
        ],
        ensure_ascii=False, sort_keys=False,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


# ── Persistence schema ────────────────────────────────────────────


MIGRATION_SQL = """
CREATE TABLE IF NOT EXISTS corpus_embeddings (
    entry_key   TEXT NOT NULL,
    model       TEXT NOT NULL,
    corpus_sig  TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    vector      BLOB NOT NULL,
    text_hash   TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (entry_key, model)
);
CREATE INDEX IF NOT EXISTS idx_corpus_embeddings_sig
    ON corpus_embeddings(corpus_sig);
"""


def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent schema setup. Called from server.py boot."""
    with conn:
        conn.executescript(MIGRATION_SQL)


# ── Embedding transport ───────────────────────────────────────────


def _post_embed_batch(texts: list[str], *, model: str, url: str) -> list[list[float]]:
    """POST a batch of inputs to Ollama's /api/embed (supports native array input)."""
    if not texts:
        return []
    body = json.dumps({"model": model, "input": texts}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{url.rstrip('/')}/api/embed", data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=EMBED_REQUEST_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        raise EmbedBackendDown(f"embed request failed: {exc}") from exc

    embeddings = payload.get("embeddings")
    if isinstance(embeddings, list) and len(embeddings) == len(texts):
        out: list[list[float]] = []
        for vec in embeddings:
            if not vec:
                raise RagError(f"empty embedding vector in batch response: {payload}")
            if len(vec) != EMBED_DIM:
                log.warning("Embedding has dim=%d, expected %d", len(vec), EMBED_DIM)
            out.append([float(x) for x in vec])
        return out

    msg = payload.get("error") or ""
    if "model" in str(msg).lower() and "not found" in str(msg).lower():
        raise EmbedModelMissing(str(msg))
    if len(texts) == 1:
        vec = payload.get("embedding") or []
        if vec:
            return [[float(x) for x in vec]]
    raise RagError(f"unexpected batch embedding response (expected {len(texts)}): {payload}")


def _post_embed(text: str, *, model: str, url: str) -> list[float]:
    """POST to Ollama's /api/embed. Returns the 768-dim vector."""
    body = json.dumps({"model": model, "input": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{url.rstrip('/')}/api/embed", data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=EMBED_REQUEST_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        raise EmbedBackendDown(f"embed request failed: {exc}") from exc

    embeddings = payload.get("embeddings")
    if embeddings and isinstance(embeddings, list):
        vec = embeddings[0]
    else:
        vec = payload.get("embedding") or []

    if not vec:
        msg = payload.get("error") or "no embedding in response"
        if "model" in str(msg).lower() and "not found" in str(msg).lower():
            raise EmbedModelMissing(str(msg))
        raise RagError(f"empty embedding response: {payload}")

    if len(vec) != EMBED_DIM:
        log.warning("Embedding has dim=%d, expected %d", len(vec), EMBED_DIM)
    return [float(x) for x in vec]


_DEFAULT_POST_EMBED = _post_embed


def _get_query_embedding(question: str, *, model: str, url: str) -> list[float]:
    """Embed a query string with a bounded thread-safe LRU cache.

    Bypasses the cache if ``_post_embed`` has been monkey-patched (tests).
    """
    if _post_embed is not _DEFAULT_POST_EMBED:
        return _post_embed(question, model=model, url=url)

    cache_key = (model, url.rstrip("/"), question.strip())
    with _CACHE_LOCK:
        cached = _QUERY_EMBED_CACHE.get(cache_key)
        if cached is not None:
            _QUERY_EMBED_CACHE.move_to_end(cache_key)
            return cached

    vec = _post_embed(question, model=model, url=url)
    with _CACHE_LOCK:
        _QUERY_EMBED_CACHE[cache_key] = vec
        _QUERY_EMBED_CACHE.move_to_end(cache_key)
        while len(_QUERY_EMBED_CACHE) > _QUERY_EMBED_CACHE_MAX:
            _QUERY_EMBED_CACHE.popitem(last=False)
    return vec


def _pack_vector(vec: list[float]) -> bytes:
    """float32 little-endian, fixed-length — matches NumPy's default
    so unpack works whether or not NumPy is installed."""
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_vector(blob: bytes, dim: int) -> list[float]:
    return list(struct.unpack(f"<{dim}f", blob))


# ── Build / refresh the embedding index ──────────────────────────


def build_index(
    conn: sqlite3.Connection,
    entries: list[CorpusEntry] | None = None,
    *,
    model: str = DEFAULT_EMBED_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    force: bool = False,
    batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
) -> dict:
    """Ensure every corpus entry has an embedding row.

    Uses Ollama's native batch ``/api/embed`` input array + a single SQLite
    transaction to cut indexing time by an order of magnitude, while staying
    compatible with single-entry ``_post_embed`` mocks in unit tests.

    Returns
    -------
    dict with keys ``corpus_sig``, ``model``, ``total``, ``embedded``,
    ``skipped`` — useful for /api/interpret/rag-status.
    """
    from datetime import datetime, timezone

    if entries is None:
        entries, _, sig = _load_corpus_bundle()
    else:
        sig = corpus_signature(entries)

    if not force:
        # Check whether the current sig already has all entries embedded
        cur = conn.execute(
            "SELECT COUNT(*) FROM corpus_embeddings WHERE model = ? AND corpus_sig = ?",
            (model, sig),
        )
        already = cur.fetchone()[0]
        if already == len(entries):
            return {"corpus_sig": sig, "model": model, "total": len(entries),
                    "embedded": 0, "skipped": already}

    existing_hashes: dict[str, str] = {}
    if not force:
        rows = conn.execute(
            "SELECT entry_key, text_hash FROM corpus_embeddings WHERE model = ? AND corpus_sig = ?",
            (model, sig),
        ).fetchall()
        existing_hashes = {row[0]: row[1] for row in rows}

    pending: list[tuple[CorpusEntry, str, str]] = []
    skipped = 0
    for entry in entries:
        text = entry.embeddable_text()
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if not force and existing_hashes.get(entry.entry_key) == text_hash:
            skipped += 1
            continue
        pending.append((entry, text, text_hash))

    if not pending:
        return {"corpus_sig": sig, "model": model, "total": len(entries),
                "embedded": 0, "skipped": skipped}

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows_to_insert: list[tuple] = []
    use_batch = _post_embed is _DEFAULT_POST_EMBED and batch_size > 1 and len(pending) > 1

    if use_batch:
        step = max(1, int(batch_size))
        for start in range(0, len(pending), step):
            chunk = pending[start : start + step]
            texts = [item[1] for item in chunk]
            try:
                vecs = _post_embed_batch(texts, model=model, url=ollama_url)
            except (EmbedBackendDown, EmbedModelMissing):
                raise
            except RagError:
                # Fallback to single-entry calls if an older embed server rejects array input.
                vecs = [_post_embed(t, model=model, url=ollama_url) for t in texts]
            for (entry, _, text_hash), vec in zip(chunk, vecs):
                rows_to_insert.append(
                    (
                        entry.entry_key, model, sig, len(vec),
                        _pack_vector(vec), text_hash, now_iso,
                    )
                )
    else:
        for entry, text, text_hash in pending:
            vec = _post_embed(text, model=model, url=ollama_url)
            rows_to_insert.append(
                (
                    entry.entry_key, model, sig, len(vec),
                    _pack_vector(vec), text_hash, now_iso,
                )
            )

    with conn:
        conn.executemany(
            """INSERT OR REPLACE INTO corpus_embeddings
                   (entry_key, model, corpus_sig, dim, vector, text_hash, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            rows_to_insert,
        )

    return {"corpus_sig": sig, "model": model, "total": len(entries),
            "embedded": len(rows_to_insert), "skipped": skipped}


# ── Retrieval ─────────────────────────────────────────────────────


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity. Uses NumPy if available, otherwise stdlib.
    Returns a scalar in roughly [-1, 1]; 1.0 = identical direction.
    """
    if _HAS_NUMPY:
        va = np.asarray(a, dtype=np.float32)
        vb = np.asarray(b, dtype=np.float32)
        denom = float(np.linalg.norm(va) * np.linalg.norm(vb)) or 1e-12
        return float(np.dot(va, vb)) / denom
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1e-12
    nb = math.sqrt(sum(y * y for y in b)) or 1e-12
    return dot / (na * nb)


def _fetch_entry_blobs(
    conn: sqlite3.Connection,
    entry_keys: list[str],
    *,
    model: str = DEFAULT_EMBED_MODEL,
) -> dict[str, tuple[int, bytes]]:
    if not entry_keys:
        return {}
    placeholders = ",".join("?" * len(entry_keys))
    rows = conn.execute(
        f"""SELECT entry_key, dim, vector
            FROM corpus_embeddings
            WHERE model = ? AND entry_key IN ({placeholders})""",
        (model, *entry_keys),
    ).fetchall()
    return {row[0]: (int(row[1]), row[2]) for row in rows}


def fetch_entry_vectors(
    conn: sqlite3.Connection,
    entry_keys: list[str],
    *,
    model: str = DEFAULT_EMBED_MODEL,
) -> dict[str, list[float]]:
    """Return {entry_key: vector} for the requested keys. Missing keys
    are silently omitted — caller decides how to handle (degraded mode
    or build_index first)."""
    blobs = _fetch_entry_blobs(conn, entry_keys, model=model)
    return {k: _unpack_vector(blob, dim) for k, (dim, blob) in blobs.items()}


def retrieve_for_cards(
    conn: sqlite3.Connection,
    *,
    cards: list[dict],
    question: str | None = None,
    model: str = DEFAULT_EMBED_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    top_k_per_card: int = 1,
) -> list[RetrievedChunk]:
    """Return the most relevant corpus entries for the given spread.

    Logic:
      1. Filter the corpus to the exact (card_id, orientation) entries
         present in the spread. Each card is guaranteed at least one
         matching corpus entry (since we ship 78 × 2 = 156).
      2. If the user supplied a ``question``, embed it once (with LRU cache)
         and rank per-card matches by cosine similarity against the question
         vector. Otherwise we return the single canonical entry for
         each card (top_k_per_card=1) without any embedder call.
    """
    if not cards:
        return []
    _, by_key, _ = _load_corpus_bundle()

    candidates: list[CorpusEntry] = []
    for card in cards:
        raw_cid = card.get("card_id", card.get("cardId"))
        if raw_cid is None:
            continue
        try:
            cid = int(raw_cid)
        except (TypeError, ValueError):
            continue
        is_reversed = bool(card.get("is_reversed", card.get("isReversed", False)))
        orient = "reversed" if is_reversed else "upright"
        entry = by_key.get(f"{cid}:{orient}")
        if entry is not None:
            candidates.append(entry)

    if not candidates:
        return []

    # No question → return canonical entries in spread order.
    if not (question and question.strip()):
        return [RetrievedChunk(entry=e, score=1.0) for e in candidates]

    # Question supplied → rank within candidates using zero-copy float32 views when NumPy is available.
    blobs = _fetch_entry_blobs(conn, [c.entry_key for c in candidates], model=model)
    if not blobs:
        log.info("retrieve_for_cards: no embeddings yet, returning canonical order")
        return [RetrievedChunk(entry=e, score=1.0) for e in candidates]

    q_vec = _get_query_embedding(question, model=model, url=ollama_url)
    scored: list[RetrievedChunk] = []
    if _HAS_NUMPY:
        qv = np.asarray(q_vec, dtype=np.float32)
        q_norm = float(np.linalg.norm(qv)) or 1e-12
        for entry in candidates:
            item = blobs.get(entry.entry_key)
            if item is None:
                scored.append(RetrievedChunk(entry=entry, score=0.0))
                continue
            dim, blob = item
            ev = np.frombuffer(blob, dtype="<f4", count=dim)
            denom = (q_norm * float(np.linalg.norm(ev))) or 1e-12
            scored.append(RetrievedChunk(entry=entry, score=float(np.dot(qv, ev)) / denom))
    else:
        for entry in candidates:
            item = blobs.get(entry.entry_key)
            if item is None:
                scored.append(RetrievedChunk(entry=entry, score=0.0))
                continue
            dim, blob = item
            scored.append(
                RetrievedChunk(entry=entry, score=_cosine(q_vec, _unpack_vector(blob, dim)))
            )

    order = {entry.entry_key: idx for idx, entry in enumerate(candidates)}
    scored.sort(key=lambda r: (-r.score, order[r.entry.entry_key]))

    if top_k_per_card != 1:
        log.debug("top_k_per_card=%d requested; only 1 entry per key exists", top_k_per_card)
    return scored


# ── Status helper for the /api/interpret/rag-status endpoint ───────


def rag_status(
    conn: sqlite3.Connection,
    *,
    model: str = DEFAULT_EMBED_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
) -> dict:
    """Snapshot for the admin UI: is the index built? Is the embed
    model installed? How fresh is the cache vs the on-disk corpus?
    """
    entries, _, sig = _load_corpus_bundle()
    cur = conn.execute(
        "SELECT COUNT(*) FROM corpus_embeddings WHERE model = ? AND corpus_sig = ?",
        (model, sig),
    )
    indexed = cur.fetchone()[0]

    # Probe whether the embed model is installed in Ollama
    model_installed = False
    embed_backend = "down"
    try:
        with urllib.request.urlopen(
            f"{ollama_url.rstrip('/')}/api/tags", timeout=2
        ) as r:
            tags = json.loads(r.read().decode("utf-8"))
        embed_backend = "ready"
        model_installed = any(m.get("name", "").startswith(model) for m in tags.get("models", []))
    except (urllib.error.URLError, ConnectionError, OSError):
        pass

    return {
        "corpus_total": len(entries),
        "corpus_sig": sig,
        "indexed": indexed,
        "model": model,
        "model_installed": model_installed,
        "embed_backend": embed_backend,
        "ready": indexed == len(entries) and model_installed and embed_backend == "ready",
    }
