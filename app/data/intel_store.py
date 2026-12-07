"""
长期多目标情报库（Intelligence Vault）持久化入口 Mixin

按职责拆分为三个模块，保持单文件轻量易维护：
  - intel_schema.py       表结构 DDL、FTS5 触发器与 sqlite-vec 加载器
  - intel_entity_store.py Entity 档案与跨平台账号归并（自动同步 social_edges same 边）
  - intel_store.py        双时态事实账本、演化版本、混合检索分块/向量、自动撞库告警与总览统计
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Optional

from app.data.intel_entity_store import IntelEntityStoreMixin
from app.data.intel_schema import (
    HAS_SQLITE_VEC,
    init_intel_schema,
    loads_json,
    now_iso,
    try_load_sqlite_vec,
)

__all__ = ["HAS_SQLITE_VEC", "IntelStoreMixin", "try_load_sqlite_vec"]


def _decode_claim_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["evidence_ids"] = loads_json(item.pop("evidence_ids_json", "[]"), [])
    return item


def _decode_revision_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["tags"] = loads_json(item.pop("tags_json", "[]"), [])
    item["stats"] = loads_json(item.pop("stats_json", "{}"), {})
    item["delta"] = loads_json(item.pop("delta_json", "{}"), {})
    return item


def _decode_collision_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["evidence"] = loads_json(item.pop("evidence_json", "{}"), {})
    return item


def _decode_chunk_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["tokens"] = loads_json(item.pop("tokens_json", "[]"), [])
    item["meta"] = loads_json(item.pop("meta_json", "{}"), {})
    return item


class IntelStoreMixin(IntelEntityStoreMixin):
    """混入 DataStore 的情报库持久化层。"""

    def _init_intel_schema(self, conn: sqlite3.Connection) -> None:
        init_intel_schema(conn)

    # ==================== Bi-temporal Claims 双时态事实账本 ====================

    def upsert_entity_claim(
        self,
        entity_id: str,
        *,
        dimension: str,
        fact_key: str,
        statement: str,
        confidence: str = "medium",
        evidence_ids: Optional[list[str]] = None,
        source_session_id: str = "",
        valid_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """Graphiti 风格双时态写入：同键变更时不硬删旧事实，标记 superseded + invalid_at。"""
        now = now_iso()
        v_at = str(valid_at or now).strip() or now
        dim = str(dimension or "general").strip()
        fkey = str(fact_key or "").strip()
        stmt = str(statement or "").strip()
        conf = str(confidence or "medium").strip().lower()
        if conf not in ("high", "medium", "low"):
            conf = "medium"
        ev_ids = list(dict.fromkeys(str(x).strip() for x in (evidence_ids or []) if str(x).strip()))

        with self._connect() as conn:
            existing_rows = (
                conn.execute(
                    """
                    SELECT * FROM entity_claims
                    WHERE entity_id=? AND dimension=? AND fact_key=? AND status='active'
                    ORDER BY created_at DESC
                    """,
                    (entity_id, dim, fkey),
                ).fetchall()
                if fkey
                else []
            )
            norm_new = " ".join(stmt.split()).lower()
            for row in existing_rows:
                if " ".join(str(row["statement"] or "").split()).lower() == norm_new:
                    merged_evs = list(dict.fromkeys(loads_json(row["evidence_ids_json"], []) + ev_ids))
                    rank = {"low": 1, "medium": 2, "high": 3}
                    best_conf = conf if rank.get(conf, 2) >= rank.get(row["confidence"], 2) else row["confidence"]
                    conn.execute(
                        "UPDATE entity_claims SET confidence=?, evidence_ids_json=? WHERE id=?",
                        (best_conf, json.dumps(merged_evs, ensure_ascii=False), row["id"]),
                    )
                    conn.commit()
                    updated = conn.execute("SELECT * FROM entity_claims WHERE id=?", (row["id"],)).fetchone()
                    res = _decode_claim_row(updated)
                    res["_action"] = "unchanged"
                    return res

            claim_id = f"clm_{uuid.uuid4().hex[:12]}"
            superseded_ids: list[str] = []
            for row in existing_rows:
                conn.execute(
                    "UPDATE entity_claims SET status='superseded', invalid_at=?, superseded_by=? WHERE id=?",
                    (v_at, claim_id, row["id"]),
                )
                superseded_ids.append(row["id"])

            conn.execute(
                """
                INSERT INTO entity_claims
                (id, entity_id, dimension, fact_key, statement, confidence,
                 evidence_ids_json, source_session_id, status, valid_at, invalid_at, superseded_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, '', '', ?)
                """,
                (
                    claim_id,
                    entity_id,
                    dim,
                    fkey,
                    stmt,
                    conf,
                    json.dumps(ev_ids, ensure_ascii=False),
                    str(source_session_id or ""),
                    v_at,
                    now,
                ),
            )
            conn.commit()
            created = conn.execute("SELECT * FROM entity_claims WHERE id=?", (claim_id,)).fetchone()
            res = _decode_claim_row(created)
            res["_action"] = "superseded" if superseded_ids else "created"
            res["_superseded_ids"] = superseded_ids
            return res

    def list_entity_claims(self, entity_id: str, *, status: str = "all") -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status and status != "all":
                rows = conn.execute(
                    "SELECT * FROM entity_claims WHERE entity_id=? AND status=? ORDER BY valid_at DESC, created_at DESC",
                    (entity_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM entity_claims WHERE entity_id=?
                    ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, valid_at DESC, created_at DESC
                    """,
                    (entity_id,),
                ).fetchall()
        return [_decode_claim_row(r) for r in rows]

    def update_claim_status(
        self, claim_id: str, status: str, *, confidence: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        if status not in ("active", "superseded", "contradicted", "retracted"):
            raise ValueError(f"无效的事实状态: {status}")
        invalid_at = "" if status == "active" else now_iso()
        with self._connect() as conn:
            if confidence in ("high", "medium", "low"):
                conn.execute(
                    "UPDATE entity_claims SET status=?, invalid_at=?, confidence=? WHERE id=?",
                    (status, invalid_at, confidence, claim_id),
                )
            else:
                conn.execute(
                    "UPDATE entity_claims SET status=?, invalid_at=? WHERE id=?",
                    (status, invalid_at, claim_id),
                )
            conn.commit()
            row = conn.execute("SELECT * FROM entity_claims WHERE id=?", (claim_id,)).fetchone()
        return _decode_claim_row(row) if row else None

    # ==================== Living Dossier Revisions 演化版本 ====================

    def add_entity_revision(
        self,
        entity_id: str,
        *,
        session_id: str = "",
        headline: str = "",
        tags: Optional[list[str]] = None,
        stats: Optional[dict[str, Any]] = None,
        delta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        now = now_iso()
        with self._connect() as conn:
            prev = conn.execute("SELECT MAX(version) AS max_v FROM entity_revisions WHERE entity_id=?", (entity_id,)).fetchone()
            next_v = int((prev["max_v"] if prev and prev["max_v"] is not None else 0)) + 1
            cur = conn.execute(
                """
                INSERT INTO entity_revisions
                (entity_id, session_id, version, headline, tags_json, stats_json, delta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entity_id,
                    str(session_id or ""),
                    next_v,
                    str(headline or ""),
                    json.dumps(tags or [], ensure_ascii=False),
                    json.dumps(stats or {}, ensure_ascii=False),
                    json.dumps(delta or {}, ensure_ascii=False),
                    now,
                ),
            )
            rev_id = cur.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM entity_revisions WHERE id=?", (rev_id,)).fetchone()
        return _decode_revision_row(row)

    def list_entity_revisions(self, entity_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entity_revisions WHERE entity_id=? ORDER BY version DESC LIMIT ?",
                (entity_id, limit),
            ).fetchall()
        return [_decode_revision_row(r) for r in rows]

    # ==================== Intel Chunks & Embeddings 混合检索存储 ====================

    def upsert_intel_chunk(
        self,
        *,
        chunk_key: str,
        source_type: str,
        content: str,
        content_hash: str,
        entity_id: str = "",
        platform: str = "",
        uid: str = "",
        node_id: str = "",
        title: str = "",
        tokens: Optional[list[str]] = None,
        meta: Optional[dict[str, Any]] = None,
        event_time: str = "",
    ) -> tuple[int, bool]:
        """幂等写入文本分块（FTS5 触发器自动同步），内容哈希未变时跳过重写。"""
        clean_tokens = list(dict.fromkeys(str(t).strip() for t in (tokens or []) if str(t).strip()))
        tokens_text = " ".join(clean_tokens)
        now = now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, content_hash, entity_id FROM intel_chunks WHERE chunk_key=?", (chunk_key,)
            ).fetchone()
            if existing:
                if existing["content_hash"] == content_hash and existing["entity_id"] == entity_id:
                    return int(existing["id"]), False
                if existing["content_hash"] == content_hash:
                    conn.execute(
                        "UPDATE intel_chunks SET entity_id=?, updated_at=? WHERE id=?",
                        (entity_id, now, existing["id"]),
                    )
                    conn.commit()
                    return int(existing["id"]), False
                conn.execute(
                    """
                    UPDATE intel_chunks
                    SET entity_id=?, platform=?, uid=?, node_id=?, source_type=?,
                        title=?, content=?, tokens_text=?, tokens_json=?, meta_json=?,
                        content_hash=?, event_time=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        entity_id, platform, uid, node_id, source_type, title, content,
                        tokens_text, json.dumps(clean_tokens, ensure_ascii=False),
                        json.dumps(meta or {}, ensure_ascii=False), content_hash, event_time, now, existing["id"],
                    ),
                )
                conn.execute("DELETE FROM intel_embeddings WHERE chunk_id=?", (existing["id"],))
                conn.commit()
                return int(existing["id"]), True

            cur = conn.execute(
                """
                INSERT INTO intel_chunks
                (chunk_key, entity_id, platform, uid, node_id, source_type, title, content,
                 tokens_text, tokens_json, meta_json, content_hash, event_time, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk_key, entity_id, platform, uid, node_id, source_type, title, content,
                    tokens_text, json.dumps(clean_tokens, ensure_ascii=False),
                    json.dumps(meta or {}, ensure_ascii=False), content_hash, event_time, now,
                ),
            )
            conn.commit()
            return int(cur.lastrowid), True

    def save_chunk_embedding(
        self, chunk_id: int, embedding_blob: bytes, dim: int, *, provider: str = "", model: str = ""
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO intel_embeddings (chunk_id, provider, model, dim, embedding, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chunk_id) DO UPDATE SET
                    provider=excluded.provider, model=excluded.model,
                    dim=excluded.dim, embedding=excluded.embedding, updated_at=excluded.updated_at
                """,
                (int(chunk_id), provider, model, int(dim), sqlite3.Binary(embedding_blob), now_iso()),
            )
            conn.commit()

    def list_intel_chunks(
        self,
        *,
        entity_id: Optional[str] = None,
        platform: Optional[str] = None,
        uid: Optional[str] = None,
        source_types: Optional[list[str]] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if entity_id is not None:
            clauses.append("entity_id=?")
            params.append(entity_id)
        if platform:
            clauses.append("platform=?")
            params.append(platform)
        if uid:
            clauses.append("uid=?")
            params.append(uid)
        if source_types:
            ph = ",".join("?" for _ in source_types)
            clauses.append(f"source_type IN ({ph})")
            params.extend(source_types)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM intel_chunks {where} ORDER BY updated_at DESC, id DESC LIMIT ?", params
            ).fetchall()
        return [_decode_chunk_row(r) for r in rows]

    # ==================== Entity Collisions 自动撞库告警 ====================

    def upsert_entity_collision(
        self,
        entity_a: str,
        entity_b: str,
        *,
        target_type: str = "entity",
        collision_type: str,
        score: float,
        title: str,
        summary: str,
        evidence: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        a, b = str(entity_a or "").strip(), str(entity_b or "").strip()
        if target_type == "entity" and a > b:
            a, b = b, a
        now = now_iso()
        sc = round(max(0.0, min(1.0, float(score))), 4)
        ev_json = json.dumps(evidence or {}, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO entity_collisions
                (entity_a, entity_b, target_type, collision_type, score, title, summary,
                 evidence_json, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                ON CONFLICT(entity_a, entity_b, collision_type) DO UPDATE SET
                    target_type=excluded.target_type, score=excluded.score, title=excluded.title,
                    summary=excluded.summary, evidence_json=excluded.evidence_json, updated_at=excluded.updated_at
                """,
                (a, b, target_type, collision_type, sc, title, summary, ev_json, now, now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM entity_collisions WHERE entity_a=? AND entity_b=? AND collision_type=?",
                (a, b, collision_type),
            ).fetchone()
        return _decode_collision_row(row)

    def list_entity_collisions(
        self,
        *,
        entity_id: Optional[str] = None,
        status: str = "all",
        collision_type: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if entity_id:
            clauses.append("(entity_a=? OR entity_b=?)")
            params.extend([entity_id, entity_id])
        if status and status != "all":
            clauses.append("status=?")
            params.append(status)
        if collision_type and collision_type != "all":
            clauses.append("collision_type=?")
            params.append(collision_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM entity_collisions {where}
                ORDER BY CASE WHEN status='new' THEN 0 WHEN status='confirmed' THEN 1 ELSE 2 END,
                         score DESC, updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [_decode_collision_row(r) for r in rows]

    def get_entity_collision(self, collision_id: int) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM entity_collisions WHERE id=?", (int(collision_id),)).fetchone()
        return _decode_collision_row(row) if row else None

    def update_collision_status(self, collision_id: int, status: str) -> Optional[dict[str, Any]]:
        if status not in ("new", "confirmed", "dismissed"):
            raise ValueError(f"无效的碰撞告警状态: {status}")
        with self._connect() as conn:
            conn.execute(
                "UPDATE entity_collisions SET status=?, updated_at=? WHERE id=?",
                (status, now_iso(), int(collision_id)),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM entity_collisions WHERE id=?", (int(collision_id),)).fetchone()
        return _decode_collision_row(row) if row else None

    # ==================== 情报库总览统计 ====================

    def get_intel_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM entities WHERE status='active') AS entity_count,
                  (SELECT COUNT(*) FROM entities WHERE status='active' AND watchlist=1) AS watchlist_count,
                  (SELECT COUNT(*) FROM entity_accounts) AS bound_accounts,
                  (SELECT COUNT(*) FROM entity_claims WHERE status='active') AS active_claims,
                  (SELECT COUNT(*) FROM entity_claims WHERE status!='active') AS historical_claims,
                  (SELECT COUNT(*) FROM entity_revisions) AS revision_count,
                  (SELECT COUNT(*) FROM intel_chunks) AS chunk_count,
                  (SELECT COUNT(*) FROM intel_embeddings) AS embedding_count,
                  (SELECT COUNT(*) FROM entity_collisions WHERE status='new') AS new_collisions,
                  (SELECT COUNT(*) FROM entity_collisions WHERE status='confirmed') AS confirmed_collisions,
                  (SELECT COUNT(*) FROM social_nodes) AS social_node_count,
                  (SELECT COUNT(*) FROM social_edges) AS social_edge_count,
                  (SELECT COUNT(*) FROM face_embeddings) AS face_embedding_count
                """
            ).fetchone()
            vec_ok = try_load_sqlite_vec(conn)
        stats = dict(row) if row else {}
        stats["sqlite_vec_available"] = bool(vec_ok)
        stats["fts5_available"] = True
        return stats
