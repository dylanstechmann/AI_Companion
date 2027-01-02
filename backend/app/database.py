"""
AI Companion – Async SQLite Database Layer
===========================================
All database access runs through ``aiosqlite`` for non-blocking I/O.

Tables
------
* **characters**         – AI personas the user can chat with.
* **messages**           – Full conversation history per character.
* **users**              – Authenticated accounts.
* **payments**           – Payment invoices and settlement status.
* **usage_logs**         – Credit usage audit entries.
* **user_credits**       – Per-user credit balances.
* **push_subscriptions** – Web Push subscriptions per user.
* **research_jobs**           – Deep-research requests, progress, and reports.
* **chat_pdfs**               – PDFs attached to chat replies for the generating account.
* **character_relationships** – Per-account affection and streak state for companion-mode characters.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any, Optional
import uuid

import aiosqlite

from app import config
from app.characters import DEFAULT_CHARACTERS
from app.companion import score_interaction, serialize_relationship
from app.http_utils import SAFE_UPLOAD_FILENAME_RE, UPLOAD_URL_PREFIX

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 9

_DEFAULT_AVATAR_3D_BY_NAME: dict[str, str] = {
    c["name"]: c.get("avatar_3d_url", "")
    for c in DEFAULT_CHARACTERS
    if c.get("avatar_3d_url")
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_ensured_db_dirs: set[str] = set()


def _db_path() -> str:
    """Return the resolved database file path, ensuring parent dirs once per directory."""
    settings = config.get_settings()
    path = settings.DATABASE_PATH
    parent_str = str(Path(path).parent)
    if parent_str not in _ensured_db_dirs:
        Path(parent_str).mkdir(parents=True, exist_ok=True)
        _ensured_db_dirs.add(parent_str)
    return path


@asynccontextmanager
async def _connect():
    """Open a connection with row-factory, busy_timeout, and foreign_keys."""
    conn = await aiosqlite.connect(_db_path())
    conn.row_factory = aiosqlite.Row
    try:
        await conn.execute("PRAGMA busy_timeout = 5000")
        await conn.execute("PRAGMA foreign_keys = ON")
        yield conn
    finally:
        await conn.close()


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """Convert an ``aiosqlite.Row`` to a plain dict."""
    return dict(row)


async def _table_columns(db: aiosqlite.Connection, table_name: str) -> set[str]:
    """Return the set of column names for *table_name*."""
    cursor = await db.execute(f"PRAGMA table_info({table_name})")
    rows = await cursor.fetchall()
    return {row["name"] for row in rows}


# ---------------------------------------------------------------------------
# Schema initialisation & versioned migrations
# ---------------------------------------------------------------------------

async def init_db() -> None:
    """Create tables if they do not exist and run versioned migrations."""
    async with _connect() as db:
        await db.execute("PRAGMA journal_mode=WAL")

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS characters (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                name                   TEXT    NOT NULL,
                description            TEXT    NOT NULL DEFAULT '',
                system_prompt          TEXT    NOT NULL,
                is_default             BOOLEAN NOT NULL DEFAULT 0,
                created_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                user_id                INTEGER REFERENCES users(id),
                avatar_url             TEXT DEFAULT '',
                appearance_description TEXT DEFAULT '',
                avatar_3d_url          TEXT DEFAULT '',
                companion_mode         BOOLEAN NOT NULL DEFAULT 0,
                voice_id               TEXT NOT NULL DEFAULT '',
                model_override         TEXT NOT NULL DEFAULT '',
                greeting               TEXT NOT NULL DEFAULT '',
                starter_prompts        TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                character_id INTEGER NOT NULL,
                role         TEXT    NOT NULL,
                content      TEXT    NOT NULL,
                image_url    TEXT,
                created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                user_id      INTEGER REFERENCES users(id),
                FOREIGN KEY (character_id) REFERENCES characters(id)
                    ON DELETE CASCADE
            )
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_character
                ON messages(character_id, created_at)
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                email         TEXT    NOT NULL UNIQUE,
                password_hash TEXT    NOT NULL,
                display_name  TEXT    DEFAULT '',
                created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                is_active     BOOLEAN NOT NULL DEFAULT 1
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL REFERENCES users(id),
                invoice_id  TEXT UNIQUE NOT NULL,
                amount_sats INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                provider    TEXT NOT NULL DEFAULT 'unknown',
                pack_id     TEXT NOT NULL DEFAULT '',
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                paid_at     TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL REFERENCES users(id),
                action      TEXT NOT NULL,
                cost_sats   REAL NOT NULL DEFAULT 0,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_credits (
                user_id      INTEGER PRIMARY KEY REFERENCES users(id),
                balance_sats REAL NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL REFERENCES users(id),
                endpoint    TEXT UNIQUE NOT NULL,
                p256dh      TEXT NOT NULL,
                auth        TEXT NOT NULL,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Versioned migrations via PRAGMA user_version
        ver_cursor = await db.execute("PRAGMA user_version")
        ver_row = await ver_cursor.fetchone()
        version = int(ver_row[0]) if ver_row else 0
        initial_version = version
        current_step = version

        if version > SCHEMA_VERSION:
            logger.warning(
                "SQLite schema user_version (%d) is newer than supported SCHEMA_VERSION (%d); skipping migrations.",
                version,
                SCHEMA_VERSION,
            )
        elif version < SCHEMA_VERSION:
            logger.info(
                "Running SQLite migrations | from_version=%d to_version=%d",
                version,
                SCHEMA_VERSION,
            )

        try:
            if version < 1:
                current_step = 1
                char_cols = await _table_columns(db, "characters")
                if "user_id" not in char_cols:
                    await db.execute("ALTER TABLE characters ADD COLUMN user_id INTEGER REFERENCES users(id)")
                if "avatar_url" not in char_cols:
                    await db.execute("ALTER TABLE characters ADD COLUMN avatar_url TEXT DEFAULT ''")
                if "appearance_description" not in char_cols:
                    await db.execute("ALTER TABLE characters ADD COLUMN appearance_description TEXT DEFAULT ''")
                if "avatar_3d_url" not in char_cols:
                    await db.execute("ALTER TABLE characters ADD COLUMN avatar_3d_url TEXT DEFAULT ''")

                msg_cols = await _table_columns(db, "messages")
                if "user_id" not in msg_cols:
                    await db.execute("ALTER TABLE messages ADD COLUMN user_id INTEGER REFERENCES users(id)")

                await db.execute("PRAGMA user_version = 1")

            if version < 2:
                current_step = 2
                pay_cols = await _table_columns(db, "payments")
                if "provider" not in pay_cols:
                    await db.execute("ALTER TABLE payments ADD COLUMN provider TEXT NOT NULL DEFAULT 'unknown'")
                if "pack_id" not in pay_cols:
                    await db.execute("ALTER TABLE payments ADD COLUMN pack_id TEXT NOT NULL DEFAULT ''")

                for char_name, avatar_3d_url in _DEFAULT_AVATAR_3D_BY_NAME.items():
                    await db.execute(
                        """
                        UPDATE characters
                        SET avatar_3d_url = ?
                        WHERE name = ? AND is_default = 1 AND (avatar_3d_url IS NULL OR avatar_3d_url = '')
                        """,
                        (avatar_3d_url, char_name),
                    )

                await db.execute("PRAGMA user_version = 2")

            if version < 3:
                current_step = 3
                # Backfill legacy payment provider/pack_id rows upgraded from pre-v2 schemas.
                # Use case-sensitive GLOB so 'cs_' matches literal Stripe Checkout IDs rather than
                # case-insensitive LIKE wildcards that could match PayPal/BTCPay IDs starting with CS/cs.
                await db.execute(
                    """
                    UPDATE payments
                    SET provider = 'stripe'
                    WHERE provider = 'unknown'
                      AND (invoice_id GLOB 'cs_*' OR invoice_id GLOB 'stripe-mock-*')
                    """
                )
                await db.execute(
                    """
                    UPDATE payments
                    SET provider = 'paypal'
                    WHERE provider = 'unknown' AND invoice_id GLOB 'paypal-mock-*'
                    """
                )
                await db.execute(
                    """
                    UPDATE payments
                    SET provider = 'btcpay'
                    WHERE provider = 'unknown' AND invoice_id GLOB 'btcpay-mock-*'
                    """
                )
                for cents, pid in ((500, "starter"), (2000, "plus"), (7500, "pro"), (30000, "enterprise")):
                    await db.execute(
                        "UPDATE payments SET pack_id = ? WHERE pack_id = '' AND amount_sats = ?",
                        (pid, cents),
                    )

                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_payments_user_created
                        ON payments(user_id, created_at)
                    """
                )
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_usage_logs_user_created
                        ON usage_logs(user_id, action, created_at)
                    """
                )
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user
                        ON push_subscriptions(user_id)
                    """
                )
                await db.execute("PRAGMA user_version = 3")

            if version < 4:
                current_step = 4
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS research_jobs (
                        job_id      TEXT PRIMARY KEY,
                        user_id     INTEGER NOT NULL REFERENCES users(id),
                        query       TEXT NOT NULL,
                        cost_sats   REAL NOT NULL DEFAULT 0,
                        status      TEXT NOT NULL DEFAULT 'queued',
                        report      TEXT,
                        error       TEXT,
                        email_sent  BOOLEAN,
                        created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        finished_at TIMESTAMP
                    )
                    """
                )
                await db.execute("PRAGMA user_version = 4")

            if version < 5:
                current_step = 5
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_pdfs (
                        pdf_id     TEXT PRIMARY KEY NOT NULL,
                        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        body       BLOB NOT NULL
                    )
                    """
                )
                await db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_pdfs_message_owner ON chat_pdfs(message_id, user_id)"
                )
                await db.execute("PRAGMA user_version = 5")

            if version < 6:
                current_step = 6
                char_cols = await _table_columns(db, "characters")
                if "companion_mode" not in char_cols:
                    await db.execute(
                        "ALTER TABLE characters ADD COLUMN companion_mode BOOLEAN NOT NULL DEFAULT 0"
                    )
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS character_relationships (
                        character_id        INTEGER NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
                        user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        affection_score     INTEGER NOT NULL DEFAULT 0,
                        interaction_count   INTEGER NOT NULL DEFAULT 0,
                        streak_days         INTEGER NOT NULL DEFAULT 0,
                        last_interaction_at TIMESTAMP,
                        updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (character_id, user_id)
                    )
                    """
                )
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_character_relationships_user
                        ON character_relationships(user_id, character_id)
                    """
                )
                await db.execute("PRAGMA user_version = 6")

            if version < 7:
                current_step = 7
                char_cols = await _table_columns(db, "characters")
                if "voice_id" not in char_cols:
                    await db.execute(
                        "ALTER TABLE characters ADD COLUMN voice_id TEXT NOT NULL DEFAULT ''"
                    )
                if "model_override" not in char_cols:
                    await db.execute(
                        "ALTER TABLE characters ADD COLUMN model_override TEXT NOT NULL DEFAULT ''"
                    )
                if "greeting" not in char_cols:
                    await db.execute(
                        "ALTER TABLE characters ADD COLUMN greeting TEXT NOT NULL DEFAULT ''"
                    )
                if "starter_prompts" not in char_cols:
                    await db.execute(
                        "ALTER TABLE characters ADD COLUMN starter_prompts TEXT NOT NULL DEFAULT '[]'"
                    )
                await db.execute("PRAGMA user_version = 7")

            if version < 8:
                current_step = 8
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_research_jobs_user_created
                        ON research_jobs(user_id, created_at DESC, job_id DESC)
                    """
                )
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_research_jobs_status
                        ON research_jobs(status)
                    """
                )
                await db.execute("PRAGMA user_version = 8")

            if version < 9:
                current_step = 9
                # Repair pre-v2 PayPal/BTCPay rows misclassified as 'stripe' by the
                # former case-insensitive LIKE 'cs_%' backfill on v3–v7 databases.
                await db.execute(
                    """
                    UPDATE payments
                    SET provider = 'unknown'
                    WHERE provider = 'stripe'
                      AND NOT (invoice_id GLOB 'cs_*' OR invoice_id GLOB 'stripe-mock-*')
                    """
                )
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_messages_image_url
                        ON messages(image_url)
                        WHERE image_url IS NOT NULL
                    """
                )
                await db.execute("PRAGMA user_version = 9")
        except Exception:
            logger.exception("SQLite migration failed at step v%d.", current_step)
            raise

        await db.commit()
        final_cursor = await db.execute("PRAGMA user_version")
        final_row = await final_cursor.fetchone()
        final_version = int(final_row[0]) if final_row else version
    logger.info(
        "Database tables initialised | db_version=%d migrated_from=%d",
        final_version,
        initial_version,
    )


async def check_db_health() -> bool:
    """Verify SQLite connectivity with a lightweight SELECT 1 probe."""
    try:
        async with _connect() as db:
            cursor = await db.execute("SELECT 1")
            row = await cursor.fetchone()
            return bool(row and row[0] == 1)
    except Exception:
        logger.exception("SQLite health probe failed.")
        return False


async def seed_defaults() -> None:
    """Insert default characters when the ``characters`` table is empty."""
    async with _connect() as db:
        cursor = await db.execute("SELECT COUNT(*) AS cnt FROM characters")
        row = await cursor.fetchone()
        if row and row["cnt"] > 0:
            logger.info("Characters table already populated – skipping seed.")
            return

        now = datetime.now(timezone.utc).isoformat()
        for char in DEFAULT_CHARACTERS:
            await db.execute(
                """
                INSERT INTO characters (
                    name, description, system_prompt, is_default,
                    avatar_url, appearance_description, avatar_3d_url, created_at
                )
                VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    char["name"],
                    char["description"],
                    char["system_prompt"],
                    char.get("avatar_url", ""),
                    char.get("appearance_description", ""),
                    char.get("avatar_3d_url", ""),
                    now,
                ),
            )
        await db.commit()
    logger.info("Seeded %d default characters.", len(DEFAULT_CHARACTERS))


# ---------------------------------------------------------------------------
# Character CRUD
# ---------------------------------------------------------------------------

def _parse_starter_prompts(raw: Any) -> list[str]:
    """Decode stored JSON starter prompt chips safely into a bounded list of strings."""
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except ValueError:
            return []
        items = decoded if isinstance(decoded, list) else []
    else:
        return []

    cleaned: list[str] = []
    for item in items:
        if isinstance(item, str):
            text = item.strip()
            if text:
                cleaned.append(text[:120])
        if len(cleaned) >= 6:
            break
    return cleaned


def _normalize_character_dict(
    row: dict[str, Any],
    *,
    relationship: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Normalize boolean/JSON persona fields and optionally attach a relationship snapshot."""
    data = dict(row)
    data["companion_mode"] = bool(data.get("companion_mode", False))
    data["voice_id"] = str(data.get("voice_id") or "")
    data["model_override"] = str(data.get("model_override") or "")
    data["greeting"] = str(data.get("greeting") or "")
    data["starter_prompts"] = _parse_starter_prompts(data.get("starter_prompts"))
    if relationship is not None:
        data["relationship"] = relationship
    return data


async def get_all_characters(user_id: int | None = None) -> list[dict[str, Any]]:
    """Return every character, ordered by id, with *user_id* relationship state when given."""
    async with _connect() as db:
        cursor = await db.execute("SELECT * FROM characters ORDER BY id")
        rows = await cursor.fetchall()
        rel_by_char: dict[int, dict[str, Any]] = {}
        if user_id is not None and rows:
            rel_cursor = await db.execute(
                """
                SELECT character_id, affection_score, interaction_count,
                       streak_days, last_interaction_at
                FROM character_relationships
                WHERE user_id = ?
                """,
                (user_id,),
            )
            for rel_row in await rel_cursor.fetchall():
                rel_by_char[int(rel_row["character_id"])] = _row_to_dict(rel_row)
        results: list[dict[str, Any]] = []
        for row in rows:
            char = _row_to_dict(row)
            rel = (
                serialize_relationship(rel_by_char.get(int(char["id"])))
                if user_id is not None
                else None
            )
            results.append(_normalize_character_dict(char, relationship=rel))
        return results


async def get_character(
    character_id: int,
    *,
    user_id: int | None = None,
) -> Optional[dict[str, Any]]:
    """Return a single character by id, or ``None``."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT * FROM characters WHERE id = ?", (character_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return None
        rel: Optional[dict[str, Any]] = None
        if user_id is not None:
            rel_cursor = await db.execute(
                """
                SELECT character_id, affection_score, interaction_count,
                       streak_days, last_interaction_at
                FROM character_relationships
                WHERE character_id = ? AND user_id = ?
                """,
                (character_id, user_id),
            )
            rel_row = await rel_cursor.fetchone()
            rel = serialize_relationship(_row_to_dict(rel_row) if rel_row else None)
        return _normalize_character_dict(_row_to_dict(row), relationship=rel)


async def create_character(
    name: str,
    description: str,
    system_prompt: str,
    avatar_url: str = "",
    appearance_description: str = "",
    avatar_3d_url: str = "",
    companion_mode: bool = False,
    voice_id: str = "",
    model_override: str = "",
    greeting: str = "",
    starter_prompts: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Insert a new user-created character and return it."""
    mode_flag = bool(companion_mode)
    clean_voice = (voice_id or "").strip()
    clean_model = (model_override or "").strip()
    clean_greeting = (greeting or "").strip()
    clean_prompts = _parse_starter_prompts(starter_prompts or [])
    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await db.execute(
            """
            INSERT INTO characters (
                name, description, system_prompt, is_default,
                avatar_url, appearance_description, avatar_3d_url,
                companion_mode, voice_id, model_override, greeting,
                starter_prompts, created_at
            )
            VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                description,
                system_prompt,
                avatar_url,
                appearance_description,
                avatar_3d_url,
                int(mode_flag),
                clean_voice,
                clean_model,
                clean_greeting,
                json.dumps(clean_prompts),
                now,
            ),
        )
        await db.commit()
        return {
            "id": cursor.lastrowid,
            "name": name,
            "description": description,
            "system_prompt": system_prompt,
            "is_default": False,
            "avatar_url": avatar_url,
            "appearance_description": appearance_description,
            "avatar_3d_url": avatar_3d_url,
            "companion_mode": mode_flag,
            "voice_id": clean_voice,
            "model_override": clean_model,
            "greeting": clean_greeting,
            "starter_prompts": clean_prompts,
            "created_at": now,
        }


async def update_character(
    character_id: int,
    **fields: Any,
) -> Optional[dict[str, Any]]:
    """Update one or more fields on an existing character."""
    allowed = {
        "name",
        "description",
        "system_prompt",
        "avatar_url",
        "appearance_description",
        "avatar_3d_url",
        "companion_mode",
        "voice_id",
        "model_override",
        "greeting",
        "starter_prompts",
    }
    updates: dict[str, Any] = {}
    for k, v in fields.items():
        if k in allowed and v is not None:
            if k == "companion_mode":
                updates[k] = int(bool(v))
            elif k == "starter_prompts":
                updates[k] = json.dumps(_parse_starter_prompts(v))
            elif k in ("voice_id", "model_override", "greeting"):
                updates[k] = str(v).strip()
            else:
                updates[k] = v
    if not updates:
        return await get_character(character_id)

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    values = list(updates.values()) + [character_id]

    async with _connect() as db:
        await db.execute(
            f"UPDATE characters SET {set_clause} WHERE id = ?",  # noqa: S608
            values,
        )
        await db.commit()

    return await get_character(character_id)


async def get_character_relationship(
    character_id: int,
    user_id: int,
) -> dict[str, Any]:
    """Return *user_id*'s current relationship snapshot for *character_id*."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT character_id, affection_score, interaction_count,
                   streak_days, last_interaction_at
            FROM character_relationships
            WHERE character_id = ? AND user_id = ?
            """,
            (character_id, user_id),
        )
        row = await cursor.fetchone()
        return serialize_relationship(_row_to_dict(row) if row else None)


async def record_companion_interaction(
    character_id: int,
    user_id: int,
    user_message: str,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Atomically advance *user_id*'s affection state for *character_id* by one reply."""
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """
                SELECT affection_score, interaction_count, streak_days, last_interaction_at
                FROM character_relationships
                WHERE character_id = ? AND user_id = ?
                """,
                (character_id, user_id),
            )
            row = await cursor.fetchone()
            current_score = int(row["affection_score"]) if row else 0
            current_count = int(row["interaction_count"]) if row else 0
            current_streak = int(row["streak_days"]) if row else 0
            last_at = row["last_interaction_at"] if row else None

            outcome = score_interaction(
                user_message,
                current_score=current_score,
                current_streak=current_streak,
                last_interaction_at=last_at,
                now=now,
            )
            new_count = current_count + 1
            updated_at = outcome["last_interaction_at"]

            await db.execute(
                """
                INSERT INTO character_relationships (
                    character_id, user_id, affection_score, interaction_count,
                    streak_days, last_interaction_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(character_id, user_id) DO UPDATE SET
                    affection_score = excluded.affection_score,
                    interaction_count = excluded.interaction_count,
                    streak_days = excluded.streak_days,
                    last_interaction_at = excluded.last_interaction_at,
                    updated_at = excluded.updated_at
                """,
                (
                    character_id,
                    user_id,
                    outcome["affection_score"],
                    new_count,
                    outcome["streak_days"],
                    updated_at,
                    updated_at,
                ),
            )
            await db.commit()
            outcome["interaction_count"] = new_count
            return outcome
        except Exception:
            if db.in_transaction:
                await db.rollback()
            raise


async def reset_character_relationship(
    character_id: int,
    user_id: int,
) -> dict[str, Any]:
    """Reset *user_id*'s affection progress for *character_id* back to Level 1."""
    async with _connect() as db:
        await db.execute(
            "DELETE FROM character_relationships WHERE character_id = ? AND user_id = ?",
            (character_id, user_id),
        )
        await db.commit()
    return serialize_relationship(None)


async def delete_character(character_id: int) -> bool:
    """Delete a non-default character and unlink orphaned uploaded images."""
    candidate_uploads: set[str] = set()
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            char_cursor = await db.execute(
                "SELECT is_default FROM characters WHERE id = ?",
                (character_id,),
            )
            char_row = await char_cursor.fetchone()
            if char_row is None:
                await db.rollback()
                return False
            if char_row["is_default"]:
                await db.rollback()
                raise ValueError("Cannot delete a default character.")

            img_cursor = await db.execute(
                "SELECT DISTINCT image_url FROM messages WHERE character_id = ? AND image_url LIKE '/api/uploads/%'",
                (character_id,),
            )
            for row in await img_cursor.fetchall():
                url = str(row["image_url"] or "")
                if url.startswith(UPLOAD_URL_PREFIX):
                    fname = url[len(UPLOAD_URL_PREFIX) :]
                    if SAFE_UPLOAD_FILENAME_RE.match(fname):
                        candidate_uploads.add(fname)

            del_cursor = await db.execute("DELETE FROM characters WHERE id = ?", (character_id,))
            if del_cursor.rowcount != 1:
                await db.rollback()
                return False

            if candidate_uploads:
                kept_cursor = await db.execute(
                    "SELECT DISTINCT image_url FROM messages WHERE image_url IN (SELECT value FROM json_each(?))",
                    (json.dumps([f"{UPLOAD_URL_PREFIX}{f}" for f in candidate_uploads]),),
                )
                for row in await kept_cursor.fetchall():
                    url = str(row["image_url"] or "")
                    if url.startswith(UPLOAD_URL_PREFIX):
                        candidate_uploads.discard(url[len(UPLOAD_URL_PREFIX) :])
            await db.commit()
        except Exception:
            if db.in_transaction:
                await db.rollback()
            raise

    if candidate_uploads:
        def _unlink_orphans(files: set[str], base_dir: Path) -> None:
            uploads_dir = base_dir.resolve()
            for fname in files:
                target = (uploads_dir / fname).resolve()
                if target.parent == uploads_dir:
                    with suppress(OSError):
                        target.unlink(missing_ok=True)

        await asyncio.to_thread(
            _unlink_orphans,
            candidate_uploads,
            Path(config.get_settings().DATA_DIR) / "uploads",
        )
    return True


# ---------------------------------------------------------------------------
# Message CRUD
# ---------------------------------------------------------------------------

async def get_messages(
    character_id: int,
    limit: int = 100,
    offset: int = 0,
    *,
    pdf_owner_id: int | None = None,
    newest_first: bool = True,
) -> list[dict[str, Any]]:
    """Return a bounded history window, with PDF IDs only for the requesting account."""
    order_sql = "created_at DESC, id DESC" if newest_first else "created_at ASC, id ASC"
    async with _connect() as db:
        cursor = await db.execute(
            f"""
            SELECT * FROM messages
            WHERE character_id = ?
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            (character_id, limit, offset),
        )
        rows = await cursor.fetchall()
        if newest_first:
            rows = list(reversed(rows))
        messages = [_row_to_dict(row) for row in rows]
        if pdf_owner_id is not None and messages:
            by_id = {message["id"]: message for message in messages}
            cursor = await db.execute(
                """
                SELECT message_id, pdf_id FROM chat_pdfs
                WHERE user_id = ? AND message_id IN (SELECT value FROM json_each(?))
                ORDER BY rowid
                """,
                (pdf_owner_id, json.dumps(list(by_id))),
            )
            for pdf in await cursor.fetchall():
                by_id[pdf["message_id"]].setdefault("pdf_ids", []).append(pdf["pdf_id"])
        return messages


async def add_message(
    character_id: int,
    role: str,
    content: str,
    image_url: Optional[str] = None,
    *,
    pdfs: list[bytes] | None = None,
    pdf_owner_id: int | None = None,
) -> dict[str, Any]:
    """Persist a message and any attached PDFs in the same transaction."""
    if pdfs and (role != "assistant" or pdf_owner_id is None):
        raise ValueError("PDFs must belong to an account and be attached to a reply.")

    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await db.execute(
            """
            INSERT INTO messages (character_id, role, content, image_url, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (character_id, role, content, image_url, now),
        )
        message: dict[str, Any] = {
            "id": cursor.lastrowid,
            "character_id": character_id,
            "role": role,
            "content": content,
            "image_url": image_url,
            "created_at": now,
        }
        if pdfs:
            pdf_ids = [uuid.uuid4().hex for _ in pdfs]
            await db.executemany(
                "INSERT INTO chat_pdfs (pdf_id, message_id, user_id, body) VALUES (?, ?, ?, ?)",
                [(pdf_id, cursor.lastrowid, pdf_owner_id, body) for pdf_id, body in zip(pdf_ids, pdfs)],
            )
            message["pdf_ids"] = pdf_ids
        await db.commit()
        return message


async def save_chat_turn(
    *,
    character_id: int,
    user_message: str,
    user_image_url: Optional[str] = None,
    assistant_reply: str = "",
    opening_greeting: str = "",
    pdfs: list[bytes] | None = None,
    pdf_owner_id: int | None = None,
) -> list[str]:
    """Atomically store an optional opening greeting, user message, assistant reply, and PDFs.

    The opening greeting is inserted only when *character_id* still has zero messages
    inside the ``BEGIN IMMEDIATE`` transaction, preventing duplicate greeting rows on
    concurrent first turns and preventing half-saved turns on timeouts.
    """
    if pdfs and (not assistant_reply.strip() or pdf_owner_id is None):
        raise ValueError("PDFs must belong to an account and be attached to a reply.")

    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        await db.execute("BEGIN IMMEDIATE")
        try:
            if opening_greeting:
                existing = await db.execute(
                    "SELECT 1 FROM messages WHERE character_id = ? LIMIT 1",
                    (character_id,),
                )
                if await existing.fetchone() is None:
                    await db.execute(
                        """
                        INSERT INTO messages (character_id, role, content, image_url, created_at)
                        VALUES (?, 'assistant', ?, NULL, ?)
                        """,
                        (character_id, opening_greeting, now),
                    )

            await db.execute(
                """
                INSERT INTO messages (character_id, role, content, image_url, created_at)
                VALUES (?, 'user', ?, ?, ?)
                """,
                (character_id, user_message, user_image_url, now),
            )

            pdf_ids: list[str] = []
            if assistant_reply.strip():
                reply_cursor = await db.execute(
                    """
                    INSERT INTO messages (character_id, role, content, image_url, created_at)
                    VALUES (?, 'assistant', ?, NULL, ?)
                    """,
                    (character_id, assistant_reply, now),
                )
                if pdfs:
                    pdf_ids = [uuid.uuid4().hex for _ in pdfs]
                    await db.executemany(
                        "INSERT INTO chat_pdfs (pdf_id, message_id, user_id, body) VALUES (?, ?, ?, ?)",
                        [
                            (pdf_id, reply_cursor.lastrowid, pdf_owner_id, body)
                            for pdf_id, body in zip(pdf_ids, pdfs)
                        ],
                    )
            await db.commit()
            return pdf_ids
        except Exception:
            if db.in_transaction:
                await db.rollback()
            raise


async def get_chat_pdf(pdf_id: str, user_id: int) -> bytes | None:
    """Read an attachment only for the account that generated it."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT body FROM chat_pdfs WHERE pdf_id = ? AND user_id = ?",
            (pdf_id, user_id),
        )
        row = await cursor.fetchone()
        return row["body"] if row is not None else None


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------

async def create_user(email: str, password_hash: str, display_name: str = "") -> dict[str, Any]:
    """Create a new user and return it (including password_hash for internal use)."""
    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await db.execute(
            """
            INSERT INTO users (email, password_hash, display_name, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (email, password_hash, display_name, now),
        )
        await db.commit()
        return {
            "id": cursor.lastrowid,
            "email": email,
            "password_hash": password_hash,
            "display_name": display_name,
            "created_at": now,
            "is_active": True,
        }


async def get_user_by_email(email: str) -> Optional[dict[str, Any]]:
    """Return a user by email, or None."""
    async with _connect() as db:
        cursor = await db.execute("SELECT * FROM users WHERE email = ?", (email,))
        row = await cursor.fetchone()
        return _row_to_dict(row) if row else None


async def get_user_by_id(user_id: int) -> Optional[dict[str, Any]]:
    """Return a user by id, or None."""
    async with _connect() as db:
        cursor = await db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        return _row_to_dict(row) if row else None


# ---------------------------------------------------------------------------
# Payment & Usage helpers
# ---------------------------------------------------------------------------

async def create_payment(
    user_id: int,
    invoice_id: str,
    amount_sats: int,
    provider: str = "unknown",
    pack_id: str = "",
) -> dict[str, Any]:
    """Record a new pending payment invoice."""
    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await db.execute(
            """
            INSERT INTO payments (user_id, invoice_id, amount_sats, status, provider, pack_id, created_at)
            VALUES (?, ?, ?, 'pending', ?, ?, ?)
            """,
            (user_id, invoice_id, amount_sats, provider, pack_id, now),
        )
        await db.commit()
        return {
            "id": cursor.lastrowid,
            "user_id": user_id,
            "invoice_id": invoice_id,
            "amount_sats": amount_sats,
            "status": "pending",
            "provider": provider,
            "pack_id": pack_id,
            "created_at": now,
        }


async def claim_and_credit_payment(
    invoice_id: str,
    provider: str,
    *,
    credits: Optional[float] = None,
    pack_credits: Optional[dict[str, float]] = None,
    expected_user_id: Optional[int] = None,
) -> Optional[tuple[dict[str, Any], float]]:
    """Atomically mark a pending or previously failed payment paid and credit once.

    Returns ``(payment_row, credited_amount)`` if this call won the settlement,
    or ``None`` if the invoice was missing, belonged to another provider/user,
    or was already settled.
    """
    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        await db.execute("BEGIN IMMEDIATE")
        try:
            row_cursor = await db.execute(
                "SELECT * FROM payments WHERE invoice_id = ?",
                (invoice_id,),
            )
            row = await row_cursor.fetchone()
            if row is None:
                await db.rollback()
                return None
            payment = _row_to_dict(row)
            if payment.get("status") not in {"pending", "failed", "expired"}:
                await db.rollback()
                return None
            if payment.get("provider") not in (provider, "unknown"):
                await db.rollback()
                return None
            if expected_user_id is not None and int(payment["user_id"]) != int(expected_user_id):
                await db.rollback()
                return None

            cursor = await db.execute(
                """
                UPDATE payments
                SET status = 'paid', provider = ?, paid_at = ?
                WHERE invoice_id = ? AND provider IN (?, 'unknown') AND status IN ('pending', 'failed', 'expired')
                """,
                (provider, now, invoice_id, provider),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None

            if credits is not None:
                credited = float(credits)
            else:
                pid = str(payment.get("pack_id") or "")
                if pack_credits and pid in pack_credits:
                    credited = float(pack_credits[pid])
                else:
                    credited = float(payment["amount_sats"])

            user_id = int(payment["user_id"])
            await db.execute(
                """
                INSERT INTO user_credits (user_id, balance_sats)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET balance_sats = balance_sats + ?
                """,
                (user_id, credited, credited),
            )
            updated_cursor = await db.execute(
                "SELECT * FROM payments WHERE invoice_id = ?",
                (invoice_id,),
            )
            updated_row = await updated_cursor.fetchone()
            await db.commit()
            return (_row_to_dict(updated_row) if updated_row else payment), credited
        except Exception:
            if db.in_transaction:
                await db.rollback()
            raise


async def fail_payment(invoice_id: str, provider: str, *, status: str = "failed") -> bool:
    """Mark a pending invoice failed/expired without changing credit balances."""
    if status not in {"failed", "expired"}:
        raise ValueError("Unsupported payment failure status.")
    async with _connect() as db:
        cursor = await db.execute(
            """
            UPDATE payments
            SET status = ?, provider = ?
            WHERE invoice_id = ? AND provider IN (?, 'unknown') AND status = 'pending'
            """,
            (status, provider, invoice_id, provider),
        )
        await db.commit()
        return cursor.rowcount == 1


async def get_payment_by_invoice(invoice_id: str) -> Optional[dict[str, Any]]:
    """Return a payment by invoice_id."""
    async with _connect() as db:
        cursor = await db.execute("SELECT * FROM payments WHERE invoice_id = ?", (invoice_id,))
        row = await cursor.fetchone()
        return _row_to_dict(row) if row else None


async def add_usage_log(user_id: int, action: str, cost_sats: float) -> dict[str, Any]:
    """Log a usage event."""
    async with _connect() as db:
        now = datetime.now(timezone.utc).isoformat()
        cursor = await db.execute(
            "INSERT INTO usage_logs (user_id, action, cost_sats, created_at) VALUES (?, ?, ?, ?)",
            (user_id, action, cost_sats, now),
        )
        await db.commit()
        return {
            "id": cursor.lastrowid,
            "user_id": user_id,
            "action": action,
            "cost_sats": cost_sats,
            "created_at": now,
        }


async def get_user_credits(user_id: int) -> float:
    """Get user's credit balance."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT balance_sats FROM user_credits WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return float(row["balance_sats"]) if row else 0.0


async def add_user_credits(user_id: int, amount_sats: float) -> float:
    """Add credits to user's balance. Returns new balance."""
    async with _connect() as db:
        await db.execute(
            """
            INSERT INTO user_credits (user_id, balance_sats)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET balance_sats = balance_sats + ?
            """,
            (user_id, amount_sats, amount_sats),
        )
        await db.commit()
    return await get_user_credits(user_id)


async def deduct_user_credits(user_id: int, amount_sats: float) -> bool:
    """Atomically deduct credits. Returns False if insufficient balance."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            UPDATE user_credits
            SET balance_sats = balance_sats - ?
            WHERE user_id = ? AND balance_sats >= ?
            """,
            (amount_sats, user_id, amount_sats),
        )
        await db.commit()
        return cursor.rowcount == 1


async def get_usage_history(user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """Return usage log entries for a user."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT * FROM usage_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
        rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]


async def get_payment_history(user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """Return payment records for a user."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT * FROM payments WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
        rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Research job helpers
# ---------------------------------------------------------------------------

async def create_research_job(job_id: str, user_id: int, query: str, cost_sats: float) -> None:
    """Record a queued deep-research job and the credits already reserved for it."""
    async with _connect() as db:
        await db.execute(
            """
            INSERT INTO research_jobs (job_id, user_id, query, cost_sats, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_id, user_id, query, cost_sats, datetime.now(timezone.utc).isoformat()),
        )
        await db.commit()


async def start_research_job(job_id: str) -> None:
    """Mark a queued job as running."""
    async with _connect() as db:
        await db.execute(
            "UPDATE research_jobs SET status = 'running' WHERE job_id = ? AND status = 'queued'",
            (job_id,),
        )
        await db.commit()


async def complete_research_job(job_id: str, report: str, email_sent: Optional[bool]) -> None:
    """Save the finished report. Raises if the job was already settled."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            UPDATE research_jobs
            SET status = 'completed', report = ?, email_sent = ?, finished_at = ?
            WHERE job_id = ? AND status IN ('queued', 'running')
            """,
            (report, email_sent, datetime.now(timezone.utc).isoformat(), job_id),
        )
        await db.commit()
        if cursor.rowcount != 1:
            raise RuntimeError("Research job was already settled.")


async def fail_research_jobs(error: str, job_id: Optional[str] = None) -> int:
    """Fail unfinished jobs and return their credits in one transaction.

    Settles only *job_id* when given, otherwise every unfinished job (startup
    recovery). A settled job no longer matches, so credits are returned once.
    """
    now = datetime.now(timezone.utc).isoformat()
    settled: list[tuple[str, int, float]] = []
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """
                SELECT job_id, user_id, cost_sats FROM research_jobs
                WHERE status IN ('queued', 'running') AND (? IS NULL OR job_id = ?)
                """,
                (job_id, job_id),
            )
            jobs = await cursor.fetchall()
            for job in jobs:
                await db.execute(
                    "UPDATE research_jobs SET status = 'failed', error = ?, finished_at = ? WHERE job_id = ?",
                    (error, now, job["job_id"]),
                )
                await db.execute(
                    """
                    INSERT INTO user_credits (user_id, balance_sats)
                    VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET balance_sats = balance_sats + ?
                    """,
                    (job["user_id"], job["cost_sats"], job["cost_sats"]),
                )
                settled.append((str(job["job_id"]), int(job["user_id"]), float(job["cost_sats"])))
            await db.commit()
        except Exception:
            if db.in_transaction:
                await db.rollback()
            raise
    for settled_job_id, uid, cost in settled:
        logger.info(
            "Settled failed research job refund | job_id=%s user_id=%d cost_sats=%.2f scope=%s",
            settled_job_id,
            uid,
            cost,
            "single" if job_id is not None else "startup_recovery",
        )
    return len(settled)


async def get_research_job(job_id: str, user_id: int) -> Optional[dict[str, Any]]:
    """Return a job only if it belongs to *user_id*."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT job_id, status, query, report, error, email_sent, created_at, finished_at
            FROM research_jobs
            WHERE job_id = ? AND user_id = ?
            """,
            (job_id, user_id),
        )
        row = await cursor.fetchone()
        return _row_to_dict(row) if row else None


async def list_research_jobs(
    user_id: int,
    *,
    limit: Optional[int] = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return jobs *user_id* started, newest first, without the reports."""
    if offset < 0:
        raise ValueError("offset must be non-negative")
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    async with _connect() as db:
        if limit is None:
            cursor = await db.execute(
                """
                SELECT job_id, status, query, error, email_sent, created_at, finished_at
                FROM research_jobs
                WHERE user_id = ?
                ORDER BY created_at DESC, job_id DESC
                """,
                (user_id,),
            )
        else:
            cursor = await db.execute(
                """
                SELECT job_id, status, query, error, email_sent, created_at, finished_at
                FROM research_jobs
                WHERE user_id = ?
                ORDER BY created_at DESC, job_id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset),
            )
        return [_row_to_dict(row) for row in await cursor.fetchall()]


async def delete_research_job(job_id: str, user_id: int) -> bool:
    """Delete a finished job. Unfinished jobs stay, because their row holds the refund."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            DELETE FROM research_jobs
            WHERE job_id = ? AND user_id = ? AND status IN ('completed', 'failed')
            """,
            (job_id, user_id),
        )
        await db.commit()
        return cursor.rowcount == 1


# ---------------------------------------------------------------------------
# Push Notification helpers
# ---------------------------------------------------------------------------

async def add_push_subscription(user_id: int, endpoint: str, p256dh: str, auth: str) -> None:
    """Add or update a web push subscription for *user_id*, enforcing ownership."""
    await add_push_subscription_with_limit(
        user_id, endpoint, p256dh, auth, max_subscriptions=None
    )


async def add_push_subscription_with_limit(
    user_id: int,
    endpoint: str,
    p256dh: str,
    auth: str,
    *,
    max_subscriptions: Optional[int] = 20,
) -> None:
    """Atomically enforce ownership + per-user cap and upsert a push subscription."""
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT user_id FROM push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            )
            existing = await cursor.fetchone()
            if existing is not None and existing["user_id"] != user_id:
                await db.rollback()
                raise PermissionError("Push subscription endpoint belongs to another user.")

            if existing is None and max_subscriptions is not None:
                cnt_cur = await db.execute(
                    "SELECT COUNT(*) AS cnt FROM push_subscriptions WHERE user_id = ?",
                    (user_id,),
                )
                cnt_row = await cnt_cur.fetchone()
                current_count = int(cnt_row["cnt"]) if cnt_row else 0
                if current_count >= max_subscriptions:
                    await db.rollback()
                    raise ValueError(
                        f"Maximum push subscription limit ({max_subscriptions}) reached."
                    )

            await db.execute(
                """
                INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth
                """,
                (user_id, endpoint, p256dh, auth),
            )
            await db.commit()
        except Exception:
            if db.in_transaction:
                await db.rollback()
            raise


async def count_push_subscriptions(user_id: int) -> int:
    """Return the number of registered push subscriptions for *user_id*."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) AS cnt FROM push_subscriptions WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0


async def get_push_subscriptions(user_id: int) -> list[dict[str, Any]]:
    """Return all registered push subscriptions for a user."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, user_id, endpoint, p256dh, auth, created_at
            FROM push_subscriptions
            WHERE user_id = ?
            """,
            (user_id,),
        )
        rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]


async def delete_push_subscription(endpoint: str) -> bool:
    """Remove a push subscription by endpoint. Returns True if removed."""
    async with _connect() as db:
        cursor = await db.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
        )
        await db.commit()
        return cursor.rowcount > 0
