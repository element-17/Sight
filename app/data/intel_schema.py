"""
长期多目标情报库（Intelligence Vault）SQLite 表结构定义、FTS5 触发器与 sqlite-vec 加载工具。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any

from app.data.schema_comments import DDLSpec, format_ddl

CST = timezone(timedelta(hours=8))

INTEL_CHUNKS_FTS_TRIGRAM_DDL = format_ddl(
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS intel_chunks_fts USING fts5( -- 情报分块 FTS5 全文倒排虚拟表（trigram 分词，外置内容表 intel_chunks）
        title,       -- 分块标题（同步自 intel_chunks.title）
        content,     -- 分块正文（同步自 intel_chunks.content）
        tokens_text, -- 空格分隔特征词元（同步自 intel_chunks.tokens_text）
        content='intel_chunks', content_rowid='id', tokenize='trigram'
    )
    """
)

INTEL_CHUNKS_FTS_FALLBACK_DDL = format_ddl(
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS intel_chunks_fts USING fts5( -- 情报分块 FTS5 全文倒排虚拟表（unicode61 回退分词，外置内容表 intel_chunks）
        title,       -- 分块标题（同步自 intel_chunks.title）
        content,     -- 分块正文（同步自 intel_chunks.content）
        tokens_text, -- 空格分隔特征词元（同步自 intel_chunks.tokens_text）
        content='intel_chunks', content_rowid='id'
    )
    """
)

INTEL_TABLE_DDLS: dict[str, DDLSpec] = {
    "entities": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS entities ( -- 长期情报库目标实体活档案主表（跨平台聚合同一现实主体）
            id                 TEXT    PRIMARY KEY,               -- 实体唯一 ID（格式：ent_<12位十六进制>）
            name               TEXT    NOT NULL,                  -- 实体主显示名称
            aliases_json       TEXT    NOT NULL DEFAULT '[]',     -- 已知别名或曾用昵称列表 JSON
            tags_json          TEXT    NOT NULL DEFAULT '[]',     -- 画像标签列表 JSON
            headline           TEXT    NOT NULL DEFAULT '',       -- 一句话核心画像摘要
            notes              TEXT    NOT NULL DEFAULT '',       -- 人工研判备注说明
            watchlist          INTEGER NOT NULL DEFAULT 0,        -- 是否加入重点关注清单（0=否，1=是）
            status             TEXT    NOT NULL DEFAULT 'active', -- 实体状态（active=活跃，archived=已归档）
            primary_session_id TEXT    NOT NULL DEFAULT '',       -- 主关联 AI 侧写会话 ID（关联 agent_profiles.id）
            avatar_url         TEXT    NOT NULL DEFAULT '',       -- 实体代表头像 URL
            created_at         TEXT    NOT NULL,                  -- 实体档案创建时间（ISO-8601，北京时间 +08:00）
            updated_at         TEXT    NOT NULL                   -- 实体档案最近更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "entity_accounts": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS entity_accounts ( -- 实体与跨平台账号绑定关系表（绑定时自动同步 social_nodes 与 same 边）
            id          INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键
            entity_id   TEXT    NOT NULL,                  -- 所属实体 ID（关联 entities.id）
            platform    TEXT    NOT NULL,                  -- 平台标识（如 bilibili/douyin/github/netease）
            uid         TEXT    NOT NULL,                  -- 平台用户唯一 ID
            node_id     TEXT    NOT NULL,                  -- 规范化图谱节点 ID（格式：platform:uid，关联 social_nodes.node_id）
            nickname    TEXT    NOT NULL DEFAULT '',       -- 绑定时的账号昵称快照
            avatar_url  TEXT    NOT NULL DEFAULT '',       -- 绑定时的账号头像 URL 快照
            source      TEXT    NOT NULL DEFAULT 'manual', -- 绑定来源（manual/agent_profile/collision_merge 等）
            confidence  REAL    NOT NULL DEFAULT 1.0,      -- 账号归属置信度（0.0~1.0）
            created_at  TEXT    NOT NULL,                  -- 账号绑定时间（ISO-8601，北京时间 +08:00）
            UNIQUE(entity_id, platform, uid)               -- 联合唯一：同一实体下同一平台账号仅绑定一次
        )
        """
    ),
    "entity_claims": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS entity_claims ( -- 双时态实体事实账本表（Graphiti 风格，事实变更不硬删而是标记 superseded）
            id                TEXT    PRIMARY KEY,                -- 事实条目唯一 ID（格式：clm_<12位十六进制>）
            entity_id         TEXT    NOT NULL,                   -- 所属实体 ID（关联 entities.id）
            dimension         TEXT    NOT NULL DEFAULT 'general', -- 画像维度分类（overview/identity/activity/location/interest/social/general 等）
            fact_key          TEXT    NOT NULL DEFAULT '',        -- 维度内事实键（如 headline/chronotype/locations/dim:<key>，同键变更触发演进）
            statement         TEXT    NOT NULL,                   -- 事实陈述正文
            confidence        TEXT    NOT NULL DEFAULT 'medium',  -- 置信度等级（high/medium/low）
            evidence_ids_json TEXT    NOT NULL DEFAULT '[]',      -- 支撑该事实的 [E#] 证据编号列表 JSON
            source_session_id TEXT    NOT NULL DEFAULT '',        -- 产生该事实的 AI 侧写会话 ID（关联 agent_profiles.id，手动/快照演化可为空）
            status            TEXT    NOT NULL DEFAULT 'active',  -- 事实生命周期状态（active/superseded/contradicted/retracted）
            valid_at          TEXT    NOT NULL,                   -- 事实业务生效时间（ISO-8601，双时态 valid time）
            invalid_at        TEXT    NOT NULL DEFAULT '',        -- 事实失效时间（ISO-8601，active 时为空）
            superseded_by     TEXT    NOT NULL DEFAULT '',        -- 替代本条的新事实 ID（关联 entity_claims.id）
            created_at        TEXT    NOT NULL                    -- 事实入库时间（ISO-8601，双时态 transaction time）
        )
        """
    ),
    "entity_revisions": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS entity_revisions ( -- 实体活档案演化版本历史表（记录历次更新的指标与 Delta 变更）
            id          INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键
            entity_id   TEXT    NOT NULL,                  -- 所属实体 ID（关联 entities.id）
            session_id  TEXT    NOT NULL DEFAULT '',       -- 触发本次演化的 AI 侧写会话 ID（零 LLM 快照演化时为空）
            version     INTEGER NOT NULL DEFAULT 1,        -- 实体递增版本号（从 1 开始）
            headline    TEXT    NOT NULL DEFAULT '',       -- 该版本的核心画像摘要快照
            tags_json   TEXT    NOT NULL DEFAULT '[]',     -- 该版本的标签列表 JSON 快照
            stats_json  TEXT    NOT NULL DEFAULT '{}',     -- 该版本的行为与规模统计指标 JSON
            delta_json  TEXT    NOT NULL DEFAULT '{}',     -- 相对上一版本的增量变化明细 JSON（事实/标签/账号增减）
            created_at  TEXT    NOT NULL                   -- 版本生成时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "intel_chunks": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS intel_chunks ( -- 情报库全文与混合检索分块表（写入时通过触发器自动同步至 FTS5）
            id           INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键（同时作为 FTS5 的 content_rowid 与 intel_embeddings.chunk_id）
            chunk_key    TEXT    NOT NULL UNIQUE,           -- 幂等分块业务键（如 profile:pid:uid / content:pid:uid:0 / evidence:sid:E1）
            entity_id    TEXT    NOT NULL DEFAULT '',       -- 归属实体 ID（关联 entities.id，未归档账号为空字符串）
            platform     TEXT    NOT NULL DEFAULT '',       -- 来源平台标识
            uid          TEXT    NOT NULL DEFAULT '',       -- 来源平台用户 ID
            node_id      TEXT    NOT NULL DEFAULT '',       -- 规范化账号节点 ID（格式：platform:uid）
            source_type  TEXT    NOT NULL,                  -- 分块内容来源类型（profile/content/event/record/timeline/evidence/report/claim/social_node）
            title        TEXT    NOT NULL DEFAULT '',       -- 分块标题（参与 FTS5 倒排索引）
            content      TEXT    NOT NULL,                  -- 分块正文内容（参与 FTS5 倒排索引与语义向量化）
            tokens_text  TEXT    NOT NULL DEFAULT '',       -- 空格分隔的特征线索词元文本（参与 FTS5 倒排索引）
            tokens_json  TEXT    NOT NULL DEFAULT '[]',     -- 提取出的显著特征词元数组 JSON（用于 IDF 稀有词碰撞与词元检索）
            meta_json    TEXT    NOT NULL DEFAULT '{}',     -- 来源附加元信息 JSON（如偏移量/条目数/证据来源）
            content_hash TEXT    NOT NULL,                  -- 标题+正文内容哈希（用于幂等判断是否需要重写与重新向量化）
            event_time   TEXT    NOT NULL DEFAULT '',       -- 内容关联业务发生时间或快照时间
            updated_at   TEXT    NOT NULL                   -- 分块最近索引更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "intel_chunks_fts": (INTEL_CHUNKS_FTS_TRIGRAM_DDL, INTEL_CHUNKS_FTS_FALLBACK_DDL),
    "intel_embeddings": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS intel_embeddings ( -- 情报分块稠密语义向量表（配合 sqlite-vec / NumPy 混合检索）
            chunk_id    INTEGER PRIMARY KEY,         -- 关联情报分块 ID（对应 intel_chunks.id）
            provider    TEXT    NOT NULL DEFAULT '', -- Embedding 服务提供方（如 openai/gemini/ollama）
            model       TEXT    NOT NULL DEFAULT '', -- Embedding 模型名称（跨模型隔离检索）
            dim         INTEGER NOT NULL,            -- 向量维度（如 768/1536/3072）
            embedding   BLOB    NOT NULL,            -- L2 归一化 float32 语义向量二进制（字节数 = dim * 4）
            updated_at  TEXT    NOT NULL             -- 向量生成或更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "entity_collisions": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS entity_collisions ( -- 跨目标四维自动撞库告警表（OpenAleph/OpenCTI 风格线索碰撞）
            id             INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增主键（碰撞告警 ID）
            entity_a       TEXT    NOT NULL,                  -- 碰撞主体 A（实体 ID；实体对实体时按字典序保证 entity_a <= entity_b）
            entity_b       TEXT    NOT NULL,                  -- 碰撞主体 B（实体 ID，或 target_type='node' 时的 node:<platform:uid>）
            target_type    TEXT    NOT NULL DEFAULT 'entity', -- 碰撞对象 B 的类型（entity=已建档实体，node=未归档社交节点）
            collision_type TEXT    NOT NULL,                  -- 碰撞维度类型（shared_social/face_match/keyword_overlap/semantic_overlap/identity_suspect）
            score          REAL    NOT NULL DEFAULT 0.0,      -- 碰撞置信度综合评分（0.0~1.0）
            title          TEXT    NOT NULL,                  -- 碰撞告警标题
            summary        TEXT    NOT NULL,                  -- 碰撞命中原因与关联摘要
            evidence_json  TEXT    NOT NULL DEFAULT '{}',     -- 碰撞详细证据 JSON（共同非大 V 联系人/命中人脸/稀有词/相似度细节等）
            status         TEXT    NOT NULL DEFAULT 'new',    -- 人工核查状态（new=待核查，confirmed=已确认，dismissed=已忽略）
            created_at     TEXT    NOT NULL,                  -- 首次命中告警时间（ISO-8601，北京时间 +08:00）
            updated_at     TEXT    NOT NULL,                  -- 告警最近刷新时间（ISO-8601，北京时间 +08:00）
            UNIQUE(entity_a, entity_b, collision_type)        -- 联合唯一：同一目标对的同类碰撞仅保留一条并刷新证据
        )
        """
    ),
}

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
    conn.execute(INTEL_TABLE_DDLS["entities"])
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entities_updated ON entities(status, watchlist DESC, updated_at DESC)"
    )

    conn.execute(INTEL_TABLE_DDLS["entity_accounts"])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_accounts_entity ON entity_accounts(entity_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_accounts_node ON entity_accounts(node_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_accounts_platform_uid ON entity_accounts(platform, uid)")

    conn.execute(INTEL_TABLE_DDLS["entity_claims"])
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_claims_lookup ON entity_claims(entity_id, status, dimension, valid_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_claims_key ON entity_claims(entity_id, dimension, fact_key, status)"
    )

    conn.execute(INTEL_TABLE_DDLS["entity_revisions"])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_revisions_entity ON entity_revisions(entity_id, version DESC)")

    conn.execute(INTEL_TABLE_DDLS["intel_chunks"])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_chunks_entity ON intel_chunks(entity_id, source_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_chunks_node ON intel_chunks(node_id, source_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_chunks_platform_uid ON intel_chunks(platform, uid, source_type)")

    # SQLite FTS5 trigram 全文倒排（原生支持中文任意子串，极旧 SQLite 自动回退 unicode61）
    try:
        conn.execute(INTEL_CHUNKS_FTS_TRIGRAM_DDL)
    except sqlite3.OperationalError:
        conn.execute(INTEL_CHUNKS_FTS_FALLBACK_DDL)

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

    conn.execute(INTEL_TABLE_DDLS["intel_embeddings"])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_embeddings_dim ON intel_embeddings(dim, model)")

    conn.execute(INTEL_TABLE_DDLS["entity_collisions"])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_collisions_a ON entity_collisions(entity_a, status, score DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_collisions_b ON entity_collisions(entity_b, status, score DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_collisions_status ON entity_collisions(status, score DESC, updated_at DESC)")
