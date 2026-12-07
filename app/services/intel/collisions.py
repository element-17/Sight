"""
OpenAleph / OpenCTI 风格四维自动线索碰撞引擎：
  1. shared_social：图谱直连 + 过滤大 V/机构号后的共同非大 V 联系人；
  2. face_match：face_same / co_appear 视觉同人与合照碰撞；
  3. keyword_overlap & semantic_overlap：IDF 稀有线索词碰撞 + 质心/分块对稠密语义碰撞；
  4. identity_suspect：在未归档 social_nodes 中主动发现疑似跨平台小号/同人节点。
"""
from __future__ import annotations

from collections import defaultdict
from difflib import SequenceMatcher
import math
from typing import Any

from app.agent.graph_explorer import _norm_handle
from app.credentials import _PLATFORM_NAMES
from app.data.store import DataStore
from app.services.intel.shared import (
    compute_corpus_token_idf,
    cross_entity_semantic_match,
    is_noisy_public_node,
    load_entity_node_sets,
    load_entity_vectors,
    load_social_graph_snapshot,
)
from app.services.intel.tokenizer import extract_salient_tokens


def run_entity_collisions(
    store: DataStore,
    entity_id: str,
    *,
    max_node_suspects: int = 8,
) -> dict[str, Any]:
    """针对单个目标实体执行四维跨库自动撞库。"""
    ent_map, ent_nodes, node_to_ent = load_entity_node_sets(store)
    if entity_id not in ent_map:
        return {"entity_id": entity_id, "detected": 0, "collisions": []}

    target = ent_map[entity_id]
    target_nids = ent_nodes.get(entity_id, set())
    nodes_map, edges = load_social_graph_snapshot(store)

    neighbors_clean: dict[str, set[str]] = defaultdict(set)
    direct_rel: dict[tuple[str, str], set[str]] = defaultdict(set)
    face_edges: list[dict[str, Any]] = []

    for e in edges:
        s, t, rel = str(e["source_node_id"]), str(e["target_node_id"]), str(e["relation"])
        if s == t:
            continue
        direct_rel[(s, t)].add(rel)
        direct_rel[(t, s)].add(rel)
        if rel in ("face_same", "co_appear"):
            face_edges.append(e)
        if not is_noisy_public_node(nodes_map.get(t, {})):
            neighbors_clean[s].add(t)
        if not is_noisy_public_node(nodes_map.get(s, {})):
            neighbors_clean[t].add(s)

    target_clean_nbrs = set().union(*(neighbors_clean.get(n, set()) for n in target_nids)) - target_nids if target_nids else set()
    ent_tokens, idf, ent_token_sample = compute_corpus_token_idf(store)
    ent_vectors = load_entity_vectors(store)
    target_tokens = ent_tokens.get(entity_id, set())
    detected: list[dict[str, Any]] = []

    # ---- A. 跨实体碰撞（Entity vs Entity） ----
    for other_id, other in ent_map.items():
        if other_id == entity_id:
            continue
        other_nids = ent_nodes.get(other_id, set())

        # 1. 社交拓扑碰撞
        direct_pairs = [
            {"from": sn, "to": on, "relation": rel}
            for sn in target_nids
            for on in other_nids
            for rel in sorted(direct_rel.get((sn, on), ()))
            if rel not in ("face_same", "co_appear")
        ]
        other_clean_nbrs = set().union(*(neighbors_clean.get(n, set()) for n in other_nids)) - other_nids if other_nids else set()
        shared_clean = sorted((target_clean_nbrs & other_clean_nbrs) - target_nids - other_nids)
        if direct_pairs or shared_clean:
            score = min(0.98, (0.48 if direct_pairs else 0.0) + min(0.50, 0.16 * len(shared_clean)))
            if score >= 0.25 or direct_pairs or len(shared_clean) >= 2:
                shared_preview = [
                    {
                        "node_id": nid,
                        "platform": nodes_map.get(nid, {}).get("platform") or nid.split(":", 1)[0],
                        "nickname": nodes_map.get(nid, {}).get("nickname") or nid,
                        "fans": int(nodes_map.get(nid, {}).get("fans") or 0),
                    }
                    for nid in shared_clean[:10]
                ]
                parts = []
                if direct_pairs:
                    parts.append(f"存在 {len(direct_pairs)} 条直接社交连边")
                if shared_preview:
                    parts.append(f"共享 {len(shared_clean)} 个非大V共同联系人（{'、'.join(x['nickname'] for x in shared_preview[:4])}）")
                detected.append(
                    store.upsert_entity_collision(
                        entity_id, other_id, target_type="entity", collision_type="shared_social", score=score,
                        title=f"社交圈层重叠：{target['name']} ↔ {other['name']}",
                        summary="；".join(parts),
                        evidence={"direct_links": direct_pairs[:6], "shared_contacts": shared_preview, "shared_count": len(shared_clean)},
                    )
                )

        # 2. 视觉/人脸碰撞
        matched_face = [
            {"source": str(fe["source_node_id"]), "target": str(fe["target_node_id"]), "relation": fe["relation"], "score": round(float(fe.get("score") or 0.0), 4)}
            for fe in face_edges
            if (str(fe["source_node_id"]) in target_nids and str(fe["target_node_id"]) in other_nids)
            or (str(fe["target_node_id"]) in target_nids and str(fe["source_node_id"]) in other_nids)
        ]
        if matched_face:
            best_sim = max(x["score"] for x in matched_face)
            label = "人脸本人高度一致" if any(x["relation"] == "face_same" for x in matched_face) else "视觉合照同框"
            detected.append(
                store.upsert_entity_collision(
                    entity_id, other_id, target_type="entity", collision_type="face_match",
                    score=max(0.65, min(0.99, best_sim if best_sim > 0 else 0.75)),
                    title=f"{label}：{target['name']} ↔ {other['name']}",
                    summary=f"检测到 {len(matched_face)} 条视觉关联边（最高特征相似度 {best_sim:.2f}）",
                    evidence={"face_edges": matched_face[:6]},
                )
            )

        # 3. 文本稀疏 IDF 线索词碰撞
        shared_toks = target_tokens & ent_tokens.get(other_id, set())
        if shared_toks:
            ranked_toks = sorted(
                ((tok, idf.get(tok, 1.0)) for tok in shared_toks if idf.get(tok, 1.0) >= 1.35),
                key=lambda x: x[1], reverse=True,
            )
            if len(ranked_toks) >= 2:
                norm_score = min(0.92, 1.0 - math.exp(-sum(w for _, w in ranked_toks[:10]) / 14.0))
                if norm_score >= 0.34:
                    top_words = [tok for tok, _ in ranked_toks[:10]]
                    samples = [
                        {"token": tok, "idf": round(w, 2), "a_sample": ent_token_sample.get(entity_id, {}).get(tok, ""), "b_sample": ent_token_sample.get(other_id, {}).get(tok, "")}
                        for tok, w in ranked_toks[:5]
                    ]
                    detected.append(
                        store.upsert_entity_collision(
                            entity_id, other_id, target_type="entity", collision_type="keyword_overlap", score=norm_score,
                            title=f"多源线索词重合：{target['name']} ↔ {other['name']}",
                            summary=f"共享 {len(ranked_toks)} 个高区分度线索词：" + "、".join(top_words[:6]),
                            evidence={"shared_tokens": top_words, "samples": samples},
                        )
                    )

        # 4. 稠密向量跨实体语义碰撞
        sem = cross_entity_semantic_match(ent_vectors.get(entity_id), ent_vectors.get(other_id))
        if sem and (sem["centroid_sim"] >= 0.72 or sem["best_pair_sim"] >= 0.80):
            ta, tb = sem["best_pair_titles"]
            pair_note = f"；最相近分块「{ta}」↔「{tb}」({sem['best_pair_sim']:.2f})" if (ta and tb) else ""
            detected.append(
                store.upsert_entity_collision(
                    entity_id, other_id, target_type="entity", collision_type="semantic_overlap",
                    score=min(0.96, float(sem["effective_score"])),
                    title=f"语义画像高度相似：{target['name']} ↔ {other['name']}",
                    summary=f"整体语义余弦 {sem['centroid_sim']:.2f}{pair_note}",
                    evidence={"cosine_similarity": sem["centroid_sim"], "best_pair_similarity": sem["best_pair_sim"], "best_pair_titles": list(sem["best_pair_titles"]), "dim": sem["dim"]},
                )
            )

    # ---- B. 未归档节点疑似跨平台小号发现（Entity vs Unfiled Social Node） ----
    target_handles = {
        _norm_handle(h)
        for h in [target["name"], *(target.get("aliases") or []), *(str(a.get("nickname") or "") for a in (target.get("accounts") or []))]
        if len(_norm_handle(h)) >= 2
    }
    target_platforms = {str(a["platform"]) for a in (target.get("accounts") or [])}
    face_suspect_scores: dict[str, float] = {}
    for fe in face_edges:
        if fe["relation"] != "face_same":
            continue
        s, t, sc = str(fe["source_node_id"]), str(fe["target_node_id"]), float(fe.get("score") or 0.7)
        if s in target_nids and t not in node_to_ent:
            face_suspect_scores[t] = max(face_suspect_scores.get(t, 0.0), sc)
        elif t in target_nids and s not in node_to_ent:
            face_suspect_scores[s] = max(face_suspect_scores.get(s, 0.0), sc)

    suspects: list[tuple[float, str, dict[str, Any]]] = []
    for nid, node in nodes_map.items():
        if nid in node_to_ent or nid in target_nids or is_noisy_public_node(node):
            continue
        nick, sig = str(node.get("nickname") or "").strip(), str(node.get("signature") or "").strip()
        norm_nick, pid = _norm_handle(nick), str(node.get("platform") or "")
        reasons: list[str] = []
        score = 0.0

        f_sim = face_suspect_scores.get(nid, 0.0)
        if f_sim > 0:
            score += min(0.68, 0.45 + f_sim * 0.3)
            reasons.append(f"人脸特征同人匹配({f_sim:.2f})")

        best_name_sim, matched_alias = 0.0, ""
        if len(norm_nick) >= 3 and target_handles:
            for th in target_handles:
                ratio = SequenceMatcher(None, norm_nick, th).ratio()
                if ratio > best_name_sim:
                    best_name_sim, matched_alias = ratio, th
        if best_name_sim >= 0.78:
            score += (0.42 if pid not in target_platforms else 0.32) * best_name_sim
            reasons.append(f"网名与「{matched_alias}」相似度 {best_name_sim:.2f}")

        shared_with_target = neighbors_clean.get(nid, set()) & target_clean_nbrs
        if len(shared_with_target) >= 2:
            score += min(0.32, 0.10 * len(shared_with_target))
            reasons.append(f"共享 {len(shared_with_target)} 个非大V联系人")

        if sig and target_tokens:
            ov = [t for t in (set(extract_salient_tokens(sig, max_tokens=16)) & target_tokens) if idf.get(t, 1.0) >= 1.8]
            if len(ov) >= 2:
                score += min(0.25, 0.09 * len(ov))
                reasons.append("简介命中共同线索词：" + "、".join(ov[:3]))

        if score >= 0.45 and reasons:
            suspects.append((
                min(0.96, score), nid,
                {
                    "node": {
                        "node_id": nid, "platform": pid, "platform_name": _PLATFORM_NAMES.get(pid, pid),
                        "uid": node.get("uid") or "", "nickname": nick, "avatar_url": node.get("avatar_url") or "",
                        "signature": sig[:160], "fans": int(node.get("fans") or 0),
                    },
                    "reasons": reasons, "shared_contacts_count": len(shared_with_target),
                    "name_similarity": round(best_name_sim, 3), "face_similarity": round(f_sim, 3),
                },
            ))

    suspects.sort(key=lambda x: x[0], reverse=True)
    for sc, nid, ev in suspects[:max_node_suspects]:
        nd = ev["node"]
        detected.append(
            store.upsert_entity_collision(
                entity_id, f"node:{nid}", target_type="node", collision_type="identity_suspect", score=sc,
                title=f"疑似关联/未归档账号：{nd['platform_name']}「{nd['nickname'] or nd['uid']}」",
                summary="；".join(ev["reasons"]), evidence=ev,
            )
        )
    return {"entity_id": entity_id, "detected": len(detected), "collisions": detected}


def run_all_collisions(store: DataStore) -> dict[str, Any]:
    """全库批量撞库扫描。"""
    entities = store.list_entities(status="active")
    total_detected = sum(run_entity_collisions(store, ent["id"])["detected"] for ent in entities)
    all_new = store.list_entity_collisions(status="new", limit=200)
    return {"scanned_entities": len(entities), "detections_processed": total_detected, "new_collisions": len(all_new)}


def enrich_collisions_with_names(store: DataStore, collisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为碰撞记录补齐实体与节点展示信息。"""
    if not collisions:
        return []
    ent_ids = {
        str(c[k])
        for c in collisions
        for k in ("entity_a", "entity_b")
        if c.get(k) and not str(c[k]).startswith("node:")
    }
    ent_info: dict[str, dict[str, str]] = {}
    if ent_ids:
        with store._connect() as conn:
            ph = ",".join("?" for _ in ent_ids)
            for r in conn.execute(f"SELECT id, name, avatar_url, headline FROM entities WHERE id IN ({ph})", list(ent_ids)).fetchall():
                ent_info[r["id"]] = {"id": r["id"], "name": r["name"], "avatar_url": r["avatar_url"] or "", "headline": r["headline"] or ""}

    out = []
    for c in collisions:
        item = dict(c)
        ea, eb = str(item.get("entity_a") or ""), str(item.get("entity_b") or "")
        item["entity_a_info"] = ent_info.get(ea) or {"id": ea, "name": ea, "avatar_url": "", "headline": ""}
        if eb.startswith("node:"):
            nd = (item.get("evidence") or {}).get("node") or {}
            item["entity_b_info"] = {
                "id": eb, "name": nd.get("nickname") or eb[5:], "avatar_url": nd.get("avatar_url") or "",
                "headline": nd.get("signature") or "", "platform": nd.get("platform") or "",
                "platform_name": nd.get("platform_name") or "", "uid": nd.get("uid") or "",
            }
        else:
            item["entity_b_info"] = ent_info.get(eb) or {"id": eb, "name": eb, "avatar_url": "", "headline": ""}
        out.append(item)
    return out
