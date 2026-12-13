"""Persistent conversation log backed by PostgreSQL.

Every user request, assistant answer, and announcement is appended here —
timestamped and origin-labeled — and browsed via the full-screen conversation
log view (GET /api/conversation/log). The ai-server is the ONLY writer;
satellites are HTTP clients of the server, so single-writer semantics hold no
matter how many phones are paired.

Design rules:
- A database failure must NEVER break a turn: `log()` swallows everything.
- Startup must never block on postgres: `connect()` is launched as a
  background task with retry/backoff, and `log()`/`fetch()` lazily reconnect
  (single-flight) so a postgres restart heals without an ai-server restart.
- `origin` stores the pairing `device_name` for satellite turns (never the
  secret token — resolved by the caller at write time), NULL for kiosk/voice,
  or a source label for announcements ('api', 'mqtt', 'openclaw', 'voice-tool').
- Empty DSN ⇒ feature disabled: writes no-op, reads report `disabled`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

try:  # the test env has no asyncpg; tests patch `asyncpg.create_pool`
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None

log = logging.getLogger("hal.conversation_log")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_log (
    id     BIGSERIAL    PRIMARY KEY,
    ts     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    kind   TEXT         NOT NULL,
    text   TEXT         NOT NULL,
    origin TEXT,
    meta   JSONB
);
CREATE INDEX IF NOT EXISTS conversation_log_id_desc ON conversation_log (id DESC);

-- Schema evolution happens HERE: idempotent statements run on EVERY connect
-- (there is no migration framework). v2 (June 2026) adds orb images to the
-- log: a downscaled thumbnail per shown image, kind='image'. v1 installs had
-- the kind CHECK inline on the column — postgres auto-named it
-- conversation_log_kind_check, so the drop/add pair below both migrates v1
-- and is a cheap no-op revalidation on an already-current table.
ALTER TABLE conversation_log ADD COLUMN IF NOT EXISTS image BYTEA;
ALTER TABLE conversation_log ADD COLUMN IF NOT EXISTS image_mime TEXT;
ALTER TABLE conversation_log DROP CONSTRAINT IF EXISTS conversation_log_kind_check;
ALTER TABLE conversation_log ADD CONSTRAINT conversation_log_kind_check
    CHECK (kind IN ('user','assistant','announcement','image'));

-- Voice notes (Nov 2026): transcribed satellite recordings, browsed in the
-- Notes view (GET /api/notes) and exposed to agents over MCP.
CREATE TABLE IF NOT EXISTS voice_notes (
    id         BIGSERIAL    PRIMARY KEY,
    ts         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    text       TEXT         NOT NULL,
    origin     TEXT,
    duration_s REAL
);
CREATE INDEX IF NOT EXISTS voice_notes_id_desc ON voice_notes (id DESC);

-- People (Dec 2026): rows can belong to a person (people.py). `private` rows
-- are only returned to their owner; everything older is the household's.
ALTER TABLE conversation_log ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE conversation_log ADD COLUMN IF NOT EXISTS private BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE voice_notes ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE voice_notes ADD COLUMN IF NOT EXISTS private BOOLEAN NOT NULL DEFAULT FALSE;
"""

# Who may see a row: shared rows, or private rows of the asking person
# ($n = their person id, '' for the household / an unknown caller).
def _who(n: int) -> str:
    return f"(NOT private OR (owner <> '' AND owner = ${n}))"

VALID_KINDS = ("user", "assistant", "announcement", "image")


class ConversationLog:
    """Append + page the conversation log. Safe to use before/without postgres."""

    def __init__(self, dsn: str):
        self.dsn = (dsn or "").strip()
        self._pool = None
        self._connect_lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.dsn) and asyncpg is not None

    @property
    def connected(self) -> bool:
        return self._pool is not None

    async def connect(self) -> None:
        """Background-startup path: retry/backoff so a slow postgres boot never
        blocks (or kills) ai-server startup."""
        if not self.enabled:
            if self.dsn and asyncpg is None:
                log.warning("conversation_log: asyncpg not installed — logging disabled")
            else:
                log.info("conversation_log: no DSN configured — logging disabled")
            return
        delay = 1.0
        for attempt in range(12):
            if await self._try_connect():
                return
            await asyncio.sleep(delay)
            delay = min(delay * 1.7, 8.0)
        log.error("conversation_log: could not reach postgres — will keep retrying lazily on use")

    async def _try_connect(self) -> bool:
        """Single connect attempt (used by connect() retries and lazy reconnect)."""
        if not self.enabled:
            return False
        async with self._connect_lock:
            if self._pool is not None:
                return True
            try:
                pool = await asyncpg.create_pool(
                    dsn=self.dsn, min_size=1, max_size=4, command_timeout=10,
                )
                async with pool.acquire() as conn:
                    await conn.execute(_SCHEMA)
                self._pool = pool
                log.info("conversation_log: connected to postgres")
                return True
            except Exception as e:
                log.warning(f"conversation_log: connect failed: {type(e).__name__}: {e}")
                return False

    async def log(
        self,
        kind: str,
        text: str,
        origin: str | None = None,
        meta: dict | None = None,
        image: bytes | None = None,
        image_mime: str | None = None,
        owner: str | None = None,
        private: bool = False,
    ) -> int | None:
        """Append one entry. NEVER raises — a DB hiccup must not break a turn.
        `image` stores a (caller-downscaled) thumbnail for kind='image' rows;
        pages never ship the bytes — the view loads them lazily via
        fetch_image(). Returns the new row id (used to build a push-notification
        image URL), or None when disabled/dropped/failed."""
        try:
            text = (text or "").strip()
            if not text or kind not in VALID_KINDS:
                return None
            if self._pool is None and not await self._try_connect():
                log.warning(f"conversation_log: dropping {kind} entry (postgres unavailable)")
                return None
            async with self._pool.acquire() as conn:
                row_id = await conn.fetchval(
                    "INSERT INTO conversation_log (kind, text, origin, meta, image, image_mime, owner, private) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
                    kind, text, origin,
                    json.dumps(meta) if meta is not None else None,
                    image, image_mime, owner or "", bool(private and owner),
                )
            return int(row_id) if row_id is not None else None
        except Exception as e:
            log.warning(f"conversation_log: write failed ({type(e).__name__}: {e}) — entry dropped")
            # A failed write often means a dead pool (postgres restarted).
            # Drop it so the next call lazily reconnects.
            self._pool = None
            return None

    async def fetch(self, limit: int = 100, before_id: int | None = None,
                    person: str | None = None) -> dict:
        """One page, newest-first query reversed to ASC (oldest→newest) for
        direct append/prepend in the view. Raises on DB failure (the HTTP
        layer maps it to 503)."""
        limit = max(1, min(500, int(limit)))
        if not self.enabled:
            return {"rows": [], "has_more": False, "disabled": True}
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, ts, kind, text, origin, meta, "
                "(image IS NOT NULL) AS has_image, owner, private FROM conversation_log "
                "WHERE ($1::bigint IS NULL OR id < $1) AND " + _who(3) + " "
                "ORDER BY id DESC LIMIT $2",
                before_id, limit, person or "",
            )
        out: list[dict[str, Any]] = []
        for r in reversed(rows):  # ASC for the client
            meta = r["meta"]
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (TypeError, ValueError):
                    meta = None
            out.append({
                "id": r["id"],
                "ts": r["ts"].isoformat() if r["ts"] is not None else None,
                "kind": r["kind"],
                "text": r["text"],
                "origin": r["origin"],
                "meta": meta,
                "has_image": bool(r["has_image"]),
                "owner": r.get("owner") or "",
                "private": bool(r.get("private")),
            })
        return {"rows": out, "has_more": len(rows) == limit}

    async def fetch_image(self, row_id: int, person: str | None = None) -> tuple[bytes, str] | None:
        """The stored thumbnail (bytes, mime) for one row, or None. Raises on
        DB failure (the HTTP layer maps it to 503), like fetch()."""
        if not self.enabled:
            return None
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        async with self._pool.acquire() as conn:
            r = await conn.fetchrow(
                "SELECT image, image_mime FROM conversation_log WHERE id = $1 AND " + _who(2),
                int(row_id), person or "",
            )
        if r is None or r["image"] is None:
            return None
        return bytes(r["image"]), r["image_mime"] or "image/jpeg"

    # --- voice notes ---------------------------------------------------------

    @staticmethod
    def _note_row(r) -> dict:
        dur = r["duration_s"]
        return {
            "id": r["id"],
            "ts": r["ts"].isoformat() if r["ts"] is not None else None,
            "text": r["text"],
            "origin": r["origin"],
            "duration_s": round(float(dur), 2) if dur is not None else None,
            "owner": r.get("owner") or "",
            "private": bool(r.get("private")),
        }

    async def add_note(self, text: str, origin: str | None = None,
                       duration_s: float | None = None, owner: str | None = None,
                       private: bool = False) -> dict | None:
        """Store one transcribed voice note. NEVER raises (same rule as
        log()): returns the stored row dict, or None when disabled / empty /
        postgres unavailable — the caller still hands the text back to the
        recording device so a transcription is never silently lost."""
        try:
            text = (text or "").strip()
            if not text:
                return None
            if self._pool is None and not await self._try_connect():
                log.warning("conversation_log: voice note not stored (postgres unavailable)")
                return None
            async with self._pool.acquire() as conn:
                r = await conn.fetchrow(
                    "INSERT INTO voice_notes (text, origin, duration_s, owner, private) "
                    "VALUES ($1, $2, $3, $4, $5) RETURNING id, ts, text, origin, duration_s, owner, private",
                    text, origin,
                    float(duration_s) if duration_s is not None else None,
                    owner or "", bool(private and owner),
                )
            return self._note_row(r) if r is not None else None
        except Exception as e:
            log.warning(f"conversation_log: voice note write failed ({type(e).__name__}: {e})")
            self._pool = None
            return None

    async def fetch_notes(self, limit: int = 100, before_id: int | None = None,
                          q: str | None = None, person: str | None = None) -> dict:
        """One page of voice notes, ASC (oldest→newest) like fetch(). `q` is a
        case-insensitive substring filter. Raises on DB failure (→ 503)."""
        limit = max(1, min(500, int(limit)))
        if not self.enabled:
            return {"rows": [], "has_more": False, "disabled": True}
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        q = (q or "").strip()
        pattern = None
        if q:
            # Escape LIKE metacharacters so the query is a literal substring.
            esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{esc}%"
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, ts, text, origin, duration_s, owner, private FROM voice_notes "
                "WHERE ($1::bigint IS NULL OR id < $1) "
                "AND ($2::text IS NULL OR text ILIKE $2) AND " + _who(4) + " "
                "ORDER BY id DESC LIMIT $3",
                before_id, pattern, limit, person or "",
            )
        return {"rows": [self._note_row(r) for r in reversed(rows)],
                "has_more": len(rows) == limit}

    async def get_note(self, note_id: int, person: str | None = None) -> dict | None:
        """One note by id, or None. Raises on DB failure."""
        if not self.enabled:
            return None
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        async with self._pool.acquire() as conn:
            r = await conn.fetchrow(
                "SELECT id, ts, text, origin, duration_s, owner, private FROM voice_notes "
                "WHERE id = $1 AND " + _who(2),
                int(note_id), person or "",
            )
        return self._note_row(r) if r is not None else None

    async def set_note_private(self, note_id: int, person: str, private: bool) -> dict | None:
        """The note's owner (or anyone, for a household note, which then becomes
        theirs) decides who sees it. None when they can't."""
        if not self.enabled or not person:
            return None
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        async with self._pool.acquire() as conn:
            r = await conn.fetchrow(
                "UPDATE voice_notes SET private = $3, owner = CASE WHEN $3 THEN $2 ELSE owner END "
                "WHERE id = $1 AND owner IN ('', $2) "
                "RETURNING id, ts, text, origin, duration_s, owner, private",
                int(note_id), person, bool(private),
            )
        return self._note_row(r) if r is not None else None

    async def delete_note(self, note_id: int, person=None, *, any_owner: bool = False) -> bool:
        """Delete one note; True iff a row was removed. Raises on DB failure."""
        if not self.enabled:
            return False
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        async with self._pool.acquire() as conn:
            r = await conn.fetchval(
                "DELETE FROM voice_notes WHERE id = $1 AND ($3 OR " + _who(2) + ") RETURNING id",
                int(note_id), person or "", bool(any_owner),
            )
        return r is not None

    async def hand_over(self, person: str, keep: bool) -> None:
        """A person was removed: their private notes and log entries are deleted,
        or (keep) become the household's."""
        if not self.enabled or not person:
            return
        if self._pool is None and not await self._try_connect():
            raise RuntimeError("conversation log database unavailable")
        async with self._pool.acquire() as conn:
            for table in ("voice_notes", "conversation_log"):
                if keep:
                    await conn.execute(f"UPDATE {table} SET owner = '', private = FALSE WHERE owner = $1", person)
                else:
                    await conn.execute(f"DELETE FROM {table} WHERE owner = $1 AND private", person)
                    await conn.execute(f"UPDATE {table} SET owner = '' WHERE owner = $1", person)

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            try:
                await pool.close()
            except Exception:
                pass
