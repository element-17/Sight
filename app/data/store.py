"""
SQLite 数据存储（data/snapshots.db）

表结构总览（16 张业务表 + 1 张 FTS5 虚拟表，表级与字段级注释直接写入建表 DDL 并保存在 sqlite_master.sql）：
  基础业务表（本模块）：
    - snapshots        原始平台数据快照（含 SHA256 内容哈希去重标记）
    - timeline         跨平台行为演化时间线（由快照 Diff 与动态事件幂等落库）
    - graphs           已保存关系图谱画布快照
    - expand_tasks     社交关系异步展开队列任务
    - agent_profiles   AI Agent 深度人物侧写档案与会话
  规范化图谱与人脸表（graph_store.py）：
    - social_nodes     全局去重社交账号节点
    - social_edges     全局规范化社交关系边
    - graph_members    图谱与账号节点多对多归属
    - face_embeddings  账号多媒体人脸特征向量（float32 BLOB）
  长期情报库与混合检索表（intel_schema.py）：
    - entities / entity_accounts / entity_claims / entity_revisions
    - intel_chunks / intel_chunks_fts (FTS5) / intel_embeddings / entity_collisions

核心优化——哈希去重：
  每次保存快照前，对数据内容计算 SHA256 哈希（去除了时间等元数据字段）。
  若与最近一条同类型真实快照的哈希相同 → 只存标记 {"_marker": true}，不存完整数据。
  哈希不同 → 存完整数据，后续变化检测方法会自动跳过标记只对比真实快照。
"""
from contextlib import closing, contextmanager
import json
import sqlite3
import hashlib
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Iterator, Optional

from app.data.graph_store import GRAPH_FACE_TABLE_DDLS, GraphFaceStoreMixin
from app.data.intel_schema import INTEL_TABLE_DDLS
from app.data.intel_store import IntelStoreMixin
from app.data.schema_comments import DDLSpec, format_ddl, sync_sqlite_ddl_comments
from app.logging_config import get_logger
from app.paths import get_runtime_dir

logger = get_logger("data.store")

# 数据库路径（源码运行在项目根目录；打包运行在可执行文件同级目录）
DB_DIR = get_runtime_dir() / "data"
DB_PATH = DB_DIR / "snapshots.db"

# 北京时间
CST = timezone(timedelta(hours=8))

CORE_TABLE_DDLS: dict[str, str] = {
    "snapshots": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS snapshots ( -- 原始平台数据快照表（含 SHA256 内容哈希去重标记）
            id          INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键
            platform    TEXT    NOT NULL,                  -- 平台标识（netease/bilibili/douyin/xhs/weibo/github/qqmusic/genshin）
            uid         TEXT    NOT NULL,                  -- 平台用户唯一 ID
            data_type   TEXT    NOT NULL,                  -- 快照数据类型（profile/playlists/records/events/follows/followers）
            data_json   TEXT    NOT NULL,                  -- 快照 JSON 载荷；无变化时存去重标记 {"_marker": true, "_hash": "..."}
            created_at  TEXT    NOT NULL                   -- 快照采集时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "timeline": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS timeline ( -- 跨平台行为演化时间线表（由快照 Diff 与动态事件幂等落库）
            id               INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键
            platform         TEXT    NOT NULL,                  -- 平台标识（如 netease/bilibili/douyin/github）
            uid              TEXT    NOT NULL,                  -- 平台用户唯一 ID
            event_type       TEXT    NOT NULL,                  -- 事件类型（如 发布视频/听歌记录/关注变化/粉丝变化/动态/评论/视频弹幕）
            timestamp        INTEGER DEFAULT 0,                 -- 事件发生时间戳（Unix 毫秒；0 表示时间未知）
            time_str         TEXT    DEFAULT '',                -- 人类可读时间字符串（如 YYYY-MM-DD HH:MM）
            time_suffix      TEXT    DEFAULT '',                -- 时间精度标注（如 约10:30 / 10:00~10:30 / 时间未知）
            summary          TEXT    DEFAULT '',                -- 事件一句话摘要（支持人工编辑）
            detail           TEXT    DEFAULT '',                -- 事件详细内容或补充说明（支持人工编辑）
            time_range_since TEXT    DEFAULT '',                -- 推断时间窗口起点（ISO-8601，快照 Diff 下界）
            time_range_until TEXT    DEFAULT '',                -- 推断时间窗口终点（ISO-8601，快照 Diff 上界）
            raw_json         TEXT    DEFAULT '{}',              -- 原始事件 JSON 载荷（含 type 与平台原始数据）
            dedup_key        TEXT    NOT NULL UNIQUE,           -- 业务幂等去重键（平台:UID:类型:指纹，防重复入库）
            created_at       TEXT    NOT NULL                   -- 记录首次入库时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "graphs": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS graphs ( -- 已保存关系图谱画布快照表（与规范化节点/边表双向同步）
            id          INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键（图谱 ID）
            name        TEXT    NOT NULL UNIQUE,           -- 图谱名称（唯一，同名保存覆盖更新）
            keyword     TEXT    DEFAULT '',                -- 建图初始检索关键词或目标名称
            node_count  INTEGER DEFAULT 0,                 -- 画布节点总数（冗余统计字段）
            edge_count  INTEGER DEFAULT 0,                 -- 画布关系边总数（冗余统计字段）
            data_json   TEXT    NOT NULL,                  -- 完整图谱画布 JSON（含 nodes/edges/layout/platforms）
            created_at  TEXT    NOT NULL,                  -- 图谱创建时间（ISO-8601，北京时间 +08:00）
            updated_at  TEXT    NOT NULL                   -- 图谱最近更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "expand_tasks": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS expand_tasks ( -- 社交关系异步展开队列任务表（支持重启恢复与前端增量轮询）
            id             INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键（任务 ID，用于前端 since_id 增量轮询）
            platform       TEXT    NOT NULL,                  -- 目标平台标识（按平台分队列限速与熔断）
            uid            TEXT    NOT NULL,                  -- 待展开目标用户 UID
            nickname       TEXT    DEFAULT '',                -- 待展开目标用户昵称（队列状态面板展示用）
            graph_id       INTEGER,                           -- 所属图谱 ID（关联 graphs.id，可为空）
            params_json    TEXT    NOT NULL DEFAULT '{}',     -- 展开入参 JSON（如 follows_limit/followers_limit/skip/sec_uid）
            known_ids_json TEXT    DEFAULT '[]',              -- 入队时图谱已有节点 ID 列表 JSON（用于增量去重与互查）
            status         TEXT    NOT NULL DEFAULT 'pending', -- 任务状态（pending/running/done/failed/cancelled）
            result_json    TEXT,                              -- 执行成功后的新增节点与边结果 JSON 载荷
            error          TEXT,                              -- 失败或取消原因说明
            created_at     TEXT    NOT NULL,                  -- 任务入队时间（ISO-8601，北京时间 +08:00）
            updated_at     TEXT    NOT NULL                   -- 任务状态最近更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "agent_profiles": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS agent_profiles ( -- AI Agent 深度人物侧写档案与会话表（id 同步作为 LangGraph thread_id）
            id                TEXT    PRIMARY KEY,             -- 侧写会话唯一 ID（UUID/短哈希，同时作为 LangGraph thread_id）
            title             TEXT    NOT NULL,                -- 侧写档案标题
            target_query      TEXT    DEFAULT '',              -- 用户输入的初始目标名称或检索线索
            focus             TEXT    DEFAULT '',              -- 侧写重点关注方向或定制分析指令
            uids_json         TEXT    NOT NULL DEFAULT '{}',   -- 已确认的跨平台账号映射 JSON（{platform: uid}）
            graph_id          INTEGER,                         -- 关联的关系图谱 ID（关联 graphs.id，可为空）
            status            TEXT    NOT NULL DEFAULT 'idle', -- 会话状态（idle/running/waiting_confirm/done/failed/cancelled）
            model             TEXT    DEFAULT '',              -- 本次侧写使用的 LLM 模型标识
            report_markdown   TEXT    DEFAULT '',              -- 带 [E#] 证据引用的 Markdown 深度侧写报告正文
            structured_json   TEXT    DEFAULT '{}',            -- 结构化画像 JSON（profile_meta/baseline_stats/social_workspace/pending_interrupt）
            evidence_json     TEXT    DEFAULT '{}',            -- 零幻觉证据账本 JSON（{E1: {source, summary, media...}}）
            gaps_json         TEXT    DEFAULT '[]',            -- 信息缺口与待核查事项列表 JSON
            trace_json        TEXT    DEFAULT '[]',            -- Agent 节点执行与工具调用轨迹列表 JSON
            chat_history_json TEXT    DEFAULT '[]',            -- 基于报告的多轮追问对话历史 JSON（[{role, content, ts}]）
            error             TEXT    DEFAULT '',              -- 异常中止时的根因错误信息
            created_at        TEXT    NOT NULL,                -- 会话创建时间（ISO-8601，北京时间 +08:00）
            updated_at        TEXT    NOT NULL                 -- 会话最近更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
}

ALL_TABLE_DDLS: dict[str, DDLSpec] = {
    **CORE_TABLE_DDLS,
    **GRAPH_FACE_TABLE_DDLS,
    **INTEL_TABLE_DDLS,
}


def _now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


class DataStore(GraphFaceStoreMixin, IntelStoreMixin):
    """数据持久化存储"""

    def __init__(self, db_path: Path = None):
        self._db_path = db_path or DB_PATH
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """受控的 SQLite 连接上下文：退出时自动 commit/rollback 并关闭连接，避免句柄泄漏"""
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        with closing(conn):
            with conn:
                yield conn

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(CORE_TABLE_DDLS["snapshots"])
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_snapshot_lookup
                ON snapshots(platform, uid, data_type, created_at DESC)
            """)
            conn.execute(CORE_TABLE_DDLS["timeline"])
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_timeline_lookup
                ON timeline(platform, uid, created_at DESC)
            """)
            conn.execute(CORE_TABLE_DDLS["graphs"])
            conn.execute(CORE_TABLE_DDLS["expand_tasks"])
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_expand_task_graph
                ON expand_tasks(graph_id, status, id)
            """)
            conn.execute(CORE_TABLE_DDLS["agent_profiles"])
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_profiles_updated
                ON agent_profiles(updated_at DESC)
            """)
            self._init_graph_face_schema(conn)
            self._init_intel_schema(conn)
            conn.commit()
            sync_sqlite_ddl_comments(
                conn,
                ALL_TABLE_DDLS,
                prereq_ddls={"intel_chunks_fts": [INTEL_TABLE_DDLS["intel_chunks"]]},
            )

    # ==================== 哈希计算 ====================

    @staticmethod
    def _compute_hash(data: dict) -> str:
        """对数据内容计算 SHA256 哈希（排除 _ 开头的元数据字段）"""
        content = {k: v for k, v in data.items() if not k.startswith("_")}
        raw = json.dumps(content, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _get_latest_hash(self, platform: str, uid: str, data_type: str) -> Optional[str]:
        """获取最近一条同类型真实快照（非标记）的哈希值"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM snapshots "
                "WHERE platform=? AND uid=? AND data_type=? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (platform, uid, data_type),
            ).fetchone()
        if row:
            data = json.loads(row["data_json"])
            if not data.get("_marker"):
                return data.get("_hash")
        return None

    # ==================== 保存 ====================

    def save_snapshot(self, platform: str, uid: str, data_type: str, data: dict):
        """
        保存一份数据快照。
        若内容哈希与上一条同类型真实快照相同，只存标记不存完整数据。

        Args:
            platform: 平台标识
            uid: 用户 ID
            data_type: 数据类型 (profile / playlists / records / events / follows)
            data: 数据字典
        """
        content_hash = self._compute_hash(data)
        latest_hash = self._get_latest_hash(platform, uid, data_type)

        if latest_hash == content_hash:
            # 与上一条相同，只存标记
            marker = {"_marker": True, "_hash": content_hash}
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO snapshots (platform, uid, data_type, data_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (platform, uid, data_type, json.dumps(marker, ensure_ascii=False), _now_iso()),
                )
                conn.commit()
            return

        # 内容有变化，存完整数据
        data["_hash"] = content_hash
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO snapshots (platform, uid, data_type, data_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (platform, uid, data_type, json.dumps(data, ensure_ascii=False), _now_iso()),
            )
            conn.commit()

    # ==================== 读取 ====================

    def get_snapshots(
        self,
        platform: str,
        uid: str,
        data_type: str,
        since: str = None,
        limit: int = 100,
    ) -> list[dict]:
        """
        获取历史快照列表

        Args:
            platform: 平台
            uid: 用户 ID
            data_type: 数据类型
            since: ISO 时间字符串，只返回此时间之后的数据
            limit: 最大返回数
        """
        with self._connect() as conn:
            if since:
                rows = conn.execute(
                    "SELECT data_json, created_at FROM snapshots "
                    "WHERE platform=? AND uid=? AND data_type=? AND created_at >= ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (platform, uid, data_type, since, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT data_json, created_at FROM snapshots "
                    "WHERE platform=? AND uid=? AND data_type=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (platform, uid, data_type, limit),
                ).fetchall()

        result = []
        for row in rows:
            data = json.loads(row["data_json"])
            data["_snapshot_time"] = row["created_at"]
            result.append(data)
        return result

    # ==================== 活动时间线持久化 ====================

    def insert_timeline_entries(self, entries) -> int:
        """
        将时间线条目持久化到 timeline 表。
        使用 INSERT OR IGNORE + UNIQUE(dedup_key) 避免重复加入。

        Args:
            entries: TimelineEntry 对象列表

        Returns:
            实际新插入的条目数
        """
        inserted = 0
        now = _now_iso()
        with self._connect() as conn:
            for entry in entries:
                time_range = getattr(entry, "time_range", {}) or {}
                cur = conn.execute(
                    """INSERT OR IGNORE INTO timeline
                    (platform, uid, event_type, timestamp, time_str, time_suffix,
                     summary, detail, time_range_since, time_range_until,
                     raw_json, dedup_key, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        entry.platform,
                        entry.uid,
                        entry.event_type,
                        entry.timestamp,
                        entry.time_str,
                        entry.time_suffix,
                        entry.summary,
                        entry.detail,
                        time_range.get("since", ""),
                        time_range.get("until", ""),
                        json.dumps(entry.raw, ensure_ascii=False),
                        entry.dedup_key(),
                        now,
                    ),
                )
                inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.commit()
        logger.debug(f"时间线持久化: 收到 {len(entries)} 条，新增 {inserted} 条")
        return inserted

    def get_timeline_entries(
        self,
        platform: str = None,
        uid: str = None,
        event_type: str = None,
        since: str = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """
        查询持久化的时间线条目。

        Args:
            platform: 平台筛选（可选）
            uid: 用户筛选（可选）
            event_type: 事件类型筛选（可选）
            since: ISO 时间，只返回此时间之后创建的条目
            limit: 最大返回数
            offset: 偏移量

        Returns:
            时间线条目列表（dict）
        """
        conditions = []
        params = []
        if platform:
            conditions.append("platform=?")
            params.append(platform)
        if uid:
            conditions.append("uid=?")
            params.append(uid)
        if event_type:
            conditions.append("event_type=?")
            params.append(event_type)
        if since:
            conditions.append("created_at >= ?")
            params.append(since)

        where = " AND ".join(conditions) if conditions else "1=1"

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM timeline WHERE {where} "
                "ORDER BY created_at DESC, timestamp DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()

        return [dict(r) for r in rows]

    def update_timeline_entry(
        self, entry_id: int, summary: str = None, detail: str = None
    ) -> bool:
        """
        更新时间线条目的 summary 和/或 detail。

        Returns:
            True 如果更新成功（存在该记录），False 如果记录不存在
        """
        updates = []
        params = []
        if summary is not None:
            updates.append("summary=?")
            params.append(summary)
        if detail is not None:
            updates.append("detail=?")
            params.append(detail)
        if not updates:
            return False

        params.append(entry_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE timeline SET {', '.join(updates)} WHERE id=?",
                params,
            )
            conn.commit()
            return conn.total_changes > 0

    def delete_timeline_entry(self, entry_id: int) -> bool:
        """删除一条时间线条目。返回 True 表示删除成功。"""
        with self._connect() as conn:
            conn.execute("DELETE FROM timeline WHERE id=?", (entry_id,))
            conn.commit()
            return conn.total_changes > 0

    # ==================== 关系图谱持久化 ====================

    def save_graph(self, name: str, keyword: str, data: dict) -> int:
        """
        按名称保存一张关系图谱（节点/边完整 JSON）；同名图谱覆盖更新。

        Returns:
            图谱 id（新建或被更新的那条记录）
        """
        now = _now_iso()
        payload = json.dumps(data, ensure_ascii=False)
        node_count = len(data.get("nodes") or [])
        edge_count = len(data.get("edges") or [])
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM graphs WHERE name=?", (name,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE graphs SET keyword=?, data_json=?, node_count=?, edge_count=?, updated_at=? "
                    "WHERE id=?",
                    (keyword, payload, node_count, edge_count, now, row["id"]),
                )
                graph_id = row["id"]
            else:
                cur = conn.execute(
                    "INSERT INTO graphs (name, keyword, data_json, node_count, edge_count, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, keyword, payload, node_count, edge_count, now, now),
                )
                graph_id = cur.lastrowid
            self._sync_graph_entities(conn, int(graph_id), data, now=now)
            conn.commit()
        return graph_id

    def list_graphs(self) -> list[dict]:
        """列出所有已保存图谱的元信息（不含节点/边数据），按更新时间倒序。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, keyword, node_count, edge_count, created_at, updated_at "
                "FROM graphs ORDER BY updated_at DESC, id DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_graph(self, graph_id: int, include_derived_edges: bool = True) -> Optional[dict]:
        """获取一张图谱的完整数据（元信息 + data 字段里的 nodes/edges）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, keyword, data_json, node_count, edge_count, created_at, updated_at "
                "FROM graphs WHERE id=?",
                (graph_id,),
            ).fetchone()
            if not row:
                return None
            result = dict(row)
            data = json.loads(result.pop("data_json"))
            if include_derived_edges and isinstance(data, dict):
                data = self._merge_derived_graph_edges(conn, int(graph_id), data)
        result["data"] = data
        return result

    def delete_graph(self, graph_id: int) -> bool:
        """删除一张已保存图谱及其成员关联（保留全局账号节点与人脸特征资产）。返回 True 表示删除成功。"""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM graphs WHERE id=?", (graph_id,))
            deleted = bool(cur.rowcount and cur.rowcount > 0)
            if deleted:
                conn.execute("DELETE FROM graph_members WHERE graph_id=?", (graph_id,))
            conn.commit()
            return deleted

    # ==================== AI Agent 侧写档案持久化 ====================

    @staticmethod
    def _decode_agent_profile_row(row: sqlite3.Row, include_detail: bool = True) -> dict:
        item = dict(row)
        try:
            uids = json.loads(item.pop("uids_json") or "{}")
        except (ValueError, TypeError):
            uids = {}
        item["uids"] = uids if isinstance(uids, dict) else {}

        if not include_detail:
            return item

        for src_col, dst_key, fallback in (
            ("structured_json", "structured", {}),
            ("evidence_json", "evidence", {}),
            ("gaps_json", "gaps", []),
            ("trace_json", "trace", []),
            ("chat_history_json", "chat_history", []),
        ):
            raw = item.pop(src_col, None)
            try:
                parsed = json.loads(raw) if raw else fallback
            except (ValueError, TypeError):
                parsed = fallback
            item[dst_key] = parsed
        return item

    def create_agent_profile(
        self,
        profile_id: str,
        title: str,
        *,
        target_query: str = "",
        focus: str = "",
        uids: Optional[dict] = None,
        graph_id: Optional[int] = None,
        status: str = "idle",
        model: str = "",
    ) -> dict:
        """创建一条新的 AI 侧写档案记录（profile_id 同时作为 LangGraph thread_id）。"""
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO agent_profiles
                (id, title, target_query, focus, uids_json, graph_id, status, model,
                 report_markdown, structured_json, evidence_json, gaps_json,
                 trace_json, chat_history_json, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '{}', '{}', '[]', '[]', '[]', '', ?, ?)""",
                (
                    profile_id,
                    title,
                    target_query or "",
                    focus or "",
                    json.dumps(uids or {}, ensure_ascii=False),
                    graph_id,
                    status,
                    model or "",
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_agent_profile(profile_id)

    def update_agent_profile(self, profile_id: str, **fields) -> Optional[dict]:
        """按字段增量更新 AI 侧写档案。"""
        col_map = {
            "title": ("title", False),
            "target_query": ("target_query", False),
            "focus": ("focus", False),
            "uids": ("uids_json", True),
            "graph_id": ("graph_id", False),
            "status": ("status", False),
            "model": ("model", False),
            "report_markdown": ("report_markdown", False),
            "structured": ("structured_json", True),
            "evidence": ("evidence_json", True),
            "gaps": ("gaps_json", True),
            "trace": ("trace_json", True),
            "chat_history": ("chat_history_json", True),
            "error": ("error", False),
        }
        sets = ["updated_at=?"]
        params: list = [_now_iso()]
        for key, value in fields.items():
            if key not in col_map:
                continue
            col, is_json = col_map[key]
            sets.append(f"{col}=?")
            params.append(json.dumps(value, ensure_ascii=False) if is_json else value)
        params.append(profile_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE agent_profiles SET {', '.join(sets)} WHERE id=?",
                params,
            )
            conn.commit()
        return self.get_agent_profile(profile_id)

    def list_agent_profiles(self) -> list[dict]:
        """列出所有已保存的 AI 侧写档案元信息（供侧边栏展示）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, target_query, focus, uids_json, graph_id, status, model, "
                "error, created_at, updated_at, LENGTH(report_markdown) AS report_len "
                "FROM agent_profiles ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
        out = []
        for r in rows:
            item = self._decode_agent_profile_row(r, include_detail=False)
            item["has_report"] = bool(item.pop("report_len", 0))
            out.append(item)
        return out

    def get_agent_profile(self, profile_id: str) -> Optional[dict]:
        """获取单条 AI 侧写档案的完整数据。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_profiles WHERE id=?",
                (profile_id,),
            ).fetchone()
        if not row:
            return None
        return self._decode_agent_profile_row(row, include_detail=True)

    def delete_agent_profile(self, profile_id: str) -> bool:
        """删除一条 AI 侧写档案。返回 True 表示删除成功。"""
        with self._connect() as conn:
            conn.execute("DELETE FROM agent_profiles WHERE id=?", (profile_id,))
            conn.commit()
            return conn.total_changes > 0

    # ==================== 社交展开队列持久化 ====================

    def insert_expand_task(
        self,
        platform: str,
        uid: str,
        nickname: str,
        graph_id,
        params: dict,
        known_ids: list,
    ) -> int:
        """登记一个待执行的展开任务，返回任务 id"""
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO expand_tasks "
                "(platform, uid, nickname, graph_id, params_json, known_ids_json, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    platform, uid, nickname, graph_id,
                    json.dumps(params, ensure_ascii=False),
                    json.dumps(known_ids, ensure_ascii=False),
                    now, now,
                ),
            )
            conn.commit()
            return cur.lastrowid

    def update_expand_task(self, task_id: int, status: str, result: dict = None, error: str = None):
        """回写任务状态；done 时存结果载荷，failed/cancelled 时存原因"""
        sets = ["status=?", "updated_at=?"]
        params: list = [status, _now_iso()]
        if result is not None:
            sets.append("result_json=?")
            params.append(json.dumps(result, ensure_ascii=False))
        if error is not None:
            sets.append("error=?")
            params.append(error)
        params.append(task_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE expand_tasks SET {', '.join(sets)} WHERE id=?", params)
            conn.commit()

    def get_recoverable_expand_tasks(self) -> list[dict]:
        """获取中断遗留的任务（pending/running，服务重启后重新入队）"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM expand_tasks WHERE status IN ('pending', 'running') ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_expand_results(self, graph_id, since_id: int = 0, limit: int = 50) -> list[dict]:
        """按 id 增量获取已完结任务（done/failed/cancelled），供前端轮询合并"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, platform, uid, nickname, graph_id, status, result_json, error, params_json, updated_at "
                "FROM expand_tasks WHERE graph_id=? AND id>? AND status IN ('done','failed','cancelled') "
                "ORDER BY id LIMIT ?",
                (graph_id, since_id, limit),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["result"] = json.loads(item.pop("result_json")) if item["result_json"] else None
            # 提取任务请求的方向（limit>0 即请求了该方向），前端据此累计进度与展开标记
            dirs = {"follows": False, "followers": False}
            try:
                params = json.loads(item.pop("params_json") or "{}")
                dirs["follows"] = int(params.get("follows_limit") or 0) > 0
                dirs["followers"] = int(params.get("followers_limit") or 0) > 0
            except (ValueError, TypeError):
                pass
            item["dirs"] = dirs
            out.append(item)
        return out

    def count_expand_tasks(self, graph_id, statuses: list[str]) -> int:
        """统计某图谱指定状态的任务数（预算/轮询终止判断用）"""
        marks = ",".join("?" for _ in statuses)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS c FROM expand_tasks WHERE graph_id=? AND status IN ({marks})",
                [graph_id] + statuses,
            ).fetchone()
        return row["c"] if row else 0

    def cancel_pending_expand_tasks(
        self,
        graph_id=None,
        platform: str = None,
        uid: str = None,
    ) -> int:
        """把某图谱（或全部图谱，可限平台/uid）的 pending 任务标记为 cancelled。返回取消数量。"""
        sql = "UPDATE expand_tasks SET status='cancelled', error='用户中断', updated_at=? WHERE status='pending'"
        params: list = [_now_iso()]
        if graph_id is not None:
            sql += " AND graph_id=?"
            params.append(graph_id)
        if platform:
            sql += " AND platform=?"
            params.append(platform)
        if uid:
            sql += " AND uid=?"
            params.append(uid)
        with self._connect() as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def purge_old_expand_tasks(self, keep_hours: int = 24) -> int:
        """清理超过保留期的已完结任务，防止表无限膨胀"""
        cutoff = (datetime.now(CST) - timedelta(hours=keep_hours)).isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM expand_tasks WHERE status IN ('done','failed','cancelled') AND updated_at < ?",
                (cutoff,),
            )
            conn.commit()
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    # ==================== 变化检测辅助 ====================

    def _load_today_real_snapshots(
        self, platform: str, uid: str, data_type: str
    ) -> list[sqlite3.Row]:
        """
        加载今天该类型的所有「真实」快照（排除标记），按时间升序。
        若今天真实快照不足 2 条，向前追溯到最近一天。
        """
        today_start = datetime.now(CST).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).isoformat()

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data_json, created_at FROM snapshots "
                "WHERE platform=? AND uid=? AND data_type=? "
                "AND created_at >= ? "
                "ORDER BY created_at ASC",
                (platform, uid, data_type, today_start),
            ).fetchall()

            # 过滤掉标记快照
            real_rows = []
            for row in rows:
                data = json.loads(row["data_json"])
                if not data.get("_marker"):
                    real_rows.append(row)

            # 若今天完全没有采集到快照（如 Cookie 已失效或今日未拉取），不拿往日旧快照充当今日变化
            if not real_rows:
                return []

            # 若今天只有 1 条真实快照，向前追溯最近 1 条非标记真实快照作为对比基线
            if len(real_rows) == 1:
                older = conn.execute(
                    "SELECT data_json, created_at FROM snapshots "
                    "WHERE platform=? AND uid=? AND data_type=? "
                    "AND created_at < ? "
                    "ORDER BY created_at DESC LIMIT 20",
                    (platform, uid, data_type, today_start),
                ).fetchall()
                for row in older:
                    data = json.loads(row["data_json"])
                    if not data.get("_marker"):
                        real_rows.insert(0, row)
                        break

        return real_rows

    # ==================== 记录变化检测（听歌/观看） ====================

    def detect_record_changes(
        self, platform: str, uid: str
    ) -> dict:
        """
        对比今天所有 records 快照（逐对比较），累积每次播放次数的增长。

        每条变化包含:
          - song_id, song_name, artist, album, cover_url
          - change_type: "new" | "increased"
          - old_count, new_count, delta
          - time_range: {since, until}
        """
        rows = self._load_today_real_snapshots(platform, uid, "records")

        if len(rows) < 2:
            return {
                "has_data": len(rows) > 0,
                "snapshots_count": len(rows),
                "changes": [],
            }

        all_changes = []

        for i in range(len(rows) - 1):
            older = json.loads(rows[i]["data_json"])
            newer = json.loads(rows[i + 1]["data_json"])
            time_range = {
                "since": rows[i]["created_at"],
                "until": rows[i + 1]["created_at"],
            }

            # ---- 对比 allTime ----
            older_at = self._build_song_map(older.get("allTime", []))
            newer_at = self._build_song_map(newer.get("allTime", []))
            all_changes.extend(
                self._diff_song_maps(older_at, newer_at, "all", time_range)
            )

            # ---- 对比 weekly ----
            older_wk = self._build_song_map(older.get("weekly", []))
            newer_wk = self._build_song_map(newer.get("weekly", []))
            all_changes.extend(
                self._diff_song_maps(older_wk, newer_wk, "week", time_range)
            )

        # 去重：同一首歌在同一时间段 all/ week 都出现时，优先保留 weekly
        merged = self._dedup_pair_changes(all_changes)

        return {
            "has_data": True,
            "latest_time": rows[-1]["created_at"],
            "snapshots_count": len(rows),
            "changes": merged,
        }

    @staticmethod
    def _build_song_map(song_list: list) -> dict:
        """song 列表 → {song_id: {meta..., play_count}}"""
        result = {}
        for s in song_list:
            sid = str(s.get("entry_id", s.get("id", "")))
            if not sid:
                continue
            result[sid] = {
                "song_name": s.get("title", s.get("name", "")),
                "artist": s.get("artist_or_uploader", s.get("artists", "")),
                "album": s.get("album_or_category", s.get("album", "")),
                "cover_url": s.get("cover_url", s.get("coverUrl", "")),
                "play_count": int(s.get("play_count", s.get("playCount", 0)) or 0),
            }
        return result

    @staticmethod
    def _diff_song_maps(
        older: dict, newer: dict, period: str, time_range: dict
    ) -> list[dict]:
        """对比两个快照的歌曲映射，生成变化列表"""
        changes = []
        all_ids = set(older.keys()) | set(newer.keys())

        for sid in all_ids:
            old_data = older.get(sid)
            new_data = newer.get(sid)

            if old_data is None and new_data is not None:
                # 新出现的歌曲
                changes.append({
                    "song_id": sid,
                    "song_name": new_data["song_name"],
                    "artist": new_data["artist"],
                    "album": new_data["album"],
                    "cover_url": new_data["cover_url"],
                    "change_type": "new",
                    "old_count": 0,
                    "new_count": new_data["play_count"],
                    "delta": new_data["play_count"],
                    "period": period,
                    "time_range": time_range,
                })
            elif old_data is not None and new_data is not None:
                old_count = old_data["play_count"]
                new_count = new_data["play_count"]
                if new_count > old_count:
                    changes.append({
                        "song_id": sid,
                        "song_name": new_data["song_name"],
                        "artist": new_data["artist"],
                        "album": new_data["album"],
                        "cover_url": new_data["cover_url"],
                        "change_type": "increased",
                        "old_count": old_count,
                        "new_count": new_count,
                        "delta": new_count - old_count,
                        "period": period,
                        "time_range": time_range,
                    })

        return changes

    @staticmethod
    def _dedup_pair_changes(changes: list[dict]) -> list[dict]:
        """
        同一时间段内同一首歌 allTime 和 weekly 都出现时，
        优先保留有 time_range 的，都有则保留 weekly。
        不同时间段的变化全部保留。
        """
        # 按 (song_id, time_range.since, time_range.until) 分组去重
        groups: dict[tuple, dict] = {}
        for ch in changes:
            tr = ch.get("time_range") or {}
            key = (ch["song_id"], tr.get("since", ""), tr.get("until", ""))
            if key not in groups:
                groups[key] = ch
            else:
                existing = groups[key]
                # 优先保留 weekly；如果现有 all 且新来的是 week，替换
                if ch["period"] == "week" and existing["period"] == "all":
                    groups[key] = ch
                # 如果现有 week 且新来的是 week，也替换（后来居上）
                elif ch["period"] == "week":
                    groups[key] = ch
        return list(groups.values())

    # ==================== 通用集合类变化检测（关注/粉丝/内容列表） ====================

    def _detect_set_changes(
        self,
        platform: str,
        uid: str,
        data_type: str,
        id_keys: tuple,
        out_id_key: str,
        added_type: str,
        removed_type: str,
        field_map: dict,
        removed_defaults: dict,
    ) -> dict:
        """
        对比今天所有 data_type 快照（逐对比较），按条目 id 集合差异累积增减变化。

        id_keys: 条目 id 字段候选（依次取第一个非空值，如 ("item_id", "id")）
        out_id_key: 变化条目里承载 id 的字段名
        field_map: {输出字段: (来源字段候选元组, 缺省值)}
        removed_defaults: removed 条目里对缺失字段的覆盖缺省（如 title="已删除"）
        """
        rows = self._load_today_real_snapshots(platform, uid, data_type)

        if len(rows) < 2:
            return {
                "has_data": len(rows) > 0,
                "changes": [],
                "snapshots_count": len(rows),
            }

        def entry_id(item: dict) -> str:
            for key in id_keys:
                v = item.get(key, "")
                if v not in (None, ""):
                    return str(v)
            return ""

        def pick(item: dict, candidates, default):
            for key in candidates:
                v = item.get(key)
                if v not in (None, ""):
                    return v
            return default

        changes = []
        for i in range(len(rows) - 1):
            older = json.loads(rows[i]["data_json"])
            newer = json.loads(rows[i + 1]["data_json"])

            older_items = older.get("items", [])
            newer_items = newer.get("items", [])

            older_ids = {entry_id(f) for f in older_items}
            newer_ids = {entry_id(f) for f in newer_items}

            if newer_ids == older_ids:
                continue

            older_detail = {entry_id(f): f for f in older_items}
            newer_detail = {entry_id(f): f for f in newer_items}
            time_range = {"since": rows[i]["created_at"], "until": rows[i + 1]["created_at"]}

            for cid in (newer_ids - older_ids):
                item = newer_detail[cid]
                change = {out_id_key: cid, "change_type": added_type}
                for out_key, (candidates, default) in field_map.items():
                    change[out_key] = pick(item, candidates, default)
                change["time_range"] = time_range
                changes.append(change)

            for cid in (older_ids - newer_ids):
                item = older_detail.get(cid, {})
                change = {out_id_key: cid, "change_type": removed_type}
                for out_key, (candidates, default) in field_map.items():
                    change[out_key] = pick(item, candidates, removed_defaults.get(out_key, default))
                change["time_range"] = time_range
                changes.append(change)

        return {
            "has_data": len(rows) > 0,
            "latest_time": rows[-1]["created_at"],
            "snapshots_count": len(rows),
            "changes": changes,
        }

    # ==================== 变化检测对外接口 ====================

    def detect_follow_changes(self, platform: str, uid: str) -> dict:
        """关注变化（new_follow / unfollow），字段见 _detect_set_changes"""
        return self._detect_set_changes(
            platform, uid, "follows",
            id_keys=("uid",), out_id_key="follow_uid",
            added_type="new_follow", removed_type="unfollow",
            field_map={
                "nickname": (("nickname",), ""),
                "avatar": (("avatarUrl",), ""),
                "signature": (("signature",), ""),
            },
            removed_defaults={"nickname": "已取关用户"},
        )

    def detect_follower_changes(self, platform: str, uid: str) -> dict:
        """粉丝变化（new_follower / lost_follower）"""
        return self._detect_set_changes(
            platform, uid, "followers",
            id_keys=("uid",), out_id_key="follower_uid",
            added_type="new_follower", removed_type="lost_follower",
            field_map={
                "nickname": (("nickname",), ""),
                "avatar": (("avatarUrl",), ""),
                "signature": (("signature",), ""),
            },
            removed_defaults={"nickname": "已离开用户"},
        )

    def detect_playlist_changes(self, platform: str, uid: str) -> dict:
        """内容列表变化（new_playlist / removed_playlist）"""
        return self._detect_set_changes(
            platform, uid, "playlists",
            id_keys=("item_id", "id"), out_id_key="item_id",
            added_type="new_playlist", removed_type="removed_playlist",
            field_map={
                "title": (("title", "name"), ""),
                "creator": (("creator",), ""),
                "cover_url": (("cover_url", "coverImgUrl"), ""),
                "is_owner": (("is_owner",), True),
            },
            removed_defaults={"title": "已删除"},
        )

