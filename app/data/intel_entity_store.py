"""
实体档案（entities）与多平台账号绑定（entity_accounts）持久化 Mixin。
绑定账号时自动同步 social_nodes 与跨平台 `same` 关系边，并归口历史 intel_chunks。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Optional

from app.data.graph_store import normalize_edge_endpoints
from app.data.intel_schema import loads_json, now_iso


def _decode_entity_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["aliases"] = loads_json(item.pop("aliases_json", "[]"), [])
    item["tags"] = loads_json(item.pop("tags_json", "[]"), [])
    item["watchlist"] = bool(item.get("watchlist"))
    return item


class IntelEntityStoreMixin:
    """实体档案 CRUD 与账号归并操作（供 IntelStoreMixin 组合）。"""

    def create_entity(
        self,
        name: str,
        *,
        entity_id: Optional[str] = None,
        aliases: Optional[list[str]] = None,
        tags: Optional[list[str]] = None,
        headline: str = "",
        notes: str = "",
        watchlist: bool = False,
        primary_session_id: str = "",
        avatar_url: str = "",
        accounts: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        eid = (entity_id or "").strip() or f"ent_{uuid.uuid4().hex[:12]}"
        now = now_iso()
        clean_name = str(name or "").strip() or "未命名实体"
        clean_aliases = list(dict.fromkeys(str(a).strip() for a in (aliases or []) if str(a).strip()))
        clean_tags = list(dict.fromkeys(str(t).strip() for t in (tags or []) if str(t).strip()))

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO entities
                (id, name, aliases_json, tags_json, headline, notes, watchlist,
                 status, primary_session_id, avatar_url, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                """,
                (
                    eid,
                    clean_name,
                    json.dumps(clean_aliases, ensure_ascii=False),
                    json.dumps(clean_tags, ensure_ascii=False),
                    str(headline or "").strip(),
                    str(notes or "").strip(),
                    1 if watchlist else 0,
                    str(primary_session_id or "").strip(),
                    str(avatar_url or "").strip(),
                    now,
                    now,
                ),
            )
            conn.commit()

        for acc in accounts or []:
            if isinstance(acc, dict) and acc.get("platform") and acc.get("uid"):
                self.bind_entity_account(
                    eid,
                    platform=str(acc["platform"]),
                    uid=str(acc["uid"]),
                    nickname=str(acc.get("nickname") or ""),
                    avatar_url=str(acc.get("avatar_url") or acc.get("avatarUrl") or ""),
                    source=str(acc.get("source") or "manual"),
                    confidence=float(acc.get("confidence", 1.0) or 1.0),
                )
        return self.get_entity(eid)  # type: ignore[return-value]

    def update_entity(self, entity_id: str, **fields: Any) -> Optional[dict[str, Any]]:
        col_map = {
            "name": ("name", False),
            "aliases": ("aliases_json", True),
            "tags": ("tags_json", True),
            "headline": ("headline", False),
            "notes": ("notes", False),
            "watchlist": ("watchlist", False),
            "status": ("status", False),
            "primary_session_id": ("primary_session_id", False),
            "avatar_url": ("avatar_url", False),
        }
        sets = ["updated_at=?"]
        params: list[Any] = [now_iso()]
        for key, value in fields.items():
            if key not in col_map:
                continue
            col, is_json = col_map[key]
            sets.append(f"{col}=?")
            if key == "watchlist":
                params.append(1 if value else 0)
            elif is_json:
                deduped = list(dict.fromkeys(str(v).strip() for v in (value or []) if str(v).strip()))
                params.append(json.dumps(deduped, ensure_ascii=False))
            else:
                params.append(str(value or "").strip())
        params.append(entity_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE entities SET {', '.join(sets)} WHERE id=?", params)
            conn.commit()
        return self.get_entity(entity_id)

    def delete_entity(self, entity_id: str) -> bool:
        with self._connect() as conn:
            conn.execute("DELETE FROM entity_accounts WHERE entity_id=?", (entity_id,))
            conn.execute("DELETE FROM entity_claims WHERE entity_id=?", (entity_id,))
            conn.execute("DELETE FROM entity_revisions WHERE entity_id=?", (entity_id,))
            conn.execute("DELETE FROM entity_collisions WHERE entity_a=? OR entity_b=?", (entity_id, entity_id))
            conn.execute("UPDATE intel_chunks SET entity_id='' WHERE entity_id=?", (entity_id,))
            conn.execute("DELETE FROM entities WHERE id=?", (entity_id,))
            conn.commit()
            return conn.total_changes > 0

    def get_entity(self, entity_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM entities WHERE id=?", (entity_id,)).fetchone()
            if not row:
                return None
            ent = _decode_entity_row(row)
            acc_rows = conn.execute(
                "SELECT * FROM entity_accounts WHERE entity_id=? ORDER BY id ASC", (entity_id,)
            ).fetchall()
            ent["accounts"] = [dict(r) for r in acc_rows]
            ent["uids"] = {a["platform"]: a["uid"] for a in ent["accounts"]}

            counts = conn.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM entity_claims WHERE entity_id=? AND status='active') AS active_claims,
                  (SELECT COUNT(*) FROM entity_claims WHERE entity_id=? AND status!='active') AS history_claims,
                  (SELECT COUNT(*) FROM entity_revisions WHERE entity_id=?) AS revision_count,
                  (SELECT COUNT(*) FROM entity_collisions WHERE (entity_a=? OR entity_b=?) AND status='new') AS new_collisions,
                  (SELECT COUNT(*) FROM entity_collisions WHERE (entity_a=? OR entity_b=?) AND status!='dismissed') AS total_collisions,
                  (SELECT COUNT(*) FROM intel_chunks WHERE entity_id=?) AS chunk_count
                """,
                (entity_id,) * 8,
            ).fetchone()
            ent["counts"] = dict(counts) if counts else {}
            return ent

    def list_entities(self, *, status: str = "active", watchlist_only: bool = False) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status=?")
            params.append(status)
        if watchlist_only:
            clauses.append("watchlist=1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM entities {where} ORDER BY watchlist DESC, updated_at DESC, created_at DESC",
                params,
            ).fetchall()
            entities = [_decode_entity_row(r) for r in rows]
            if not entities:
                return []

            ent_ids = [e["id"] for e in entities]
            ph = ",".join("?" for _ in ent_ids)

            acc_map: dict[str, list[dict[str, Any]]] = {eid: [] for eid in ent_ids}
            for r in conn.execute(
                f"SELECT * FROM entity_accounts WHERE entity_id IN ({ph}) ORDER BY id ASC", ent_ids
            ).fetchall():
                acc_map.setdefault(r["entity_id"], []).append(dict(r))

            claim_counts = {
                r["entity_id"]: {"active": r["active_cnt"], "history": r["hist_cnt"]}
                for r in conn.execute(
                    f"""
                    SELECT entity_id,
                           SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active_cnt,
                           SUM(CASE WHEN status!='active' THEN 1 ELSE 0 END) AS hist_cnt
                    FROM entity_claims WHERE entity_id IN ({ph}) GROUP BY entity_id
                    """,
                    ent_ids,
                ).fetchall()
            }
            rev_counts = {
                r["entity_id"]: r["cnt"]
                for r in conn.execute(
                    f"SELECT entity_id, COUNT(*) AS cnt FROM entity_revisions WHERE entity_id IN ({ph}) GROUP BY entity_id",
                    ent_ids,
                ).fetchall()
            }
            chunk_counts = {
                r["entity_id"]: r["cnt"]
                for r in conn.execute(
                    f"SELECT entity_id, COUNT(*) AS cnt FROM intel_chunks WHERE entity_id IN ({ph}) GROUP BY entity_id",
                    ent_ids,
                ).fetchall()
            }
            new_coll: dict[str, int] = {eid: 0 for eid in ent_ids}
            tot_coll: dict[str, int] = {eid: 0 for eid in ent_ids}
            for r in conn.execute(
                f"SELECT entity_a, entity_b, status FROM entity_collisions WHERE entity_a IN ({ph}) OR entity_b IN ({ph})",
                ent_ids + ent_ids,
            ).fetchall():
                if r["status"] == "dismissed":
                    continue
                for side in (r["entity_a"], r["entity_b"]):
                    if side in tot_coll:
                        tot_coll[side] += 1
                        if r["status"] == "new":
                            new_coll[side] += 1

            for e in entities:
                eid = e["id"]
                accs = acc_map.get(eid, [])
                e["accounts"] = accs
                e["uids"] = {a["platform"]: a["uid"] for a in accs}
                cc = claim_counts.get(eid) or {"active": 0, "history": 0}
                e["counts"] = {
                    "active_claims": cc["active"],
                    "history_claims": cc["history"],
                    "revision_count": rev_counts.get(eid, 0),
                    "new_collisions": new_coll.get(eid, 0),
                    "total_collisions": tot_coll.get(eid, 0),
                    "chunk_count": chunk_counts.get(eid, 0),
                }
            return entities

    def find_entity_by_account(self, platform: str, uid: str) -> Optional[dict[str, Any]]:
        pid, u = str(platform or "").strip(), str(uid or "").strip()
        if not pid or not u:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT entity_id FROM entity_accounts WHERE platform=? AND uid=? LIMIT 1", (pid, u)
            ).fetchone()
        return self.get_entity(row["entity_id"]) if row else None

    def find_entity_by_session(self, session_id: str) -> Optional[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM entities WHERE primary_session_id=? LIMIT 1", (sid,)).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT entity_id AS id FROM entity_revisions WHERE session_id=? ORDER BY id DESC LIMIT 1",
                    (sid,),
                ).fetchone()
        return self.get_entity(row["id"]) if row else None

    def bind_entity_account(
        self,
        entity_id: str,
        platform: str,
        uid: str,
        *,
        nickname: str = "",
        avatar_url: str = "",
        source: str = "manual",
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        """绑定账号到实体，并同步 social_nodes 与跨平台 same 关系边。"""
        pid, u = str(platform or "").strip(), str(uid or "").strip()
        if not pid or not u:
            raise ValueError("platform 与 uid 不能为空")
        node_id = f"{pid}:{u}"
        now = now_iso()

        with self._connect() as conn:
            sn = conn.execute("SELECT nickname, avatar_url FROM social_nodes WHERE node_id=?", (node_id,)).fetchone()
            final_nick = str(nickname or "").strip() or (sn["nickname"] if sn else "")
            final_avatar = str(avatar_url or "").strip() or (sn["avatar_url"] if sn else "")

            conn.execute(
                """
                INSERT INTO entity_accounts
                (entity_id, platform, uid, node_id, nickname, avatar_url, source, confidence, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id, platform, uid) DO UPDATE SET
                    nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE entity_accounts.nickname END,
                    avatar_url = CASE WHEN excluded.avatar_url != '' THEN excluded.avatar_url ELSE entity_accounts.avatar_url END,
                    source = excluded.source,
                    confidence = MAX(entity_accounts.confidence, excluded.confidence)
                """,
                (entity_id, pid, u, node_id, final_nick, final_avatar, source, float(confidence), now),
            )
            conn.execute(
                """
                INSERT INTO social_nodes
                (node_id, platform, uid, nickname, avatar_url, sec_uid, signature, fans, verified, extra_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, '', '', 0, 0, '{}', ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE social_nodes.nickname END,
                    avatar_url = CASE WHEN excluded.avatar_url != '' THEN excluded.avatar_url ELSE social_nodes.avatar_url END,
                    updated_at = excluded.updated_at
                """,
                (node_id, pid, u, final_nick, final_avatar, now, now),
            )
            siblings = [
                r["node_id"]
                for r in conn.execute("SELECT node_id FROM entity_accounts WHERE entity_id=?", (entity_id,)).fetchall()
            ]
            for other_nid in siblings:
                if other_nid == node_id:
                    continue
                src, tgt = normalize_edge_endpoints(node_id, other_nid, "same")
                conn.execute(
                    """
                    INSERT INTO social_edges
                    (source, target, relation, confidence, evidence_json, created_at, updated_at)
                    VALUES (?, ?, 'same', ?, ?, ?, ?)
                    ON CONFLICT(source, target, relation) DO UPDATE SET
                        confidence = MAX(social_edges.confidence, excluded.confidence),
                        updated_at = excluded.updated_at
                    """,
                    (
                        src,
                        tgt,
                        float(confidence),
                        json.dumps({"entity_id": entity_id, "source": source}, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            conn.execute(
                "UPDATE intel_chunks SET entity_id=? WHERE (node_id=? OR (platform=? AND uid=?)) AND entity_id=''",
                (entity_id, node_id, pid, u),
            )
            if final_avatar:
                conn.execute(
                    "UPDATE entities SET avatar_url = CASE WHEN avatar_url='' THEN ? ELSE avatar_url END, updated_at=? WHERE id=?",
                    (final_avatar, now, entity_id),
                )
            else:
                conn.execute("UPDATE entities SET updated_at=? WHERE id=?", (now, entity_id))
            conn.commit()
        return self.get_entity(entity_id)  # type: ignore[return-value]

    def unbind_entity_account(self, entity_id: str, platform: str, uid: str) -> Optional[dict[str, Any]]:
        pid, u = str(platform or "").strip(), str(uid or "").strip()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM entity_accounts WHERE entity_id=? AND platform=? AND uid=?",
                (entity_id, pid, u),
            )
            conn.execute(
                "UPDATE intel_chunks SET entity_id='' WHERE entity_id=? AND node_id=?",
                (entity_id, f"{pid}:{u}"),
            )
            conn.execute("UPDATE entities SET updated_at=? WHERE id=?", (now_iso(), entity_id))
            conn.commit()
        return self.get_entity(entity_id)
