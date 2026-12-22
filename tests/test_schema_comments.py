"""
SQLite 建表 DDL 注释完整性与老库安全同步测试。

覆盖：
1. 新库初始化后，所有业务表与 FTS5 虚拟表在 sqlite_master.sql 中均具备表级注释与全字段注释；
2. 无注释老库在保留既有数据、索引、触发器与 FTS5 索引的前提下，自动安全补齐注释且二次初始化幂等；
3. 若老表曾因 ALTER TABLE 追加列导致物理列顺序与最新 DDL 不同，自动跳过更新，杜绝列位错乱；
4. SQL 注释剥离工具正确忽略字符串字面量内的 `--` 与 `/* */`。
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.data.schema_comments import (
    parse_ddl_comments,
    strip_sql_comments_and_whitespace,
    sync_sqlite_ddl_comments,
)
from app.data.store import ALL_TABLE_DDLS, DataStore


class SqliteSchemaCommentsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.db_path = Path(self._tmpdir.name) / "test_comments.db"

    def test_fresh_db_every_table_and_column_has_comment_in_sqlite_master(self) -> None:
        """新创建的 SQLite 库中，全部业务表与虚拟表的每个字段都应在 sqlite_master.sql 带注释。"""
        DataStore(self.db_path)
        conn = sqlite3.connect(str(self.db_path))
        self.addCleanup(conn.close)

        rows = conn.execute(
            """
            SELECT name, sql FROM sqlite_master
            WHERE type = 'table'
              AND name NOT LIKE 'sqlite_%'
              AND name NOT LIKE 'intel_chunks_fts_%'
            ORDER BY name
            """
        ).fetchall()
        table_sql = {name: sql for name, sql in rows}

        self.assertEqual(set(table_sql.keys()), set(ALL_TABLE_DDLS.keys()))

        for table_name, sql in table_sql.items():
            parsed = parse_ddl_comments(sql)
            self.assertTrue(
                parsed["table_comment"],
                f"表 {table_name} 缺少表级注释:\n{sql}",
            )
            pragma_cols = [
                r[1] for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            ]
            col_comments = parsed["columns"]
            assert isinstance(col_comments, dict)
            for col in pragma_cols:
                self.assertIn(
                    col,
                    col_comments,
                    f"表 {table_name} 字段 {col} 缺少字段注释:\n{sql}",
                )
                self.assertTrue(
                    col_comments[col].strip(),
                    f"表 {table_name} 字段 {col} 注释为空",
                )

        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_legacy_uncommented_db_syncs_comments_safely_and_idempotently(self) -> None:
        """老库先以无注释 DDL 建表并写入数据与 FTS5 索引，再由 DataStore 自动补齐注释。"""
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                uid TEXT NOT NULL,
                data_type TEXT NOT NULL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE intel_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chunk_key TEXT NOT NULL UNIQUE,
                entity_id TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                uid TEXT NOT NULL DEFAULT '',
                node_id TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                tokens_text TEXT NOT NULL DEFAULT '',
                tokens_json TEXT NOT NULL DEFAULT '[]',
                meta_json TEXT NOT NULL DEFAULT '{}',
                content_hash TEXT NOT NULL,
                event_time TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE intel_chunks_fts USING fts5(
                title, content, tokens_text,
                content='intel_chunks', content_rowid='id', tokenize='trigram'
            )
            """
        )
        conn.execute(
            """
            CREATE TRIGGER intel_chunks_ai AFTER INSERT ON intel_chunks BEGIN
                INSERT INTO intel_chunks_fts(rowid, title, content, tokens_text)
                VALUES (new.id, new.title, new.content, new.tokens_text);
            END
            """
        )
        conn.execute(
            "INSERT INTO snapshots (platform, uid, data_type, data_json, created_at) "
            "VALUES ('bilibili', '42', 'profile', '{\"nickname\":\"Alice\"}', '2026-10-01T10:00:00+08:00')"
        )
        conn.execute(
            "INSERT INTO intel_chunks (chunk_key, source_type, title, content, tokens_text, content_hash, updated_at) "
            "VALUES ('profile:bilibili:42', 'profile', '主页资料', '杭州胶片摄影爱好者', '杭州 胶片', 'abc123', '2026-10-01T10:00:00+08:00')"
        )
        conn.commit()
        conn.close()

        # 第一次初始化：应自动将无注释的老表 DDL 同步为带注释 DDL
        store = DataStore(self.db_path)

        conn2 = sqlite3.connect(str(self.db_path))
        self.addCleanup(conn2.close)
        for t in ("snapshots", "intel_chunks", "intel_chunks_fts"):
            sql = conn2.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)
            ).fetchone()[0]
            parsed = parse_ddl_comments(sql)
            self.assertTrue(parsed["table_comment"], f"老表 {t} 未同步表级注释")
            self.assertTrue(parsed["columns"], f"老表 {t} 未同步字段注释")

        # 数据、完整性与 FTS5 检索均完好无损
        self.assertEqual(conn2.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        snaps = store.get_snapshots("bilibili", "42", "profile")
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0]["nickname"], "Alice")
        hits = conn2.execute(
            "SELECT rowid, title FROM intel_chunks_fts WHERE intel_chunks_fts MATCH '胶片摄影'"
        ).fetchall()
        self.assertEqual(len(hits), 1)

        # 第二次同步应完全幂等（返回 0）
        updated_again = sync_sqlite_ddl_comments(conn2, ALL_TABLE_DDLS)
        self.assertEqual(updated_again, 0)

    def test_altered_legacy_column_order_is_skipped_safely(self) -> None:
        """若老库 face_embeddings 通过 ALTER TABLE 将 crop_id 追加在末尾，禁止覆盖其 DDL 以防列错位。"""
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            """
            CREATE TABLE face_embeddings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT NOT NULL,
                media_hash TEXT NOT NULL,
                media_url TEXT DEFAULT '',
                media_type TEXT NOT NULL DEFAULT 'avatar',
                face_index INTEGER NOT NULL DEFAULT 0,
                face_count INTEGER NOT NULL DEFAULT 1,
                is_primary INTEGER NOT NULL DEFAULT 0,
                bbox_json TEXT NOT NULL DEFAULT '[]',
                det_score REAL NOT NULL DEFAULT 1.0,
                quality_score REAL NOT NULL DEFAULT 1.0,
                model_ver TEXT NOT NULL DEFAULT 'default',
                dim INTEGER NOT NULL,
                embedding BLOB NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                UNIQUE(node_id, media_hash, face_index, model_ver)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO face_embeddings
                (node_id, media_hash, dim, embedding, meta_json, created_at)
            VALUES ('douyin:1', 'h1', 2, X'0000803F00000000', '{"src":"old"}', '2026-09-01T00:00:00+08:00')
            """
        )
        conn.commit()
        conn.close()

        DataStore(self.db_path)

        conn2 = sqlite3.connect(str(self.db_path))
        conn2.row_factory = sqlite3.Row
        self.addCleanup(conn2.close)
        row = conn2.execute(
            "SELECT crop_id, meta_json, created_at FROM face_embeddings WHERE node_id='douyin:1'"
        ).fetchone()
        self.assertEqual(row["crop_id"], "")
        self.assertEqual(row["meta_json"], '{"src":"old"}')
        self.assertEqual(row["created_at"], "2026-09-01T00:00:00+08:00")
        cols = [r["name"] for r in conn2.execute("PRAGMA table_info(face_embeddings)").fetchall()]
        self.assertEqual(cols[-1], "crop_id")
        self.assertEqual(
            [tuple(r) for r in conn2.execute("PRAGMA integrity_check").fetchall()],
            [("ok",)],
        )

    def test_strip_sql_comments_preserves_string_literals(self) -> None:
        """单引号字面量内的 `--` 与 `/* */` 不得被误判为注释。"""
        a = "CREATE TABLE t (x TEXT DEFAULT '--keep /*too*/' -- real comment\n)"
        b = "CREATE TABLE t (x TEXT DEFAULT '--keep /*too*/')"
        self.assertEqual(
            strip_sql_comments_and_whitespace(a),
            strip_sql_comments_and_whitespace(b),
        )


if __name__ == "__main__":
    unittest.main()
