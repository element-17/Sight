"""
Sight 长期多目标情报库（Intelligence Vault）与 Write-time Hybrid RAG 服务包

按职责拆分为独立精简子模块：
  - tokenizer.py   中英文高信息量线索词元抽取
  - embeddings.py  可选 Gemini / OpenAI 兼容稠密向量客户端
  - indexer.py     增量 & 全量分块索引器（FTS5 触发器同步）
  - search.py      FTS5 + IDF 词元 + sqlite-vec/NumPy 三路 RRF 混合检索
  - shared.py      大 V 噪音过滤、语料 IDF 与跨实体向量聚合
  - evolution.py   Graphiti 风格双时态事实账本与活档案增量演化
  - collisions.py  OpenAleph / OpenCTI 风格四维自动撞库引擎
  - analytics.py   多目标对比矩阵、以人搜人（Lookalike）与真实图谱社区发现
"""
from app.services.intel.analytics import (
    build_entity_detail,
    compare_entities,
    detect_communities,
    find_similar_entities,
)
from app.services.intel.collisions import (
    enrich_collisions_with_names,
    run_all_collisions,
    run_entity_collisions,
)
from app.services.intel.embeddings import (
    EmbedFn,
    embed_pending_chunks,
    embed_texts,
    get_embedding_status,
)
from app.services.intel.evolution import (
    bootstrap_entities_from_profiles,
    evolve_entity_from_snapshots,
    sync_session_to_entity,
)
from app.services.intel.indexer import (
    index_account_snapshots,
    index_agent_session,
    index_entity,
    index_entity_claims,
    index_social_nodes,
    rebuild_full_index,
)
from app.services.intel.search import hybrid_search
from app.services.intel.tokenizer import extract_salient_tokens

__all__ = [
    "EmbedFn",
    "bootstrap_entities_from_profiles",
    "build_entity_detail",
    "compare_entities",
    "detect_communities",
    "embed_pending_chunks",
    "embed_texts",
    "enrich_collisions_with_names",
    "evolve_entity_from_snapshots",
    "extract_salient_tokens",
    "find_similar_entities",
    "get_embedding_status",
    "hybrid_search",
    "index_account_snapshots",
    "index_agent_session",
    "index_entity",
    "index_entity_claims",
    "index_social_nodes",
    "rebuild_full_index",
    "run_all_collisions",
    "run_entity_collisions",
    "sync_session_to_entity",
]
