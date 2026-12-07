"""
群体透视与宏观结构分析（GraphRAG 启发）：
  - compare_entities：多目标并排对比矩阵 + BFS 最短图谱路径；
  - find_similar_entities：以人搜人（Lookalike）；
  - detect_communities：真实关系图谱加权 Label Propagation 社区聚类；
  - build_entity_detail：组装实体活档案完整工作台载荷。
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
import math
from typing import Any, Optional

from app.data.store import DataStore
from app.services.intel.collisions import enrich_collisions_with_names
from app.services.intel.shared import (
    compute_corpus_token_idf,
    cross_entity_semantic_match,
    is_noisy_public_node,
    load_entity_node_sets,
    load_entity_vectors,
    load_social_graph_snapshot,
)
from app.services.intel.tokenizer import extract_salient_tokens


def _shortest_path_bfs(
    adj: dict[str, set[str]], starts: set[str], goals: set[str], *, max_hops: int = 4
) -> Optional[list[str]]:
    if not starts or not goals:
        return None
    if starts & goals:
        return [next(iter(starts & goals))]
    visited = set(starts)
    q: deque[list[str]] = deque([s] for s in starts)
    while q:
        path = q.popleft()
        if len(path) - 1 >= max_hops:
            continue
        for nxt in adj.get(path[-1], ()):
            if nxt in goals:
                return path + [nxt]
            if nxt not in visited:
                visited.add(nxt)
                q.append(path + [nxt])
    return None


def compare_entities(store: DataStore, entity_ids: list[str]) -> dict[str, Any]:
    """多目标并排对比矩阵（2~6 个实体）。"""
    clean_ids = list(dict.fromkeys(str(x).strip() for x in (entity_ids or []) if str(x).strip()))[:6]
    if len(clean_ids) < 2:
        raise ValueError("请至少选择 2 个实体档案进行对比")

    ent_map, ent_nodes, _ = load_entity_node_sets(store)
    selected = [ent_map[eid] for eid in clean_ids if eid in ent_map]
    if len(selected) < 2:
        raise ValueError("有效的实体档案不足 2 个")

    nodes_map, edges = load_social_graph_snapshot(store)
    adj_clean: dict[str, set[str]] = defaultdict(set)
    face_map: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in edges:
        s, t, rel = str(e["source_node_id"]), str(e["target_node_id"]), str(e["relation"])
        if s == t:
            continue
        if rel in ("face_same", "co_appear"):
            rec = {"relation": rel, "score": round(float(e.get("score") or 0.0), 3)}
            face_map[(s, t)].append(rec)
            face_map[(t, s)].append(rec)
        if not is_noisy_public_node(nodes_map.get(s, {})) and not is_noisy_public_node(nodes_map.get(t, {})):
            adj_clean[s].add(t)
            adj_clean[t].add(s)

    ent_tokens, idf, _ = compute_corpus_token_idf(store)
    ent_vectors = load_entity_vectors(store)

    entity_cards: list[dict[str, Any]] = []
    ent_nbrs: dict[str, set[str]] = {}
    for ent in selected:
        eid = ent["id"]
        nids = ent_nodes.get(eid, set())
        nbrs = set().union(*(adj_clean.get(n, set()) for n in nids)) - nids if nids else set()
        ent_nbrs[eid] = nbrs
        revs = store.list_entity_revisions(eid, limit=1)
        latest_stats = (revs[0].get("stats") or {}) if revs else {}
        entity_cards.append({
            "id": eid, "name": ent["name"], "avatar_url": ent.get("avatar_url") or "",
            "headline": ent.get("headline") or "", "tags": ent.get("tags") or [],
            "platforms": [a["platform"] for a in (ent.get("accounts") or [])],
            "account_count": len(ent.get("accounts") or []),
            "chronotype": latest_stats.get("chronotype") or "",
            "peak_hours": latest_stats.get("peak_hours") or [],
            "clean_contact_count": len(nbrs),
            "active_claims_count": len(store.list_entity_claims(eid, status="active")),
            "top_tokens": sorted(list(ent_tokens.get(eid, set())), key=lambda t: idf.get(t, 1.0), reverse=True)[:10],
        })

    pairs: list[dict[str, Any]] = []
    for i in range(len(selected)):
        for j in range(i + 1, len(selected)):
            ea, eb = selected[i], selected[j]
            ida, idb = ea["id"], eb["id"]
            shared_nbrs = sorted(ent_nbrs[ida] & ent_nbrs[idb])
            path_ids = _shortest_path_bfs(adj_clean, ent_nodes[ida], ent_nodes[idb], max_hops=4)
            path_labels = [
                {"node_id": nid, "nickname": nodes_map.get(nid, {}).get("nickname") or nid, "platform": nodes_map.get(nid, {}).get("platform") or nid.split(":", 1)[0]}
                for nid in (path_ids or [])
            ]
            shared_toks = sorted(
                (t for t in (ent_tokens.get(ida, set()) & ent_tokens.get(idb, set())) if idf.get(t, 1.0) >= 1.3),
                key=lambda t: idf.get(t, 1.0), reverse=True,
            )[:12]
            sem_info = cross_entity_semantic_match(ent_vectors.get(ida), ent_vectors.get(idb))
            faces = [f for na in ent_nodes[ida] for nb in ent_nodes[idb] for f in face_map.get((na, nb), [])]
            pairs.append({
                "entity_a": {"id": ida, "name": ea["name"]},
                "entity_b": {"id": idb, "name": eb["name"]},
                "shortest_path": path_labels,
                "hops": (len(path_labels) - 1) if path_labels else None,
                "shared_contacts": [
                    {"node_id": nid, "nickname": nodes_map.get(nid, {}).get("nickname") or nid, "platform": nodes_map.get(nid, {}).get("platform") or nid.split(":", 1)[0]}
                    for nid in shared_nbrs[:10]
                ],
                "shared_contacts_count": len(shared_nbrs),
                "shared_keywords": shared_toks,
                "semantic_similarity": sem_info["effective_score"] if sem_info else None,
                "face_matches": faces[:5],
            })

    contact_counter: Counter[str] = Counter()
    token_counter: Counter[str] = Counter()
    for ent in selected:
        for nid in ent_nbrs[ent["id"]]:
            contact_counter[nid] += 1
        for tok in ent_tokens.get(ent["id"], set()):
            if idf.get(tok, 1.0) >= 1.3:
                token_counter[tok] += 1

    return {
        "entities": entity_cards,
        "pairs": pairs,
        "group_shared_contacts": [
            {"node_id": nid, "nickname": nodes_map.get(nid, {}).get("nickname") or nid, "platform": nodes_map.get(nid, {}).get("platform") or nid.split(":", 1)[0], "hit_entities": cnt}
            for nid, cnt in contact_counter.most_common(15) if cnt >= 2
        ],
        "group_shared_keywords": [
            {"token": tok, "hit_entities": cnt, "idf": round(idf.get(tok, 1.0), 2)}
            for tok, cnt in token_counter.most_common(20) if cnt >= 2
        ],
    }


def find_similar_entities(store: DataStore, entity_id: str, *, limit: int = 8) -> list[dict[str, Any]]:
    """以人搜人（Lookalike）：融合社交 Jaccard + IDF 关键词余弦 + 稠密向量相似度。"""
    ent_map, ent_nodes, _ = load_entity_node_sets(store)
    if entity_id not in ent_map:
        return []
    nodes_map, edges = load_social_graph_snapshot(store)
    adj_clean: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        s, t = str(e["source_node_id"]), str(e["target_node_id"])
        if s != t and not is_noisy_public_node(nodes_map.get(s, {})) and not is_noisy_public_node(nodes_map.get(t, {})):
            adj_clean[s].add(t)
            adj_clean[t].add(s)

    def _clean_nbrs(eid: str) -> set[str]:
        nids = ent_nodes.get(eid, set())
        return (set().union(*(adj_clean.get(n, set()) for n in nids)) - nids) if nids else set()

    ent_tokens, idf, _ = compute_corpus_token_idf(store)
    ent_vectors = load_entity_vectors(store)
    target_nbrs = _clean_nbrs(entity_id)
    target_toks = ent_tokens.get(entity_id, set())
    target_norm = math.sqrt(sum((idf.get(t, 1.0) ** 2) for t in target_toks)) or 1.0

    results: list[dict[str, Any]] = []
    for other_id, other in ent_map.items():
        if other_id == entity_id:
            continue
        other_nbrs = _clean_nbrs(other_id)
        shared_nbrs = target_nbrs & other_nbrs
        union_nbrs = target_nbrs | other_nbrs
        social_jaccard = (len(shared_nbrs) / len(union_nbrs)) if union_nbrs else 0.0

        other_toks = ent_tokens.get(other_id, set())
        shared_toks = target_toks & other_toks
        other_norm = math.sqrt(sum((idf.get(t, 1.0) ** 2) for t in other_toks)) or 1.0
        tfidf_cos = sum((idf.get(t, 1.0) ** 2) for t in shared_toks) / (target_norm * other_norm) if shared_toks else 0.0

        sem_info = cross_entity_semantic_match(ent_vectors.get(entity_id), ent_vectors.get(other_id))
        vec_cos = sem_info["effective_score"] if sem_info else None
        combined = (0.40 * social_jaccard + 0.25 * tfidf_cos + 0.35 * max(0.0, vec_cos)) if vec_cos is not None else (0.55 * social_jaccard + 0.45 * tfidf_cos)
        if combined < 0.04 and not shared_nbrs and len(shared_toks) < 2:
            continue

        reasons: list[str] = []
        if shared_nbrs:
            reasons.append(f"共享 {len(shared_nbrs)} 个非大V联系人")
        top_shared_toks = sorted(shared_toks, key=lambda t: idf.get(t, 1.0), reverse=True)[:5]
        if top_shared_toks:
            reasons.append("共同线索：" + "、".join(top_shared_toks))
        if vec_cos is not None and vec_cos >= 0.6:
            reasons.append(f"语义向量相似度 {vec_cos:.2f}")

        results.append({
            "entity_id": other_id, "name": other["name"], "avatar_url": other.get("avatar_url") or "",
            "headline": other.get("headline") or "", "tags": other.get("tags") or [],
            "score": round(min(0.99, combined), 4), "social_jaccard": round(social_jaccard, 4),
            "keyword_cosine": round(tfidf_cos, 4), "semantic_cosine": round(vec_cos, 4) if vec_cos is not None else None,
            "shared_contacts_count": len(shared_nbrs), "shared_keywords": top_shared_toks, "reasons": reasons,
        })

    results.sort(key=lambda x: x["score"], reverse=True)
    return results[: int(limit)]


def detect_communities(
    store: DataStore, *, min_size: int = 2, max_communities: int = 12
) -> dict[str, Any]:
    """基于过滤大 V 后的真实图谱边 + 已确认碰撞边运行加权 Label Propagation 社区发现。"""
    ent_map, _, node_to_ent = load_entity_node_sets(store)
    nodes_map, edges = load_social_graph_snapshot(store)

    adj: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    directed_follows = {(str(e["source_node_id"]), str(e["target_node_id"])) for e in edges if e["relation"] == "follows"}

    def _canon(nid: str) -> Optional[str]:
        if nid in node_to_ent:
            return f"ent:{node_to_ent[nid]}"
        return None if is_noisy_public_node(nodes_map.get(nid, {})) else nid

    for e in edges:
        s_raw, t_raw, rel = str(e["source_node_id"]), str(e["target_node_id"]), str(e["relation"])
        s, t = _canon(s_raw), _canon(t_raw)
        if not s or not t or s == t:
            continue
        w = 3.0 if rel in ("same", "manual", "face_same") else (2.5 if rel == "co_appear" else (2.0 if (rel == "follows" and (t_raw, s_raw) in directed_follows) else 0.9))
        adj[s][t] = max(adj[s].get(t, 0.0), w)
        adj[t][s] = max(adj[t].get(s, 0.0), w)

    for col in store.list_entity_collisions(status="confirmed", limit=300):
        if col["target_type"] != "entity":
            continue
        u, v = f"ent:{col['entity_a']}", f"ent:{col['entity_b']}"
        w = max(1.5, float(col["score"]) * 3.0)
        adj[u][v] = max(adj[u].get(v, 0.0), w)
        adj[v][u] = max(adj[v].get(u, 0.0), w)

    vertices = sorted(adj.keys())
    if not vertices:
        return {"communities": [], "total_vertices": 0, "total_communities": 0}

    labels = {v: v for v in vertices}
    order = sorted(vertices, key=lambda v: (-len(adj[v]), v))
    for _ in range(15):
        changed = False
        for v in order:
            w_by_lb: dict[str, float] = defaultdict(float)
            for nb, w in adj[v].items():
                w_by_lb[labels[nb]] += w
            if not w_by_lb:
                continue
            best = min(w_by_lb.keys(), key=lambda lb: (-w_by_lb[lb], lb))
            if best != labels[v]:
                labels[v] = best
                changed = True
        if not changed:
            break

    groups: dict[str, list[str]] = defaultdict(list)
    for v, lb in labels.items():
        groups[lb].append(v)

    ent_tokens, idf, _ = compute_corpus_token_idf(store)
    communities: list[dict[str, Any]] = []
    for idx, (_, members) in enumerate(sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])), start=1):
        if len(members) < min_size:
            continue
        mset = set(members)
        internal_edges = sum(1 for u in members for nb in adj[u] if nb in mset and u < nb)
        max_possible = len(members) * (len(members) - 1) / 2
        density = round(internal_edges / max_possible, 3) if max_possible > 0 else 0.0

        member_entities, member_nodes = [], []
        tok_weights: Counter[str] = Counter()
        for m in members:
            if m.startswith("ent:"):
                ent = ent_map.get(m[4:])
                if ent:
                    member_entities.append({"id": ent["id"], "name": ent["name"], "avatar_url": ent.get("avatar_url") or "", "headline": ent.get("headline") or "", "tags": ent.get("tags") or []})
                    for t in ent_tokens.get(ent["id"], set()):
                        tok_weights[t] += idf.get(t, 1.0)
                    for t in ent.get("tags") or []:
                        tok_weights[str(t).lower()] += 2.5
            else:
                nd = nodes_map.get(m, {})
                member_nodes.append({
                    "node_id": m, "platform": nd.get("platform") or m.split(":", 1)[0],
                    "nickname": nd.get("nickname") or m, "avatar_url": nd.get("avatar_url") or "",
                    "signature": str(nd.get("signature") or "")[:90], "degree": len(adj[m]),
                })
                if nd.get("signature"):
                    for t in extract_salient_tokens(nd["signature"], max_tokens=8):
                        tok_weights[t] += 1.0

        member_nodes.sort(key=lambda x: x["degree"], reverse=True)
        top_keywords = [tok for tok, _ in tok_weights.most_common(8)]
        communities.append({
            "id": f"comm_{idx}",
            "name": f"圈层 #{idx} · {' / '.join(top_keywords[:3])}" if top_keywords else f"关系圈层 #{idx}（{len(members)} 成员）",
            "size": len(members), "entity_count": len(member_entities), "node_count": len(member_nodes),
            "internal_edges": internal_edges, "density": density, "keywords": top_keywords,
            "entities": member_entities, "top_nodes": member_nodes[:12],
        })

    communities.sort(key=lambda c: (-c["entity_count"], -c["size"], -c["internal_edges"]))
    return {"communities": communities[: int(max_communities)], "total_vertices": len(vertices), "total_communities": len(communities)}


def build_entity_detail(store: DataStore, entity_id: str) -> Optional[dict[str, Any]]:
    """组装单个实体档案完整工作台载荷。"""
    ent = store.get_entity(entity_id)
    if not ent:
        return None
    ent["claims"] = store.list_entity_claims(entity_id, status="all")
    ent["revisions"] = store.list_entity_revisions(entity_id, limit=20)
    ent["collisions"] = enrich_collisions_with_names(
        store, store.list_entity_collisions(entity_id=entity_id, status="all", limit=50)
    )
    ent["similar_entities"] = find_similar_entities(store, entity_id, limit=6)
    return ent
