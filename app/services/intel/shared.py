"""
情报分析引擎共享底座：图谱快照读取、大V噪音过滤、语料级 IDF 权重与跨实体向量相似度计算。
"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from typing import Any, Optional

from app.agent.graph_explorer import _is_institutional_name
from app.data.store import DataStore
from app.services.face_service import HAS_NUMPY, _np, decode_embedding

CELEBRITY_FANS_THRESHOLD = 20000


def is_noisy_public_node(node: dict[str, Any]) -> bool:
    """复用 graph_explorer 规则过滤认证大V、高粉公众账号与机构号，防虚假共同关注碰撞。"""
    if bool(node.get("verified")):
        return True
    try:
        fans = int(node.get("fans") or 0)
    except (TypeError, ValueError):
        fans = 0
    if fans >= CELEBRITY_FANS_THRESHOLD:
        return True
    return _is_institutional_name(str(node.get("nickname") or ""), str(node.get("signature") or ""))


def load_social_graph_snapshot(store: DataStore) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    with store._connect() as conn:
        nodes = {
            r["node_id"]: dict(r)
            for r in conn.execute(
                "SELECT node_id, platform, uid, nickname, avatar_url, signature, fans, verified FROM social_nodes"
            ).fetchall()
        }
        edges = [
            dict(r)
            for r in conn.execute(
                "SELECT source AS source_node_id, target AS target_node_id, relation, confidence AS score, evidence_json FROM social_edges"
            ).fetchall()
        ]
    return nodes, edges


def load_entity_node_sets(
    store: DataStore,
) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]], dict[str, str]]:
    """返回 (entities_by_id, entity_id -> {node_ids}, node_id -> entity_id)。"""
    entities = store.list_entities(status="active")
    ent_map = {e["id"]: e for e in entities}
    ent_nodes: dict[str, set[str]] = {}
    node_to_ent: dict[str, str] = {}
    for e in entities:
        nids = {str(a["node_id"]) for a in (e.get("accounts") or []) if a.get("node_id")}
        ent_nodes[e["id"]] = nids
        for nid in nids:
            node_to_ent[nid] = e["id"]
    return ent_map, ent_nodes, node_to_ent


def compute_corpus_token_idf(
    store: DataStore,
) -> tuple[dict[str, set[str]], dict[str, float], dict[str, dict[str, str]]]:
    """统计每个实体的线索词集合、全库 IDF 权重与词元来源片段。"""
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT entity_id, title, content, tokens_json FROM intel_chunks WHERE entity_id != ''"
        ).fetchall()

    ent_tokens: dict[str, set[str]] = defaultdict(set)
    ent_token_sample: dict[str, dict[str, str]] = defaultdict(dict)
    df: Counter[str] = Counter()
    total_chunks = max(1, len(rows))

    for r in rows:
        eid = str(r["entity_id"])
        try:
            toks = json.loads(r["tokens_json"] or "[]")
        except Exception:
            toks = []
        seen: set[str] = set()
        snippet = f"{r['title']}：{' '.join(str(r['content'] or '').split())[:90]}"
        for t in toks:
            tok = str(t).strip().lower()
            if len(tok) < 2:
                continue
            ent_tokens[eid].add(tok)
            if tok not in ent_token_sample[eid]:
                ent_token_sample[eid][tok] = snippet
            if tok not in seen:
                df[tok] += 1
                seen.add(tok)

    idf = {tok: math.log((total_chunks + 1.0) / (cnt + 1.0)) + 1.0 for tok, cnt in df.items()}
    return ent_tokens, idf, ent_token_sample


def load_entity_vectors(store: DataStore) -> dict[str, dict[str, Any]]:
    """加载各实体稠密向量（质心 + 分块矩阵，避免高频日常动态稀释局部强语义碰撞）。"""
    with store._connect() as conn:
        rows = conn.execute(
            """
            SELECT c.entity_id, c.title, e.dim, e.embedding
            FROM intel_embeddings e
            JOIN intel_chunks c ON c.id = e.chunk_id
            WHERE c.entity_id != ''
            """
        ).fetchall()
    if not rows:
        return {}

    buckets: dict[str, list[tuple[int, str, bytes]]] = defaultdict(list)
    for r in rows:
        buckets[str(r["entity_id"])].append((int(r["dim"]), str(r["title"] or ""), r["embedding"]))

    out: dict[str, dict[str, Any]] = {}
    for eid, items in buckets.items():
        main_dim = Counter(d for d, _, _ in items).most_common(1)[0][0]
        filtered = [(t, b) for d, t, b in items if d == main_dim][:80]
        if not filtered:
            continue
        titles = [t for t, _ in filtered]
        blobs = [b for _, b in filtered]
        if HAS_NUMPY and _np is not None:
            mat = _np.vstack([_np.frombuffer(b, dtype="<f4") for b in blobs])
            mean_v = mat.mean(axis=0).astype(_np.float64)
            norm = float(_np.linalg.norm(mean_v))
            out[eid] = {"dim": main_dim, "centroid": (mean_v / norm).tolist() if norm > 1e-12 else None, "mat": mat, "titles": titles}
        else:
            vecs = [decode_embedding(b, main_dim) for b in blobs]
            acc = [0.0] * main_dim
            for v in vecs:
                for i, x in enumerate(v):
                    acc[i] += x
            norm = math.sqrt(sum(x * x for x in acc))
            out[eid] = {"dim": main_dim, "centroid": [x / norm for x in acc] if norm > 1e-12 else None, "vecs": vecs, "titles": titles}
    return out


def cross_entity_semantic_match(
    va: Optional[dict[str, Any]],
    vb: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """计算两实体整体质心余弦 + 最优分块对局部余弦。"""
    if not va or not vb or va["dim"] != vb["dim"]:
        return None
    ca, cb = va.get("centroid"), vb.get("centroid")
    centroid_sim = float(sum(x * y for x, y in zip(ca, cb))) if (ca and cb) else 0.0
    best_pair_sim = 0.0
    best_pair_titles = ("", "")

    if HAS_NUMPY and _np is not None and "mat" in va and "mat" in vb:
        sim_mat = va["mat"] @ vb["mat"].T
        ia, ib = divmod(int(_np.argmax(sim_mat)), int(sim_mat.shape[1]))
        best_pair_sim = float(sim_mat[ia, ib])
        best_pair_titles = (va["titles"][ia], vb["titles"][ib])
    elif "vecs" in va and "vecs" in vb:
        for ia, vec_a in enumerate(va["vecs"]):
            for ib, vec_b in enumerate(vb["vecs"]):
                s = float(sum(x * y for x, y in zip(vec_a, vec_b)))
                if s > best_pair_sim:
                    best_pair_sim = s
                    best_pair_titles = (va["titles"][ia], vb["titles"][ib])

    return {
        "dim": va["dim"],
        "centroid_sim": round(centroid_sim, 4),
        "best_pair_sim": round(best_pair_sim, 4),
        "best_pair_titles": best_pair_titles,
        "effective_score": round(max(centroid_sim, best_pair_sim * 0.95), 4),
    }
