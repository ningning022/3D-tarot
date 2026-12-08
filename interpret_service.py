"""
Service layer for the tarot interpretation agent.

Responsibilities:
  - Build prompt messages from a saved reading row
  - Stream chat completions from Ollama (local) or OpenRouter (cloud fallback)
  - Resolve the active strategy from interpret_settings table
  - Persist completed interpretations into the interpretations table

Transport is hand-rolled urllib so this module ships with zero runtime
dependencies beyond the Python standard library (matches the rest of
the project's no-dependency philosophy).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from dataclasses import dataclass
from typing import Iterable, Iterator

from interpret_prompts import (
    DEFAULT_STYLE,
    STYLES,
    build_messages,
    build_revision_messages,
    detect_slop,
)
import interpret_agent
import interpret_rag


# ── Configuration ──────────────────────────────────────────────

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "qwen/qwen-2.5-72b-instruct"
DEFAULT_NUM_PREDICT = 600  # cap output tokens (Chinese ~300-500 chars target)
DEFAULT_TEMPERATURE = 0.78  # warm enough for prose, not chaos

OLLAMA_HEALTH_TIMEOUT_S = 5   # /api/tags can take ~2s when models are loaded; 2s was race-y
OLLAMA_HEALTH_CACHE_TTL_S = 15.0
OLLAMA_GENERATE_TIMEOUT_S = 180

_HEALTH_CACHE_LOCK = threading.Lock()
_HEALTH_CACHE: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}

_AGENT_EXECUTOR_LOCK = threading.Lock()
_AGENT_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None


def _get_agent_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _AGENT_EXECUTOR
    if _AGENT_EXECUTOR is None:
        with _AGENT_EXECUTOR_LOCK:
            if _AGENT_EXECUTOR is None:
                _AGENT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix="tarot-agent"
                )
    return _AGENT_EXECUTOR


def clear_health_cache() -> None:
    """Clear the cached Ollama health probe results."""
    with _HEALTH_CACHE_LOCK:
        _HEALTH_CACHE.clear()


# ── Exceptions ─────────────────────────────────────────────────


class InterpretError(Exception):
    """Base class for interpretation-pipeline errors."""

    code = "interpret_error"


class OllamaUnreachable(InterpretError):
    code = "ollama_down"


class OllamaModelMissing(InterpretError):
    code = "model_missing"


class OpenRouterNoKey(InterpretError):
    code = "openrouter_no_key"


class InterpretBackendError(InterpretError):
    code = "backend_error"


# ── Strategy descriptors ──────────────────────────────────────


@dataclass(frozen=True)
class StrategyResult:
    """What the strategy resolver returns."""

    backend: str  # 'ollama' | 'openrouter'
    model: str
    url: str
    api_key: str | None = None


# ── Settings persistence ──────────────────────────────────────


def get_settings(conn: sqlite3.Connection) -> dict[str, str]:
    """Read the interpret_settings table into a plain dict."""
    cur = conn.execute("SELECT key, value FROM interpret_settings")
    return {row[0]: row[1] for row in cur.fetchall()}


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert a single setting (UI calls this through the HTTP layer)."""
    with conn:
        conn.execute(
            "INSERT INTO interpret_settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    if key in {"ollama_url", "ollama_model", "backend"}:
        clear_health_cache()


def resolve_strategy(settings: dict[str, str]) -> StrategyResult:
    """Pick the active backend based on settings + Ollama health.

    Strategy rules:
      1. If backend explicitly set to 'openrouter' and a key is on file
         → cloud.
      2. Otherwise try Ollama first; if its health probe answers, use it.
      3. If Ollama is down and an OpenRouter key is on file → cloud.
      4. Otherwise raise OllamaUnreachable so the UI can surface a setup
         banner.
    """
    backend = settings.get("backend", "ollama")
    api_key = settings.get("openrouter_api_key", "").strip() or None
    ollama_url = settings.get("ollama_url", DEFAULT_OLLAMA_URL)
    ollama_model = settings.get("ollama_model", DEFAULT_OLLAMA_MODEL)
    openrouter_model = settings.get("openrouter_model", DEFAULT_OPENROUTER_MODEL)
    openrouter_url = settings.get("openrouter_url", DEFAULT_OPENROUTER_URL)

    if backend == "openrouter":
        if not api_key:
            raise OpenRouterNoKey("OpenRouter API key not configured")
        return StrategyResult(
            backend="openrouter",
            model=openrouter_model,
            url=openrouter_url,
            api_key=api_key,
        )

    # Backend = ollama (default). Health-check.
    health = check_ollama_health(ollama_url, ollama_model)
    if health["status"] == "ready":
        return StrategyResult(backend="ollama", model=ollama_model, url=ollama_url)

    # Ollama down → fall back to cloud if key present
    if api_key:
        return StrategyResult(
            backend="openrouter",
            model=openrouter_model,
            url=openrouter_url,
            api_key=api_key,
        )

    # No fallback available
    if health["status"] == "model_missing":
        raise OllamaModelMissing(
            f"Ollama is running but model {ollama_model!r} is not installed"
        )
    raise OllamaUnreachable(f"Ollama not reachable at {ollama_url}")


def check_ollama_health(
    url: str,
    model: str,
    *,
    use_cache: bool = True,
) -> dict[str, str]:
    """Probe `${url}/api/tags`. Returns {status, model, message}.

    Results are cached briefly (OLLAMA_HEALTH_CACHE_TTL_S) to avoid paying
    the ~2s /api/tags round-trip on every back-to-back stream start.

    Possible statuses:
      - 'ready'           — server up + requested model installed
      - 'model_missing'   — server up but model not pulled
      - 'down'            — server not reachable
    """
    cache_key = (url.rstrip("/"), model)
    now = time.monotonic()
    if use_cache:
        with _HEALTH_CACHE_LOCK:
            cached = _HEALTH_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < OLLAMA_HEALTH_CACHE_TTL_S:
                return dict(cached[1])

    try:
        req = urllib.request.Request(
            f"{url.rstrip('/')}/api/tags",
            headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=OLLAMA_HEALTH_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        result = {"status": "down", "model": model, "message": str(exc)}
    else:
        models = {m.get("name") for m in payload.get("models", [])}
        if model in models:
            result = {"status": "ready", "model": model, "message": "ok"}
        else:
            result = {
                "status": "model_missing",
                "model": model,
                "message": f"installed: {sorted(models) or '(none)'}",
            }

    if use_cache:
        with _HEALTH_CACHE_LOCK:
            _HEALTH_CACHE[cache_key] = (time.monotonic(), dict(result))
    return result


# ── HTTP clients (streaming) ──────────────────────────────────


def _utf8_post(url: str, body_dict: dict, headers: dict, timeout: int):
    """POST a JSON body as UTF-8 bytes. Returns the raw urllib response.

    Critical: we encode the body ourselves because the default JSON
    request handling on some Windows Python builds mangles non-ASCII
    characters (we hit this empirically with Chinese prompts via
    PowerShell — same root cause class).
    """
    body_bytes = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    for k, v in headers.items():
        req.add_header(k, v)
    return urllib.request.urlopen(req, timeout=timeout)


def stream_ollama(
    url: str,
    model: str,
    messages: list[dict],
    *,
    temperature: float = DEFAULT_TEMPERATURE,
    num_predict: int = DEFAULT_NUM_PREDICT,
) -> Iterator[str]:
    """Yield content tokens from Ollama's /api/chat streaming endpoint."""
    body = {
        "model": model,
        "stream": True,
        "messages": messages,
        "options": {"temperature": temperature, "num_predict": num_predict},
    }
    endpoint = f"{url.rstrip('/')}/api/chat"
    try:
        resp = _utf8_post(endpoint, body, headers={}, timeout=OLLAMA_GENERATE_TIMEOUT_S)
    except urllib.error.URLError as exc:
        raise InterpretBackendError(f"Ollama POST failed: {exc}") from exc

    with closing(resp):
        for raw in resp:
            if not raw:
                continue
            try:
                chunk = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                continue
            piece = (chunk.get("message") or {}).get("content", "")
            if piece:
                yield piece
            if chunk.get("done"):
                return


def stream_openrouter(
    url: str,
    model: str,
    messages: list[dict],
    *,
    api_key: str,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int = DEFAULT_NUM_PREDICT,
) -> Iterator[str]:
    """Yield content tokens from OpenRouter's OpenAI-compatible SSE stream."""
    body = {
        "model": model,
        "stream": True,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    endpoint = f"{url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": "https://github.com/ningning022/3D-tarot",
        "X-Title": "Akashic Tarot Interpretation",
    }
    try:
        resp = _utf8_post(endpoint, body, headers=headers, timeout=OLLAMA_GENERATE_TIMEOUT_S)
    except urllib.error.URLError as exc:
        raise InterpretBackendError(f"OpenRouter POST failed: {exc}") from exc

    with closing(resp):
        for raw in resp:
            line = raw.decode("utf-8").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content", "")
            if piece:
                yield piece


def stream_from_strategy(strategy: StrategyResult, messages: list[dict]) -> Iterator[str]:
    """Dispatch to the right client based on the resolved strategy."""
    if strategy.backend == "ollama":
        return stream_ollama(strategy.url, strategy.model, messages)
    if strategy.backend == "openrouter":
        return stream_openrouter(
            strategy.url, strategy.model, messages, api_key=strategy.api_key or ""
        )
    raise InterpretBackendError(f"Unknown backend {strategy.backend!r}")


# ── Persistence ────────────────────────────────────────────────


def compute_prompt_hash(messages: list[dict]) -> str:
    """Stable hash of the prompt content. Used to detect prompt-template
    changes between regenerations of the same reading."""
    blob = json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def save_interpretation(
    conn: sqlite3.Connection,
    *,
    reading_id: int,
    model: str,
    style: str,
    language: str,
    content: str,
    prompt_hash: str,
    duration_ms: int,
    created_at: str,
    input_snapshot: dict | None = None,
    rag_snapshot: dict | None = None,
    trace_id: str | None = None,
    prompt_version: str = "legacy-v1",
    generation_status: str = "complete",
    safety_flags: list[str] | None = None,
    public_id: str | None = None,
) -> int:
    """Insert a finished interpretation row. Returns the new row id."""
    if generation_status not in {"complete", "partial", "failed"}:
        raise ValueError("Unsupported generation_status")
    public_id = public_id or uuid.uuid4().hex
    with conn:
        cur = conn.execute(
            """
            INSERT INTO interpretations (
                public_id, reading_id, model, style, language, content,
                prompt_hash, created_at, duration_ms, input_snapshot_json,
                rag_snapshot_json, trace_id, prompt_version,
                generation_status, safety_flags_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                public_id,
                reading_id,
                model,
                style,
                language,
                content,
                prompt_hash,
                created_at,
                duration_ms,
                json.dumps(input_snapshot, ensure_ascii=False)
                if input_snapshot is not None
                else None,
                json.dumps(rag_snapshot, ensure_ascii=False)
                if rag_snapshot is not None
                else None,
                trace_id,
                prompt_version,
                generation_status,
                json.dumps(safety_flags or [], ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid or 0)


def load_interpretation(
    conn: sqlite3.Connection, reading_id: int, *, all_rows: bool = False
) -> list[dict] | dict | None:
    """Return the latest interpretation (or all rows) for a reading."""
    rows = conn.execute(
        """
        SELECT id, public_id, reading_id, model, style, language, content,
               prompt_hash, created_at, duration_ms, input_snapshot_json,
               rag_snapshot_json, trace_id, prompt_version,
               generation_status, safety_flags_json
        FROM interpretations
        WHERE reading_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (reading_id,),
    ).fetchall()
    if not rows:
        return [] if all_rows else None
    records = []
    for row in rows:
        record = dict(row)
        record["input_snapshot"] = json.loads(
            record.pop("input_snapshot_json") or "null"
        )
        record["rag_snapshot"] = json.loads(
            record.pop("rag_snapshot_json") or "null"
        )
        record["safety_flags"] = json.loads(
            record.pop("safety_flags_json") or "[]"
        )
        records.append(record)
    return records if all_rows else records[0]


def update_interpretation_safety(
    conn: sqlite3.Connection,
    interpretation_id: int,
    issues: list[str],
) -> None:
    with conn:
        conn.execute(
            "UPDATE interpretations SET safety_flags_json = ? WHERE id = ?",
            (json.dumps(issues, ensure_ascii=False), interpretation_id),
        )


# ── DB migration ───────────────────────────────────────────────


MIGRATION_SQL = """
CREATE TABLE IF NOT EXISTS interpretations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id TEXT NOT NULL UNIQUE,
    reading_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    style TEXT NOT NULL DEFAULT 'traditional',
    language TEXT NOT NULL,
    content TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    duration_ms INTEGER,
    input_snapshot_json TEXT,
    rag_snapshot_json TEXT,
    trace_id TEXT,
    prompt_version TEXT NOT NULL DEFAULT 'legacy-v1',
    generation_status TEXT NOT NULL DEFAULT 'complete',
    safety_flags_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_interpretations_reading ON interpretations(reading_id);

CREATE TABLE IF NOT EXISTS interpret_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migrate_interpretation_columns(conn: sqlite3.Connection) -> None:
    definitions = {
        "public_id": "TEXT",
        "input_snapshot_json": "TEXT",
        "rag_snapshot_json": "TEXT",
        "trace_id": "TEXT",
        "prompt_version": "TEXT NOT NULL DEFAULT 'legacy-v1'",
        "generation_status": "TEXT NOT NULL DEFAULT 'complete'",
        "safety_flags_json": "TEXT NOT NULL DEFAULT '[]'",
    }
    for column, definition in definitions.items():
        _ensure_column(conn, "interpretations", column, definition)
    rows = conn.execute(
        "SELECT id FROM interpretations "
        "WHERE public_id IS NULL OR public_id = ''"
    ).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE interpretations SET public_id = ? WHERE id = ?",
            (uuid.uuid4().hex, row[0]),
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_interpretations_public_id "
        "ON interpretations(public_id)"
    )


def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent schema setup. Call once on server boot."""
    with conn:
        conn.executescript(MIGRATION_SQL)
        _migrate_interpretation_columns(conn)
    # RAG + agent_steps tables live in the same DB; co-migrate so a
    # single boot path initializes everything an interpretation needs.
    interpret_rag.migrate(conn)
    interpret_agent.migrate(conn)


# ── RAG retrieval helper ─────────────────────────────────────────


def _retrieve_chunks(
    conn: sqlite3.Connection,
    cards: list[dict],
    question: str | None,
    settings: dict[str, str],
) -> tuple[list[dict], int, str]:
    """Pull RAG chunks for the current spread.

    Returns ``(chunks, duration_ms, status)``. Degrades gracefully:
      - If the embedding index isn't built yet, returns canonical
        entries (deterministic card-id match, no embedder call).
      - If the embed backend is down + a question is supplied, falls
        back to canonical entries rather than failing the whole stream.
    """
    embed_model = settings.get("embed_model", interpret_rag.DEFAULT_EMBED_MODEL)
    ollama_url = settings.get("ollama_url", DEFAULT_OLLAMA_URL)
    started = time.monotonic()
    rag_status = "ready"
    try:
        results = interpret_rag.retrieve_for_cards(
            conn, cards=cards, question=question,
            model=embed_model, ollama_url=ollama_url,
        )
    except interpret_rag.RagError:
        # Embedder unreachable / model missing — fall back to canonical
        # by retrying without the question argument.
        rag_status = "degraded"
        try:
            results = interpret_rag.retrieve_for_cards(
                conn, cards=cards, question=None,
                model=embed_model, ollama_url=ollama_url,
            )
        except interpret_rag.RagError:
            duration_ms = int((time.monotonic() - started) * 1000)
            return [], duration_ms, "unavailable"
    duration_ms = int((time.monotonic() - started) * 1000)
    # Translate dataclasses into plain dicts the prompt builder expects.
    out = []
    for chunk in results:
        e = chunk.entry
        out.append({
            "card_id": e.card_id,
            "zh": e.zh, "en": e.en,
            "orientation": e.orientation,
            "imagery": e.imagery,
            "situations": e.situations,
            "keywords": e.keywords,
            "score": chunk.score,
        })
    return out, duration_ms, rag_status


# ── Public orchestration entry-points ──────────────────────────

DEFAULT_MAX_AGENT_RETRIES = 1


def _openrouter_fallback_strategy(settings: dict[str, str]) -> StrategyResult | None:
    api_key = settings.get("openrouter_api_key", "").strip()
    if not api_key:
        return None
    return StrategyResult(
        backend="openrouter",
        model=settings.get("openrouter_model", DEFAULT_OPENROUTER_MODEL),
        url=settings.get("openrouter_url", DEFAULT_OPENROUTER_URL),
        api_key=api_key,
    )


def interpret_reading_events(
    conn: sqlite3.Connection,
    *,
    reading_id: int,
    cards: list[dict],
    template_name: str,
    style: str = DEFAULT_STYLE,
    language: str = "zh",
    question: str | None = None,
    user_context: str | None = None,
    persist: bool = True,
    enable_rag: bool = True,
    enable_agent: bool = True,
    max_retries: int = DEFAULT_MAX_AGENT_RETRIES,
    input_snapshot: dict | None = None,
    prompt_version: str = "legacy-v1",
    module_overlay: str | None = None,
    module_payload: dict | None = None,
    output_contract: str | None = None,
    module_safety_rules: list[str] | None = None,
) -> Iterator[dict]:
    """Full Agent orchestration loop yielding structured SSE-ready events.

    Event shapes:
      - ``{"stage": "classify"|"retrieve"|"generate"|"critique"|"revise"|"fallback", ...}``
      - ``{"reset": True, "attempt": int, "issues": list[str], "reason": str}``
      - ``{"chunk": str}``

    Loop behaviour when ``enable_agent`` is True and ``question`` is given:
      1. ``classify`` (local Ollama only) → steers RAG focus + prompt lens
      2. ``retrieve`` → canonical card meanings + optional question re-rank
      3. ``generate`` (attempt 1, streamed live; automatic in-loop Ollama →
         OpenRouter runtime fallback if Ollama fails before first token and
         an OpenRouter key is configured)
      4. ``critique`` + deterministic ``detect_slop()`` + safety gate
      5. If revision is required and ``attempt <= max_retries``, build a
         targeted repair prompt (``build_revision_messages``), stream the
         revised answer (emitting ``reset: True`` on first token so the UI
         never blanks out), and re-critique. If revision transport fails
         before emitting tokens, gracefully fall back to the completed draft 1.
    """
    settings = get_settings(conn)
    strategy = resolve_strategy(settings)

    # Agent mode only kicks in when there's a question to reason about.
    run_agent = bool(enable_agent and question and question.strip())
    trace_id = interpret_agent.new_trace_id() if run_agent else None
    step_index = 0

    def _record(step: interpret_agent.AgentStep) -> None:
        nonlocal step_index
        if not run_agent or trace_id is None:
            return
        interpret_agent.record_step(
            conn,
            reading_id=reading_id,
            trace_id=trace_id,
            step_index=step_index,
            step=step,
        )
        step_index += 1

    # 1) CLASSIFY + 2) RETRIEVE
    # Classify (pure HTTP to Ollama) and RAG retrieve (SQLite read + embed HTTP)
    # are independent, so when both are enabled we run classify in a background
    # worker thread while retrieve executes on the caller thread (preserving
    # SQLite thread affinity) — cutting pre-stream TTFT by min(t_clf, t_rag).
    classification: dict = {}
    retrieved: list[dict] = []
    retrieve_ms = 0
    rag_status = "disabled"

    should_classify = bool(run_agent and strategy.backend == "ollama")
    if should_classify and enable_rag:
        yield {"stage": "classify", "model": strategy.model}
        ollama_url = settings.get("ollama_url", DEFAULT_OLLAMA_URL)
        clf_future = _get_agent_executor().submit(
            interpret_agent.classify,
            question,
            model=strategy.model,
            url=ollama_url,
            language=language,
        )
        yield {"stage": "retrieve"}
        try:
            retrieved, retrieve_ms, rag_status = _retrieve_chunks(
                conn, cards, question, settings
            )
        finally:
            clf_step, classification = clf_future.result()
        _record(clf_step)
        rstep = interpret_agent.retrieve_step(
            retrieved=retrieved,
            duration_ms=retrieve_ms,
            topic_bias=classification.get("topic"),
        )
        _record(rstep)
    else:
        if should_classify:
            yield {"stage": "classify", "model": strategy.model}
            clf_step, classification = interpret_agent.classify(
                question,
                model=strategy.model,
                url=settings.get("ollama_url", DEFAULT_OLLAMA_URL),
                language=language,
            )
            _record(clf_step)

        if enable_rag:
            if run_agent:
                yield {"stage": "retrieve"}
            retrieved, retrieve_ms, rag_status = _retrieve_chunks(
                conn, cards, question, settings
            )
        if run_agent:
            rstep = interpret_agent.retrieve_step(
                retrieved=retrieved,
                duration_ms=retrieve_ms,
                topic_bias=classification.get("topic"),
            )
            _record(rstep)

    # 3) GENERATE → CRITIQUE → [REVISE → CRITIQUE] bounded loop
    base_messages = build_messages(
        cards,
        template_name,
        language=language,
        style=style,
        question=question,
        user_context=user_context,
        retrieved_chunks=retrieved,
        classification=classification or None,
        module_overlay=module_overlay,
        module_payload=module_payload,
        output_contract=output_contract,
        module_safety_rules=module_safety_rules,
    )
    active_messages = base_messages
    active_prompt_hash = compute_prompt_hash(active_messages)

    max_attempts = 1 + (max(0, int(max_retries)) if run_agent else 0)
    overall_started = time.monotonic()

    final_text = ""
    final_prompt_hash = active_prompt_hash
    final_model = f"{strategy.backend}:{strategy.model}"
    final_issues: list[str] = []
    completed = False
    retry_issues: list[str] = []
    retry_reason = ""
    attempt_buffer: list[str] = []
    attempt_started = overall_started
    current_attempt = 1
    current_attempt_recorded = False

    def _iter_attempt_chunks(messages: list[dict]) -> Iterator[str]:
        """Stream one attempt, falling back from Ollama to OpenRouter mid-loop
        if Ollama fails before emitting any tokens and a cloud key is set."""
        nonlocal strategy, final_model
        emitted_any = False
        try:
            for piece in stream_from_strategy(strategy, messages):
                emitted_any = True
                yield piece
        except InterpretBackendError as exc:
            if emitted_any or strategy.backend != "ollama":
                raise
            fallback = _openrouter_fallback_strategy(settings)
            if fallback is None:
                raise
            clear_health_cache()
            prev_model = f"{strategy.backend}:{strategy.model}"
            strategy = fallback
            final_model = f"{strategy.backend}:{strategy.model}"
            fb_reason = str(exc)[:200]
            _record(
                interpret_agent.fallback_step(
                    from_backend=prev_model,
                    to_backend=final_model,
                    duration_ms=0,
                    reason=fb_reason,
                    ok=True,
                )
            )
            # Note: caller yields the stage event if desired; we signal via
            # an internal sentinel? Better: handle directly in the loop below.
            for piece in stream_from_strategy(strategy, messages):
                yield piece

    try:
        for attempt in range(1, max_attempts + 1):
            current_attempt = attempt
            current_attempt_recorded = False
            attempt_buffer = []
            attempt_started = time.monotonic()
            active_prompt_hash = compute_prompt_hash(active_messages)
            prev_backend_label = f"{strategy.backend}:{strategy.model}"

            if attempt == 1:
                if run_agent:
                    yield {
                        "stage": "generate",
                        "attempt": 1,
                        "backend": strategy.backend,
                        "model": strategy.model,
                    }
            else:
                yield {
                    "stage": "revise",
                    "attempt": attempt,
                    "issues": list(retry_issues),
                    "reason": retry_reason,
                    "backend": strategy.backend,
                    "model": strategy.model,
                }

            sent_reset = False
            try:
                for piece in _iter_attempt_chunks(active_messages):
                    current_backend_label = f"{strategy.backend}:{strategy.model}"
                    if current_backend_label != prev_backend_label:
                        yield {
                            "stage": "fallback",
                            "from": prev_backend_label,
                            "to": current_backend_label,
                            "attempt": attempt,
                        }
                        prev_backend_label = current_backend_label
                    if attempt > 1 and not sent_reset:
                        # Lazy reset on first revised token so the UI keeps
                        # showing draft 1 during review/warmup and never blanks.
                        yield {
                            "reset": True,
                            "attempt": attempt,
                            "issues": list(retry_issues),
                            "reason": retry_reason,
                        }
                        sent_reset = True
                    attempt_buffer.append(piece)
                    yield {"chunk": piece}
            except InterpretBackendError as exc:
                if attempt > 1 and not sent_reset and final_text:
                    # Revision failed before overwriting draft 1 → graceful
                    # degradation back to the completed draft 1!
                    rev_dur = int((time.monotonic() - attempt_started) * 1000)
                    _record(
                        interpret_agent.revise_step(
                            model=f"{strategy.backend}:{strategy.model}",
                            duration_ms=rev_dur,
                            attempt=attempt,
                            reasons=retry_issues,
                            answer="",
                            prompt_hash=active_prompt_hash,
                            ok=False,
                            error=str(exc)[:200],
                        )
                    )
                    _record(
                        interpret_agent.fallback_step(
                            from_backend=f"revise:attempt_{attempt}",
                            to_backend="draft:attempt_1",
                            duration_ms=0,
                            reason=str(exc)[:200],
                            ok=True,
                        )
                    )
                    current_attempt_recorded = True
                    yield {
                        "stage": "fallback",
                        "from": f"revise:attempt_{attempt}",
                        "to": "draft:attempt_1",
                        "reason": str(exc)[:200],
                    }
                    completed = True
                    break
                raise

            attempt_duration_ms = int((time.monotonic() - attempt_started) * 1000)
            attempt_text = "".join(attempt_buffer).strip()

            if not attempt_text:
                if attempt > 1 and final_text:
                    _record(
                        interpret_agent.revise_step(
                            model=f"{strategy.backend}:{strategy.model}",
                            duration_ms=attempt_duration_ms,
                            attempt=attempt,
                            reasons=retry_issues,
                            answer="",
                            prompt_hash=active_prompt_hash,
                            ok=False,
                            error="Empty revision output",
                        )
                    )
                    _record(
                        interpret_agent.fallback_step(
                            from_backend=f"revise:attempt_{attempt}",
                            to_backend="draft:attempt_1",
                            duration_ms=0,
                            reason="Empty revision output",
                            ok=True,
                        )
                    )
                    current_attempt_recorded = True
                    completed = True
                    break
                completed = True
                break

            final_text = attempt_text
            final_prompt_hash = active_prompt_hash
            final_model = f"{strategy.backend}:{strategy.model}"

            if not run_agent:
                completed = True
                break

            # Record generation / revision trace step
            if attempt == 1:
                _record(
                    interpret_agent.generate_step(
                        model=final_model,
                        duration_ms=attempt_duration_ms,
                        answer=attempt_text,
                        prompt_hash=active_prompt_hash,
                        attempt=1,
                    )
                )
            else:
                _record(
                    interpret_agent.revise_step(
                        model=final_model,
                        duration_ms=attempt_duration_ms,
                        attempt=attempt,
                        reasons=retry_issues,
                        answer=attempt_text,
                        prompt_hash=active_prompt_hash,
                        ok=True,
                    )
                )
            current_attempt_recorded = True

            # Deterministic slop check + local LLM critique
            slop_hits = detect_slop(attempt_text, language)
            crit_out: dict = {}
            if strategy.backend == "ollama":
                yield {"stage": "critique", "attempt": attempt}
                cstep, crit_out = interpret_agent.critique(
                    attempt_text,
                    question=question,
                    cards=cards,
                    model=strategy.model,
                    url=settings.get("ollama_url", DEFAULT_OLLAMA_URL),
                    language=language,
                )
                _record(cstep)

            should_retry, merged_issues, reason = interpret_agent.should_retry_critique(
                crit_out,
                slop_hits=slop_hits,
                module_safety_rules=module_safety_rules,
            )
            final_issues = merged_issues

            if should_retry and attempt < max_attempts:
                retry_issues = merged_issues
                retry_reason = reason
                active_messages = build_revision_messages(
                    base_messages,
                    previous_answer=attempt_text,
                    issues=merged_issues,
                    summary=str(crit_out.get("summary") or ""),
                    language=language,
                )
                continue

            completed = True
            break
    finally:
        total_duration_ms = int((time.monotonic() - overall_started) * 1000)
        partial_text = "".join(attempt_buffer).strip()
        if not completed and partial_text:
            # Preserve partial stream from the interrupted attempt
            final_text = partial_text
            final_prompt_hash = active_prompt_hash
            final_model = f"{strategy.backend}:{strategy.model}"
        generation_status = "complete" if completed else "partial"

        if persist and final_text:
            from datetime import datetime, timezone

            save_interpretation(
                conn,
                reading_id=reading_id,
                model=final_model,
                style=style,
                language=language,
                content=final_text,
                prompt_hash=final_prompt_hash,
                duration_ms=total_duration_ms,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                input_snapshot=input_snapshot,
                rag_snapshot={"status": rag_status, "entries": retrieved},
                trace_id=trace_id,
                prompt_version=prompt_version,
                generation_status=generation_status,
                safety_flags=final_issues,
            )

        if run_agent and not current_attempt_recorded and partial_text:
            part_dur = int((time.monotonic() - attempt_started) * 1000)
            if current_attempt == 1:
                _record(
                    interpret_agent.generate_step(
                        model=final_model,
                        duration_ms=part_dur,
                        answer=partial_text,
                        prompt_hash=active_prompt_hash,
                        attempt=1,
                    )
                )
            else:
                _record(
                    interpret_agent.revise_step(
                        model=final_model,
                        duration_ms=part_dur,
                        attempt=current_attempt,
                        reasons=retry_issues,
                        answer=partial_text,
                        prompt_hash=active_prompt_hash,
                        ok=False,
                        error="interrupted",
                    )
                )


def interpret_reading_stream(
    conn: sqlite3.Connection,
    *,
    reading_id: int,
    cards: list[dict],
    template_name: str,
    style: str = DEFAULT_STYLE,
    language: str = "zh",
    question: str | None = None,
    user_context: str | None = None,
    persist: bool = True,
    enable_rag: bool = True,
    enable_agent: bool = True,
    max_retries: int = 0,
    input_snapshot: dict | None = None,
    prompt_version: str = "legacy-v1",
    module_overlay: str | None = None,
    module_payload: dict | None = None,
    output_contract: str | None = None,
    module_safety_rules: list[str] | None = None,
) -> Iterator[str]:
    """Text-only streaming wrapper around ``interpret_reading_events``.

    Defaults ``max_retries=0`` so string-only callers never receive
    concatenated pre-reset + post-reset drafts. SSE and eval callers that
    handle ``{"reset": True}`` events should use ``interpret_reading_events``.
    In-loop runtime backend fallback (Ollama → OpenRouter before token 1)
    still runs transparently here.
    """
    for event in interpret_reading_events(
        conn,
        reading_id=reading_id,
        cards=cards,
        template_name=template_name,
        style=style,
        language=language,
        question=question,
        user_context=user_context,
        persist=persist,
        enable_rag=enable_rag,
        enable_agent=enable_agent,
        max_retries=max_retries,
        input_snapshot=input_snapshot,
        prompt_version=prompt_version,
        module_overlay=module_overlay,
        module_payload=module_payload,
        output_contract=output_contract,
        module_safety_rules=module_safety_rules,
    ):
        chunk = event.get("chunk")
        if chunk:
            yield chunk
