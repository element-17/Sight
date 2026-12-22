"""
规范化社交图谱表与人脸特征向量持久化 Mixin

将原本仅保存在 graphs.data_json 中的节点/边同步拆表到：
  - social_nodes     全局去重账号节点（跨图谱复用）
  - social_edges     全局规范化关系边（含 follows / same / alike / manual / face_same / co_appear）
  - graph_members    图谱与账号节点归属关联
  - face_embeddings  节点关联的多媒体人脸特征向量（L2 归一化 float32 BLOB）

设计要点：
  1. 100% 向后兼容原有 graphs 表读写；初始化时自动将既有 graphs.data_json 幂等回填。
  2. 无向对称关系（same / alike / manual / face_same / co_appear）统一按 source <= target 规范化落盘，避免重复边。
  3. k-hop 邻居查询采用逐层集合 BFS（命中 src/tgt 复合索引），杜绝稠密图递归路径爆炸。
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
import sqlite3
from typing import Any, Iterable, Optional

from app.data.schema_comments import format_ddl

CST = timezone(timedelta(hours=8))

GRAPH_FACE_TABLE_DDLS: dict[str, str] = {
    "social_nodes": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS social_nodes ( -- 全局规范化社交账号节点表（跨图谱复用去重）
            node_id    TEXT    PRIMARY KEY,  -- 全局唯一节点 ID（格式：platform:uid）
            platform   TEXT    NOT NULL,     -- 平台标识（如 bilibili/douyin/weibo/github/netease/xhs）
            uid        TEXT    NOT NULL,     -- 平台用户唯一 ID
            nickname   TEXT    DEFAULT '',   -- 用户昵称
            avatar_url TEXT    DEFAULT '',   -- 用户头像图片 URL
            sec_uid    TEXT    DEFAULT '',   -- 平台二级加密标识（主要用于抖音 sec_uid）
            signature  TEXT    DEFAULT '',   -- 个人简介或个性签名
            fans       INTEGER DEFAULT 0,    -- 粉丝数（用于大 V 过滤与核心圈加权）
            verified   INTEGER DEFAULT 0,    -- 是否官方或认证账号（0=否，1=是）
            extra_json TEXT    DEFAULT '{}', -- 其余扩展属性 JSON（如地区/性别/认证头衔/主页链接）
            created_at TEXT    NOT NULL,     -- 节点首次入库时间（ISO-8601，北京时间 +08:00）
            updated_at TEXT    NOT NULL      -- 节点资料最近更新时间（ISO-8601，北京时间 +08:00）
        )
        """
    ),
    "social_edges": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS social_edges ( -- 全局规范化社交关系边表（无向对称边按 source <= target 落盘）
            source        TEXT    NOT NULL,              -- 起点节点 ID（关联 social_nodes.node_id）
            target        TEXT    NOT NULL,              -- 终点节点 ID（关联 social_nodes.node_id）
            relation      TEXT    NOT NULL,              -- 关系类型（有向：follows；无向：same/alike/manual/face_same/co_appear）
            confidence    REAL    NOT NULL DEFAULT 1.0,  -- 关系置信度或相似度得分（0.0~1.0）
            evidence_json TEXT    NOT NULL DEFAULT '{}', -- 建边依据 JSON（如人脸比对详情/实体归并来源/模型版本）
            created_at    TEXT    NOT NULL,              -- 关系边首次建立时间（ISO-8601，北京时间 +08:00）
            updated_at    TEXT    NOT NULL,              -- 关系边最近更新时间（ISO-8601，北京时间 +08:00）
            PRIMARY KEY (source, target, relation)       -- 联合主键：同一节点对的同种关系全局唯一
        )
        """
    ),
    "graph_members": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS graph_members ( -- 图谱与账号节点多对多归属关联表
            graph_id  INTEGER NOT NULL,     -- 所属图谱 ID（关联 graphs.id）
            node_id   TEXT    NOT NULL,     -- 成员账号节点 ID（关联 social_nodes.node_id）
            added_at  TEXT    NOT NULL,     -- 节点加入该图谱的时间（ISO-8601，北京时间 +08:00）
            PRIMARY KEY (graph_id, node_id) -- 联合主键：同一图谱内同一节点唯一
        )
        """
    ),
    "face_embeddings": format_ddl(
        """
        CREATE TABLE IF NOT EXISTS face_embeddings ( -- 账号多媒体人脸特征向量表（L2 归一化 float32 BLOB）
            id            INTEGER PRIMARY KEY AUTOINCREMENT,   -- 自增主键（人脸特征记录 ID）
            node_id       TEXT    NOT NULL,                    -- 归属账号节点 ID（关联 social_nodes.node_id）
            media_hash    TEXT    NOT NULL,                    -- 源媒体内容哈希（防重复推理与定位本地缓存）
            media_url     TEXT    DEFAULT '',                  -- 源媒体原始 URL（头像/动态配图/封面/视频帧）
            media_type    TEXT    NOT NULL DEFAULT 'avatar',   -- 媒体来源类型（avatar/post/cover/frame/other）
            face_index    INTEGER NOT NULL DEFAULT 0,          -- 同一图片中检测到的人脸序号（从 0 开始）
            face_count    INTEGER NOT NULL DEFAULT 1,          -- 该张图片中检测到的总人脸数（用于区分单人照与合照）
            is_primary    INTEGER NOT NULL DEFAULT 0,          -- 是否标定为账号本人主脸（0=否，1=是；区分 face_same 与 co_appear）
            bbox_json     TEXT    NOT NULL DEFAULT '[]',       -- 人脸检测框坐标 JSON（[x1, y1, x2, y2]）
            det_score     REAL    NOT NULL DEFAULT 1.0,        -- 人脸检测置信度（0.0~1.0）
            quality_score REAL    NOT NULL DEFAULT 1.0,        -- 人脸清晰度与质量综合评分（0.0~1.0）
            model_ver     TEXT    NOT NULL DEFAULT 'default',  -- 人脸特征提取模型版本（如 buffalo_l:w600k_r50，跨版本隔离）
            dim           INTEGER NOT NULL,                    -- 特征向量维度（如 512）
            embedding     BLOB    NOT NULL,                    -- L2 归一化 float32 特征向量二进制（字节数 = dim * 4）
            crop_id       TEXT    NOT NULL DEFAULT '',         -- 本地人脸裁剪缩略图 ID（24 位十六进制，对应 /api/face/crop/{crop_id}）
            meta_json     TEXT    NOT NULL DEFAULT '{}',       -- 扩展元信息 JSON（如出处动态/时间戳/裁剪参数）
            created_at    TEXT    NOT NULL,                    -- 特征提取入库时间（ISO-8601，北京时间 +08:00）
            UNIQUE(node_id, media_hash, face_index, model_ver) -- 联合唯一：同一节点同一媒体同人脸同模型仅存一条
        )
        """
    ),
}

UNDIRECTED_RELATIONS = frozenset({"same", "alike", "manual", "face_same", "co_appear"})
FACE_DERIVED_RELATIONS = ("face_same", "co_appear")
ALL_VALID_RELATIONS = frozenset(
    {"follows", "same", "alike", "manual", "face_same", "co_appear"}
)
VALID_MEDIA_TYPES = frozenset({"avatar", "post", "cover", "frame", "other"})

# SQLite 单次 IN 参数分片大小（远低于默认 SQLITE_MAX_VARIABLE_NUMBER=999/32766）
_SQL_CHUNK_SIZE = 400


def _now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def normalize_edge_endpoints(source: str, target: str, relation: str) -> tuple[str, str]:
    """无向对称边规范化端点顺序，防止 (A, B) 与 (B, A) 重复入库。"""
    s = str(source or "").strip()
    t = str(target or "").strip()
    if relation in UNDIRECTED_RELATIONS and s > t:
        return t, s
    return s, t


def _chunks(items: list[str], size: int = _SQL_CHUNK_SIZE) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _is_real_node(node: dict) -> bool:
    if not isinstance(node, dict):
        return False
    nid = str(node.get("id") or "").strip()
    platform = str(node.get("platform") or "").strip()
    if not nid or nid == "keyword" or platform == "keyword":
        return False
    return True


def _extract_node_fields(node: dict) -> Optional[dict[str, Any]]:
    if not _is_real_node(node):
        return None
    nid = str(node.get("id") or "").strip()
    platform = str(node.get("platform") or "").strip()
    uid = str(node.get("uid") or "").strip()
    if (not platform or not uid) and ":" in nid:
        p_part, u_part = nid.split(":", 1)
        platform = platform or p_part.strip()
        uid = uid or u_part.strip()
    if not platform or not uid:
        return None

    known_keys = {
        "id",
        "node_id",
        "platform",
        "uid",
        "nickname",
        "avatarUrl",
        "avatar_url",
        "sec_uid",
        "signature",
        "fans",
        "verified",
        "is_verified",
        "x",
        "y",
    }
    extra = {k: v for k, v in node.items() if k not in known_keys}
    try:
        fans = int(node.get("fans") or 0)
    except (ValueError, TypeError):
        fans = 0
    verified = 1 if (node.get("verified") or node.get("is_verified")) else 0
    avatar_url = str(node.get("avatarUrl") or node.get("avatar_url") or "")
    return {
        "node_id": nid,
        "platform": platform,
        "uid": uid,
        "nickname": str(node.get("nickname") or ""),
        "avatar_url": avatar_url,
        "sec_uid": str(node.get("sec_uid") or ""),
        "signature": str(node.get("signature") or ""),
        "fans": fans,
        "verified": verified,
        "extra_json": json.dumps(extra, ensure_ascii=False) if extra else "{}",
    }


def _decode_social_node_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["id"] = item["node_id"]
    item["avatarUrl"] = item.get("avatar_url", "")
    item["verified"] = bool(item.get("verified"))
    try:
        extra = json.loads(item.pop("extra_json") or "{}")
    except (ValueError, TypeError):
        extra = {}
    item["extra"] = extra if isinstance(extra, dict) else {}
    return item


def _decode_social_edge_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    try:
        evidence = json.loads(item.pop("evidence_json") or "{}")
    except (ValueError, TypeError):
        evidence = {}
    item["evidence"] = evidence if isinstance(evidence, dict) else {}
    return item


def _decode_face_row(row: sqlite3.Row, include_blob: bool = False) -> dict[str, Any]:
    item = dict(row)
    item["is_primary"] = bool(item.get("is_primary"))
    crop_id = str(item.get("crop_id") or "")
    item["crop_id"] = crop_id
    item["crop_url"] = f"/api/face/crop/{crop_id}" if crop_id else ""
    for src_col, dst_key, fallback in (
        ("bbox_json", "bbox", []),
        ("meta_json", "meta", {}),
    ):
        raw = item.pop(src_col, None)
        try:
            parsed = json.loads(raw) if raw else fallback
        except (ValueError, TypeError):
            parsed = fallback
        item[dst_key] = parsed
    if not include_blob:
        item.pop("embedding", None)
    return item


class GraphFaceStoreMixin:
    """挂接到 DataStore 的规范化图谱与人脸向量存储能力。"""

    # ==================== 建表与老库自动回填迁移 ====================

    def _init_graph_face_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(GRAPH_FACE_TABLE_DDLS["social_nodes"])
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_social_nodes_plat_uid
            ON social_nodes(platform, uid)
            """
        )
        conn.execute(GRAPH_FACE_TABLE_DDLS["social_edges"])
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_social_edges_src
            ON social_edges(source, relation)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_social_edges_tgt
            ON social_edges(target, relation)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_social_edges_rel
            ON social_edges(relation, confidence DESC)
            """
        )
        conn.execute(GRAPH_FACE_TABLE_DDLS["graph_members"])
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_graph_members_node
            ON graph_members(node_id)
            """
        )
        conn.execute(GRAPH_FACE_TABLE_DDLS["face_embeddings"])
        # 幂等列迁移：老表若缺少 crop_id 列自动补齐
        face_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(face_embeddings)").fetchall()
        }
        if "crop_id" not in face_cols:
            conn.execute(
                "ALTER TABLE face_embeddings ADD COLUMN crop_id TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_face_node_model
            ON face_embeddings(node_id, model_ver)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_face_media_hash
            ON face_embeddings(media_hash, model_ver)
            """
        )
        self._backfill_legacy_graphs(conn)

    def _backfill_legacy_graphs(self, conn: sqlite3.Connection) -> None:
        """幂等迁移：将老库中已有 graphs.data_json 回填至 social_nodes/social_edges/graph_members。"""
        rows = conn.execute(
            """
            SELECT g.id, g.data_json, g.updated_at
            FROM graphs g
            WHERE NOT EXISTS (
                SELECT 1 FROM graph_members gm WHERE gm.graph_id = g.id
            )
            """
        ).fetchall()
        if not rows:
            return
        for row in rows:
            try:
                data = json.loads(row["data_json"])
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            self._sync_graph_entities(
                conn,
                int(row["id"]),
                data,
                now=str(row["updated_at"] or _now_iso()),
            )

    def _upsert_node_conn(
        self, conn: sqlite3.Connection, fields: dict[str, Any], now: str
    ) -> None:
        conn.execute(
            """
            INSERT INTO social_nodes
                (node_id, platform, uid, nickname, avatar_url, sec_uid, signature,
                 fans, verified, extra_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                nickname   = CASE WHEN excluded.nickname   != '' THEN excluded.nickname   ELSE social_nodes.nickname   END,
                avatar_url = CASE WHEN excluded.avatar_url != '' THEN excluded.avatar_url ELSE social_nodes.avatar_url END,
                sec_uid    = CASE WHEN excluded.sec_uid    != '' THEN excluded.sec_uid    ELSE social_nodes.sec_uid    END,
                signature  = CASE WHEN excluded.signature  != '' THEN excluded.signature  ELSE social_nodes.signature  END,
                fans       = CASE WHEN excluded.fans       > 0   THEN excluded.fans       ELSE social_nodes.fans       END,
                verified   = CASE WHEN excluded.verified   = 1   THEN 1                   ELSE social_nodes.verified   END,
                extra_json = CASE WHEN excluded.extra_json != '{}' THEN excluded.extra_json ELSE social_nodes.extra_json END,
                updated_at = excluded.updated_at
            """,
            (
                fields["node_id"],
                fields["platform"],
                fields["uid"],
                fields["nickname"],
                fields["avatar_url"],
                fields["sec_uid"],
                fields["signature"],
                fields["fans"],
                fields["verified"],
                fields["extra_json"],
                now,
                now,
            ),
        )

    def _upsert_edge_conn(
        self,
        conn: sqlite3.Connection,
        source: str,
        target: str,
        relation: str,
        *,
        confidence: float = 1.0,
        evidence: Optional[dict[str, Any]] = None,
        now: Optional[str] = None,
    ) -> None:
        rel = str(relation or "").strip()
        if not rel or rel == "hit":
            return
        s, t = normalize_edge_endpoints(source, target, rel)
        if not s or not t or s == t or s == "keyword" or t == "keyword":
            return
        ts = now or _now_iso()
        ev_json = json.dumps(evidence or {}, ensure_ascii=False)
        conn.execute(
            """
            INSERT INTO social_edges
                (source, target, relation, confidence, evidence_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, target, relation) DO UPDATE SET
                confidence = MAX(social_edges.confidence, excluded.confidence),
                evidence_json = CASE
                    WHEN excluded.evidence_json != '{}' THEN excluded.evidence_json
                    ELSE social_edges.evidence_json
                END,
                updated_at = excluded.updated_at
            """,
            (s, t, rel, float(confidence), ev_json, ts, ts),
        )

    def _sync_graph_entities(
        self,
        conn: sqlite3.Connection,
        graph_id: int,
        data: dict[str, Any],
        *,
        now: Optional[str] = None,
    ) -> None:
        """将图谱 data 同步至 social_nodes / social_edges / graph_members。"""
        ts = now or _now_iso()
        node_ids: set[str] = set()
        for raw_node in data.get("nodes") or []:
            fields = _extract_node_fields(raw_node)
            if not fields:
                continue
            node_ids.add(fields["node_id"])
            self._upsert_node_conn(conn, fields, ts)

        # 同步图谱成员关系（保持与当前图的真实账号集合精确一致）
        existing_rows = conn.execute(
            "SELECT node_id FROM graph_members WHERE graph_id=?",
            (graph_id,),
        ).fetchall()
        existing_ids = {r["node_id"] for r in existing_rows}

        to_add = node_ids - existing_ids
        to_del = existing_ids - node_ids
        if to_del:
            for chunk in _chunks(list(to_del)):
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM graph_members WHERE graph_id=? AND node_id IN ({marks})",
                    [graph_id] + chunk,
                )
        if to_add:
            conn.executemany(
                "INSERT OR IGNORE INTO graph_members (graph_id, node_id, added_at) VALUES (?, ?, ?)",
                [(graph_id, nid, ts) for nid in to_add],
            )

        # 同步关系边（跳过 keyword 的 hit 展示边）
        for raw_edge in data.get("edges") or []:
            if not isinstance(raw_edge, dict):
                continue
            src = str(raw_edge.get("source") or "").strip()
            dst = str(raw_edge.get("target") or "").strip()
            rel = str(raw_edge.get("relation") or "").strip()
            if not src or not dst or not rel or rel == "hit":
                continue
            if src == "keyword" or dst == "keyword":
                continue
            try:
                conf = float(raw_edge.get("confidence", 1.0))
            except (ValueError, TypeError):
                conf = 1.0
            ev = raw_edge.get("evidence")
            ev_dict = ev if isinstance(ev, dict) else {}
            self._upsert_edge_conn(
                conn,
                src,
                dst,
                rel,
                confidence=conf,
                evidence=ev_dict,
                now=ts,
            )

    def _merge_derived_graph_edges(
        self,
        conn: sqlite3.Connection,
        graph_id: int,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """读取图谱时，自动把 social_edges 中新推导出的 face_same / co_appear 边并入返回结果。"""
        nodes = data.get("nodes") or []
        node_ids = {
            str(n.get("id") or "").strip()
            for n in nodes
            if _is_real_node(n)
        }
        if len(node_ids) < 2:
            return data

        id_list = sorted(node_ids)
        derived_rows: list[sqlite3.Row] = []
        rel_marks = ",".join("?" for _ in FACE_DERIVED_RELATIONS)
        for chunk in _chunks(id_list):
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT source, target, relation, confidence, evidence_json
                FROM social_edges
                WHERE relation IN ({rel_marks}) AND source IN ({marks})
                """,
                list(FACE_DERIVED_RELATIONS) + chunk,
            ).fetchall()
            for r in rows:
                if r["target"] in node_ids:
                    derived_rows.append(r)

        if not derived_rows:
            return data

        edges = list(data.get("edges") or [])
        edge_index: dict[tuple[str, str, str], int] = {}
        for idx, e in enumerate(edges):
            if not isinstance(e, dict):
                continue
            rel = str(e.get("relation") or "")
            s, t = normalize_edge_endpoints(
                str(e.get("source") or ""),
                str(e.get("target") or ""),
                rel,
            )
            edge_index[(s, t, rel)] = idx

        for r in derived_rows:
            rel = r["relation"]
            s, t = normalize_edge_endpoints(r["source"], r["target"], rel)
            try:
                ev = json.loads(r["evidence_json"] or "{}")
            except (ValueError, TypeError):
                ev = {}
            edge_obj: dict[str, Any] = {
                "source": s,
                "target": t,
                "relation": rel,
                "confidence": round(float(r["confidence"]), 4),
            }
            if ev:
                edge_obj["evidence"] = ev
            key = (s, t, rel)
            if key in edge_index:
                edges[edge_index[key]] = edge_obj
            else:
                edge_index[key] = len(edges)
                edges.append(edge_obj)

        data["edges"] = edges
        return data

    # ==================== 规范化节点与边 CRUD ====================

    def upsert_social_node(self, node: dict[str, Any]) -> Optional[dict[str, Any]]:
        fields = _extract_node_fields(node)
        if not fields:
            return None
        now = _now_iso()
        with self._connect() as conn:
            self._upsert_node_conn(conn, fields, now)
            conn.commit()
            row = conn.execute(
                "SELECT * FROM social_nodes WHERE node_id=?",
                (fields["node_id"],),
            ).fetchone()
        return _decode_social_node_row(row) if row else None

    def get_social_node(self, node_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM social_nodes WHERE node_id=?",
                (str(node_id or "").strip(),),
            ).fetchone()
        return _decode_social_node_row(row) if row else None

    def list_social_nodes(
        self,
        *,
        graph_id: Optional[int] = None,
        platform: Optional[str] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if graph_id is not None:
                sql = (
                    "SELECT n.* FROM social_nodes n "
                    "INNER JOIN graph_members gm ON gm.node_id = n.node_id "
                    "WHERE gm.graph_id = ?"
                )
                params: list[Any] = [int(graph_id)]
                if platform:
                    sql += " AND n.platform = ?"
                    params.append(platform)
                sql += " ORDER BY n.updated_at DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
            else:
                sql = "SELECT * FROM social_nodes"
                params = []
                if platform:
                    sql += " WHERE platform = ?"
                    params.append(platform)
                sql += " ORDER BY updated_at DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
        return [_decode_social_node_row(r) for r in rows]

    def get_graph_node_ids(self, graph_id: int) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT node_id FROM graph_members WHERE graph_id=? ORDER BY node_id",
                (int(graph_id),),
            ).fetchall()
        return [r["node_id"] for r in rows]

    def upsert_social_edge(
        self,
        source: str,
        target: str,
        relation: str,
        *,
        confidence: float = 1.0,
        evidence: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        rel = str(relation or "").strip()
        s, t = normalize_edge_endpoints(source, target, rel)
        if not s or not t or not rel or s == t:
            return None
        now = _now_iso()
        with self._connect() as conn:
            self._upsert_edge_conn(
                conn,
                s,
                t,
                rel,
                confidence=confidence,
                evidence=evidence,
                now=now,
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM social_edges WHERE source=? AND target=? AND relation=?",
                (s, t, rel),
            ).fetchone()
        return _decode_social_edge_row(row) if row else None

    def delete_social_edge(self, source: str, target: str, relation: str) -> bool:
        rel = str(relation or "").strip()
        s, t = normalize_edge_endpoints(source, target, rel)
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM social_edges WHERE source=? AND target=? AND relation=?",
                (s, t, rel),
            )
            conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)

    def get_social_edges(
        self,
        *,
        node_ids: Optional[list[str]] = None,
        relations: Optional[list[str]] = None,
        graph_id: Optional[int] = None,
        min_confidence: float = 0.0,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            scope_ids: Optional[set[str]] = None
            if graph_id is not None:
                gm_rows = conn.execute(
                    "SELECT node_id FROM graph_members WHERE graph_id=?",
                    (int(graph_id),),
                ).fetchall()
                scope_ids = {r["node_id"] for r in gm_rows}
                if node_ids is not None:
                    scope_ids &= {str(x) for x in node_ids}
            elif node_ids is not None:
                scope_ids = {str(x) for x in node_ids if str(x).strip()}

            conditions = ["confidence >= ?"]
            base_params: list[Any] = [float(min_confidence)]
            if relations:
                marks = ",".join("?" for _ in relations)
                conditions.append(f"relation IN ({marks})")
                base_params.extend(relations)

            if scope_ids is None:
                where = " AND ".join(conditions)
                rows = conn.execute(
                    f"SELECT * FROM social_edges WHERE {where} ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                    base_params + [int(limit)],
                ).fetchall()
                return [_decode_social_edge_row(r) for r in rows]

            if not scope_ids:
                return []

            collected: dict[tuple[str, str, str], dict[str, Any]] = {}
            where_prefix = " AND ".join(conditions)
            for chunk in _chunks(sorted(scope_ids)):
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM social_edges WHERE {where_prefix} AND source IN ({marks})",
                    base_params + chunk,
                ).fetchall()
                for r in rows:
                    if graph_id is not None and r["target"] not in scope_ids:
                        continue
                    key = (r["source"], r["target"], r["relation"])
                    if key not in collected:
                        collected[key] = _decode_social_edge_row(r)
                if graph_id is None:
                    rows_in = conn.execute(
                        f"SELECT * FROM social_edges WHERE {where_prefix} AND target IN ({marks})",
                        base_params + chunk,
                    ).fetchall()
                    for r in rows_in:
                        key = (r["source"], r["target"], r["relation"])
                        if key not in collected:
                            collected[key] = _decode_social_edge_row(r)

            out = list(collected.values())
            out.sort(key=lambda x: (-float(x.get("confidence", 0)), str(x.get("updated_at", ""))))
            return out[: int(limit)]

    # ==================== 索引驱动的 k-hop 附近节点查询 ====================

    def get_k_hop_neighbors(
        self,
        node_id: str,
        *,
        max_hops: int = 2,
        relations: Optional[list[str]] = None,
        graph_id: Optional[int] = None,
        direction: str = "both",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """
        基于 social_edges(source, relation) 与 social_edges(target, relation) 索引，
        以逐层集合 BFS 查出目标节点 1..max_hops 跳内的附近节点。

        返回列表按 hop 升序排列，每项包含:
            {"node_id": str, "hop": int, "node": dict | None}
        """
        root = str(node_id or "").strip()
        if not root:
            return []
        hops = max(1, min(int(max_hops), 6))
        max_results = max(1, int(limit))
        dir_mode = direction if direction in ("both", "out", "in") else "both"

        with self._connect() as conn:
            allowed_nodes: Optional[set[str]] = None
            if graph_id is not None:
                gm_rows = conn.execute(
                    "SELECT node_id FROM graph_members WHERE graph_id=?",
                    (int(graph_id),),
                ).fetchall()
                allowed_nodes = {r["node_id"] for r in gm_rows}

            rel_clause = ""
            rel_params: list[Any] = []
            if relations:
                marks = ",".join("?" for _ in relations)
                rel_clause = f" AND relation IN ({marks})"
                rel_params = list(relations)

            visited_hops: dict[str, int] = {root: 0}
            frontier: list[str] = [root]
            found_order: list[tuple[str, int]] = []

            for hop in range(1, hops + 1):
                if not frontier or len(found_order) >= max_results:
                    break
                next_frontier: list[str] = []
                for chunk in _chunks(frontier):
                    marks = ",".join("?" for _ in chunk)
                    neighbors: set[str] = set()
                    if dir_mode in ("both", "out"):
                        out_rows = conn.execute(
                            f"SELECT DISTINCT target FROM social_edges WHERE source IN ({marks}){rel_clause}",
                            chunk + rel_params,
                        ).fetchall()
                        neighbors.update(r["target"] for r in out_rows)
                    if dir_mode in ("both", "in"):
                        in_rows = conn.execute(
                            f"SELECT DISTINCT source FROM social_edges WHERE target IN ({marks}){rel_clause}",
                            chunk + rel_params,
                        ).fetchall()
                        neighbors.update(r["source"] for r in in_rows)

                    for nb in sorted(neighbors):
                        if nb in visited_hops:
                            continue
                        if allowed_nodes is not None and nb not in allowed_nodes:
                            continue
                        visited_hops[nb] = hop
                        next_frontier.append(nb)
                        found_order.append((nb, hop))
                        if len(found_order) >= max_results:
                            break
                    if len(found_order) >= max_results:
                        break
                frontier = next_frontier

            if not found_order:
                return []

            nb_ids = [nid for nid, _ in found_order]
            node_map: dict[str, dict[str, Any]] = {}
            for chunk in _chunks(nb_ids):
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM social_nodes WHERE node_id IN ({marks})",
                    chunk,
                ).fetchall()
                for r in rows:
                    node_map[r["node_id"]] = _decode_social_node_row(r)

        return [
            {"node_id": nid, "hop": hop, "node": node_map.get(nid)}
            for nid, hop in found_order
        ]

    # ==================== 人脸特征向量持久化 ====================

    def upsert_face_embedding(
        self,
        *,
        node_id: str,
        media_hash: str,
        embedding_blob: bytes,
        dim: int,
        media_url: str = "",
        media_type: str = "avatar",
        face_index: int = 0,
        face_count: int = 1,
        is_primary: bool = False,
        bbox: Optional[list[float]] = None,
        det_score: float = 1.0,
        quality_score: float = 1.0,
        model_ver: str = "default",
        crop_id: str = "",
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """写入或幂等更新一条人脸特征向量，返回不含原始 BLOB 的记录字典。"""
        nid = str(node_id or "").strip()
        mhash = str(media_hash or "").strip()
        mver = str(model_ver or "default").strip() or "default"
        mtype = media_type if media_type in VALID_MEDIA_TYPES else "other"
        cid = str(crop_id or "").strip()
        now = _now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO face_embeddings
                    (node_id, media_hash, media_url, media_type, face_index, face_count,
                     is_primary, bbox_json, det_score, quality_score, model_ver, dim,
                     embedding, crop_id, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, media_hash, face_index, model_ver) DO UPDATE SET
                    media_url     = CASE WHEN excluded.media_url != '' THEN excluded.media_url ELSE face_embeddings.media_url END,
                    media_type    = excluded.media_type,
                    face_count    = excluded.face_count,
                    is_primary    = CASE WHEN excluded.is_primary = 1 THEN 1 ELSE face_embeddings.is_primary END,
                    bbox_json     = excluded.bbox_json,
                    det_score     = excluded.det_score,
                    quality_score = excluded.quality_score,
                    dim           = excluded.dim,
                    embedding     = excluded.embedding,
                    crop_id       = CASE WHEN excluded.crop_id != '' THEN excluded.crop_id ELSE face_embeddings.crop_id END,
                    meta_json     = excluded.meta_json
                """,
                (
                    nid,
                    mhash,
                    str(media_url or ""),
                    mtype,
                    int(face_index),
                    max(1, int(face_count)),
                    1 if is_primary else 0,
                    json.dumps(bbox or [], ensure_ascii=False),
                    float(det_score),
                    float(quality_score),
                    mver,
                    int(dim),
                    sqlite3.Binary(embedding_blob),
                    cid,
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT * FROM face_embeddings
                WHERE node_id=? AND media_hash=? AND face_index=? AND model_ver=?
                """,
                (nid, mhash, int(face_index), mver),
            ).fetchone()
        return _decode_face_row(row, include_blob=False)

    def get_face_embedding(
        self, face_id: int, *, include_blob: bool = False
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM face_embeddings WHERE id=?",
                (int(face_id),),
            ).fetchone()
        return _decode_face_row(row, include_blob=include_blob) if row else None

    def list_face_embeddings(
        self,
        *,
        node_id: Optional[str] = None,
        node_ids: Optional[list[str]] = None,
        graph_id: Optional[int] = None,
        model_ver: Optional[str] = None,
        include_blob: bool = False,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        cols = (
            "*"
            if include_blob
            else "id, node_id, media_hash, media_url, media_type, face_index, face_count, "
            "is_primary, bbox_json, det_score, quality_score, model_ver, dim, crop_id, meta_json, created_at"
        )
        with self._connect() as conn:
            target_ids: Optional[list[str]] = None
            if node_id:
                target_ids = [str(node_id).strip()]
            elif node_ids is not None:
                target_ids = sorted({str(x).strip() for x in node_ids if str(x).strip()})
            elif graph_id is not None:
                gm_rows = conn.execute(
                    "SELECT node_id FROM graph_members WHERE graph_id=?",
                    (int(graph_id),),
                ).fetchall()
                target_ids = [r["node_id"] for r in gm_rows]

            if target_ids is not None:
                if not target_ids:
                    return []
                results: list[dict[str, Any]] = []
                for chunk in _chunks(target_ids):
                    marks = ",".join("?" for _ in chunk)
                    sql = f"SELECT {cols} FROM face_embeddings WHERE node_id IN ({marks})"
                    params: list[Any] = list(chunk)
                    if model_ver:
                        sql += " AND model_ver=?"
                        params.append(model_ver)
                    sql += " ORDER BY id ASC"
                    for r in conn.execute(sql, params).fetchall():
                        results.append(_decode_face_row(r, include_blob=include_blob))
                        if len(results) >= int(limit):
                            return results
                return results

            sql = f"SELECT {cols} FROM face_embeddings"
            params = []
            if model_ver:
                sql += " WHERE model_ver=?"
                params.append(model_ver)
            sql += " ORDER BY id ASC LIMIT ?"
            params.append(int(limit))
            rows = conn.execute(sql, params).fetchall()
        return [_decode_face_row(r, include_blob=include_blob) for r in rows]

    def update_face_primary_flags(
        self,
        node_id: str,
        primary_face_ids: list[int],
        *,
        model_ver: Optional[str] = None,
    ) -> int:
        """更新指定节点的主脸标记，返回被设为 primary 的行数。"""
        nid = str(node_id or "").strip()
        if not nid:
            return 0
        with self._connect() as conn:
            if model_ver:
                conn.execute(
                    "UPDATE face_embeddings SET is_primary=0 WHERE node_id=? AND model_ver=?",
                    (nid, model_ver),
                )
            else:
                conn.execute(
                    "UPDATE face_embeddings SET is_primary=0 WHERE node_id=?",
                    (nid,),
                )
            updated = 0
            clean_ids = [int(x) for x in primary_face_ids]
            if clean_ids:
                marks = ",".join("?" for _ in clean_ids)
                cur = conn.execute(
                    f"UPDATE face_embeddings SET is_primary=1 WHERE node_id=? AND id IN ({marks})",
                    [nid] + clean_ids,
                )
                updated = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.commit()
        return updated

    def get_existing_face_media_hashes(
        self, node_id: str, *, model_ver: Optional[str] = None
    ) -> set[str]:
        """查询某节点已提取过人脸的 media_hash 集合，用于增量跳过重复推理。"""
        nid = str(node_id or "").strip()
        if not nid:
            return set()
        with self._connect() as conn:
            if model_ver:
                rows = conn.execute(
                    "SELECT DISTINCT media_hash FROM face_embeddings WHERE node_id=? AND model_ver=?",
                    (nid, model_ver),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT media_hash FROM face_embeddings WHERE node_id=?",
                    (nid,),
                ).fetchall()
        return {r["media_hash"] for r in rows}

    def delete_face_embedding(self, face_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM face_embeddings WHERE id=?",
                (int(face_id),),
            )
            conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)

    def get_face_store_stats(self) -> dict[str, Any]:
        """统计规范化图谱表与人脸特征表的总体规模。"""
        with self._connect() as conn:
            nodes_cnt = conn.execute("SELECT COUNT(*) FROM social_nodes").fetchone()[0]
            faces_cnt = conn.execute("SELECT COUNT(*) FROM face_embeddings").fetchone()[0]
            face_nodes_cnt = conn.execute(
                "SELECT COUNT(DISTINCT node_id) FROM face_embeddings"
            ).fetchone()[0]
            rel_rows = conn.execute(
                "SELECT relation, COUNT(*) AS cnt FROM social_edges GROUP BY relation"
            ).fetchall()
            model_rows = conn.execute(
                "SELECT model_ver, dim, COUNT(*) AS cnt FROM face_embeddings GROUP BY model_ver, dim"
            ).fetchall()
        edges_by_relation = {r["relation"]: int(r["cnt"]) for r in rel_rows}
        return {
            "social_nodes": int(nodes_cnt),
            "social_edges": sum(edges_by_relation.values()),
            "edges_by_relation": edges_by_relation,
            "face_embeddings": int(faces_cnt),
            "nodes_with_faces": int(face_nodes_cnt),
            "models": [
                {"model_ver": r["model_ver"], "dim": int(r["dim"]), "count": int(r["cnt"])}
                for r in model_rows
            ],
        }
