"""
长期多目标情报库（Intelligence Vault）SQLite 表结构定义、FTS5 触发器与 sqlite-vec 加载工具。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any

CST = timezone(timedelta(hours=8))

try:
    import sqlite_vec as _sqlite_vec  # type: ignore

    HAS_SQLITE_VEC = True
except ImportError:  # pragma: no cover
    _sqlite_vec = None
    HAS_SQLITE_VEC = False


def now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def try_load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """尝试在当前 SQLite 连接上加载开源 sqlite-vec 扩展（不可用时静默降级）。"""
    if not HAS_SQLITE_VEC or _sqlite_vec is None:
        return False
    try:
        conn.enable_load_extension(True)
        _sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except Exception:
        try:
            conn.enable_load_extension(False)
        except Exception:
            pass
        return False


def loads_json(raw: Any, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        parsed = json.loads(raw)
        if type(fallback) is list and not isinstance(parsed, list):
            return fallback
        if type(fallback) is dict and not isinstance(parsed, dict):
            return fallback
        return parsed
    except (ValueError, TypeError):
        return fallback


def init_intel_schema(conn: sqlite3.Connection) -> None:
    """初始化情报库 8 张持久化表与 FTS5 同步触发器（幂等可重入）。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entities (
            id                 TEXT    PRIMARY KEY,
            name               TEXT    NOT NULL,
            aliases_json       TEXT    NOT NULL DEFAULT '[]',
            tags_json          TEXT    NOT NULL DEFAULT '[]',
            headline           TEXT    NOT NULL DEFAULT '',
            notes              TEXT    NOT NULL DEFAULT '',
            watchlist          INTEGER NOT NULL DEFAULT 0,
            status             TEXT    NOT NULL DEFAULT 'active',
            primary_session_id TEXT    NOT NULL DEFAULT '',
            avatar_url         TEXT    NOT NULL DEFAULT '',
            created_at         TEXT    NOT NULL,
            updated_at         TEXT    NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entities_updated ON entities(status, watchlist DESC, updated_at DESC)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_accounts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id   TEXT    NOT NULL,
            platform    TEXT    NOT NULL,
            uid         TEXT    NOT NULL,
            node_id     TEXT    NOT NULL,
            nickname    TEXT    NOT NULL DEFAULT '',
            avatar_url  TEXT    NOT NULL DEFAULT '',
            source      TEXT    NOT NULL DEFAULT 'manual',
            confidence  REAL    NOT NULL DEFAULT 1.0,
            created_at  TEXT    NOT NULL,
            UNIQUE(entity_id, platform, uid)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_accounts_entity ON entity_accounts(entity_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_accounts_node ON entity_accounts(node_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_accounts_platform_uid ON entity_accounts(platform, uid)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_claims (
            id                TEXT    PRIMARY KEY,
            entity_id         TEXT    NOT NULL,
            dimension         TEXT    NOT NULL DEFAULT 'general',
            fact_key          TEXT    NOT NULL DEFAULT '',
            statement         TEXT    NOT NULL,
            confidence        TEXT    NOT NULL DEFAULT 'medium',
            evidence_ids_json TEXT    NOT NULL DEFAULT '[]',
            source_session_id TEXT    NOT NULL DEFAULT '',
            status            TEXT    NOT NULL DEFAULT 'active',
            valid_at          TEXT    NOT NULL,
            invalid_at        TEXT    NOT NULL DEFAULT '',
            superseded_by     TEXT    NOT NULL DEFAULT '',
            created_at        TEXT    NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_claims_lookup ON entity_claims(entity_id, status, dimension, valid_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_claims_key ON entity_claims(entity_id, dimension, fact_key, status)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_revisions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id   TEXT    NOT NULL,
            session_id  TEXT    NOT NULL DEFAULT '',
            version     INTEGER NOT NULL DEFAULT 1,
            headline    TEXT    NOT NULL DEFAULT '',
            tags_json   TEXT    NOT NULL DEFAULT '[]',
            stats_json  TEXT    NOT NULL DEFAULT '{}',
            delta_json  TEXT    NOT NULL DEFAULT '{}',
            created_at  TEXT    NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_revisions_entity ON entity_revisions(entity_id, version DESC)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS intel_chunks (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_key    TEXT    NOT NULL UNIQUE,
            entity_id    TEXT    NOT NULL DEFAULT '',
            platform     TEXT    NOT NULL DEFAULT '',
            uid          TEXT    NOT NULL DEFAULT '',
            node_id      TEXT    NOT NULL DEFAULT '',
            source_type  TEXT    NOT NULL,
            title        TEXT    NOT NULL DEFAULT '',
            content      TEXT    NOT NULL,
            tokens_text  TEXT    NOT NULL DEFAULT '',
            tokens_json  TEXT    NOT NULL DEFAULT '[]',
            meta_json    TEXT    NOT NULL DEFAULT '{}',
            content_hash TEXT    NOT NULL,
            event_time   TEXT    NOT NULL DEFAULT '',
            updated_at   TEXT    NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_chunks_entity ON intel_chunks(entity_id, source_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_chunks_node ON intel_chunks(node_id, source_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_chunks_platform_uid ON intel_chunks(platform, uid, source_type)")

    # SQLite FTS5 trigram 全文倒排（原生支持中文任意子串，极旧 SQLite 自动回退 unicode61）
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS intel_chunks_fts USING fts5(
                title, content, tokens_text,
                content='intel_chunks', content_rowid='id', tokenize='trigram'
            )
            """
        )
    except sqlite3.OperationalError:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS intel_chunks_fts USING fts5(
                title, content, tokens_text,
                content='intel_chunks', content_rowid='id'
            )
            """
        )

    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS intel_chunks_ai AFTER INSERT ON intel_chunks BEGIN
            INSERT INTO intel_chunks_fts(rowid, title, content, tokens_text)
            VALUES (new.id, new.title, new.content, new.tokens_text);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS intel_chunks_ad AFTER DELETE ON intel_chunks BEGIN
            INSERT INTO intel_chunks_fts(intel_chunks_fts, rowid, title, content, tokens_text)
            VALUES ('delete', old.id, old.title, old.content, old.tokens_text);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS intel_chunks_au AFTER UPDATE ON intel_chunks BEGIN
            INSERT INTO intel_chunks_fts(intel_chunks_fts, rowid, title, content, tokens_text)
            VALUES ('delete', old.id, old.title, old.content, old.tokens_text);
            INSERT INTO intel_chunks_fts(rowid, title, content, tokens_text)
            VALUES (new.id, new.title, new.content, new.tokens_text);
        END
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS intel_embeddings (
            chunk_id    INTEGER PRIMARY KEY,
            provider    TEXT    NOT NULL DEFAULT '',
            model       TEXT    NOT NULL DEFAULT '',
            dim         INTEGER NOT NULL,
            embedding   BLOB    NOT NULL,
            updated_at  TEXT    NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_embeddings_dim ON intel_embeddings(dim, model)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_collisions (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_a       TEXT    NOT NULL,
            entity_b       TEXT    NOT NULL,
            target_type    TEXT    NOT NULL DEFAULT 'entity',
            collision_type TEXT    NOT NULL,
            score          REAL    NOT NULL DEFAULT 0.0,
            title          TEXT    NOT NULL,
            summary        TEXT    NOT NULL,
            evidence_json  TEXT    NOT NULL DEFAULT '{}',
            status         TEXT    NOT NULL DEFAULT 'new',
            created_at     TEXT    NOT NULL,
            updated_at     TEXT    NOT NULL,
            UNIQUE(entity_a, entity_b, collision_type)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_collisions_a ON entity_collisions(entity_a, status, score DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_collisions_b ON entity_collisions(entity_b, status, score DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_collisions_status ON entity_collisions(status, score DESC, updated_at DESC)")
