import asyncio
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

DEFAULT_TICKET_DB_PATH = os.getenv("TICKET_DB_FILE", os.path.join("data", "tickets.db"))
WIB_TZ = timezone(timedelta(hours=7))


def now_ts() -> int:
    return int(time.time())


def today_wib_str() -> str:
    return datetime.now(WIB_TZ).strftime("%Y-%m-%d")


class TicketStore:
    """
    Async-friendly local SQLite store (WAL mode) for MedusaBlox Discord tickets,
    order drafts, rolling conversation history, and daily AI token accounting.
    Runs 100% on the bot VPS with zero load on the main PostgreSQL server.
    """

    def __init__(self, db_path: str = DEFAULT_TICKET_DB_PATH):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def init_db_sync(self) -> None:
        with self._lock:
            if self._initialized:
                return
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS tickets (
                        channel_id TEXT PRIMARY KEY,
                        guild_id TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        username TEXT,
                        ticket_type TEXT NOT NULL DEFAULT 'order',
                        status TEXT NOT NULL DEFAULT 'OPEN',
                        ai_paused INTEGER NOT NULL DEFAULT 0,
                        paused_by TEXT,
                        ai_turn_count INTEGER NOT NULL DEFAULT 0,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        cached_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                        ai_model TEXT,
                        escalated_reason TEXT,
                        last_customer_msg_at INTEGER,
                        last_admin_msg_at INTEGER,
                        last_ai_msg_at INTEGER,
                        fallback_triggered INTEGER NOT NULL DEFAULT 0,
                        rolling_summary TEXT,
                        completed_at INTEGER,
                        auto_close_at INTEGER,
                        rating_submitted INTEGER NOT NULL DEFAULT 0,
                        rating_order_id TEXT,
                        rating_admin_id TEXT,
                        rating_ticket_message_id TEXT,
                        rating_dm_message_id TEXT,
                        created_at INTEGER NOT NULL,
                        closed_at INTEGER
                    );

                    CREATE INDEX IF NOT EXISTS idx_tickets_guild_user_status
                        ON tickets (guild_id, user_id, status);

                    CREATE TABLE IF NOT EXISTS ticket_order_drafts (
                        channel_id TEXT PRIMARY KEY,
                        revision_no INTEGER NOT NULL DEFAULT 0,
                        roblox_username TEXT,
                        method TEXT,
                        robux_amount INTEGER,
                        unit_rate INTEGER,
                        base_subtotal_idr INTEGER,
                        discount_percent REAL,
                        discount_idr INTEGER,
                        rate_note TEXT,
                        has_server_tag INTEGER NOT NULL DEFAULT 0,
                        subtotal_idr INTEGER,
                        admin_fee_idr INTEGER,
                        total_idr INTEGER,
                        qris_message_id TEXT,
                        welcome_message_id TEXT,
                        revision_message_id TEXT,
                        payment_choice_message_id TEXT,
                        qris_status TEXT NOT NULL DEFAULT 'NONE',
                        payment_method TEXT,
                        order_number TEXT,
                        order_url TEXT,
                        gamepass_id TEXT,
                        eligibility_status TEXT,
                        eligibility_note TEXT,
                        payment_proof_url TEXT,
                        is_locked INTEGER NOT NULL DEFAULT 0,
                        updated_at INTEGER NOT NULL,
                        FOREIGN KEY (channel_id) REFERENCES tickets(channel_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS ticket_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        channel_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        author_name TEXT,
                        content TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        FOREIGN KEY (channel_id) REFERENCES tickets(channel_id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_ticket_messages_channel_id
                        ON ticket_messages (channel_id, id);

                    CREATE TABLE IF NOT EXISTS ai_daily_usage (
                        date_wib TEXT PRIMARY KEY,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        cached_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        requests_count INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd REAL NOT NULL DEFAULT 0.0
                    );
                    """
                )
                conn.commit()
                # Idempotent column upgrades for existing local SQLite databases
                existing_ticket_cols = {
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(tickets)").fetchall()
                }
                if "ticket_type" not in existing_ticket_cols:
                    conn.execute("ALTER TABLE tickets ADD COLUMN ticket_type TEXT NOT NULL DEFAULT 'order'")
                for col_name, col_def in (
                    ("cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_model", "TEXT"),
                    ("completed_at", "INTEGER"),
                    ("auto_close_at", "INTEGER"),
                    ("rating_submitted", "INTEGER NOT NULL DEFAULT 0"),
                    ("rating_order_id", "TEXT"),
                    ("rating_admin_id", "TEXT"),
                    ("rating_ticket_message_id", "TEXT"),
                    ("rating_dm_message_id", "TEXT"),
                ):
                    if col_name not in existing_ticket_cols:
                        conn.execute(f"ALTER TABLE tickets ADD COLUMN {col_name} {col_def}")

                existing_daily_cols = {
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(ai_daily_usage)").fetchall()
                }
                if "cached_tokens" not in existing_daily_cols:
                    conn.execute("ALTER TABLE ai_daily_usage ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")

                existing_cols = {
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(ticket_order_drafts)").fetchall()
                }
                if "order_number" not in existing_cols:
                    conn.execute("ALTER TABLE ticket_order_drafts ADD COLUMN order_number TEXT")
                if "order_url" not in existing_cols:
                    conn.execute("ALTER TABLE ticket_order_drafts ADD COLUMN order_url TEXT")
                if "gamepass_id" not in existing_cols:
                    conn.execute("ALTER TABLE ticket_order_drafts ADD COLUMN gamepass_id TEXT")
                if "eligibility_status" not in existing_cols:
                    conn.execute("ALTER TABLE ticket_order_drafts ADD COLUMN eligibility_status TEXT")
                if "eligibility_note" not in existing_cols:
                    conn.execute("ALTER TABLE ticket_order_drafts ADD COLUMN eligibility_note TEXT")
                for col_name, col_def in (
                    ("base_subtotal_idr", "INTEGER"),
                    ("discount_percent", "REAL"),
                    ("discount_idr", "INTEGER"),
                    ("rate_note", "TEXT"),
                    ("has_server_tag", "INTEGER NOT NULL DEFAULT 0"),
                    ("payment_method", "TEXT"),
                    ("welcome_message_id", "TEXT"),
                    ("revision_message_id", "TEXT"),
                    ("payment_choice_message_id", "TEXT"),
                ):
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE ticket_order_drafts ADD COLUMN {col_name} {col_def}")
                conn.commit()
                self._initialized = True
            finally:
                conn.close()

    async def init_db(self) -> None:
        await asyncio.to_thread(self.init_db_sync)

    def _run(self, fn, *args, **kwargs):
        if not self._initialized:
            self.init_db_sync()
        with self._lock:
            conn = self._connect()
            try:
                result = fn(conn, *args, **kwargs)
                conn.commit()
                return result
            finally:
                conn.close()

    async def create_ticket(
        self,
        channel_id: int,
        guild_id: int,
        user_id: int,
        username: str,
        ticket_type: str = "order",
    ) -> dict:
        def _op(conn: sqlite3.Connection):
            ts = now_ts()
            cid = str(channel_id)
            ttype = "support" if str(ticket_type).lower() == "support" else "order"
            conn.execute(
                """
                INSERT OR REPLACE INTO tickets (
                    channel_id, guild_id, user_id, username, ticket_type, status, ai_paused,
                    last_customer_msg_at, created_at
                ) VALUES (?, ?, ?, ?, ?, 'OPEN', 0, ?, ?)
                """,
                (cid, str(guild_id), str(user_id), username[:150], ttype, ts, ts),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO ticket_order_drafts (
                    channel_id, revision_no, qris_status, is_locked, updated_at
                ) VALUES (?, 0, 'NONE', 0, ?)
                """,
                (cid, ts),
            )
            row = conn.execute("SELECT * FROM tickets WHERE channel_id = ?", (cid,)).fetchone()
            return dict(row) if row else {}

        return await asyncio.to_thread(self._run, _op)

    async def get_ticket(self, channel_id: int) -> Optional[dict]:
        def _op(conn: sqlite3.Connection):
            row = conn.execute(
                "SELECT * FROM tickets WHERE channel_id = ?",
                (str(channel_id),),
            ).fetchone()
            return dict(row) if row else None

        return await asyncio.to_thread(self._run, _op)

    async def count_open_tickets_for_user(self, guild_id: int, user_id: int) -> int:
        def _op(conn: sqlite3.Connection):
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM tickets
                WHERE guild_id = ? AND user_id = ? AND status != 'CLOSED'
                """,
                (str(guild_id), str(user_id)),
            ).fetchone()
            return int(row["cnt"]) if row else 0

        return await asyncio.to_thread(self._run, _op)

    async def list_open_tickets_waiting_fallback(self) -> list[dict]:
        def _op(conn: sqlite3.Connection):
            rows = conn.execute(
                """
                SELECT * FROM tickets
                WHERE status NOT IN ('CLOSED', 'ESCALATED_ADMIN', 'PROOF_UPLOADED')
                  AND ai_paused = 0
                  AND fallback_triggered = 0
                  AND last_customer_msg_at IS NOT NULL
                  AND (last_admin_msg_at IS NULL OR last_admin_msg_at < last_customer_msg_at)
                  AND (last_ai_msg_at IS NULL OR last_ai_msg_at < last_customer_msg_at)
                """
            ).fetchall()
            return [dict(r) for r in rows]

        return await asyncio.to_thread(self._run, _op)

    async def list_tickets_due_for_auto_close(self, current_ts: Optional[int] = None) -> list[dict]:
        ts = int(current_ts if current_ts is not None else now_ts())

        def _op(conn: sqlite3.Connection):
            rows = conn.execute(
                """
                SELECT * FROM tickets
                WHERE status != 'CLOSED'
                  AND auto_close_at IS NOT NULL
                  AND auto_close_at <= ?
                """,
                (ts,),
            ).fetchall()
            return [dict(r) for r in rows]

        return await asyncio.to_thread(self._run, _op)

    async def update_ticket(self, channel_id: int, **fields: Any) -> Optional[dict]:
        if not fields:
            return await self.get_ticket(channel_id)

        allowed = {
            "status",
            "ai_paused",
            "paused_by",
            "ai_turn_count",
            "prompt_tokens",
            "cached_tokens",
            "completion_tokens",
            "estimated_cost_usd",
            "ai_model",
            "escalated_reason",
            "last_customer_msg_at",
            "last_admin_msg_at",
            "last_ai_msg_at",
            "fallback_triggered",
            "rolling_summary",
            "completed_at",
            "auto_close_at",
            "rating_submitted",
            "rating_order_id",
            "rating_admin_id",
            "rating_ticket_message_id",
            "rating_dm_message_id",
            "closed_at",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return await self.get_ticket(channel_id)

        def _op(conn: sqlite3.Connection):
            cid = str(channel_id)
            cols = ", ".join(f"{k} = ?" for k in clean.keys())
            vals = list(clean.values()) + [cid]
            conn.execute(f"UPDATE tickets SET {cols} WHERE channel_id = ?", vals)
            row = conn.execute("SELECT * FROM tickets WHERE channel_id = ?", (cid,)).fetchone()
            return dict(row) if row else None

        return await asyncio.to_thread(self._run, _op)

    async def get_draft(self, channel_id: int) -> Optional[dict]:
        def _op(conn: sqlite3.Connection):
            row = conn.execute(
                "SELECT * FROM ticket_order_drafts WHERE channel_id = ?",
                (str(channel_id),),
            ).fetchone()
            return dict(row) if row else None

        return await asyncio.to_thread(self._run, _op)

    async def upsert_draft(self, channel_id: int, **fields: Any) -> dict:
        allowed = {
            "revision_no",
            "roblox_username",
            "method",
            "robux_amount",
            "unit_rate",
            "base_subtotal_idr",
            "discount_percent",
            "discount_idr",
            "rate_note",
            "has_server_tag",
            "subtotal_idr",
            "admin_fee_idr",
            "total_idr",
            "qris_message_id",
            "welcome_message_id",
            "revision_message_id",
            "payment_choice_message_id",
            "qris_status",
            "payment_method",
            "order_number",
            "order_url",
            "gamepass_id",
            "eligibility_status",
            "eligibility_note",
            "payment_proof_url",
            "is_locked",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        clean["updated_at"] = now_ts()

        def _op(conn: sqlite3.Connection):
            cid = str(channel_id)
            conn.execute(
                """
                INSERT OR IGNORE INTO ticket_order_drafts (
                    channel_id, revision_no, qris_status, is_locked, updated_at
                ) VALUES (?, 0, 'NONE', 0, ?)
                """,
                (cid, clean["updated_at"]),
            )
            cols = ", ".join(f"{k} = ?" for k in clean.keys())
            vals = list(clean.values()) + [cid]
            conn.execute(f"UPDATE ticket_order_drafts SET {cols} WHERE channel_id = ?", vals)
            row = conn.execute(
                "SELECT * FROM ticket_order_drafts WHERE channel_id = ?",
                (cid,),
            ).fetchone()
            return dict(row) if row else {}

        return await asyncio.to_thread(self._run, _op)

    async def append_message(
        self,
        channel_id: int,
        role: str,
        content: str,
        author_name: Optional[str] = None,
    ) -> None:
        text = (content or "").strip()
        if not text:
            return

        def _op(conn: sqlite3.Connection):
            conn.execute(
                """
                INSERT INTO ticket_messages (channel_id, role, author_name, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (str(channel_id), role, (author_name or "")[:100], text[:4000], now_ts()),
            )

        await asyncio.to_thread(self._run, _op)

    async def get_recent_messages(self, channel_id: int, limit: int = 8) -> list[dict]:
        def _op(conn: sqlite3.Connection):
            rows = conn.execute(
                """
                SELECT role, author_name, content, created_at
                FROM ticket_messages
                WHERE channel_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(channel_id), max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

        return await asyncio.to_thread(self._run, _op)

    async def get_all_messages(self, channel_id: int, limit: int = 120) -> list[dict]:
        def _op(conn: sqlite3.Connection):
            rows = conn.execute(
                """
                SELECT role, author_name, content, created_at
                FROM ticket_messages
                WHERE channel_id = ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (str(channel_id), max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

        return await asyncio.to_thread(self._run, _op)

    async def record_ai_usage(
        self,
        channel_id: int,
        prompt_tokens: int,
        completion_tokens: int,
        estimated_cost_usd: float,
        cached_tokens: int = 0,
        ai_model: Optional[str] = None,
    ) -> None:
        date_key = today_wib_str()

        def _op(conn: sqlite3.Connection):
            cid = str(channel_id)
            safe_prompt = max(0, int(prompt_tokens))
            safe_cached = min(safe_prompt, max(0, int(cached_tokens)))
            safe_completion = max(0, int(completion_tokens))
            safe_cost = max(0.0, float(estimated_cost_usd))
            clean_model = (str(ai_model).strip()[:80]) if ai_model else None
            conn.execute(
                """
                UPDATE tickets
                SET ai_turn_count = ai_turn_count + 1,
                    prompt_tokens = prompt_tokens + ?,
                    cached_tokens = cached_tokens + ?,
                    completion_tokens = completion_tokens + ?,
                    estimated_cost_usd = estimated_cost_usd + ?,
                    ai_model = COALESCE(?, ai_model),
                    last_ai_msg_at = ?
                WHERE channel_id = ?
                """,
                (
                    safe_prompt,
                    safe_cached,
                    safe_completion,
                    safe_cost,
                    clean_model,
                    now_ts(),
                    cid,
                ),
            )
            conn.execute(
                """
                INSERT INTO ai_daily_usage (date_wib, prompt_tokens, cached_tokens, completion_tokens, requests_count, estimated_cost_usd)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(date_wib) DO UPDATE SET
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    cached_tokens = cached_tokens + excluded.cached_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    requests_count = requests_count + 1,
                    estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd
                """,
                (
                    date_key,
                    safe_prompt,
                    safe_cached,
                    safe_completion,
                    safe_cost,
                ),
            )

        await asyncio.to_thread(self._run, _op)

    async def get_daily_usage(self, date_wib: Optional[str] = None) -> dict:
        key = date_wib or today_wib_str()

        def _op(conn: sqlite3.Connection):
            row = conn.execute(
                "SELECT * FROM ai_daily_usage WHERE date_wib = ?",
                (key,),
            ).fetchone()
            if row:
                return dict(row)
            return {
                "date_wib": key,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "requests_count": 0,
                "estimated_cost_usd": 0.0,
            }

        return await asyncio.to_thread(self._run, _op)


_STORE_INSTANCE: Optional[TicketStore] = None


def get_ticket_store() -> TicketStore:
    global _STORE_INSTANCE
    if _STORE_INSTANCE is None:
        _STORE_INSTANCE = TicketStore()
    return _STORE_INSTANCE
