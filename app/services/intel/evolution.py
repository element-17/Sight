"""
Graphiti 风格双时态活档案演化（Living Dossier）与历史会话自动回填：
  - sync_session_to_entity：将 AI 侧写结果沉降为实体、双时态事实与 Delta Revision；
  - evolve_entity_from_snapshots：零 LLM 增量快照/时间线偏移核验；
  - bootstrap_entities_from_profiles：首次打开自动幂等回填既有 agent_profiles。
"""
from __future__ import annotations

from typing import Any, Optional

from app.agent.analyzers import compute_activity_stats
from app.data.store import DataStore
from app.services.intel.collisions import run_all_collisions, run_entity_collisions
from app.services.intel.embeddings import EmbedFn
from app.services.intel.indexer import index_entity, index_social_nodes
from app.services.platform_fetcher import find_latest_real_snapshot


def _pick_account_meta(store: DataStore, platform: str, uid: str) -> tuple[str, str]:
    prof = find_latest_real_snapshot(store, platform, uid, "profile")
    if isinstance(prof, dict):
        nick, avatar = str(prof.get("nickname") or "").strip(), str(prof.get("avatar_url") or "").strip()
        if nick or avatar:
            return nick, avatar
    with store._connect() as conn:
        row = conn.execute(
            "SELECT nickname, avatar_url FROM social_nodes WHERE node_id=?", (f"{platform}:{uid}",)
        ).fetchone()
    return (str(row["nickname"] or ""), str(row["avatar_url"] or "")) if row else ("", "")


def _extract_claims_from_session(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """从 AI 侧写会话中确定性抽取可追踪演化的双时态事实条目。"""
    claims: list[dict[str, Any]] = []
    structured = profile.get("structured") or {}
    meta = structured.get("profile_meta") if isinstance(structured.get("profile_meta"), dict) else {}
    bstats = structured.get("baseline_stats") if isinstance(structured.get("baseline_stats"), dict) else {}
    act = bstats.get("activity") if isinstance(bstats.get("activity"), dict) else {}
    soc = bstats.get("social") if isinstance(bstats.get("social"), dict) else {}
    sid = str(profile.get("id") or "")
    valid_at = str(profile.get("updated_at") or profile.get("created_at") or "")

    headline = str(meta.get("headline") or "").strip()
    if headline:
        claims.append({
            "dimension": "overview", "fact_key": "headline", "statement": headline,
            "confidence": str(meta.get("confidence_overall") or "medium"),
            "evidence_ids": [], "source_session_id": sid, "valid_at": valid_at,
        })

    for dim in meta.get("dimensions") or []:
        if not isinstance(dim, dict) or not str(dim.get("summary") or "").strip():
            continue
        dkey = str(dim.get("key") or dim.get("title") or "general").strip().lower()
        dtitle = str(dim.get("title") or dkey).strip()
        claims.append({
            "dimension": dkey, "fact_key": f"dim:{dkey}",
            "statement": f"{dtitle}：{str(dim['summary']).strip()}",
            "confidence": str(dim.get("confidence") or "medium"),
            "evidence_ids": [str(x) for x in (dim.get("evidence_ids") or []) if x],
            "source_session_id": sid, "valid_at": valid_at,
        })

    chronotype = str(act.get("chronotype") or "").strip()
    if chronotype and int(act.get("total_timed_events") or 0) > 0:
        peaks = ", ".join(f"{int(h):02d}:00" for h in (act.get("peak_hours") or [])[:4]) or "分散"
        late = round(float(act.get("late_night_ratio") or 0.0) * 100, 1)
        claims.append({
            "dimension": "activity", "fact_key": "chronotype",
            "statement": f"作息节律为「{chronotype}」，高峰时段 {peaks}，深夜活跃占比 {late}%（样本 {act.get('total_timed_events')} 条）",
            "confidence": "high", "evidence_ids": [], "source_session_id": sid, "valid_at": valid_at,
        })

    locs = [str(x).strip() for x in (act.get("locations") or []) if str(x).strip()]
    if locs:
        claims.append({
            "dimension": "location", "fact_key": "locations",
            "statement": "公开资料地域线索：" + "、".join(dict.fromkeys(locs)),
            "confidence": "high", "evidence_ids": [], "source_session_id": sid, "valid_at": valid_at,
        })

    artists = [str(a.get("name") if isinstance(a, dict) else a).strip() for a in (act.get("top_artists") or [])[:6] if a]
    if [x for x in artists if x]:
        claims.append({
            "dimension": "interest", "fact_key": "top_artists",
            "statement": "高频偏好音乐人/创作者：" + "、".join(x for x in artists if x),
            "confidence": "high", "evidence_ids": [], "source_session_id": sid, "valid_at": valid_at,
        })

    langs = [str(x.get("name") if isinstance(x, dict) else x).strip() for x in (act.get("top_languages") or [])[:6] if x]
    if [x for x in langs if x]:
        claims.append({
            "dimension": "interest", "fact_key": "top_languages",
            "statement": "开源技术栈/语言偏好：" + "、".join(x for x in langs if x),
            "confidence": "high", "evidence_ids": [], "source_session_id": sid, "valid_at": valid_at,
        })

    mutuals = [
        f"{m.get('nickname', '')}({m.get('platform_name', '')})"
        for m in (soc.get("mutual_core_contacts") or [])[:6]
        if isinstance(m, dict) and m.get("nickname")
    ]
    if mutuals:
        claims.append({
            "dimension": "social", "fact_key": "mutual_core",
            "statement": "核心互关联系人：" + "、".join(mutuals),
            "confidence": "high", "evidence_ids": [], "source_session_id": sid, "valid_at": valid_at,
        })
    return claims


def sync_session_to_entity(
    store: DataStore,
    session_id: str,
    *,
    entity_id: Optional[str] = None,
    run_collisions: bool = True,
    embed: bool = False,
    embed_fn: Optional[EmbedFn] = None,
) -> Optional[dict[str, Any]]:
    """将一次 AI 侧写会话沉降进长期实体档案，自动执行双时态事实演进与撞库。"""
    prof = store.get_agent_profile(session_id)
    if not prof:
        return None

    uids = prof.get("uids") if isinstance(prof.get("uids"), dict) else {}
    structured = prof.get("structured") if isinstance(prof.get("structured"), dict) else {}
    meta = structured.get("profile_meta") if isinstance(structured.get("profile_meta"), dict) else {}
    bstats = structured.get("baseline_stats") if isinstance(structured.get("baseline_stats"), dict) else {}
    act = bstats.get("activity") if isinstance(bstats.get("activity"), dict) else {}

    ent = store.get_entity(entity_id) if entity_id else store.find_entity_by_session(session_id)
    if ent is None:
        for pid, u in uids.items():
            ent = store.find_entity_by_account(pid, u)
            if ent is not None:
                break

    new_tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()]
    new_headline = str(meta.get("headline") or "").strip()

    nicknames: list[str] = []
    first_avatar = ""
    bound_payload: list[dict[str, Any]] = []
    for pid, u in uids.items():
        nick, av = _pick_account_meta(store, pid, u)
        if nick:
            nicknames.append(nick)
        if av and not first_avatar:
            first_avatar = av
        bound_payload.append({"platform": pid, "uid": u, "nickname": nick, "avatar_url": av, "source": "agent_profile", "confidence": 1.0})

    prev_tags, prev_accounts, prev_revs = [], set(), []
    if ent is None:
        display_name = (
            str(prof.get("title") or "").strip()
            or str(prof.get("target_query") or "").strip()
            or (nicknames[0] if nicknames else "")
            or f"目标-{session_id[:6]}"
        )
        ent = store.create_entity(
            display_name, aliases=nicknames, tags=new_tags, headline=new_headline,
            primary_session_id=session_id, avatar_url=first_avatar, accounts=bound_payload,
        )
    else:
        prev_tags = list(ent.get("tags") or [])
        prev_accounts = {str(a["node_id"]) for a in (ent.get("accounts") or [])}
        prev_revs = store.list_entity_revisions(ent["id"], limit=1)
        store.update_entity(
            ent["id"],
            aliases=list(dict.fromkeys([*(ent.get("aliases") or []), *nicknames])),
            tags=new_tags if new_tags else prev_tags,
            headline=new_headline or ent.get("headline") or "",
            primary_session_id=session_id,
            avatar_url=ent.get("avatar_url") or first_avatar,
        )
        for acc in bound_payload:
            store.bind_entity_account(
                ent["id"], acc["platform"], acc["uid"],
                nickname=acc["nickname"], avatar_url=acc["avatar_url"], source="agent_profile", confidence=1.0,
            )

    eid = ent["id"]
    incoming_claims = _extract_claims_from_session(prof)
    new_claims_delta, superseded_delta = [], []
    for cl in incoming_claims:
        res = store.upsert_entity_claim(eid, **cl)
        if res.get("_action") == "created":
            new_claims_delta.append({"dimension": res["dimension"], "statement": res["statement"]})
        elif res.get("_action") == "superseded":
            superseded_delta.append({"dimension": res["dimension"], "statement": res["statement"], "superseded_ids": res.get("_superseded_ids") or []})

    added_tags = [t for t in new_tags if t not in prev_tags]
    removed_tags = [t for t in prev_tags if new_tags and t not in new_tags]
    new_accounts = sorted({f"{a['platform']}:{a['uid']}" for a in bound_payload} - prev_accounts) if prev_accounts else []

    activity_shift: dict[str, Any] = {}
    prev_stats = (prev_revs[0].get("stats") or {}) if prev_revs else {}
    if prev_stats.get("chronotype") and act.get("chronotype") and prev_stats["chronotype"] != act["chronotype"]:
        activity_shift["chronotype"] = {"from": prev_stats["chronotype"], "to": act["chronotype"]}
    if isinstance(prev_stats.get("late_night_ratio"), (int, float)) and isinstance(act.get("late_night_ratio"), (int, float)):
        diff_late = round((act["late_night_ratio"] - prev_stats["late_night_ratio"]) * 100, 1)
        if abs(diff_late) >= 8.0:
            activity_shift["late_night_ratio_delta_pct"] = diff_late

    should_add_rev = not (
        prev_revs and prev_revs[0].get("session_id") == session_id
        and not (added_tags or removed_tags or new_claims_delta or superseded_delta or new_accounts or activity_shift)
    )
    if should_add_rev:
        parts = []
        if not prev_revs:
            parts.append(f"初始建档，绑定 {len(bound_payload)} 个平台账号，写入 {len(incoming_claims)} 条结构化事实")
        else:
            if new_accounts:
                parts.append(f"新增绑定账号 {len(new_accounts)} 个")
            if superseded_delta:
                parts.append(f"更新/覆写历史判断 {len(superseded_delta)} 条")
            if new_claims_delta:
                parts.append(f"新增事实 {len(new_claims_delta)} 条")
            if added_tags:
                parts.append("新增标签：" + "、".join(added_tags[:5]))
            if activity_shift.get("chronotype"):
                cs = activity_shift["chronotype"]
                parts.append(f"作息偏移：{cs['from']} → {cs['to']}")
            if not parts:
                parts.append("复核更新档案状态，核心画像保持稳定")
        store.add_entity_revision(
            eid, session_id=session_id, headline=new_headline, tags=new_tags,
            stats={
                "account_count": len(bound_payload), "chronotype": str(act.get("chronotype") or ""),
                "late_night_ratio": act.get("late_night_ratio"), "peak_hours": act.get("peak_hours") or [],
                "total_timed_events": act.get("total_timed_events") or 0,
            },
            delta={
                "summary_text": "；".join(parts), "added_tags": added_tags, "removed_tags": removed_tags,
                "new_accounts": new_accounts, "new_claims": new_claims_delta[:10],
                "superseded_claims": superseded_delta[:10], "activity_shift": activity_shift,
            },
        )

    index_entity(store, eid, embed=embed, embed_fn=embed_fn)
    if run_collisions:
        run_entity_collisions(store, eid)
    return store.get_entity(eid)


def evolve_entity_from_snapshots(
    store: DataStore,
    entity_id: str,
    *,
    run_collisions: bool = True,
    embed: bool = False,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, Any]:
    """零 LLM 增量演化核验：直接比对最新快照与时间线生成双时态事实与 Delta Revision。"""
    ent = store.get_entity(entity_id)
    if not ent:
        raise KeyError("实体档案不存在")

    accounts = ent.get("accounts") or []
    raw_payloads: dict[str, dict[str, Any]] = {}
    timeline_rows: list[dict[str, Any]] = []
    for acc in accounts:
        pid, u = acc["platform"], acc["uid"]
        raw_payloads[pid] = {
            "platform": pid, "uid": u,
            "profile": find_latest_real_snapshot(store, pid, u, "profile"),
            "playlists": (find_latest_real_snapshot(store, pid, u, "playlists") or {}).get("items", []),
            "events": (find_latest_real_snapshot(store, pid, u, "events") or {}).get("items", []),
            "records": find_latest_real_snapshot(store, pid, u, "records") or {"allTime": [], "weekly": []},
        }
        timeline_rows.extend(store.get_timeline_entries(platform=pid, uid=u, limit=40))

    timeline_rows.sort(key=lambda r: (r.get("created_at", ""), r.get("timestamp", 0)), reverse=True)
    act = compute_activity_stats(raw_payloads, timeline_entries=timeline_rows[:60])

    prev_revs = store.list_entity_revisions(entity_id, limit=1)
    prev_ts = prev_revs[0]["created_at"] if prev_revs else ""
    recent_tl = [
        f"{str(r.get('time_str') or r.get('created_at') or '')[:16]} {r.get('summary', '')}".strip()
        for r in timeline_rows
        if (not prev_ts or str(r.get("created_at") or "") > prev_ts) and r.get("summary")
    ][:10]

    new_claims_delta, superseded_delta = [], []

    def _record(dim: str, fkey: str, stmt: str) -> None:
        res = store.upsert_entity_claim(entity_id, dimension=dim, fact_key=fkey, statement=stmt, confidence="high")
        if res.get("_action") == "created":
            new_claims_delta.append({"dimension": dim, "statement": stmt})
        elif res.get("_action") == "superseded":
            superseded_delta.append({"dimension": dim, "statement": stmt, "superseded_ids": res.get("_superseded_ids") or []})

    if int(act.get("total_timed_events") or 0) > 0:
        peaks = ", ".join(f"{int(h):02d}:00" for h in (act.get("peak_hours") or [])[:4]) or "分散"
        late = round(float(act.get("late_night_ratio") or 0.0) * 100, 1)
        _record("activity", "chronotype", f"作息节律为「{act['chronotype']}」，高峰时段 {peaks}，深夜活跃占比 {late}%（样本 {act['total_timed_events']} 条）")
    if act.get("locations"):
        _record("location", "locations", "公开资料地域线索：" + "、".join(dict.fromkeys(act["locations"])))
    if act.get("top_artists"):
        names = [a["name"] for a in act["top_artists"][:6] if isinstance(a, dict) and a.get("name")]
        if names:
            _record("interest", "top_artists", "高频偏好音乐人/创作者：" + "、".join(names))
    if act.get("top_languages"):
        langs = [x["name"] for x in act["top_languages"][:6] if isinstance(x, dict) and x.get("name")]
        if langs:
            _record("interest", "top_languages", "开源技术栈/语言偏好：" + "、".join(langs))

    activity_shift: dict[str, Any] = {}
    prev_stats = (prev_revs[0].get("stats") or {}) if prev_revs else {}
    if prev_stats.get("chronotype") and act.get("chronotype") and prev_stats["chronotype"] != act["chronotype"]:
        activity_shift["chronotype"] = {"from": prev_stats["chronotype"], "to": act["chronotype"]}

    parts = []
    if superseded_delta:
        parts.append(f"事实演进/覆写 {len(superseded_delta)} 条")
    if new_claims_delta:
        parts.append(f"新发现确定性事实 {len(new_claims_delta)} 条")
    if recent_tl:
        parts.append(f"捕获新增时间线事件 {len(recent_tl)} 条")
    if activity_shift.get("chronotype"):
        cs = activity_shift["chronotype"]
        parts.append(f"作息迁移：{cs['from']} → {cs['to']}")

    rev = store.add_entity_revision(
        entity_id, headline=ent.get("headline") or "", tags=ent.get("tags") or [],
        stats={
            "account_count": len(accounts), "chronotype": act.get("chronotype") or "",
            "late_night_ratio": act.get("late_night_ratio"), "peak_hours": act.get("peak_hours") or [],
            "total_timed_events": act.get("total_timed_events") or 0,
        },
        delta={
            "summary_text": "；".join(parts) or "增量核验完成，本地快照暂无结构性偏移",
            "added_tags": [], "removed_tags": [], "new_accounts": [],
            "new_claims": new_claims_delta, "superseded_claims": superseded_delta,
            "timeline_highlights": recent_tl, "activity_shift": activity_shift,
        },
    )
    idx_res = index_entity(store, entity_id, embed=embed, embed_fn=embed_fn)
    coll_res = run_entity_collisions(store, entity_id) if run_collisions else {"detected": 0, "collisions": []}
    return {"entity": store.get_entity(entity_id), "revision": rev, "indexed": idx_res, "collisions_detected": coll_res["detected"]}


def bootstrap_entities_from_profiles(store: DataStore) -> dict[str, int]:
    """幂等将历史已完成的 AI 侧写会话回填为长期实体档案。"""
    imported = 0
    for s in store.list_agent_profiles():
        if s.get("status") not in ("done", "cancelled") and not s.get("has_report"):
            continue
        if store.find_entity_by_session(s["id"]) is not None:
            continue
        sync_session_to_entity(store, s["id"], run_collisions=False, embed=False)
        imported += 1
    if imported > 0:
        index_social_nodes(store, limit=2000)
        run_all_collisions(store)
    return {"imported": imported}
