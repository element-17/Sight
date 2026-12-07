"""
三路 RRF 混合检索引擎：
  1. SQLite FTS5 trigram BM25（>=3 字短语倒排，1~2 字中文自动降级 LIKE）；
  2. 高信息量词元（Salient Token）跨距匹配；
  3. 开源 sqlite-vec（vec_distance_cosine）向量近邻检索，无扩展时自动降级 NumPy BLAS / 纯 Python。
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Optional, Sequence

from app.credentials import _PLATFORM_NAMES
from app.data.intel_schema import HAS_SQLITE_VEC, try_load_sqlite_vec
from app.data.store import DataStore
from app.services.face_service import HAS_NUMPY, _np, decode_embedding, encode_embedding
from app.services.intel.embeddings import EmbedFn, embed_texts
from app.services.intel.tokenizer import extract_salient_tokens


def _sanitize_fts_term(term: str) -> str:
    clean = str(term or "").replace('"', " ").replace("'", " ").strip()
    return f'"{clean}"' if clean else ""


def _vector_search_chunks(
    store: DataStore,
    query_vec: Sequence[float],
    *,
    entity_id: Optional[str] = None,
    exclude_entity_id: Optional[str] = None,
    platform: Optional[str] = None,
    uid: Optional[str] = None,
    source_types: Optional[list[str]] = None,
    top_k: int = 30,
) -> tuple[list[tuple[int, float]], str]:
    """向量近邻检索（sqlite-vec 优先 → NumPy BLAS → 纯 Python）。"""
    q_blob, dim = encode_embedding(query_vec)
    clauses = ["e.dim = ?"]
    params: list[Any] = [dim]
    if entity_id:
        clauses.append("c.entity_id = ?")
        params.append(entity_id)
    if exclude_entity_id:
        clauses.append("c.entity_id != ?")
        params.append(exclude_entity_id)
    if platform:
        clauses.append("c.platform = ?")
        params.append(platform)
    if uid:
        clauses.append("c.uid = ?")
        params.append(uid)
    if source_types:
        ph = ",".join("?" for _ in source_types)
        clauses.append(f"c.source_type IN ({ph})")
        params.extend(source_types)
    where = " AND ".join(clauses)

    with store._connect() as conn:
        if try_load_sqlite_vec(conn):
            rows = conn.execute(
                f"""
                SELECT e.chunk_id, (1.0 - vec_distance_cosine(e.embedding, ?)) AS sim
                FROM intel_embeddings e
                JOIN intel_chunks c ON c.id = e.chunk_id
                WHERE {where}
                ORDER BY vec_distance_cosine(e.embedding, ?) ASC
                LIMIT ?
                """,
                [sqlite3.Binary(q_blob), *params, sqlite3.Binary(q_blob), int(top_k)],
            ).fetchall()
            return [(int(r["chunk_id"]), float(r["sim"])) for r in rows if r["sim"] is not None], "sqlite-vec"

        rows = conn.execute(
            f"SELECT e.chunk_id, e.embedding FROM intel_embeddings e JOIN intel_chunks c ON c.id = e.chunk_id WHERE {where}",
            params,
        ).fetchall()

    if not rows:
        return [], "numpy" if HAS_NUMPY else "python"

    chunk_ids = [int(r["chunk_id"]) for r in rows]
    if HAS_NUMPY and _np is not None:
        q = _np.frombuffer(q_blob, dtype="<f4")
        mat = _np.vstack([_np.frombuffer(r["embedding"], dtype="<f4") for r in rows])
        sims = mat @ q
        order = _np.argsort(-sims)[: int(top_k)]
        return [(chunk_ids[int(i)], float(sims[int(i)])) for i in order], "numpy"

    q_list = decode_embedding(q_blob, dim)
    scored = [(cid, float(sum(a * b for a, b in zip(q_list, decode_embedding(r["embedding"], dim))))) for cid, r in zip(chunk_ids, rows)]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[: int(top_k)], "python"


def _make_snippet(text: str, query: str, max_len: int = 220) -> str:
    body = " ".join(str(text or "").split())
    if len(body) <= max_len:
        return body
    low = body.lower()
    pos = -1
    for t in re.split(r"\s+", (query or "").strip()):
        if len(t) >= 2:
            idx = low.find(t.lower())
            if idx >= 0:
                pos = idx
                break
    if pos < 0:
        return body[:max_len] + "…"
    start = max(0, pos - 48)
    end = min(len(body), start + max_len)
    return f"{'…' if start > 0 else ''}{body[start:end]}{'…' if end < len(body) else ''}"


def hybrid_search(
    store: DataStore,
    query: str,
    *,
    entity_id: Optional[str] = None,
    exclude_entity_id: Optional[str] = None,
    platform: Optional[str] = None,
    uid: Optional[str] = None,
    source_types: Optional[list[str]] = None,
    limit: int = 20,
    use_vector: bool = True,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, Any]:
    """三路 RRF 混合检索入口。"""
    q = str(query or "").strip()
    if not q:
        return {"query": "", "hits": [], "backend": "none", "total": 0}

    filter_clauses: list[str] = []
    filter_params: list[Any] = []
    if entity_id:
        filter_clauses.append("c.entity_id = ?")
        filter_params.append(entity_id)
    if exclude_entity_id:
        filter_clauses.append("c.entity_id != ?")
        filter_params.append(exclude_entity_id)
    if platform:
        filter_clauses.append("c.platform = ?")
        filter_params.append(platform)
    if uid:
        filter_clauses.append("c.uid = ?")
        filter_params.append(uid)
    if source_types:
        ph = ",".join("?" for _ in source_types)
        filter_clauses.append(f"c.source_type IN ({ph})")
        filter_params.extend(source_types)
    extra_where = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

    rrf_scores: dict[int, float] = {}
    match_sources: dict[int, list[str]] = {}
    vec_sims: dict[int, float] = {}

    def _add_rank(cid: int, rank: int, src: str, weight: float = 1.0) -> None:
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + weight / (60.0 + rank)
        srcs = match_sources.setdefault(cid, [])
        if src not in srcs:
            srcs.append(src)

    raw_terms = [t.strip() for t in re.split(r"[\s,，;；/]+", q) if t.strip()]
    fts_terms = [_sanitize_fts_term(t) for t in raw_terms if len(t) >= 3]
    short_terms = [t for t in raw_terms if 1 <= len(t) < 3]

    with store._connect() as conn:
        if fts_terms:
            try:
                rows = conn.execute(
                    f"""
                    SELECT c.id, bm25(intel_chunks_fts) AS rank_score
                    FROM intel_chunks_fts
                    JOIN intel_chunks c ON c.id = intel_chunks_fts.rowid
                    WHERE intel_chunks_fts MATCH ? {extra_where}
                    ORDER BY rank_score ASC LIMIT ?
                    """,
                    [" OR ".join(fts_terms[:6]), *filter_params, max(40, limit * 3)],
                ).fetchall()
                for idx, r in enumerate(rows, start=1):
                    _add_rank(int(r["id"]), idx, "fts5", weight=1.2)
            except sqlite3.OperationalError:
                pass

        fallback_terms = short_terms if short_terms else (raw_terms if not rrf_scores else [])
        if fallback_terms:
            like_clauses, like_params = [], []
            for t in fallback_terms[:5]:
                pat = f"%{t}%"
                like_clauses.append("(c.title LIKE ? OR c.content LIKE ? OR c.tokens_text LIKE ?)")
                like_params.extend([pat, pat, pat])
            rows = conn.execute(
                f"SELECT c.id FROM intel_chunks c WHERE ({' OR '.join(like_clauses)}) {extra_where} ORDER BY c.updated_at DESC LIMIT ?",
                [*like_params, *filter_params, max(40, limit * 3)],
            ).fetchall()
            for idx, r in enumerate(rows, start=1):
                _add_rank(int(r["id"]), idx, "exact", weight=1.0)

        q_tokens = extract_salient_tokens(q, extra_tokens=raw_terms, max_tokens=12)
        if q_tokens:
            tok_clauses = ["c.tokens_text LIKE ?" for _ in q_tokens[:6]]
            tok_params = [f"%{t}%" for t in q_tokens[:6]]
            rows = conn.execute(
                f"SELECT c.id, c.tokens_json FROM intel_chunks c WHERE ({' OR '.join(tok_clauses)}) {extra_where} LIMIT 120",
                [*tok_params, *filter_params],
            ).fetchall()
            q_set = set(q_tokens)
            scored_tok = []
            for r in rows:
                try:
                    ov = len(q_set & set(json.loads(r["tokens_json"] or "[]")))
                except Exception:
                    ov = 0
                if ov > 0:
                    scored_tok.append((int(r["id"]), ov))
            scored_tok.sort(key=lambda x: x[1], reverse=True)
            for idx, (cid, _) in enumerate(scored_tok[: max(30, limit * 2)], start=1):
                _add_rank(cid, idx, "token", weight=0.8)

    vec_backend = "fts5_only"
    if use_vector:
        with store._connect() as conn:
            has_embs = conn.execute("SELECT 1 FROM intel_embeddings LIMIT 1").fetchone() is not None
        if has_embs:
            try:
                vecs, _, _ = embed_texts([q], embed_fn=embed_fn)
                if vecs:
                    vhits, vec_backend = _vector_search_chunks(
                        store, vecs[0], entity_id=entity_id, exclude_entity_id=exclude_entity_id,
                        platform=platform, uid=uid, source_types=source_types, top_k=max(30, limit * 2),
                    )
                    for idx, (cid, sim) in enumerate(vhits, start=1):
                        if sim >= 0.25:
                            _add_rank(cid, idx, f"vector:{vec_backend}", weight=1.15)
                            vec_sims[cid] = round(sim, 4)
            except Exception:
                pass

    if not rrf_scores:
        return {"query": q, "hits": [], "backend": vec_backend, "total": 0}

    top_ids = [cid for cid, _ in sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)[: int(limit)]]
    with store._connect() as conn:
        ph = ",".join("?" for _ in top_ids)
        rows = conn.execute(f"SELECT * FROM intel_chunks WHERE id IN ({ph})", top_ids).fetchall()
        row_map = {int(r["id"]): r for r in rows}
        ent_ids = list({r["entity_id"] for r in rows if r["entity_id"]})
        ent_names: dict[str, str] = {}
        if ent_ids:
            eph = ",".join("?" for _ in ent_ids)
            ent_names = {
                er["id"]: er["name"]
                for er in conn.execute(f"SELECT id, name FROM entities WHERE id IN ({eph})", ent_ids).fetchall()
            }

    max_score = max(rrf_scores[cid] for cid in top_ids) or 1.0
    hits = []
    for cid in top_ids:
        r = row_map.get(cid)
        if not r:
            continue
        pid = str(r["platform"] or "")
        try:
            meta = json.loads(r["meta_json"] or "{}")
        except Exception:
            meta = {}
        hits.append(
            {
                "chunk_id": cid,
                "chunk_key": r["chunk_key"],
                "entity_id": r["entity_id"],
                "entity_name": ent_names.get(r["entity_id"], ""),
                "platform": pid,
                "platform_name": _PLATFORM_NAMES.get(pid, pid) if pid else "",
                "uid": r["uid"],
                "node_id": r["node_id"],
                "source_type": r["source_type"],
                "title": r["title"],
                "snippet": _make_snippet(r["content"], q),
                "content": r["content"],
                "score": round(rrf_scores[cid] / max_score, 4),
                "raw_rrf": round(rrf_scores[cid], 5),
                "vector_similarity": vec_sims.get(cid),
                "match_sources": match_sources.get(cid, []),
                "event_time": r["event_time"],
                "meta": meta,
            }
        )
    return {
        "query": q,
        "hits": hits,
        "backend": vec_backend,
        "total": len(hits),
        "sqlite_vec_available": HAS_SQLITE_VEC,
    }
