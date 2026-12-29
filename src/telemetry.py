"""Usage telemetry: every Gemini call (tokens, latency, errors), voice tool calls and tasks.

Stored locally in `.skydive_metrics.db` (SQLite) and read by `python -m src.dashboard`.
Recording must never break or slow the agent: every write is best-effort and swallows errors.
"""

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_METRICS_PATH = ROOT / ".skydive_metrics.db"
PRICING_PATH = ROOT / "pricing.json"

# USD per 1M tokens, Standard (paid) tier, from ai.google.dev/gemini-api/docs/pricing
# (read 2026-12-29). Edit pricing.json to override; the free tier costs nothing.
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"in_text": 0.30, "in_image": 0.30, "in_audio": 0.30, "out_text": 2.50, "out_audio": 2.50},
    "gemini-3.1-flash-lite": {"in_text": 0.25, "in_image": 0.25, "in_audio": 0.50, "out_text": 1.50, "out_audio": 1.50},
    "gemini-3.6-flash": {"in_text": 0.75, "in_image": 0.75, "in_audio": 0.75, "out_text": 3.75, "out_audio": 3.75},
    "gemini-live-1": {"in_text": 0.75, "in_image": 1.00, "in_audio": 3.00, "out_text": 4.50, "out_audio": 12.00},
    "gemini-3.1-flash-live-preview": {"in_text": 0.75, "in_image": 1.00, "in_audio": 3.00, "out_text": 4.50, "out_audio": 12.00},
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,          -- visao | zoom | voz
    model TEXT NOT NULL,
    ok INTEGER NOT NULL,
    error_code TEXT,
    latency_ms INTEGER,
    in_text INTEGER DEFAULT 0,
    in_image INTEGER DEFAULT 0,
    in_audio INTEGER DEFAULT 0,
    out_text INTEGER DEFAULT 0,
    out_audio INTEGER DEFAULT 0,
    thinking INTEGER DEFAULT 0,
    total INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0,
    task_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON api_calls(ts);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    ts_start REAL NOT NULL,
    ts_end REAL,
    goal TEXT,
    origin TEXT,                   -- voz | cli
    success INTEGER,
    exit_code INTEGER,
    steps INTEGER,
    summary TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_ts ON tasks(ts_start);
CREATE TABLE IF NOT EXISTS voice_tools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    ok INTEGER,
    cancelled INTEGER DEFAULT 0,
    latency_ms INTEGER,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_tools_ts ON voice_tools(ts);
"""

_lock = threading.Lock()
_initialized: set[str] = set()
_current_task = threading.local()
_pricing_cache: Optional[dict[str, dict[str, float]]] = None


def _db_path() -> Path:
    return DEFAULT_METRICS_PATH


def connect(path: Optional[Path] = None) -> sqlite3.Connection:
    db = Path(path or _db_path())
    conn = sqlite3.connect(db, timeout=2.0)
    key = str(db)
    if key not in _initialized:
        conn.executescript(_SCHEMA)
        _initialized.add(key)
    return conn


def _write(sql: str, params: tuple[Any, ...]) -> None:
    try:
        with _lock:
            conn = connect()
            try:
                conn.execute(sql, params)
                conn.commit()
            finally:
                conn.close()
    except Exception as exc:  # telemetry must never break the agent
        logger.debug("Telemetria falhou: %s", exc)


def pricing() -> dict[str, dict[str, float]]:
    global _pricing_cache
    if _pricing_cache is None:
        table = {k: dict(v) for k, v in DEFAULT_PRICING.items()}
        try:
            if PRICING_PATH.exists():
                override = json.loads(PRICING_PATH.read_text(encoding="utf-8"))
                for model, prices in override.get("models", {}).items():
                    table.setdefault(model, {}).update(prices)
        except Exception as exc:
            logger.warning("pricing.json inválido, usando preços padrão: %s", exc)
        _pricing_cache = table
    return _pricing_cache


def estimate_cost(model: str, counts: dict[str, int]) -> float:
    p = pricing().get(model)
    if not p:
        return 0.0
    usd = (
        counts.get("in_text", 0) * p.get("in_text", 0)
        + counts.get("in_image", 0) * p.get("in_image", 0)
        + counts.get("in_audio", 0) * p.get("in_audio", 0)
        + (counts.get("out_text", 0) + counts.get("thinking", 0)) * p.get("out_text", 0)
        + counts.get("out_audio", 0) * p.get("out_audio", 0)
    )
    return usd / 1_000_000


def _modality_counts(details: Any) -> dict[str, int]:
    out = {"text": 0, "image": 0, "audio": 0}
    for d in details or []:
        mod = str(getattr(getattr(d, "modality", None), "value", getattr(d, "modality", ""))).upper()
        n = int(getattr(d, "token_count", 0) or 0)
        if "AUDIO" in mod:
            out["audio"] += n
        elif "IMAGE" in mod or "VIDEO" in mod:
            out["image"] += n
        else:
            out["text"] += n
    return out


def usage_counts(usage: Any) -> dict[str, int]:
    """Normalize generate_content / Live usage metadata into billable buckets."""
    if usage is None:
        return {}
    prompt = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_total = int(
        getattr(usage, "candidates_token_count", None) or getattr(usage, "response_token_count", None) or 0
    )
    thinking = int(getattr(usage, "thoughts_token_count", 0) or 0)
    total = int(getattr(usage, "total_token_count", 0) or (prompt + out_total + thinking))
    ins = _modality_counts(getattr(usage, "prompt_tokens_details", None))
    outs = _modality_counts(
        getattr(usage, "candidates_tokens_details", None) or getattr(usage, "response_tokens_details", None)
    )
    # Tokens without a modality breakdown (system prompt, tools) are billed as text.
    ins["text"] += max(0, prompt - sum(ins.values()))
    out_audio = outs["audio"]
    return {
        "in_text": ins["text"],
        "in_image": ins["image"],
        "in_audio": ins["audio"],
        "out_text": max(0, out_total - out_audio),
        "out_audio": out_audio,
        "thinking": thinking,
        "total": total,
    }


def record_call(
    source: str,
    model: str,
    ok: bool,
    latency_ms: Optional[float],
    usage: Any = None,
    error_code: Optional[str] = None,
) -> None:
    counts = usage_counts(usage)
    _write(
        "INSERT INTO api_calls (ts, source, model, ok, error_code, latency_ms, in_text, in_image, in_audio, "
        "out_text, out_audio, thinking, total, cost_usd, task_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            time.time(), source, model, int(ok), error_code,
            None if latency_ms is None else int(latency_ms),
            counts.get("in_text", 0), counts.get("in_image", 0), counts.get("in_audio", 0),
            counts.get("out_text", 0), counts.get("out_audio", 0), counts.get("thinking", 0),
            counts.get("total", 0), estimate_cost(model, counts), current_task_id(),
        ),
    )


def record_tool(tool: str, ok: Optional[bool], latency_ms: float, cancelled: bool = False, detail: str = "") -> None:
    _write(
        "INSERT INTO voice_tools (ts, tool, ok, cancelled, latency_ms, detail) VALUES (?,?,?,?,?,?)",
        (time.time(), tool, None if ok is None else int(ok), int(cancelled), int(latency_ms), detail[:200]),
    )


def start_task(goal: str, origin: str) -> str:
    task_id = uuid.uuid4().hex[:12]
    _current_task.value = task_id
    _write("INSERT INTO tasks (id, ts_start, goal, origin) VALUES (?,?,?,?)", (task_id, time.time(), goal[:300], origin))
    return task_id


def end_task(task_id: str, success: bool, exit_code: int, steps: int, summary: str) -> None:
    _write(
        "UPDATE tasks SET ts_end=?, success=?, exit_code=?, steps=?, summary=? WHERE id=?",
        (time.time(), int(success), exit_code, steps, (summary or "")[:300], task_id),
    )
    if getattr(_current_task, "value", None) == task_id:
        _current_task.value = None


def current_task_id() -> Optional[str]:
    return getattr(_current_task, "value", None)
