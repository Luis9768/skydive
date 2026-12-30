"""Local SQLite memory: past task episodes, learned facts about this computer, and app aliases."""

from pathlib import Path
import re
import sqlite3
import time
import unicodedata
from typing import Optional

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / ".skydive_memory.db"
MAX_FACTS = 300
_STOPWORDS = {
    "abrir", "abre", "para", "com", "que", "uma", "the", "and", "pelo", "pela", "dos", "das",
    "nos", "nas", "por", "seu", "sua", "meu", "minha", "esta", "este", "isso", "depois",
}


def _norm_tokens(text: str) -> set[str]:
    deaccented = "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)
    ).lower()
    return {t for t in re.split(r"[^a-z0-9]+", deaccented) if len(t) >= 3 and t not in _STOPWORDS}


# Screen-specific details change every time a page loads: element numbers from the
# accessibility tree ('elemento 28', 'ID 13'), pixel positions ('y=26'), a spreadsheet row
# ('linha 39'). Learned as "facts" they mislead later tasks, so they are never kept or used.
_VOLATILE_RE = re.compile(
    r"(?i)\b(?:id|ids|element_id|elemento|elementos)\b|\b[xy]\s*=\s*\d+|\blinha\s+\d+"
)
_VOLATILE_PART_RE = re.compile(
    r"(?i)\s*\(\s*(?:id|element_id|elemento)\s*\d+\s*\)|\b(?:id|element_id|elemento)\s*\d+"
)


def is_volatile_fact(text: str) -> bool:
    """True when the 'fact' only describes one screen (element numbers, pixels, rows)."""
    return bool(_VOLATILE_RE.search(text or ""))


def scrub_volatile(text: str) -> str:
    """Drop element numbers from a past goal ('clicar no campo (elemento 28)' -> 'clicar no campo')."""
    return " ".join(_VOLATILE_PART_RE.sub("", text or "").split())


def _norm_key(text: str) -> str:
    return " ".join(sorted(_norm_tokens(text)))


class EpisodicMemory:
    """Stores past successful automations, reusable facts about this PC and resolved app names."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or DEFAULT_DB_PATH
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path), timeout=2.0)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    goal TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS computer_facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    fact TEXT NOT NULL,
                    norm_key TEXT NOT NULL UNIQUE,
                    source_goal TEXT NOT NULL DEFAULT '',
                    hits INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_aliases (
                    query_norm TEXT PRIMARY KEY,
                    resolved_name TEXT NOT NULL,
                    location TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    uses INTEGER NOT NULL DEFAULT 1
                )
                """
            )

    # ------------------------------------------------------------------ episodes
    def save_episode(self, goal: str, summary: str, notes: list[str] | None = None) -> None:
        """Persist a completed task episode for future reference."""
        joined_notes = " | ".join(notes[-5:]) if notes else ""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO task_episodes (created_at, goal, summary, notes) VALUES (?, ?, ?, ?)",
                (time.time(), goal.strip(), summary.strip(), joined_notes),
            )

    def retrieve_relevant(self, goal: str, limit: int = 2) -> list[str]:
        """Return up to `limit` relevant past episodes by keyword overlap (accent-insensitive)."""
        tokens = _norm_tokens(goal)
        if not tokens:
            return []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT goal, summary, notes FROM task_episodes ORDER BY id DESC LIMIT 60"
                ).fetchall()
        except Exception:
            return []

        scored: list[tuple[int, str]] = []
        for past_goal, past_summary, past_notes in rows:
            hay = _norm_tokens(f"{past_goal} {past_summary} {past_notes}")
            hits = len(tokens & hay)
            if hits > 0:
                tip = f"Objetivo anterior: {scrub_volatile(past_goal)} -> {scrub_volatile(past_summary)}"
                if past_notes:
                    tip += f" (Notas: {scrub_volatile(past_notes)})"
                scored.append((hits, tip))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [tip for _, tip in scored[:limit]]

    # ------------------------------------------------------------------ facts
    def save_facts(self, facts: list[str], source_goal: str = "") -> int:
        """Store reusable facts about this computer (deduplicated). Returns how many were new."""
        added = 0
        now = time.time()
        with self._connect() as conn:
            for fact in facts:
                cleaned = " ".join(fact.split())[:300]
                key = _norm_key(cleaned)
                if not cleaned or not key or is_volatile_fact(cleaned):
                    continue
                cur = conn.execute(
                    "UPDATE computer_facts SET updated_at = ?, fact = ? WHERE norm_key = ?",
                    (now, cleaned, key),
                )
                if cur.rowcount == 0:
                    conn.execute(
                        "INSERT INTO computer_facts (created_at, updated_at, fact, norm_key, source_goal) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (now, now, cleaned, key, source_goal.strip()[:300]),
                    )
                    added += 1
            # Keep the table bounded: drop the least useful/oldest facts.
            conn.execute(
                "DELETE FROM computer_facts WHERE id NOT IN ("
                "SELECT id FROM computer_facts ORDER BY hits DESC, updated_at DESC LIMIT ?)",
                (MAX_FACTS,),
            )
        return added

    def retrieve_facts(self, context: str, limit: int = 6) -> list[str]:
        """Return facts relevant to the goal/window context (keyword overlap, then usefulness)."""
        tokens = _norm_tokens(context)
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT id, fact, source_goal, hits FROM computer_facts"
                ).fetchall()
        except Exception:
            return []
        scored: list[tuple[int, int, int, str]] = []
        for fid, fact, source_goal, hits in rows:
            if is_volatile_fact(fact):
                continue
            overlap = len(tokens & _norm_tokens(f"{fact} {source_goal}")) if tokens else 0
            if overlap > 0:
                scored.append((overlap, hits, fid, fact))
        scored.sort(key=lambda r: (r[0], r[1], r[2]), reverse=True)
        chosen = scored[:limit]
        if chosen:
            try:
                with self._connect() as conn:
                    conn.executemany(
                        "UPDATE computer_facts SET hits = hits + 1 WHERE id = ?",
                        [(r[2],) for r in chosen],
                    )
            except Exception:
                pass
        return [r[3] for r in chosen]

    def top_facts(self, limit: int = 15) -> list[str]:
        """Most used facts (for the voice model's instruction)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT fact FROM computer_facts ORDER BY hits DESC, updated_at DESC"
                ).fetchall()
        except Exception:
            return []
        return [r[0] for r in rows if not is_volatile_fact(r[0])][:limit]

    def purge_volatile_facts(self) -> int:
        """Delete stored facts that only describe one screen. Returns how many were removed."""
        try:
            with self._connect() as conn:
                rows = conn.execute("SELECT id, fact FROM computer_facts").fetchall()
                bad = [(fid,) for fid, fact in rows if is_volatile_fact(fact)]
                conn.executemany("DELETE FROM computer_facts WHERE id = ?", bad)
            return len(bad)
        except Exception:
            return 0

    # ------------------------------------------------------------------ app aliases
    def remember_app(self, query: str, resolved_name: str, location: str, kind: str) -> None:
        """Remember how a spoken app/site name was resolved (shortcut path, exe, AppID)."""
        key = _norm_key(query) or query.strip().lower()
        if not key:
            return
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO app_aliases (query_norm, resolved_name, location, kind, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(query_norm) DO UPDATE SET "
                "resolved_name = excluded.resolved_name, location = excluded.location, "
                "kind = excluded.kind, updated_at = excluded.updated_at, uses = uses + 1",
                (key, resolved_name, location, kind, time.time()),
            )

    def lookup_app(self, query: str) -> Optional[tuple[str, str, str]]:
        """Return (resolved_name, location, kind) learned for this spoken name, if any."""
        key = _norm_key(query) or query.strip().lower()
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT resolved_name, location, kind FROM app_aliases WHERE query_norm = ?",
                    (key,),
                ).fetchone()
        except Exception:
            return None
        return (row[0], row[1], row[2]) if row else None

    def forget_app(self, query: str) -> None:
        key = _norm_key(query) or query.strip().lower()
        with self._connect() as conn:
            conn.execute("DELETE FROM app_aliases WHERE query_norm = ?", (key,))
