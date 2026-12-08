import argparse
import gzip
import json
import mimetypes
import os
import posixpath
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import consultation_modules
import consultation_service
import interpret_service


ROOT_DIR = Path(__file__).resolve().parent
DB_PATH = ROOT_DIR / "data" / "tarot.sqlite3"
DEFAULT_PORT = 8080

_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_PATHS: set[Path] = set()

_COMPRESSIBLE_EXTENSIONS = frozenset(
    {".js", ".css", ".html", ".json", ".svg", ".md", ".txt"}
)
_IMMUTABLE_ASSET_PREFIXES = ("/image2/", "/assets/", "/docs/demo/", "/docs/visuals/")
_REVALIDATE_ASSET_PREFIXES = ("/js/", "/css/")
_GZIP_MIN_BYTES = 512
_API_GZIP_MIN_BYTES = 1024
_STATIC_GZIP_CACHE_MAX = 64
_STATIC_GZIP_CACHE_LOCK = threading.Lock()
_STATIC_GZIP_CACHE: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()

_READ_CACHE_MAX = 128
_READ_CACHE_LOCK = threading.Lock()
_DB_WRITE_GEN = 0
_API_READ_CACHE: OrderedDict[tuple, tuple[int, dict, bytes]] = OrderedDict()
_SETTINGS_CACHE: dict[tuple, dict[str, str]] = {}


def invalidate_read_caches() -> None:
    """Bump write generation and clear read/settings caches after any DB mutation."""
    global _DB_WRITE_GEN
    with _READ_CACHE_LOCK:
        _DB_WRITE_GEN += 1
        _API_READ_CACHE.clear()
        _SETTINGS_CACHE.clear()


def _db_state_token() -> tuple:
    """Fast filesystem + write-gen token that invalidates on both in-process
    and out-of-band SQLite writes without keeping any file handles open."""
    resolved = DB_PATH.resolve()
    try:
        st = os.stat(resolved)
        db_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        db_sig = (0, 0)
    try:
        wst = os.stat(f"{resolved}-wal")
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = (0, 0)
    return (str(resolved), _DB_WRITE_GEN, db_sig, wal_sig)


def _get_cached_settings() -> dict[str, str]:
    ensure_db_initialized()
    token = _db_state_token()
    with _READ_CACHE_LOCK:
        cached = _SETTINGS_CACHE.get(token)
    if cached is not None:
        return dict(cached)
    with closing(get_connection()) as conn:
        settings = interpret_service.get_settings(conn)
    with _READ_CACHE_LOCK:
        _SETTINGS_CACHE.clear()
        _SETTINGS_CACHE[token] = dict(settings)
    return settings


def _is_cacheable_api_get(path: str) -> bool:
    if path in {"/api/consultation-modules", "/api/readings", "/api/consultations", "/api/daily-draw", "/api/interpret/settings"}:
        return True
    if path.startswith("/api/readings/") or path.startswith("/api/consultations/"):
        return True
    if path.startswith("/api/interpret/") and path not in {"/api/interpret/health", "/api/interpret/rag-status"}:
        return True
    return False

_ALLOWED_STATIC_FILES = frozenset(
    {
        "/Three.html",
        "/admin.html",
        "/telemetry.html",
        "/favicon.ico",
    }
)
_ALLOWED_STATIC_PREFIXES = (
    "/css/",
    "/js/",
    "/image2/",
    "/assets/",
    "/docs/",
)
_NON_STREAM_INTERPRET_POST_ENDPOINTS = frozenset(
    {
        "/api/interpret/settings",
        "/api/interpret/rag-build",
    }
)
_LOCAL_CORS_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_connection():
    resolved = DB_PATH.resolve()
    if resolved not in _INITIALIZED_DB_PATHS:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # sqlite3.connect(..., timeout=5.0) already sets busy_timeout=5000ms.
    # WAL mode is persistent in the DB file header and configured once in init_db().
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_db_initialized():
    resolved = DB_PATH.resolve()
    if resolved in _INITIALIZED_DB_PATHS and DB_PATH.exists():
        return
    with _DB_INIT_LOCK:
        if resolved in _INITIALIZED_DB_PATHS and DB_PATH.exists():
            return
        init_db()


def is_allowed_static_path(raw_path: str) -> bool:
    """Allowlist public frontend pages and assets; block DB, code, and hidden files."""
    path = unquote(urlparse(raw_path).path or "")
    if not path.startswith("/") or "\x00" in path or "\\" in path:
        return False
    normalized = posixpath.normpath(path)
    if normalized != path and path.endswith("/"):
        return False
    segments = [seg for seg in normalized.split("/") if seg]
    if any(seg in {".", ".."} or seg.startswith(".") for seg in segments):
        return False
    if normalized in _ALLOWED_STATIC_FILES:
        return True
    return any(normalized.startswith(prefix) for prefix in _ALLOWED_STATIC_PREFIXES)


def resolve_cors_origin(origin: str | None) -> str | None:
    """Reflect only localhost/loopback browser origins; never emit wildcard '*'."""
    if not origin:
        return None
    parsed = urlparse(origin.strip())
    if parsed.scheme not in {"http", "https"}:
        return None
    if parsed.hostname not in _LOCAL_CORS_HOSTS:
        return None
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return None
    if parsed.username or parsed.password:
        return None
    return origin.strip()


def _is_interpret_stream_post_path(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    if normalized in _NON_STREAM_INTERPRET_POST_ENDPOINTS:
        return False
    return normalized.startswith("/api/interpret/")


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(get_connection()) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    spread_number INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'spread',
                    template_key TEXT NOT NULL DEFAULT 'free',
                    template_name TEXT NOT NULL DEFAULT '自由牌阵 / Free Spread',
                    reading_date TEXT
                );

                CREATE TABLE IF NOT EXISTS reading_cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reading_id INTEGER NOT NULL,
                    slot INTEGER NOT NULL,
                    slot_label TEXT NOT NULL DEFAULT '',
                    card_id INTEGER NOT NULL,
                    zh TEXT NOT NULL,
                    en TEXT NOT NULL,
                    image_file TEXT NOT NULL,
                    is_reversed INTEGER NOT NULL CHECK (is_reversed IN (0, 1)),
                    FOREIGN KEY (reading_id) REFERENCES readings(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_readings_created_at
                    ON readings(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_reading_cards_reading_id_slot
                    ON reading_cards(reading_id, slot);
                CREATE INDEX IF NOT EXISTS idx_reading_cards_card_id
                    ON reading_cards(card_id);
                """
            )
            ensure_column(
                conn,
                "readings",
                "kind",
                "TEXT NOT NULL DEFAULT 'spread'",
            )
            ensure_column(
                conn,
                "readings",
                "template_key",
                "TEXT NOT NULL DEFAULT 'free'",
            )
            ensure_column(
                conn,
                "readings",
                "template_name",
                "TEXT NOT NULL DEFAULT '自由牌阵 / Free Spread'",
            )
            ensure_column(conn, "readings", "reading_date", "TEXT")
            ensure_column(
                conn,
                "reading_cards",
                "slot_label",
                "TEXT NOT NULL DEFAULT ''",
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_draw_reading_date
                    ON readings(reading_date)
                    WHERE kind = 'daily' AND template_key = 'daily_draw'
                """
            )
        interpret_service.migrate(conn)
        consultation_service.migrate(conn)
    _INITIALIZED_DB_PATHS.add(DB_PATH.resolve())
    invalidate_read_caches()


def ensure_column(conn, table, column, definition):
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def json_response(status, data):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return status, {"Content-Type": "application/json; charset=utf-8"}, body


def error_response(status, message):
    return json_response(status, {"error": message})


def parse_json_body(body):
    if not body:
        return {}
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("Invalid JSON body")


def normalize_card(raw_card):
    required = ("slot", "cardId", "zh", "en", "imageFile", "isReversed")
    if not isinstance(raw_card, dict) or any(key not in raw_card for key in required):
        raise ValueError("Each card must include slot, cardId, zh, en, imageFile, and isReversed")
    slot = int(raw_card["slot"])
    return {
        "slot": slot,
        "slot_label": str(raw_card.get("slotLabel") or f"Slot {slot}"),
        "card_id": int(raw_card["cardId"]),
        "zh": str(raw_card["zh"]),
        "en": str(raw_card["en"]),
        "image_file": str(raw_card["imageFile"]),
        "is_reversed": 1 if bool(raw_card["isReversed"]) else 0,
    }


def normalize_reading_payload(payload: dict) -> dict:
    cards = payload.get("cards")
    if not isinstance(cards, list) or not cards:
        raise ValueError("cards must be a non-empty list")
    spread_number = int(payload.get("spreadNumber", 0))
    if spread_number < 0:
        raise ValueError("spreadNumber must be zero or greater")
    kind = str(payload.get("kind") or "spread")
    if kind not in {"spread", "daily"}:
        raise ValueError("kind must be spread or daily")
    template_key = str(
        payload.get("templateKey")
        or ("daily_draw" if kind == "daily" else "free")
    )
    template_name = str(
        payload.get("templateName")
        or ("每日一牌 / Daily Draw" if kind == "daily" else "自由牌阵 / Free Spread")
    )
    reading_date = payload.get("readingDate")
    return {
        "spread_number": spread_number,
        "kind": kind,
        "template_key": template_key,
        "template_name": template_name,
        "reading_date": str(reading_date) if reading_date else None,
        "cards": [normalize_card(card) for card in cards],
    }


def insert_reading(conn, normalized: dict, created_at: str) -> int:
    cursor = conn.execute(
        """
        INSERT INTO readings
            (spread_number, created_at, kind, template_key, template_name, reading_date)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            normalized["spread_number"],
            created_at,
            normalized["kind"],
            normalized["template_key"],
            normalized["template_name"],
            normalized["reading_date"],
        ),
    )
    reading_id = int(cursor.lastrowid)
    conn.executemany(
        """
        INSERT INTO reading_cards
            (reading_id, slot, slot_label, card_id, zh, en, image_file, is_reversed)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                reading_id,
                card["slot"],
                card["slot_label"],
                card["card_id"],
                card["zh"],
                card["en"],
                card["image_file"],
                card["is_reversed"],
            )
            for card in normalized["cards"]
        ],
    )
    return reading_id


def create_reading(payload: dict) -> dict:
    normalized = normalize_reading_payload(payload)
    created_at = utc_now_iso()
    with closing(get_connection()) as conn:
        with conn:
            reading_id = insert_reading(conn, normalized, created_at)

    return {"id": reading_id, "createdAt": created_at}


def create_consultation(payload: dict) -> dict:
    values = consultation_service.normalize_consultation_input(payload)
    if values["input_mode"] not in {"manual", "three_d"}:
        raise ValueError(
            "POST /api/consultations requires manual or three_d inputMode"
        )
    reading = normalize_reading_payload(payload)
    consultation_service.validate_consultation_cards(
        payload.get("cards"),
        template_key=reading["template_key"],
        module_type=values["module_type"],
    )
    created_at = utc_now_iso()
    with closing(get_connection()) as conn:
        with conn:
            reading_id = insert_reading(conn, reading, created_at)
            consultation_id = consultation_service.insert_consultation(
                conn,
                reading_id=reading_id,
                values=values,
                created_at=created_at,
            )
        result = consultation_service.load_consultation(conn, consultation_id)
    return result


def row_to_card(row):
    return {
        "slot": row["slot"],
        "slotLabel": row["slot_label"] or f"Slot {row['slot']}",
        "cardId": row["card_id"],
        "zh": row["zh"],
        "en": row["en"],
        "imageFile": row["image_file"],
        "isReversed": bool(row["is_reversed"]),
    }


def fetch_readings(limit):
    limit = max(1, min(int(limit), 100))
    with closing(get_connection()) as conn:
        reading_rows = conn.execute(
            """
            SELECT id, spread_number, created_at, kind, template_key, template_name, reading_date
            FROM readings
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        if not reading_rows:
            return []
        reading_ids = [reading["id"] for reading in reading_rows]
        placeholders = ",".join("?" for _ in reading_ids)
        card_rows = conn.execute(
            f"""
            SELECT reading_id, slot, slot_label, card_id, zh, en, image_file, is_reversed
            FROM reading_cards
            WHERE reading_id IN ({placeholders})
            ORDER BY reading_id ASC, slot ASC
            """,
            reading_ids,
        ).fetchall()
        cards_by_reading: dict[int, list[dict]] = {rid: [] for rid in reading_ids}
        for row in card_rows:
            cards_by_reading[row["reading_id"]].append(row_to_card(row))
        readings = [
            {
                "id": reading["id"],
                "spreadNumber": reading["spread_number"],
                "createdAt": reading["created_at"],
                "kind": reading["kind"],
                "templateKey": reading["template_key"],
                "templateName": reading["template_name"],
                "readingDate": reading["reading_date"],
                "cards": cards_by_reading.get(reading["id"], []),
            }
            for reading in reading_rows
        ]
    return readings


def fetch_reading_with_conn(conn, reading_id):
    reading = conn.execute(
        """
        SELECT id, spread_number, created_at, kind, template_key, template_name, reading_date
        FROM readings
        WHERE id = ?
        """,
        (reading_id,),
    ).fetchone()
    if reading is None:
        return None
    card_rows = conn.execute(
        """
        SELECT slot, slot_label, card_id, zh, en, image_file, is_reversed
        FROM reading_cards
        WHERE reading_id = ?
        ORDER BY slot ASC
        """,
        (reading_id,),
    ).fetchall()
    return {
        "id": reading["id"],
        "spreadNumber": reading["spread_number"],
        "createdAt": reading["created_at"],
        "kind": reading["kind"],
        "templateKey": reading["template_key"],
        "templateName": reading["template_name"],
        "readingDate": reading["reading_date"],
        "cards": [row_to_card(row) for row in card_rows],
    }


def fetch_reading(reading_id):
    with closing(get_connection()) as conn:
        return fetch_reading_with_conn(conn, reading_id)


def fetch_consultation(consultation_id: int) -> dict | None:
    with closing(get_connection()) as conn:
        consultation = consultation_service.load_consultation(
            conn, consultation_id
        )
        if consultation is None:
            return None
        reading_id = consultation["readingId"]
        interpretations = interpret_service.load_interpretation(
            conn, reading_id, all_rows=True
        )
        if interpretations:
            reviews_by_id = consultation_service.load_reviews_for_interpretations(
                conn, [item["id"] for item in interpretations]
            )
            for interpretation in interpretations:
                interpretation["review"] = reviews_by_id.get(interpretation["id"])
        reading = fetch_reading_with_conn(conn, reading_id)
    consultation["reading"] = reading
    consultation["interpretations"] = interpretations
    return consultation


def fetch_consultations(
    limit: int, module_type: str | None = None
) -> list[dict]:
    with closing(get_connection()) as conn:
        return consultation_service.list_consultations(
            conn, limit=limit, module_type=module_type
        )


def fetch_daily_draw(reading_date):
    if not reading_date:
        raise ValueError("date is required")
    with closing(get_connection()) as conn:
        row = conn.execute(
            """
            SELECT id
            FROM readings
            WHERE kind = 'daily'
              AND template_key = 'daily_draw'
              AND reading_date = ?
            LIMIT 1
            """,
            (reading_date,),
        ).fetchone()
        if row is None:
            return None
        return fetch_reading_with_conn(conn, row["id"])


def create_daily_draw(payload):
    reading_date = str(payload.get("readingDate") or payload.get("date") or "")
    if not reading_date:
        raise ValueError("readingDate is required")
    existing = fetch_daily_draw(reading_date)
    if existing is not None:
        return 200, existing

    raw_card = payload.get("card")
    if not isinstance(raw_card, dict):
        raise ValueError("card is required")
    card = {
        **raw_card,
        "slot": raw_card.get("slot", 1),
        "slotLabel": raw_card.get("slotLabel") or "今日牌 / Daily Card",
    }
    created = create_reading(
        {
            "kind": "daily",
            "templateKey": "daily_draw",
            "templateName": "每日一牌 / Daily Draw",
            "readingDate": reading_date,
            "spreadNumber": 0,
            "cards": [card],
        }
    )
    return 201, fetch_reading(created["id"])


def clear_readings():
    with closing(get_connection()) as conn:
        with conn:
            # agent_steps predates the consultation schema and intentionally
            # has no foreign key, so it must be cleared before its readings.
            conn.execute("DELETE FROM agent_steps")
            conn.execute("DELETE FROM reading_cards")
            conn.execute("DELETE FROM readings")
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN "
                "('readings', 'reading_cards', 'consultations', "
                "'interpretations', 'interpretation_reviews', 'agent_steps')"
            )
    return {"ok": True, "deleted": True}


# ── Interpretation helpers ──────────────────────────────────
# A small subset of interpret_service wiring that other request paths
# (non-streaming) consume. The streaming path lives on TarotRequestHandler
# because it needs raw access to self.wfile.

# One in-flight interpretation per reading_id to avoid race-induced
# duplicate persistence + thrash on the model.
_INTERPRET_LOCKS: dict[int, threading.Lock] = {}
_INTERPRET_LOCKS_GUARD = threading.Lock()


def _lock_for_reading(reading_id: int) -> threading.Lock:
    with _INTERPRET_LOCKS_GUARD:
        lock = _INTERPRET_LOCKS.get(reading_id)
        if lock is None:
            if len(_INTERPRET_LOCKS) >= 512:
                stale = [
                    rid
                    for rid, candidate in _INTERPRET_LOCKS.items()
                    if not candidate.locked()
                ]
                for rid in stale[:256]:
                    _INTERPRET_LOCKS.pop(rid, None)
            lock = threading.Lock()
            _INTERPRET_LOCKS[reading_id] = lock
        return lock


def interpret_health() -> dict:
    settings = _get_cached_settings()
    url = settings.get("ollama_url", interpret_service.DEFAULT_OLLAMA_URL)
    model = settings.get("ollama_model", interpret_service.DEFAULT_OLLAMA_MODEL)
    api_key = settings.get("openrouter_api_key", "")
    health = interpret_service.check_ollama_health(url, model)
    return {
        "ollama": health["status"],
        "ollama_message": health.get("message"),
        "model": model,
        "backend": settings.get("backend", "ollama"),
        "fallback_available": bool(api_key.strip()),
    }


def interpret_rag_status() -> dict:
    """Snapshot of the RAG embedding index for the admin telemetry tab."""
    import interpret_rag  # local import keeps the cold-start path lean
    ensure_db_initialized()
    with closing(get_connection()) as conn:
        settings = interpret_service.get_settings(conn)
        ollama_url = settings.get("ollama_url", interpret_service.DEFAULT_OLLAMA_URL)
        embed_model = settings.get("embed_model", interpret_rag.DEFAULT_EMBED_MODEL)
        return interpret_rag.rag_status(conn, model=embed_model, ollama_url=ollama_url)


def interpret_rag_build() -> dict:
    """Trigger (or refresh) the embedding index. Idempotent — skips
    entries already embedded under the current corpus signature.
    Returns the build statistics dict from interpret_rag.build_index.
    """
    import interpret_rag
    ensure_db_initialized()
    with closing(get_connection()) as conn:
        settings = interpret_service.get_settings(conn)
        ollama_url = settings.get("ollama_url", interpret_service.DEFAULT_OLLAMA_URL)
        embed_model = settings.get("embed_model", interpret_rag.DEFAULT_EMBED_MODEL)
        try:
            return interpret_rag.build_index(
                conn, model=embed_model, ollama_url=ollama_url
            )
        except interpret_rag.RagError as exc:
            return {"error": exc.code, "message": str(exc)}


def interpret_agent_trace(reading_id: int) -> dict:
    """Return the most recent agent trace for a reading. Empty steps
    list when no trace has been recorded yet (e.g. interpretation was
    run without a question)."""
    import interpret_agent
    ensure_db_initialized()
    with closing(get_connection()) as conn:
        steps = interpret_agent.load_trace(conn, reading_id)
    return {"reading_id": reading_id, "steps": steps}


def interpret_get_settings() -> dict:
    ensure_db_initialized()
    with closing(get_connection()) as conn:
        raw = interpret_service.get_settings(conn)
    # Mask API key — never return it to clients.
    api_key = raw.get("openrouter_api_key", "")
    return {
        "backend": raw.get("backend", "ollama"),
        "ollama_url": raw.get("ollama_url", interpret_service.DEFAULT_OLLAMA_URL),
        "ollama_model": raw.get("ollama_model", interpret_service.DEFAULT_OLLAMA_MODEL),
        "openrouter_model": raw.get(
            "openrouter_model", interpret_service.DEFAULT_OPENROUTER_MODEL
        ),
        "default_style": raw.get("default_style", "traditional"),
        "default_language": raw.get("default_language", "zh"),
        "openrouter_api_key_set": bool(api_key.strip()),
    }


_ALLOWED_SETTING_KEYS = {
    "backend",
    "ollama_url",
    "ollama_model",
    "openrouter_url",
    "openrouter_model",
    "openrouter_api_key",
    "default_style",
    "default_language",
}


def interpret_update_settings(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Body must be a JSON object")
    ensure_db_initialized()
    with closing(get_connection()) as conn:
        for key, value in payload.items():
            if key not in _ALLOWED_SETTING_KEYS:
                continue
            interpret_service.set_setting(conn, key, "" if value is None else str(value))
    return interpret_get_settings()


def interpret_fetch(reading_id: int, *, all_rows: bool = False):
    ensure_db_initialized()
    with closing(get_connection()) as conn:
        data = interpret_service.load_interpretation(conn, reading_id, all_rows=all_rows)
    return data


def _load_reading_for_interpret(reading_id: int) -> tuple[str, list[dict]] | None:
    """Pull the reading row + its cards in slot order. Returns
    (template_name, cards) where cards have the shape interpret_prompts
    expects. None if no such reading.
    """
    reading = fetch_reading(reading_id)
    if reading is None:
        return None
    cards = []
    for c in reading.get("cards", []):
        cards.append(
            {
                "slot": c["slot"],
                "slot_label": c.get("slotLabel") or f"Slot {c['slot']}",
                # card_id MUST be threaded through: interpret_rag.retrieve_for_cards
                # skips any card without one, which silently disables RAG injection
                # for the production path while traces still show classify+generate
                # as ok. The eval runner builds cards the same way and must too.
                "card_id": c.get("cardId"),
                "zh": c.get("zh", ""),
                "en": c.get("en", ""),
                "is_reversed": bool(c.get("isReversed")),
            }
        )
    template_name = reading.get("templateName") or "自由牌阵 / Free Spread"
    return template_name, cards


def get_interpretation_module_context(consultation: dict | None) -> dict:
    """Resolve trusted prompt metadata from the saved consultation record."""
    if consultation:
        spec = consultation_modules.require_enabled_module(
            consultation.get("moduleType")
        )
        module_payload = consultation.get("modulePayload")
    else:
        spec = consultation_modules.require_enabled_module("general_reading")
        module_payload = {}
    return {
        "prompt_version": spec["prompt_version"],
        "module_overlay": spec["prompt_overlay"] if consultation else None,
        "module_payload": dict(module_payload) if isinstance(module_payload, dict) else {},
        "output_contract": spec["output_contract"] if consultation else None,
        "module_safety_rules": list(spec["safety_rules"]) if consultation else [],
    }


def handle_api_request(method, parsed_url, body=b""):
    ensure_db_initialized()
    path = parsed_url.path.rstrip("/") or "/"

    cacheable_get = method == "GET" and _is_cacheable_api_get(path)
    cache_key = None
    if cacheable_get:
        cache_key = (_db_state_token(), path, parsed_url.query)
        with _READ_CACHE_LOCK:
            cached = _API_READ_CACHE.get(cache_key)
            if cached is not None:
                _API_READ_CACHE.move_to_end(cache_key)
                status, headers, resp_body = cached
                return status, dict(headers), resp_body

    result = _dispatch_api_request(method, parsed_url, path, body)

    if method in {"POST", "PUT", "DELETE"}:
        invalidate_read_caches()
    elif cacheable_get and cache_key is not None and result[0] == 200:
        with _READ_CACHE_LOCK:
            _API_READ_CACHE[cache_key] = (result[0], dict(result[1]), result[2])
            _API_READ_CACHE.move_to_end(cache_key)
            while len(_API_READ_CACHE) > _READ_CACHE_MAX:
                _API_READ_CACHE.popitem(last=False)
    return result


def _dispatch_api_request(method, parsed_url, path, body=b""):
    try:
        if method == "GET" and path == "/api/health":
            return json_response(200, {"ok": True, "database": "ready"})

        # ── Interpretation: non-streaming endpoints ─────────────
        if method == "GET" and path == "/api/interpret/health":
            return json_response(200, interpret_health())

        if method == "GET" and path == "/api/interpret/rag-status":
            return json_response(200, interpret_rag_status())

        if method == "POST" and path == "/api/interpret/rag-build":
            return json_response(200, interpret_rag_build())

        if method == "GET" and path == "/api/interpret/settings":
            return json_response(200, interpret_get_settings())

        if method == "POST" and path == "/api/interpret/settings":
            return json_response(200, interpret_update_settings(parse_json_body(body)))

        # /api/interpret/<id>/agent-trace — must come before the
        # catch-all below or "<id>" would swallow "agent-trace".
        if method == "GET" and path.startswith("/api/interpret/") and path.endswith("/agent-trace"):
            try:
                reading_id = int(path.split("/")[3])
            except (ValueError, IndexError):
                return error_response(400, "Invalid reading id")
            return json_response(200, interpret_agent_trace(reading_id))

        if method == "GET" and path.startswith("/api/interpret/"):
            reading_id = int(path.rsplit("/", 1)[1])
            all_rows = parse_qs(parsed_url.query).get("all", ["0"])[0] in ("1", "true")
            data = interpret_fetch(reading_id, all_rows=all_rows)
            if data is None:
                return error_response(404, "No interpretation for this reading")
            return json_response(200, data)
        # POST /api/interpret/<id> is handled separately (streaming);
        # it does NOT route through this function.

        if (
            method == "PUT"
            and path.startswith("/api/interpretations/")
            and path.endswith("/review")
        ):
            try:
                interpretation_id = int(path.split("/")[3])
            except (ValueError, IndexError):
                return error_response(400, "Invalid interpretation id")
            with closing(get_connection()) as conn:
                review = consultation_service.upsert_review(
                    conn,
                    interpretation_id=interpretation_id,
                    payload=parse_json_body(body),
                    reviewed_at=utc_now_iso(),
                )
            return json_response(200, review)

        if method == "GET" and path == "/api/consultation-modules":
            return json_response(
                200, consultation_modules.list_public_modules()
            )

        if method == "POST" and path == "/api/consultations":
            created = create_consultation(parse_json_body(body))
            return json_response(201, created)

        if method == "GET" and path == "/api/consultations":
            query = parse_qs(parsed_url.query)
            limit = int(query.get("limit", ["20"])[0])
            module_type = query.get("module_type", [None])[0]
            return json_response(
                200, fetch_consultations(limit, module_type)
            )

        if method == "GET" and path.startswith("/api/consultations/"):
            consultation_id = int(path.rsplit("/", 1)[1])
            consultation = fetch_consultation(consultation_id)
            if consultation is None:
                return error_response(404, "Consultation not found")
            return json_response(200, consultation)

        if method == "POST" and path == "/api/readings":
            created = create_reading(parse_json_body(body))
            return json_response(201, created)

        if method == "DELETE" and path == "/api/readings":
            return json_response(200, clear_readings())

        if method == "GET" and path == "/api/daily-draw":
            query = parse_qs(parsed_url.query)
            reading_date = query.get("date", [""])[0]
            reading = fetch_daily_draw(reading_date)
            if reading is None:
                return error_response(404, "Daily draw not found")
            return json_response(200, reading)

        if method == "POST" and path == "/api/daily-draw":
            status, reading = create_daily_draw(parse_json_body(body))
            return json_response(status, reading)

        if method == "GET" and path == "/api/readings":
            query = parse_qs(parsed_url.query)
            limit = query.get("limit", ["20"])[0]
            return json_response(200, fetch_readings(limit))

        if method == "GET" and path.startswith("/api/readings/"):
            reading_id = int(path.rsplit("/", 1)[1])
            reading = fetch_reading(reading_id)
            if reading is None:
                return error_response(404, "Reading not found")
            return json_response(200, reading)

        return error_response(404, "API route not found")
    except ValueError as exc:
        return error_response(400, str(exc))
    except sqlite3.Error as exc:
        return error_response(500, f"Database error: {exc}")


def _cache_control_for_static_path(normalized_path: str) -> str:
    if any(normalized_path.startswith(p) for p in _IMMUTABLE_ASSET_PREFIXES):
        return "public, max-age=86400"
    if any(normalized_path.startswith(p) for p in _REVALIDATE_ASSET_PREFIXES):
        return "public, max-age=300, must-revalidate"
    return "no-cache"


def _get_gzip_static_bytes(file_path: Path, st: os.stat_result) -> bytes:
    cache_key = (str(file_path), st.st_mtime_ns, st.st_size)
    with _STATIC_GZIP_CACHE_LOCK:
        cached = _STATIC_GZIP_CACHE.get(cache_key)
        if cached is not None:
            _STATIC_GZIP_CACHE.move_to_end(cache_key)
            return cached
    compressed = gzip.compress(file_path.read_bytes(), compresslevel=6)
    with _STATIC_GZIP_CACHE_LOCK:
        _STATIC_GZIP_CACHE[cache_key] = compressed
        _STATIC_GZIP_CACHE.move_to_end(cache_key)
        while len(_STATIC_GZIP_CACHE) > _STATIC_GZIP_CACHE_MAX:
            _STATIC_GZIP_CACHE.popitem(last=False)
    return compressed


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    for token in if_none_match.split(","):
        cleaned = token.strip()
        if cleaned == "*" or cleaned == etag or cleaned == f"W/{etag}":
            return True
    return False


class TarotRequestHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT_DIR), **kwargs)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def _accepts_gzip(self) -> bool:
        accept = self.headers.get("Accept-Encoding") or ""
        return "gzip" in accept.lower()

    def _send_cors_headers(self, *, vary_encoding: bool = False):
        origin = resolve_cors_origin(self.headers.get("Origin"))
        vary_tokens = []
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            vary_tokens.append("Origin")
        if vary_encoding:
            vary_tokens.append("Accept-Encoding")
        if vary_tokens:
            self.send_header("Vary", ", ".join(vary_tokens))

    def list_directory(self, path):
        self.send_error(403, "Directory listing is disabled")
        return None

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.send_header(
            "Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"
        )
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_static_or_redirect(self, *, head_only: bool = False):
        parsed = urlparse(self.path)
        if parsed.path in {"", "/"}:
            self.send_response(302)
            self.send_header("Location", "/Three.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not is_allowed_static_path(self.path):
            self.send_error(404, "Not found")
            return

        normalized = posixpath.normpath(unquote(parsed.path or ""))
        fs_path = Path(self.translate_path(self.path))
        try:
            resolved = fs_path.resolve(strict=True)
            resolved.relative_to(ROOT_DIR.resolve())
        except (OSError, ValueError):
            self.send_error(404, "Not found")
            return
        if not resolved.is_file():
            self.send_error(404, "Not found")
            return

        st = resolved.stat()
        ext = resolved.suffix.lower()
        compressible = ext in _COMPRESSIBLE_EXTENSIONS and st.st_size >= _GZIP_MIN_BYTES
        use_gzip = compressible and self._accepts_gzip()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}{"-gz" if use_gzip else ""}"'
        cache_control = _cache_control_for_static_path(normalized)

        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        ctype = self.guess_type(str(resolved))
        if use_gzip:
            payload = _get_gzip_static_bytes(resolved, st)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if not head_only:
                self.wfile.write(payload)
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
        self.send_header("Content-Length", str(st.st_size))
        self.end_headers()
        if not head_only:
            with resolved.open("rb") as fh:
                self.copyfile(fh, self.wfile)

    def do_HEAD(self):
        if self.path.startswith("/api/"):
            self.send_error(405, "Method not allowed")
            return
        self._serve_static_or_redirect(head_only=True)

    def do_GET(self):
        if self.path.startswith("/api/"):
            self.send_api_response(*handle_api_request("GET", urlparse(self.path)))
            return
        self._serve_static_or_redirect(head_only=False)

    def do_POST(self):
        if not self.path.startswith("/api/"):
            self.send_error(404, "Not found")
            return
        # Streaming interpret endpoint bypasses the buffered handler so we
        # can flush chunks to the client as the model emits them.
        parsed = urlparse(self.path)
        if _is_interpret_stream_post_path(parsed.path):
            self._handle_interpret_stream(parsed)
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.send_api_response(*handle_api_request("POST", parsed, body))

    def do_PUT(self):
        if not self.path.startswith("/api/"):
            self.send_error(404, "Not found")
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.send_api_response(
            *handle_api_request("PUT", urlparse(self.path), body)
        )

    def _handle_interpret_stream(self, parsed):
        """SSE stream `/api/interpret/<reading_id>` → forward model chunks
        to the client. Body may carry {style, language} overrides; missing
        keys fall back to interpret_settings defaults."""
        try:
            reading_id = int(parsed.path.rsplit("/", 1)[1])
        except (ValueError, IndexError):
            self.send_api_response(*error_response(400, "Invalid reading id"))
            return

        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        try:
            overrides = parse_json_body(body) if body else {}
        except ValueError as exc:
            self.send_api_response(*error_response(400, str(exc)))
            return

        ensure_db_initialized()
        loaded = _load_reading_for_interpret(reading_id)
        if loaded is None:
            self.send_api_response(*error_response(404, "Reading not found"))
            return
        template_name, cards = loaded

        # Concurrency guard: refuse if another interpret call is in
        # flight for this same reading_id.
        lock = _lock_for_reading(reading_id)
        if not lock.acquire(blocking=False):
            self.send_api_response(*error_response(409, "Interpretation already in progress"))
            return

        try:
            with closing(get_connection()) as conn:
                settings = interpret_service.get_settings(conn)
                style = overrides.get("style") or settings.get("default_style", "traditional")
                language = overrides.get("language") or settings.get("default_language", "zh")
                raw_q = overrides.get("question")
                request_question = str(raw_q).strip() if raw_q else None
                try:
                    question, consultation = (
                        consultation_service.resolve_interpret_context(
                            conn,
                            reading_id=reading_id,
                            request_question=request_question,
                            created_at=utc_now_iso(),
                        )
                    )
                except ValueError as exc:
                    self.send_api_response(*error_response(400, str(exc)))
                    return
                conn.commit()
                input_snapshot = consultation_service.build_input_snapshot(
                    consultation=consultation,
                    reading_id=reading_id,
                    template_name=template_name,
                    cards=cards,
                    style=style,
                    language=language,
                )
                module_context = get_interpretation_module_context(consultation)
                # Agent mode is on by default when a question is
                # present; clients can opt out with enable_agent=false.
                enable_agent = bool(overrides.get("enable_agent", True))
                raw_retries = overrides.get(
                    "max_retries", interpret_service.DEFAULT_MAX_AGENT_RETRIES
                )
                try:
                    max_retries = max(0, min(int(raw_retries), 2))
                except (TypeError, ValueError):
                    max_retries = interpret_service.DEFAULT_MAX_AGENT_RETRIES

                # Open the SSE response now (any error past this point
                # streams as a data:error frame, not an HTTP error code).
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self._send_cors_headers()
                self.end_headers()

                try:
                    for event in interpret_service.interpret_reading_events(
                        conn,
                        reading_id=reading_id,
                        cards=cards,
                        template_name=template_name,
                        style=style,
                        language=language,
                        question=question,
                        user_context=(
                            consultation["userContext"]
                            if consultation
                            else None
                        ),
                        enable_agent=enable_agent,
                        max_retries=max_retries,
                        input_snapshot=input_snapshot,
                        prompt_version=module_context["prompt_version"],
                        module_overlay=module_context["module_overlay"],
                        module_payload=module_context["module_payload"],
                        output_contract=module_context["output_contract"],
                        module_safety_rules=module_context["module_safety_rules"],
                    ):
                        frame = "data: " + json.dumps(
                            event, ensure_ascii=False
                        ) + "\n\n"
                        self.wfile.write(frame.encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b"data: {\"done\": true}\n\n")
                    self.wfile.flush()
                except interpret_service.InterpretError as exc:
                    err = {"error": exc.code, "message": str(exc)}
                    self.wfile.write(("data: " + json.dumps(err) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # client aborted; nothing to clean up
        finally:
            invalidate_read_caches()
            lock.release()

    def do_DELETE(self):
        if not self.path.startswith("/api/"):
            self.send_error(404, "Not found")
            return
        self.send_api_response(*handle_api_request("DELETE", urlparse(self.path)))

    def send_api_response(self, status, headers, body):
        use_gzip = len(body) >= _API_GZIP_MIN_BYTES and self._accepts_gzip()
        payload = gzip.compress(body, compresslevel=6) if use_gzip else body
        self.send_response(status)
        self._send_cors_headers(vary_encoding=use_gzip)
        for key, value in headers.items():
            self.send_header(key, value)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def parse_cli_args(argv=None):
    env_port = DEFAULT_PORT
    raw_env_port = os.environ.get("PORT", "").strip()
    if raw_env_port.isdigit():
        env_port = int(raw_env_port)
    parser = argparse.ArgumentParser(description="Run the Akashic Tarot local server.")
    parser.add_argument(
        "--port",
        type=int,
        default=env_port,
        help=f"Port to listen on (default: {DEFAULT_PORT}, or $PORT)",
    )
    parser.add_argument(
        "--host",
        default="localhost",
        help="Host interface to bind (default: localhost)",
    )
    return parser.parse_args(argv)


def run(port=DEFAULT_PORT, host="localhost"):
    init_db()
    mimetypes.add_type("application/javascript; charset=utf-8", ".js")
    server = ThreadingHTTPServer((host, port), TarotRequestHandler)
    print(f"Akashic Tarot running at http://{host}:{port}/Three.html")
    print(f"Admin console:           http://{host}:{port}/admin.html")
    print(f"Agent telemetry:         http://{host}:{port}/telemetry.html")
    print(f"SQLite database:         {DB_PATH}")
    server.serve_forever()


if __name__ == "__main__":
    args = parse_cli_args()
    run(port=args.port, host=args.host)
