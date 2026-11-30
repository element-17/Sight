"""
人脸特征向量管理、相似度检索与社交关系推理服务

核心职责：
1. 向量编解码与双后端相似度引擎：
   - 统一使用 L2 归一化 little-endian float32 BLOB 存储（512 维仅 2 KB/张）。
   - 已安装 numpy 时自动使用 BLAS 矩阵乘法 (Q @ C.T)；未安装时无缝回退纯 Python 精确实现。
   - 预留 VectorIndexBackend 协议，后续人脸数超过 5 万可零侵入挂载 usearch/hnswlib/faiss。
2. 可插拔 CV 提取接口（FaceExtractor）：
   - 解耦视觉推理依赖（InsightFace / ONNX / 远程推理服务均可注册接入），复用 media_fetcher 防盗链拉图。
3. 主脸标定与社交关系推理：
   - 自动区分「本人一致（face_same）」与「合照同框（co_appear）」两类语义边。
   - 支持按 k-hop 附近节点、指定图谱或全库范围执行比对，并将带证据的关系边写回 social_edges。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
import operator
import struct
import threading
from typing import Any, Callable, Optional, Protocol, Sequence

from app.data.graph_store import VALID_MEDIA_TYPES, normalize_edge_endpoints
from app.data.store import DataStore

try:
    import numpy as _np  # type: ignore

    HAS_NUMPY = True
except ImportError:  # pragma: no cover - 无 numpy 环境自动回退纯 Python
    _np = None
    HAS_NUMPY = False


DEFAULT_SAME_THRESHOLD = 0.50
DEFAULT_COAPPEAR_THRESHOLD = 0.45
PRIMARY_CLUSTER_THRESHOLD = 0.48


class ExtractorNotConfiguredError(RuntimeError):
    """尚未注册 CV 人脸特征提取器时抛出。"""


# ==================== 向量编解码 ====================


def compute_media_hash(
    media_url: str = "",
    content_bytes: Optional[bytes] = None,
) -> str:
    """为源媒体生成稳定去重哈希（优先内容 SHA256，其次 URL SHA256）。"""
    if content_bytes:
        return hashlib.sha256(content_bytes).hexdigest()[:32]
    norm = str(media_url or "").strip()
    if not norm:
        raise ValueError("media_hash、media_url 或图片内容至少需提供一项")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def encode_embedding(vector: Sequence[float]) -> tuple[bytes, int]:
    """
    将特征向量校验、L2 归一化并编码为 little-endian float32 字节流。
    与 numpy.asarray(v, dtype='<f4').tobytes() 字节级完全等价。
    """
    if HAS_NUMPY and hasattr(vector, "__array__"):
        arr = _np.asarray(vector, dtype=_np.float64).reshape(-1)
        dim = int(arr.size)
        if dim == 0:
            raise ValueError("特征向量不能为空")
        if not bool(_np.all(_np.isfinite(arr))):
            raise ValueError("特征向量包含 NaN 或 Inf")
        norm = float(_np.linalg.norm(arr))
        if norm <= 1e-12:
            raise ValueError("特征向量范数为 0，无法归一化")
        unit = (arr / norm).astype("<f4")
        return unit.tobytes(), dim

    values: list[float] = []
    sq_sum = 0.0
    for x in vector:
        fx = float(x)
        if not math.isfinite(fx):
            raise ValueError("特征向量包含 NaN 或 Inf")
        values.append(fx)
        sq_sum += fx * fx

    dim = len(values)
    if dim == 0:
        raise ValueError("特征向量不能为空")
    norm = math.sqrt(sq_sum)
    if norm <= 1e-12:
        raise ValueError("特征向量范数为 0，无法归一化")

    inv = 1.0 / norm
    normed = [v * inv for v in values]
    blob = struct.pack(f"<{dim}f", *normed)
    return blob, dim


def decode_embedding(blob: bytes, dim: Optional[int] = None) -> list[float]:
    """将 little-endian float32 BLOB 解码为 Python float 列表。"""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise ValueError("embedding 必须是字节流")
    raw = bytes(blob)
    if len(raw) == 0 or len(raw) % 4 != 0:
        raise ValueError(f"非法 float32 向量长度: {len(raw)} bytes")
    actual_dim = len(raw) // 4
    if dim is not None and actual_dim != int(dim):
        raise ValueError(f"向量维度不匹配: 期望 {dim}，实际 {actual_dim}")
    return list(struct.unpack(f"<{actual_dim}f", raw))


# ==================== 向量相似度检索后端（预留 ANN 扩展点） ====================


class VectorIndexBackend(Protocol):
    """向量相似度检索后端协议（默认精确检索，可扩展 HNSW / FAISS / usearch）。"""

    backend_name: str

    def similarity_matrix(
        self,
        query_blobs: list[bytes],
        candidate_blobs: list[bytes],
        dim: int,
    ) -> list[list[float]]: ...


class ExactVectorIndex:
    """精确余弦相似度引擎：优先 NumPy BLAS 矩阵乘，缺省退化纯 Python 点积。"""

    def __init__(self, *, force_pure_python: bool = False):
        self._use_numpy = HAS_NUMPY and not force_pure_python

    @property
    def backend_name(self) -> str:
        return "numpy" if self._use_numpy else "pure_python"

    def similarity_matrix(
        self,
        query_blobs: list[bytes],
        candidate_blobs: list[bytes],
        dim: int,
    ) -> list[list[float]]:
        if not query_blobs or not candidate_blobs:
            return []
        expected_bytes = int(dim) * 4
        if self._use_numpy:
            q_mat = _np.frombuffer(b"".join(query_blobs), dtype="<f4").reshape(
                len(query_blobs), int(dim)
            )
            c_mat = _np.frombuffer(b"".join(candidate_blobs), dtype="<f4").reshape(
                len(candidate_blobs), int(dim)
            )
            sims = _np.clip(q_mat @ c_mat.T, -1.0, 1.0)
            return sims.tolist()

        fmt = f"<{int(dim)}f"
        q_vecs = [
            struct.unpack(fmt, b)
            for b in query_blobs
            if len(b) == expected_bytes
        ]
        c_vecs = [
            struct.unpack(fmt, b)
            for b in candidate_blobs
            if len(b) == expected_bytes
        ]
        if len(q_vecs) != len(query_blobs) or len(c_vecs) != len(candidate_blobs):
            raise ValueError(f"存在与声明维度 {dim} 不符的向量字节流")

        mul = operator.mul
        matrix: list[list[float]] = []
        for q in q_vecs:
            row: list[float] = []
            for c in c_vecs:
                dot = sum(map(mul, q, c))
                if dot > 1.0:
                    dot = 1.0
                elif dot < -1.0:
                    dot = -1.0
                row.append(dot)
            matrix.append(row)
        return matrix


# ==================== 可插拔 CV 人脸特征提取器协议 ====================


@dataclass
class DetectedFace:
    """单张检测出的人脸及其特征向量。"""

    embedding: Sequence[float]
    bbox: list[float] = field(default_factory=list)  # [x1, y1, x2, y2]
    det_score: float = 1.0
    quality_score: float = 1.0
    face_index: int = 0
    face_count: int = 1
    meta: dict[str, Any] = field(default_factory=dict)


class FaceExtractor(Protocol):
    """
    可插拔 CV 人脸提取器接口。
    外部可基于 InsightFace / ONNXRuntime / 本地微服务实现本协议并通过 register_face_extractor 注册。
    """

    model_ver: str

    def extract_from_bytes(self, image_bytes: bytes) -> list[DetectedFace]: ...


_extractor_lock = threading.Lock()
_registered_extractor: Optional[FaceExtractor] = None


def register_face_extractor(extractor: FaceExtractor) -> None:
    """注册全局 CV 人脸提取器实现。"""
    global _registered_extractor
    with _extractor_lock:
        _registered_extractor = extractor


def unregister_face_extractor() -> None:
    """注销当前 CV 人脸提取器（主要用于测试或热切换）。"""
    global _registered_extractor
    with _extractor_lock:
        _registered_extractor = None


def get_face_extractor() -> Optional[FaceExtractor]:
    with _extractor_lock:
        return _registered_extractor


def get_vector_backend_name() -> str:
    return "numpy" if HAS_NUMPY else "pure_python"


# ==================== 主脸标定与关系语义判定 ====================


def _face_quality_weight(face: dict[str, Any]) -> float:
    mtype = str(face.get("media_type") or "other")
    fcount = max(1, int(face.get("face_count") or 1))
    det = max(0.05, min(1.0, float(face.get("det_score") or 1.0)))
    qual = max(0.05, min(1.0, float(face.get("quality_score") or 1.0)))
    if mtype == "avatar" and fcount == 1:
        base = 1.6
    elif fcount == 1:
        base = 1.1
    elif mtype == "avatar":
        base = 0.8
    else:
        base = 0.45
    return base * det * qual


def _is_self_candidate(face: dict[str, Any], node_has_primary: bool) -> bool:
    """判断一条人脸记录是否代表该账号本人（用于区分 face_same 与 co_appear）。"""
    if face.get("is_primary"):
        return True
    if node_has_primary:
        return False
    return max(1, int(face.get("face_count") or 1)) == 1


def _classify_pair_relation(
    face_a: dict[str, Any],
    face_b: dict[str, Any],
    similarity: float,
    *,
    a_has_primary: bool,
    b_has_primary: bool,
    same_threshold: float,
    coappear_threshold: float,
) -> Optional[tuple[str, str]]:
    """
    判断一对匹配人脸对应的关系类型与可解释理由：
      - face_same : 双方均代表账号本人（主脸或单人照）且相似度 >= same_threshold
      - co_appear : 至少一方来自多人合照/非主脸且相似度 >= coappear_threshold
    """
    a_self = _is_self_candidate(face_a, a_has_primary)
    b_self = _is_self_candidate(face_b, b_has_primary)
    a_group = max(1, int(face_a.get("face_count") or 1)) > 1
    b_group = max(1, int(face_b.get("face_count") or 1)) > 1

    if a_self and b_self:
        if similarity >= same_threshold:
            if a_group or b_group:
                return "face_same", "主脸跨账号高度相似（含合照验证）"
            return "face_same", "双方本人主脸/单人照高度相似"
        return None

    if similarity >= coappear_threshold:
        if a_self and not b_self:
            return "co_appear", "对方合照/非主脸中出现本账号本人"
        if b_self and not a_self:
            return "co_appear", "本账号合照/非主脸中出现对方本人"
        return "co_appear", "双方多人合照中出现同一张关联人脸"
    return None


# ==================== 核心人脸图谱服务 ====================


class FaceGraphService:
    """封装人脸特征入库、主脸标定、k-hop/全图/全局比对与关系建边。"""

    def __init__(
        self,
        store: DataStore,
        index: Optional[VectorIndexBackend] = None,
    ):
        self._store = store
        self._index: VectorIndexBackend = index or ExactVectorIndex()

    @property
    def backend_name(self) -> str:
        return self._index.backend_name

    # ---- 特征写入与主脸标定 ----

    def ingest_embeddings(
        self,
        items: list[dict[str, Any]],
        *,
        refresh_primary: bool = True,
    ) -> list[dict[str, Any]]:
        """
        批量写入人脸特征向量（自动 L2 归一化 + 幂等去重）。

        每条 item 支持字段：
          - node_id (必填，如 "douyin:12345")；或提供 platform + uid
          - embedding (必填，浮点列表)
          - media_hash (可选，默认按 media_url 计算)
          - media_url / media_type / face_index / face_count / is_primary
          - bbox / det_score / quality_score / model_ver / meta
          - node (可选节点元信息字典，存在时同步 upsert 到 social_nodes)
        """
        saved: list[dict[str, Any]] = []
        touched_pairs: set[tuple[str, str]] = set()

        for raw in items:
            if not isinstance(raw, dict):
                raise ValueError("人脸条目必须为 JSON 对象")
            node_id = str(raw.get("node_id") or "").strip()
            if not node_id:
                plat = str(raw.get("platform") or "").strip()
                uid = str(raw.get("uid") or "").strip()
                if plat and uid:
                    node_id = f"{plat}:{uid}"
            if not node_id or node_id == "keyword":
                raise ValueError("缺少合法的 node_id（格式如 platform:uid）")

            # 可选同步节点信息，确保 social_nodes 中存在该节点
            node_meta = raw.get("node")
            if isinstance(node_meta, dict):
                node_payload = dict(node_meta)
                node_payload.setdefault("id", node_id)
                self._store.upsert_social_node(node_payload)
            elif ":" in node_id and self._store.get_social_node(node_id) is None:
                plat, uid = node_id.split(":", 1)
                self._store.upsert_social_node(
                    {
                        "id": node_id,
                        "platform": plat,
                        "uid": uid,
                        "nickname": str(raw.get("nickname") or ""),
                        "avatarUrl": str(raw.get("media_url") or "")
                        if raw.get("media_type") == "avatar"
                        else "",
                    }
                )

            vec = raw.get("embedding")
            if not isinstance(vec, (list, tuple)) and not hasattr(vec, "__array__"):
                raise ValueError(f"节点 {node_id} 缺少合法的 embedding 数组")
            blob, dim = encode_embedding(vec)

            media_url = str(raw.get("media_url") or "").strip()
            media_hash = str(raw.get("media_hash") or "").strip()
            if not media_hash:
                media_hash = compute_media_hash(media_url=media_url or f"{node_id}:{raw.get('face_index', 0)}")

            media_type = str(raw.get("media_type") or "avatar").strip().lower()
            if media_type not in VALID_MEDIA_TYPES:
                media_type = "other"
            model_ver = str(raw.get("model_ver") or "default").strip() or "default"
            face_index = max(0, int(raw.get("face_index") or 0))
            face_count = max(1, int(raw.get("face_count") or 1))
            explicit_primary = bool(raw.get("is_primary"))
            bbox = raw.get("bbox") if isinstance(raw.get("bbox"), list) else []
            det_score = float(raw.get("det_score", 1.0))
            quality_score = float(raw.get("quality_score", 1.0))
            meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
            crop_id = str(raw.get("crop_id") or meta.get("crop_id") or "").strip()

            rec = self._store.upsert_face_embedding(
                node_id=node_id,
                media_hash=media_hash,
                embedding_blob=blob,
                dim=dim,
                media_url=media_url,
                media_type=media_type,
                face_index=face_index,
                face_count=face_count,
                is_primary=explicit_primary,
                bbox=bbox,
                det_score=det_score,
                quality_score=quality_score,
                model_ver=model_ver,
                crop_id=crop_id,
                meta=meta,
            )
            saved.append(rec)
            if not explicit_primary:
                touched_pairs.add((node_id, model_ver))

        if refresh_primary:
            for nid, mver in touched_pairs:
                self.refresh_primary_faces(nid, model_ver=mver)

        # 回读最新的 primary 状态
        if saved and refresh_primary:
            refreshed = []
            for rec in saved:
                latest = self._store.get_face_embedding(int(rec["id"]), include_blob=False)
                refreshed.append(latest or rec)
            return refreshed
        return saved

    def refresh_primary_faces(
        self,
        node_id: str,
        *,
        model_ver: Optional[str] = None,
        cluster_threshold: float = PRIMARY_CLUSTER_THRESHOLD,
    ) -> list[int]:
        """
        为指定节点自动标定「账号本人主脸」：
        - 按 (model_ver, dim) 分组聚类；
        - 结合头像/单人照/清晰度权重选出最高支持度簇作为主脸簇；
        - 多人合照中的路人/好友不会被误标为主脸，便于后续正确推导 co_appear 边。
        """
        rows = self._store.list_face_embeddings(
            node_id=node_id,
            model_ver=model_ver,
            include_blob=True,
        )
        if not rows:
            return []

        groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault((r["model_ver"], int(r["dim"])), []).append(r)

        all_primary_ids: list[int] = []
        for (mver, dim), group in groups.items():
            # 若仅有单张脸：仅当单人照或头像时标为主脸（多人合照单张样本无法确定谁是号主）
            if len(group) == 1:
                only = group[0]
                primary_ids = (
                    [int(only["id"])]
                    if (
                        only.get("is_primary")
                        or int(only.get("face_count") or 1) == 1
                    )
                    else []
                )
                self._store.update_face_primary_flags(node_id, primary_ids, model_ver=mver)
                all_primary_ids.extend(primary_ids)
                continue

            blobs = [bytes(r["embedding"]) for r in group]
            sim_mat = self._index.similarity_matrix(blobs, blobs, dim)
            n = len(group)
            weights = [_face_quality_weight(r) for r in group]

            # 构建相似度连通分量（聚类）
            visited = [False] * n
            clusters: list[list[int]] = []
            for i in range(n):
                if visited[i]:
                    continue
                comp: list[int] = []
                stack = [i]
                visited[i] = True
                while stack:
                    cur = stack.pop()
                    comp.append(cur)
                    for j in range(n):
                        if not visited[j] and sim_mat[cur][j] >= cluster_threshold:
                            visited[j] = True
                            stack.append(j)
                clusters.append(comp)

            # 只允许包含至少一张单人照/显式主脸/或跨多张独立媒体重复出现的人脸簇成为主脸簇
            best_cluster: list[int] = []
            best_score = -1.0
            for comp in clusters:
                distinct_media = {group[idx]["media_hash"] for idx in comp}
                has_solo = any(int(group[idx].get("face_count") or 1) == 1 for idx in comp)
                has_explicit = any(bool(group[idx].get("is_primary")) for idx in comp)
                if not (has_solo or has_explicit or len(distinct_media) >= 2):
                    continue
                score = sum(weights[idx] for idx in comp) + 0.5 * max(0, len(distinct_media) - 1)
                if has_explicit:
                    score += 3.0
                if score > best_score:
                    best_score = score
                    best_cluster = comp

            primary_ids = [int(group[idx]["id"]) for idx in best_cluster]
            self._store.update_face_primary_flags(node_id, primary_ids, model_ver=mver)
            all_primary_ids.extend(primary_ids)

        return all_primary_ids

    # ---- 可插拔 CV 提取编排 ----

    def extract_node_media(
        self,
        node_id: str,
        *,
        media_items: Optional[list[dict[str, Any]]] = None,
        extractor: Optional[FaceExtractor] = None,
        skip_existing: bool = True,
        refresh_primary: bool = True,
        auto_match: bool = False,
        match_kwargs: Optional[dict[str, Any]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """
        复用 media_fetcher 下载节点图片（或视频），并调用已注册的 FaceExtractor 提取人脸向量入库。
        若 media_items 为空，则自动尝试提取该节点在 social_nodes 中登记的头像。
        """
        ext = extractor or get_face_extractor()
        if ext is None:
            raise ExtractorNotConfiguredError(
                "尚未注册 CV 人脸提取器（请先通过 register_face_extractor() 注册，"
                "或直接使用 POST /api/face/embeddings 写入外部提取的特征向量）"
            )

        nid = str(node_id or "").strip()
        if not nid or ":" not in nid:
            raise ValueError("node_id 格式无效，应为 platform:uid")
        platform = nid.split(":", 1)[0]

        items = list(media_items or [])
        if not items:
            node = self._store.get_social_node(nid)
            avatar = str((node or {}).get("avatar_url") or "").strip()
            if avatar:
                items = [{"url": avatar, "media_type": "avatar"}]
        if not items:
            return {
                "node_id": nid,
                "model_ver": ext.model_ver,
                "processed_media": 0,
                "skipped_media": 0,
                "extracted_faces": 0,
                "faces": [],
                "errors": ["未提供待提取图片且该节点无头像 URL"],
            }

        import inspect
        from app.services.media_fetcher import download_media

        existing_hashes = (
            self._store.get_existing_face_media_hashes(nid, model_ver=ext.model_ver)
            if skip_existing
            else set()
        )
        sig_params = inspect.signature(ext.extract_from_bytes).parameters
        supports_hash_arg = "media_hash" in sig_params

        ingest_payloads: list[dict[str, Any]] = []
        errors: list[str] = []
        processed = 0
        skipped = 0
        cancelled = False

        for item in items:
            if cancel_check and cancel_check():
                cancelled = True
                break
            url = str((item or {}).get("url") or (item or {}).get("media_url") or "").strip()
            mtype = str((item or {}).get("media_type") or "post").strip().lower()
            kind = "video" if str((item or {}).get("kind") or "").lower() == "video" else "image"
            meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
            if not url:
                continue

            url_hash = compute_media_hash(media_url=url)
            if skip_existing and url_hash in existing_hashes:
                skipped += 1
                continue

            try:
                cached = download_media(url, platform=platform, kind=kind)
                if kind == "video":
                    vid_fn = getattr(ext, "extract_from_video_path", None)
                    if vid_fn is None:
                        continue
                    mhash = url_hash
                    if skip_existing and mhash in existing_hashes:
                        skipped += 1
                        continue
                    detected = vid_fn(cached.path, media_hash=mhash) or []
                    mtype = "frame"
                else:
                    img_bytes = cached.read_bytes()
                    mhash = compute_media_hash(media_url=url, content_bytes=img_bytes)
                    if skip_existing and mhash in existing_hashes:
                        skipped += 1
                        continue
                    if supports_hash_arg:
                        detected = ext.extract_from_bytes(img_bytes, media_hash=mhash) or []
                    else:
                        detected = ext.extract_from_bytes(img_bytes) or []
                processed += 1
                total = len(detected)
                for idx, face in enumerate(detected):
                    merged_meta = {**meta, **(face.meta or {})}
                    ingest_payloads.append(
                        {
                            "node_id": nid,
                            "media_hash": mhash,
                            "media_url": url,
                            "media_type": mtype,
                            "face_index": face.face_index if face.face_index is not None else idx,
                            "face_count": max(total, int(face.face_count or 1)),
                            "bbox": list(face.bbox or []),
                            "det_score": float(face.det_score),
                            "quality_score": float(face.quality_score),
                            "model_ver": ext.model_ver,
                            "crop_id": str(merged_meta.get("crop_id") or ""),
                            "embedding": face.embedding,
                            "meta": merged_meta,
                        }
                    )
                existing_hashes.add(mhash)
                existing_hashes.add(url_hash)
            except Exception as e:
                errors.append(f"{url[:80]}: {e}")

        saved = (
            self.ingest_embeddings(ingest_payloads, refresh_primary=refresh_primary)
            if ingest_payloads
            else []
        )
        result: dict[str, Any] = {
            "node_id": nid,
            "model_ver": ext.model_ver,
            "processed_media": processed,
            "skipped_media": skipped,
            "extracted_faces": len(saved),
            "faces": saved,
            "errors": errors,
            "cancelled": cancelled,
        }
        if auto_match and saved and not cancelled:
            mk = dict(match_kwargs or {})
            mk.setdefault("model_ver", ext.model_ver)
            result["match_result"] = self.match_node_faces(nid, **mk)
        return result

    # ---- 向量相似度搜索（以脸搜人） ----

    def search_similar_faces(
        self,
        query_embedding: Sequence[float],
        *,
        model_ver: str = "default",
        graph_id: Optional[int] = None,
        node_ids: Optional[list[str]] = None,
        exclude_node_ids: Optional[list[str]] = None,
        min_similarity: float = DEFAULT_COAPPEAR_THRESHOLD,
        top_k: int = 20,
    ) -> dict[str, Any]:
        """在指定节点范围/图谱/全库内，按余弦相似度检索最接近的 Top-K 人脸记录。"""
        q_blob, q_dim = encode_embedding(query_embedding)
        candidates = self._store.list_face_embeddings(
            node_ids=node_ids,
            graph_id=graph_id,
            model_ver=model_ver,
            include_blob=True,
            limit=50000,
        )
        exclude_set = set(exclude_node_ids or [])
        filtered = [
            c
            for c in candidates
            if int(c["dim"]) == q_dim and c["node_id"] not in exclude_set
        ]
        if not filtered:
            return {
                "backend": self.backend_name,
                "model_ver": model_ver,
                "dim": q_dim,
                "scanned_faces": 0,
                "hits": [],
            }

        c_blobs = [bytes(c["embedding"]) for c in filtered]
        sims = self._index.similarity_matrix([q_blob], c_blobs, q_dim)[0]

        hits: list[dict[str, Any]] = []
        for c, sim in zip(filtered, sims):
            if sim < float(min_similarity):
                continue
            item = {k: v for k, v in c.items() if k != "embedding"}
            item["similarity"] = round(float(sim), 4)
            hits.append(item)

        hits.sort(key=lambda x: (-x["similarity"], x["id"]))
        hits = hits[: max(1, int(top_k))]

        # 补充节点信息（昵称/平台）
        hit_nids = sorted({h["node_id"] for h in hits})
        node_info = {
            nid: self._store.get_social_node(nid)
            for nid in hit_nids
        }
        for h in hits:
            node = node_info.get(h["node_id"])
            if node:
                h["node"] = {
                    "id": node["node_id"],
                    "platform": node["platform"],
                    "uid": node["uid"],
                    "nickname": node["nickname"],
                    "avatarUrl": node["avatarUrl"],
                }

        return {
            "backend": self.backend_name,
            "model_ver": model_ver,
            "dim": q_dim,
            "scanned_faces": len(filtered),
            "hits": hits,
        }

    # ---- 核心推理：节点与附近节点 / 图谱 / 全局比对并建边 ----

    def match_node_faces(
        self,
        node_id: str,
        *,
        scope: str = "neighbors",
        hops: int = 2,
        graph_id: Optional[int] = None,
        candidate_node_ids: Optional[list[str]] = None,
        model_ver: Optional[str] = None,
        same_threshold: float = DEFAULT_SAME_THRESHOLD,
        coappear_threshold: float = DEFAULT_COAPPEAR_THRESHOLD,
        persist_edges: bool = True,
        neighbor_limit: int = 1000,
    ) -> dict[str, Any]:
        """
        将目标节点的人脸特征与候选节点进行批量矩阵比对，推导 face_same / co_appear 关系边。

        scope:
          - "neighbors" : 与目标节点 1..hops 跳内的附近节点比对（索引 BFS，最快最聚焦）
          - "graph"     : 与指定 graph_id 内的所有其他节点比对
          - "global"    : 与全库所有已有人脸数据的其他节点比对
          - "custom"    : 仅与 candidate_node_ids 列表比对
        """
        root = str(node_id or "").strip()
        if not root:
            raise ValueError("缺少 node_id")

        query_faces = self._store.list_face_embeddings(
            node_id=root,
            model_ver=model_ver,
            include_blob=True,
        )
        if not query_faces:
            return {
                "node_id": root,
                "scope": scope,
                "hops": hops,
                "backend": self.backend_name,
                "query_faces": 0,
                "candidate_nodes": 0,
                "candidate_faces": 0,
                "discovered_edges": [],
                "message": "该节点尚未录入人脸特征向量",
            }

        hop_map: dict[str, int] = {}
        cand_ids: Optional[list[str]] = None

        if scope == "custom" or candidate_node_ids is not None:
            cand_ids = [nid for nid in (candidate_node_ids or []) if nid and nid != root]
        elif scope == "neighbors":
            nb_list = self._store.get_k_hop_neighbors(
                root,
                max_hops=hops,
                graph_id=graph_id,
                limit=neighbor_limit,
            )
            hop_map = {item["node_id"]: int(item["hop"]) for item in nb_list}
            cand_ids = [item["node_id"] for item in nb_list]
        elif scope == "graph":
            if graph_id is None:
                raise ValueError("scope='graph' 时必须提供 graph_id")
            cand_ids = [nid for nid in self._store.get_graph_node_ids(graph_id) if nid != root]
            # 附带计算图内邻近跳数，丰富证据展示
            nb_list = self._store.get_k_hop_neighbors(
                root, max_hops=max(2, hops), graph_id=graph_id, limit=neighbor_limit
            )
            hop_map = {item["node_id"]: int(item["hop"]) for item in nb_list}
        elif scope == "global":
            cand_ids = None
            nb_list = self._store.get_k_hop_neighbors(
                root, max_hops=max(2, hops), graph_id=graph_id, limit=neighbor_limit
            )
            hop_map = {item["node_id"]: int(item["hop"]) for item in nb_list}
        else:
            raise ValueError(f"不支持的比对范围 scope: {scope}")

        if cand_ids is not None and not cand_ids:
            return {
                "node_id": root,
                "scope": scope,
                "hops": hops,
                "backend": self.backend_name,
                "query_faces": len(query_faces),
                "candidate_nodes": 0,
                "candidate_faces": 0,
                "discovered_edges": [],
                "message": "比对范围内没有其他候选节点",
            }

        cand_faces = self._store.list_face_embeddings(
            node_ids=cand_ids,
            model_ver=model_ver,
            include_blob=True,
            limit=50000,
        )
        cand_faces = [f for f in cand_faces if f["node_id"] != root]

        if not cand_faces:
            return {
                "node_id": root,
                "scope": scope,
                "hops": hops,
                "backend": self.backend_name,
                "query_faces": len(query_faces),
                "candidate_nodes": len(cand_ids) if cand_ids is not None else 0,
                "candidate_faces": 0,
                "discovered_edges": [],
                "message": "候选节点均尚未录入人脸特征向量",
            }

        discovered = self._compute_pairwise_relations(
            query_faces,
            cand_faces,
            hop_lookup={(root, k): v for k, v in hop_map.items()},
            same_threshold=same_threshold,
            coappear_threshold=coappear_threshold,
            persist_edges=persist_edges,
        )
        cand_node_cnt = len({f["node_id"] for f in cand_faces})
        return {
            "node_id": root,
            "scope": scope,
            "hops": hops,
            "backend": self.backend_name,
            "query_faces": len(query_faces),
            "candidate_nodes": cand_node_cnt,
            "candidate_faces": len(cand_faces),
            "discovered_edges": discovered,
        }

    def match_graph_faces(
        self,
        graph_id: int,
        *,
        model_ver: Optional[str] = None,
        same_threshold: float = DEFAULT_SAME_THRESHOLD,
        coappear_threshold: float = DEFAULT_COAPPEAR_THRESHOLD,
        persist_edges: bool = True,
    ) -> dict[str, Any]:
        """对整张图谱中全部已有人脸数据的节点做批量矩阵两两比对并建边。"""
        faces = self._store.list_face_embeddings(
            graph_id=graph_id,
            model_ver=model_ver,
            include_blob=True,
            limit=50000,
        )
        distinct_nodes = sorted({f["node_id"] for f in faces})
        if len(distinct_nodes) < 2:
            return {
                "graph_id": int(graph_id),
                "backend": self.backend_name,
                "nodes_with_faces": len(distinct_nodes),
                "scanned_faces": len(faces),
                "discovered_edges": [],
                "message": "图内已录入人脸特征的节点不足 2 个，无法比对",
            }

        discovered = self._compute_pairwise_relations(
            faces,
            faces,
            hop_lookup={},
            same_threshold=same_threshold,
            coappear_threshold=coappear_threshold,
            persist_edges=persist_edges,
            symmetric_self_compare=True,
        )
        return {
            "graph_id": int(graph_id),
            "backend": self.backend_name,
            "nodes_with_faces": len(distinct_nodes),
            "scanned_faces": len(faces),
            "discovered_edges": discovered,
        }

    # ---- 内部批量矩阵推理与边聚合 ----

    def _compute_pairwise_relations(
        self,
        left_faces: list[dict[str, Any]],
        right_faces: list[dict[str, Any]],
        *,
        hop_lookup: dict[tuple[str, str], int],
        same_threshold: float,
        coappear_threshold: float,
        persist_edges: bool,
        symmetric_self_compare: bool = False,
    ) -> list[dict[str, Any]]:
        # 统计各节点是否存在明确主脸
        node_has_primary: dict[str, bool] = {}
        for f in left_faces:
            if f.get("is_primary"):
                node_has_primary[f["node_id"]] = True
            else:
                node_has_primary.setdefault(f["node_id"], False)
        for f in right_faces:
            if f.get("is_primary"):
                node_has_primary[f["node_id"]] = True
            else:
                node_has_primary.setdefault(f["node_id"], False)

        # 按 (model_ver, dim) 分组，防止不同模型或不同维度向量混比
        left_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        right_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for f in left_faces:
            left_groups.setdefault((f["model_ver"], int(f["dim"])), []).append(f)
        for f in right_faces:
            right_groups.setdefault((f["model_ver"], int(f["dim"])), []).append(f)

        # pair_key = (norm_src, norm_dst) -> {"face_same": [...], "co_appear": [...]}
        pair_hits: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
        min_gate = min(float(same_threshold), float(coappear_threshold))

        for key, lg in left_groups.items():
            rg = right_groups.get(key)
            if not rg:
                continue
            mver, dim = key
            l_blobs = [bytes(f["embedding"]) for f in lg]
            r_blobs = [bytes(f["embedding"]) for f in rg]
            sim_mat = self._index.similarity_matrix(l_blobs, r_blobs, dim)

            for i, fa in enumerate(lg):
                na = fa["node_id"]
                a_prim = node_has_primary.get(na, False)
                row_sims = sim_mat[i]
                j_start = i + 1 if symmetric_self_compare else 0
                for j in range(j_start, len(rg)):
                    fb = rg[j]
                    nb = fb["node_id"]
                    if na == nb:
                        continue
                    sim = float(row_sims[j])
                    if sim < min_gate:
                        continue
                    verdict = _classify_pair_relation(
                        fa,
                        fb,
                        sim,
                        a_has_primary=a_prim,
                        b_has_primary=node_has_primary.get(nb, False),
                        same_threshold=same_threshold,
                        coappear_threshold=coappear_threshold,
                    )
                    if verdict is None:
                        continue
                    rel, reason = verdict
                    s, t = normalize_edge_endpoints(na, nb, rel)
                    # 按规范化端点顺序对齐 source / target 证据，避免前端展示左右错位
                    f_src, f_dst = (fa, fb) if s == na else (fb, fa)
                    bucket = pair_hits.setdefault((s, t), {"face_same": [], "co_appear": []})
                    bucket[rel].append(
                        {
                            "source_node": s,
                            "target_node": t,
                            "source_face_id": int(f_src["id"]),
                            "target_face_id": int(f_dst["id"]),
                            "similarity": round(sim, 4),
                            "model_ver": mver,
                            "reason": reason,
                            "source_media_type": f_src["media_type"],
                            "target_media_type": f_dst["media_type"],
                            "source_media_url": f_src["media_url"],
                            "target_media_url": f_dst["media_url"],
                            "source_crop_id": str(f_src.get("crop_id") or ""),
                            "target_crop_id": str(f_dst.get("crop_id") or ""),
                            "source_crop_url": str(f_src.get("crop_url") or ""),
                            "target_crop_url": str(f_dst.get("crop_url") or ""),
                            "source_face_count": int(f_src["face_count"]),
                            "target_face_count": int(f_dst["face_count"]),
                        }
                    )

        discovered: list[dict[str, Any]] = []
        for (s, t), buckets in pair_hits.items():
            # 若同一对节点已判定为本人一致 (face_same)，合并证据不再重复建一条冗余 co_appear 边
            if buckets["face_same"]:
                rel = "face_same"
                matches = sorted(
                    buckets["face_same"] + buckets["co_appear"],
                    key=lambda m: -m["similarity"],
                )
            elif buckets["co_appear"]:
                rel = "co_appear"
                matches = sorted(buckets["co_appear"], key=lambda m: -m["similarity"])
            else:
                continue

            best = matches[0]
            confidence = round(float(best["similarity"]), 4)
            hop = hop_lookup.get((s, t)) or hop_lookup.get((t, s))
            evidence: dict[str, Any] = {
                "max_similarity": confidence,
                "match_count": len(matches),
                "model_ver": best["model_ver"],
                "reason": best["reason"],
                "matches": matches[:5],
            }
            if hop is not None:
                evidence["hop"] = hop

            if persist_edges:
                self._store.upsert_social_edge(
                    s,
                    t,
                    rel,
                    confidence=confidence,
                    evidence=evidence,
                )

            discovered.append(
                {
                    "source": s,
                    "target": t,
                    "relation": rel,
                    "confidence": confidence,
                    "evidence": evidence,
                }
            )

        discovered.sort(key=lambda e: (-float(e["confidence"]), e["source"], e["target"]))
        return discovered
