"""
可选语义稠密向量（Embedding）客户端与状态探针。
支持 Gemini 原生与 OpenAI 兼容端点（含硅基流动 / DashScope / 本地 Ollama）；未配置时静默降级。
"""
from __future__ import annotations

from typing import Any, Callable, Optional

import requests

from app.agent.llm_config import PROVIDER_GEMINI, load_effective_config
from app.data.intel_schema import try_load_sqlite_vec
from app.data.store import DataStore
from app.services.face_service import HAS_NUMPY, encode_embedding

EmbedFn = Callable[[list[str]], tuple[list[list[float]], str, str]]


def get_embedding_status(store: DataStore) -> dict[str, Any]:
    cfg = load_effective_config()
    with store._connect() as conn:
        vec_ext = try_load_sqlite_vec(conn)
        emb_cnt = conn.execute("SELECT COUNT(*) FROM intel_embeddings").fetchone()[0]
        chunk_cnt = conn.execute("SELECT COUNT(*) FROM intel_chunks").fetchone()[0]
    backend = "sqlite-vec" if vec_ext else ("numpy" if HAS_NUMPY else "python")
    return {
        "embedding_configured": bool(cfg.get("embedding_configured")),
        "embedding_provider": cfg.get("embedding_provider") or "",
        "embedding_model": cfg.get("embedding_model") or "",
        "vector_backend": backend,
        "sqlite_vec_available": bool(vec_ext),
        "has_numpy": bool(HAS_NUMPY),
        "chunk_count": int(chunk_cnt),
        "embedding_count": int(emb_cnt),
        "retrieval_mode": (
            f"hybrid_fts5+{backend}"
            if (cfg.get("embedding_configured") or emb_cnt > 0)
            else "fts5+idf_offline"
        ),
    }


def embed_texts(
    texts: list[str],
    *,
    embed_fn: Optional[EmbedFn] = None,
) -> tuple[list[list[float]], str, str]:
    """批量计算文本稠密向量；未配置时返回 ([], '', '') 而不抛错。"""
    clean_texts = [str(t or "").strip()[:2000] for t in texts if str(t or "").strip()]
    if not clean_texts:
        return [], "", ""
    if embed_fn is not None:
        return embed_fn(clean_texts)

    cfg = load_effective_config()
    if not cfg.get("embedding_configured"):
        return [], "", ""

    provider = str(cfg.get("embedding_provider") or "")
    model = str(cfg.get("embedding_model") or "")
    base_url = str(cfg.get("embedding_base_url") or "").rstrip("/")
    api_key = str(cfg.get("embedding_api_key") or "")
    timeout = min(45, int(cfg.get("timeout") or 30))

    if provider == PROVIDER_GEMINI:
        from google import genai  # type: ignore

        client = genai.Client(api_key=api_key)
        vectors: list[list[float]] = []
        for i in range(0, len(clean_texts), 32):
            resp = client.models.embed_content(model=model, contents=clean_texts[i : i + 32])
            for e in getattr(resp, "embeddings", None) or []:
                vals = getattr(e, "values", None)
                if vals:
                    vectors.append([float(x) for x in vals])
        return vectors, provider, model

    url = base_url if base_url.endswith("/embeddings") else f"{base_url}/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    vectors = []
    for i in range(0, len(clean_texts), 32):
        r = requests.post(
            url,
            headers=headers,
            json={"model": model, "input": clean_texts[i : i + 32]},
            timeout=timeout,
        )
        r.raise_for_status()
        payload = r.json()
        rows = sorted(payload.get("data") or [], key=lambda x: int(x.get("index", 0)))
        for row in rows:
            emb = row.get("embedding")
            if isinstance(emb, list) and emb:
                vectors.append([float(x) for x in emb])
    return vectors, provider, model


def embed_pending_chunks(
    store: DataStore,
    *,
    chunk_ids: Optional[list[int]] = None,
    limit: int = 200,
    embed_fn: Optional[EmbedFn] = None,
) -> dict[str, Any]:
    """为尚未向量化的 intel_chunks 补充 L2 归一化 float32 BLOB 向量。"""
    if embed_fn is None and not load_effective_config().get("embedding_configured"):
        return {"embedded": 0, "skipped": True, "reason": "embedding_not_configured"}

    with store._connect() as conn:
        if chunk_ids:
            ph = ",".join("?" for _ in chunk_ids)
            rows = conn.execute(
                f"""
                SELECT c.id, c.title, c.content
                FROM intel_chunks c
                LEFT JOIN intel_embeddings e ON e.chunk_id = c.id
                WHERE c.id IN ({ph}) AND e.chunk_id IS NULL
                LIMIT ?
                """,
                [*chunk_ids, int(limit)],
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.content
                FROM intel_chunks c
                LEFT JOIN intel_embeddings e ON e.chunk_id = c.id
                WHERE e.chunk_id IS NULL
                ORDER BY c.id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()

    if not rows:
        return {"embedded": 0, "skipped": False}

    texts = [f"{r['title']}\n{r['content']}".strip()[:1600] for r in rows]
    try:
        vectors, provider, model = embed_texts(texts, embed_fn=embed_fn)
    except Exception as e:
        return {"embedded": 0, "skipped": False, "error": str(e)}

    saved = 0
    for row, vec in zip(rows, vectors):
        try:
            blob, dim = encode_embedding(vec)
            store.save_chunk_embedding(int(row["id"]), blob, dim, provider=provider, model=model)
            saved += 1
        except Exception:
            continue
    return {"embedded": saved, "provider": provider, "model": model}
