"""
Write-time 增量与全量分块索引器：
将 snapshots（资料/全量作品/动态/听歌记录）、timeline、agent_profiles 证据与报告、
双时态事实及 social_nodes 幂等沉降到 intel_chunks（FTS5 触发器同步 + 可选向量化）。
"""
from __future__ import annotations

import re
from typing import Any, Optional

from app.credentials import _PLATFORM_NAMES
from app.data.store import DataStore
from app.services.intel.embeddings import EmbedFn, embed_pending_chunks, get_embedding_status
from app.services.intel.tokenizer import extract_salient_tokens, sha16
from app.services.platform_fetcher import find_latest_real_snapshot


def _build_account_entity_map(store: DataStore) -> dict[tuple[str, str], str]:
    with store._connect() as conn:
        rows = conn.execute("SELECT entity_id, platform, uid FROM entity_accounts").fetchall()
    return {(r["platform"], r["uid"]): r["entity_id"] for r in rows}


def index_account_snapshots(
    store: DataStore,
    platform: str,
    uid: str,
    *,
    entity_id: str = "",
    embed: bool = False,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, int]:
    """索引单平台账号的全量快照与时间线（覆盖最多 120 条作品/动态与 150 条时间线）。"""
    pid, u = str(platform or "").strip(), str(uid or "").strip()
    if not pid or not u:
        return {"upserted": 0, "changed": 0, "embedded": 0}
    pname = _PLATFORM_NAMES.get(pid, pid)
    node_id = f"{pid}:{u}"
    changed_ids: list[int] = []
    upserted = 0

    def _put(
        key: str,
        src_type: str,
        title: str,
        content: str,
        *,
        extra_tokens: Optional[list[str]] = None,
        meta: Optional[dict[str, Any]] = None,
        event_time: str = "",
    ) -> None:
        nonlocal upserted
        text = str(content or "").strip()
        if not text:
            return
        cid, changed = store.upsert_intel_chunk(
            chunk_key=key,
            entity_id=entity_id,
            platform=pid,
            uid=u,
            node_id=node_id,
            source_type=src_type,
            title=title[:160],
            content=text[:2400],
            tokens=extract_salient_tokens(f"{title} {text}", extra_tokens=extra_tokens),
            meta=meta or {},
            content_hash=sha16(f"{title}\n{text}"),
            event_time=event_time,
        )
        upserted += 1
        if changed:
            changed_ids.append(cid)

    # 1. Profile 主页资料
    prof = find_latest_real_snapshot(store, pid, u, "profile")
    if isinstance(prof, dict):
        nick = str(prof.get("nickname") or u)
        sig = str(prof.get("signature") or "")
        loc = str(prof.get("location") or "")
        extra = prof.get("extra") if isinstance(prof.get("extra"), dict) else {}
        seeds = [nick, loc, *(str(extra[k]) for k in ("company", "blog", "login", "unique_id", "red_id", "official") if extra.get(k))]
        parts = [f"昵称：{nick}"]
        if loc:
            parts.append(f"地区：{loc}")
        if prof.get("birthday"):
            parts.append(f"生日：{prof['birthday']}")
        if sig:
            parts.append(f"签名：{sig}")
        if extra.get("company"):
            parts.append(f"机构/公司：{extra['company']}")
        if extra.get("blog"):
            parts.append(f"外链：{extra['blog']}")
        _put(
            f"profile:{pid}:{u}", "profile", f"{pname} 主页资料 · {nick}", " | ".join(parts),
            extra_tokens=seeds, meta={"nickname": nick, "location": loc},
            event_time=str(prof.get("_snapshot_time") or ""),
        )

    # 2. Playlists / 作品 / 仓库（每 10 条合并为一个高密度分块）
    pl_snap = find_latest_real_snapshot(store, pid, u, "playlists")
    valid_pls = [it for it in ((pl_snap.get("items") if isinstance(pl_snap, dict) else None) or [])[:120] if isinstance(it, dict)]
    for idx in range(0, len(valid_pls), 10):
        batch = valid_pls[idx : idx + 10]
        lines, seeds = [], []
        for it in batch:
            t = str(it.get("title") or "").strip()
            desc = str(it.get("description") or "").strip()[:140]
            lang = str((it.get("extra") or {}).get("language") or "").strip() if isinstance(it.get("extra"), dict) else ""
            if t:
                seeds.append(t)
            if lang:
                seeds.append(lang)
            line = (f"《{t}》" if t else "") + (f" [{lang}]" if lang else "") + (f" {desc}" if desc else "")
            if line:
                lines.append(line)
        if lines:
            _put(
                f"content:{pid}:{u}:{idx // 10}", "content",
                f"{pname} 内容/作品列表 #{idx + 1}-{idx + len(batch)}", "\n".join(lines),
                extra_tokens=seeds, meta={"count": len(batch), "offset": idx},
                event_time=str(batch[0].get("create_time") or ""),
            )

    # 3. Events 动态（每 8 条合并为一个分块）
    ev_snap = find_latest_real_snapshot(store, pid, u, "events")
    valid_evs = [ev for ev in ((ev_snap.get("items") if isinstance(ev_snap, dict) else None) or [])[:120] if isinstance(ev, dict)]
    for idx in range(0, len(valid_evs), 8):
        batch = valid_evs[idx : idx + 8]
        lines, seeds = [], []
        for ev in batch:
            body = str(ev.get("content") or "").strip()[:240]
            mt, ma = str(ev.get("media_title") or "").strip(), str(ev.get("media_artist") or "").strip()
            if mt:
                seeds.append(mt)
            if ma:
                seeds.append(ma)
            piece = (f"{body} 《{mt}》" if (body and mt) else (body or (f"《{mt}》" if mt else ""))) + (f" - {ma}" if ma else "")
            if piece.strip():
                lines.append(piece.strip())
        if lines:
            _put(
                f"events:{pid}:{u}:{idx // 8}", "event",
                f"{pname} 动态记录 #{idx + 1}-{idx + len(batch)}", "\n".join(lines),
                extra_tokens=seeds, meta={"count": len(batch), "offset": idx},
                event_time=str(batch[0].get("timestamp") or ""),
            )

    # 4. Records 听歌/观看排行
    rec_snap = find_latest_real_snapshot(store, pid, u, "records")
    if isinstance(rec_snap, dict):
        songs_lines, seeds = [], []
        for bucket in ("weekly", "allTime"):
            for r in (rec_snap.get(bucket) or [])[:40]:
                if not isinstance(r, dict):
                    continue
                t, art = str(r.get("title") or "").strip(), str(r.get("artist_or_uploader") or "").strip()
                if t:
                    seeds.append(t)
                if art:
                    seeds.append(art)
                if t or art:
                    songs_lines.append(f"《{t}》 - {art}")
        if songs_lines:
            _put(
                f"records:{pid}:{u}", "record", f"{pname} 听歌与高频偏好记录",
                "；".join(dict.fromkeys(songs_lines))[:2200],
                extra_tokens=seeds[:40], meta={"count": len(songs_lines)},
                event_time=str(rec_snap.get("_snapshot_time") or ""),
            )

    # 5. Timeline 持久化演化事件
    tl_rows = store.get_timeline_entries(platform=pid, uid=u, limit=150)
    for idx in range(0, len(tl_rows), 12):
        batch = tl_rows[idx : idx + 12]
        lines = [
            f"[{str(r.get('time_str') or r.get('created_at') or '')[:16]}] {str(r.get('summary') or '').strip()}"
            + (f" ({str(r.get('detail') or '').strip()[:140]})" if str(r.get("detail") or "").strip() else "")
            for r in batch
            if str(r.get("summary") or "").strip() or str(r.get("detail") or "").strip()
        ]
        if lines:
            _put(
                f"timeline:{pid}:{u}:{idx // 12}", "timeline",
                f"{pname} 历史时间线变动 #{idx + 1}-{idx + len(batch)}", "\n".join(lines),
                meta={"count": len(batch)}, event_time=str(batch[0].get("created_at") or ""),
            )

    embedded = int(embed_pending_chunks(store, chunk_ids=changed_ids, embed_fn=embed_fn).get("embedded") or 0) if (embed and changed_ids) else 0
    return {"upserted": upserted, "changed": len(changed_ids), "embedded": embedded}


def index_agent_session(
    store: DataStore,
    session_id: str,
    *,
    entity_id: str = "",
    embed: bool = False,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, int]:
    """索引 AI 侧写会话的报告分节与全量 [E#] 证据账本。"""
    prof = store.get_agent_profile(session_id)
    if not prof:
        return {"upserted": 0, "changed": 0, "embedded": 0}
    title_prefix = str(prof.get("title") or session_id[:8])
    changed_ids: list[int] = []
    upserted = 0

    for eid, ev in (prof.get("evidence") or {}).items():
        if not isinstance(ev, dict):
            continue
        ev_title, snippet = str(ev.get("title") or eid), str(ev.get("snippet") or "").strip()
        if not snippet:
            continue
        pid, uid = str(ev.get("platform") or ""), str(ev.get("uid") or "")
        cid, changed = store.upsert_intel_chunk(
            chunk_key=f"evidence:{session_id}:{eid}",
            entity_id=entity_id,
            platform=pid,
            uid=uid,
            node_id=f"{pid}:{uid}" if pid and pid != "multi" and uid else "",
            source_type="evidence",
            title=f"[{eid}] {ev_title}"[:160],
            content=snippet[:2200],
            tokens=extract_salient_tokens(f"{ev_title} {snippet}"),
            meta={"session_id": session_id, "evidence_id": eid, "category": ev.get("category") or "", "url": ev.get("url") or ""},
            content_hash=sha16(f"{ev_title}\n{snippet}"),
            event_time=str(ev.get("timestamp") or prof.get("updated_at") or ""),
        )
        upserted += 1
        if changed:
            changed_ids.append(cid)

    report_md = str(prof.get("report_markdown") or "").strip()
    if report_md:
        for idx, sec in enumerate(re.split(r"(?m)^(?=##\s+)", report_md)):
            sec = sec.strip()
            if len(sec) < 30:
                continue
            first_line = sec.splitlines()[0].lstrip("#").strip()
            cid, changed = store.upsert_intel_chunk(
                chunk_key=f"report:{session_id}:{idx}",
                entity_id=entity_id,
                source_type="report",
                title=f"{title_prefix} · {first_line}"[:160],
                content=sec[:2400],
                tokens=extract_salient_tokens(sec),
                meta={"session_id": session_id, "section_index": idx},
                content_hash=sha16(sec),
                event_time=str(prof.get("updated_at") or ""),
            )
            upserted += 1
            if changed:
                changed_ids.append(cid)

    embedded = int(embed_pending_chunks(store, chunk_ids=changed_ids, embed_fn=embed_fn).get("embedded") or 0) if (embed and changed_ids) else 0
    return {"upserted": upserted, "changed": len(changed_ids), "embedded": embedded}


def index_entity_claims(
    store: DataStore,
    entity_id: str,
    *,
    embed: bool = False,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, int]:
    """将实体当前活跃的双时态事实写入检索索引。"""
    ent = store.get_entity(entity_id)
    if not ent:
        return {"upserted": 0, "changed": 0, "embedded": 0}
    changed_ids: list[int] = []
    upserted = 0
    for c in store.list_entity_claims(entity_id, status="active"):
        stmt = str(c.get("statement") or "").strip()
        if not stmt:
            continue
        title = f"{ent['name']} · {c['dimension']} ({c['confidence']})"
        cid, changed = store.upsert_intel_chunk(
            chunk_key=f"claim:{c['id']}",
            entity_id=entity_id,
            source_type="claim",
            title=title[:160],
            content=stmt[:2000],
            tokens=extract_salient_tokens(stmt, extra_tokens=ent.get("tags") or []),
            meta={"claim_id": c["id"], "dimension": c["dimension"], "confidence": c["confidence"], "evidence_ids": c.get("evidence_ids") or []},
            content_hash=sha16(f"{title}\n{stmt}"),
            event_time=str(c.get("valid_at") or ""),
        )
        upserted += 1
        if changed:
            changed_ids.append(cid)
    embedded = int(embed_pending_chunks(store, chunk_ids=changed_ids, embed_fn=embed_fn).get("embedded") or 0) if (embed and changed_ids) else 0
    return {"upserted": upserted, "changed": len(changed_ids), "embedded": embedded}


def index_entity(
    store: DataStore,
    entity_id: str,
    *,
    embed: bool = False,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, int]:
    """对单个实体的摘要、全部绑定账号快照、历史侧写与活跃事实执行增量索引。"""
    ent = store.get_entity(entity_id)
    if not ent:
        return {"upserted": 0, "changed": 0, "embedded": 0}
    tot = {"upserted": 0, "changed": 0, "embedded": 0}

    summary_parts = [f"实体：{ent['name']}"]
    if ent.get("aliases"):
        summary_parts.append("别名：" + "、".join(ent["aliases"]))
    if ent.get("headline"):
        summary_parts.append("画像：" + ent["headline"])
    if ent.get("tags"):
        summary_parts.append("标签：" + "、".join(ent["tags"]))
    if ent.get("notes"):
        summary_parts.append("备注：" + ent["notes"])
    summary_text = " | ".join(summary_parts)
    seeds = [ent["name"], *(ent.get("aliases") or []), *(ent.get("tags") or [])]
    cid, changed = store.upsert_intel_chunk(
        chunk_key=f"entity:{entity_id}",
        entity_id=entity_id,
        source_type="profile",
        title=f"实体档案 · {ent['name']}"[:160],
        content=summary_text[:2000],
        tokens=extract_salient_tokens(summary_text, extra_tokens=seeds),
        meta={"entity_id": entity_id, "watchlist": ent.get("watchlist", False)},
        content_hash=sha16(summary_text),
        event_time=str(ent.get("updated_at") or ""),
    )
    tot["upserted"] += 1
    if changed:
        tot["changed"] += 1
        if embed:
            tot["embedded"] += int(embed_pending_chunks(store, chunk_ids=[cid], embed_fn=embed_fn).get("embedded") or 0)

    for acc in ent.get("accounts") or []:
        r = index_account_snapshots(store, acc["platform"], acc["uid"], entity_id=entity_id, embed=embed, embed_fn=embed_fn)
        for k in tot:
            tot[k] += r.get(k, 0)

    seen_sids = {ent["primary_session_id"]} if ent.get("primary_session_id") else set()
    for rev in store.list_entity_revisions(entity_id, limit=20):
        if rev.get("session_id"):
            seen_sids.add(rev["session_id"])
    for sid in seen_sids:
        r = index_agent_session(store, sid, entity_id=entity_id, embed=embed, embed_fn=embed_fn)
        for k in tot:
            tot[k] += r.get(k, 0)

    r_claims = index_entity_claims(store, entity_id, embed=embed, embed_fn=embed_fn)
    for k in tot:
        tot[k] += r_claims.get(k, 0)
    return tot


def index_social_nodes(store: DataStore, *, limit: int = 3000) -> dict[str, int]:
    """索引 social_nodes 的昵称与签名，使未建档图谱节点也可被检索与碰撞。"""
    acc_map = _build_account_entity_map(store)
    with store._connect() as conn:
        rows = conn.execute(
            """
            SELECT node_id, platform, uid, nickname, signature, fans, verified, updated_at
            FROM social_nodes WHERE nickname != '' OR signature != ''
            ORDER BY updated_at DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    upserted = changed = 0
    for r in rows:
        pid, uid = str(r["platform"] or ""), str(r["uid"] or "")
        nick, sig = str(r["nickname"] or "").strip(), str(r["signature"] or "").strip()
        if not nick and not sig:
            continue
        pname = _PLATFORM_NAMES.get(pid, pid)
        content = f"{pname} 账号：{nick}" + (f" | 签名：{sig}" if sig else "")
        _, is_chg = store.upsert_intel_chunk(
            chunk_key=f"social_node:{r['node_id']}",
            entity_id=acc_map.get((pid, uid), ""),
            platform=pid,
            uid=uid,
            node_id=str(r["node_id"]),
            source_type="social_node",
            title=f"{pname} 图谱节点 · {nick or uid}"[:160],
            content=content[:1200],
            tokens=extract_salient_tokens(content, extra_tokens=[nick] if nick else None, max_tokens=24),
            meta={"fans": int(r["fans"] or 0), "verified": bool(r["verified"])},
            content_hash=sha16(content),
            event_time=str(r["updated_at"] or ""),
        )
        upserted += 1
        if is_chg:
            changed += 1
    return {"upserted": upserted, "changed": changed}


def rebuild_full_index(
    store: DataStore,
    *,
    embed: bool = False,
    max_embed_chunks: int = 200,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, Any]:
    """全量增量同步索引：entities + snapshots + timeline + agent_profiles + social_nodes。"""
    acc_map = _build_account_entity_map(store)
    totals: dict[str, Any] = {"upserted": 0, "changed": 0, "embedded": 0, "entities": 0, "accounts": 0, "sessions": 0}
    indexed_accounts: set[tuple[str, str]] = set()
    indexed_sessions: set[str] = set()

    for ent in store.list_entities(status="all"):
        r = index_entity(store, ent["id"], embed=False)
        totals["upserted"] += r["upserted"]
        totals["changed"] += r["changed"]
        totals["entities"] += 1
        for acc in ent.get("accounts") or []:
            indexed_accounts.add((acc["platform"], acc["uid"]))
        if ent.get("primary_session_id"):
            indexed_sessions.add(ent["primary_session_id"])

    with store._connect() as conn:
        snap_pairs = conn.execute("SELECT DISTINCT platform, uid FROM snapshots LIMIT 500").fetchall()
    for r in snap_pairs:
        pair = (str(r["platform"]), str(r["uid"]))
        if pair in indexed_accounts:
            continue
        res = index_account_snapshots(store, pair[0], pair[1], entity_id=acc_map.get(pair, ""), embed=False)
        totals["upserted"] += res["upserted"]
        totals["changed"] += res["changed"]
        totals["accounts"] += 1
        indexed_accounts.add(pair)

    for sess in store.list_agent_profiles():
        sid = sess["id"]
        if sid in indexed_sessions:
            continue
        ent = store.find_entity_by_session(sid)
        res = index_agent_session(store, sid, entity_id=ent["id"] if ent else "", embed=False)
        totals["upserted"] += res["upserted"]
        totals["changed"] += res["changed"]
        totals["sessions"] += 1

    node_res = index_social_nodes(store, limit=3000)
    totals["upserted"] += node_res["upserted"]
    totals["changed"] += node_res["changed"]

    if embed:
        emb_res = embed_pending_chunks(store, limit=max_embed_chunks, embed_fn=embed_fn)
        totals["embedded"] = int(emb_res.get("embedded") or 0)
        if emb_res.get("error"):
            totals["embedding_error"] = emb_res["error"]

    totals["status"] = get_embedding_status(store)
    return totals
