"""人脸特征向量、k-hop 附近节点查询与视觉关系推理 REST API 路由"""
from __future__ import annotations

from flask import request, send_file

from app.routes.common import _error, _result, bp, get_store
from app.services.face_extractor import (
    ensure_default_face_extractor,
    get_model_status,
    lookup_face_crop,
)
from app.services.face_pipeline import (
    get_face_scan_manager,
    scan_node_and_match,
    scan_nodes_and_match,
)
from app.services.face_service import (
    DEFAULT_COAPPEAR_THRESHOLD,
    DEFAULT_SAME_THRESHOLD,
    ExtractorNotConfiguredError,
    FaceGraphService,
    decode_embedding,
    get_face_extractor,
    get_vector_backend_name,
)
from app.services.social_expander import clamp_int


def _get_face_service() -> FaceGraphService:
    return FaceGraphService(get_store())


def _parse_optional_int(val) -> int | None:
    if val is None or str(val).strip() == "":
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _parse_float(val, default: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if val is None or str(val).strip() == "":
        return default
    try:
        num = float(val)
    except (ValueError, TypeError):
        return default
    return max(lo, min(hi, num))


# ==================== 状态与 k-hop 邻居查询 ====================


@bp.route("/face/status")
def face_status():
    """查询人脸向量引擎、可插拔 CV 提取器、ONNX 模型就绪态及规范化图谱表统计。"""
    ext = get_face_extractor()
    stats = get_store().get_face_store_stats()
    models = get_model_status()
    return _result(
        {
            "vector_backend": get_vector_backend_name(),
            "extractor_configured": ext is not None,
            "extractor_model_ver": ext.model_ver if ext is not None else "",
            "models": models,
            "stats": stats,
        }
    )


@bp.route("/face/crop/<crop_id>")
def face_crop_file(crop_id: str):
    """按严格 24 位十六进制 crop_id 安全提供已裁剪人像缩略图（零路径穿越）。"""
    path = lookup_face_crop(crop_id)
    if not path:
        return _error("人像缩略图不存在", http_status=404)
    resp = send_file(path, mimetype="image/jpeg", conditional=True)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@bp.route("/face/models/prepare", methods=["POST"])
def face_models_prepare():
    """显式预下载并预热本地 SCRFD-10GF + ArcFace ONNX 模型。"""
    ext = get_face_extractor() or ensure_default_face_extractor()
    if ext is None:
        return _error(
            "本地 CV 运行时未安装（请安装 numpy / opencv-python-headless / onnxruntime）",
            http_status=503,
        )
    try:
        prepare_fn = getattr(ext, "prepare", None)
        status = prepare_fn() if callable(prepare_fn) else get_model_status()
        return _result({"ready": True, "model_ver": ext.model_ver, "models": status})
    except Exception as e:
        return _error(f"准备视觉模型失败: {e}")


@bp.route("/face/scan/node", methods=["POST"])
def face_scan_node():
    """
    一键全自动流水线：
    自动拉取目标节点（及可选 k-hop 附近非大V节点）的头像与作品图片 → 本地 ONNX 提脸存人像 → 比对建边。
    默认 async=true 返回 job_id 供前端轮询进度；传 async=false 可同步返回完整结果。
    """
    body = request.get_json(force=True, silent=True) or {}
    node_id = str(body.get("node_id") or "").strip()
    if not node_id or ":" not in node_id:
        return _error("缺少合法的 node_id（格式如 platform:uid）", http_status=400)

    is_async = bool(body.get("async", True))
    scan_kwargs = {
        "graph_id": _parse_optional_int(body.get("graph_id")),
        "include_neighbors": bool(body.get("include_neighbors", True)),
        "neighbor_hops": clamp_int(body.get("neighbor_hops", 1), 1, 3, 1),
        "max_neighbor_nodes": clamp_int(body.get("max_neighbor_nodes", 6), 0, 20, 6),
        "skip_celebrity": bool(body.get("skip_celebrity", True)),
        "celebrity_fans_threshold": clamp_int(
            body.get("celebrity_fans_threshold", 10000), 100, 10**8, 10000
        ),
        "max_images_per_node": clamp_int(body.get("max_images_per_node", 10), 1, 30, 10),
        "include_videos": bool(body.get("include_videos", False)),
        "fetch_remote": bool(body.get("fetch_remote", True)),
        "refresh": bool(body.get("refresh", False)),
        "match_scope": str(body.get("match_scope") or "neighbors").strip(),
        "match_hops": clamp_int(body.get("match_hops", 2), 1, 4, 2),
        "same_threshold": _parse_float(body.get("same_threshold"), DEFAULT_SAME_THRESHOLD),
        "coappear_threshold": _parse_float(
            body.get("coappear_threshold"), DEFAULT_COAPPEAR_THRESHOLD
        ),
        "persist_edges": bool(body.get("persist_edges", True)),
    }

    if is_async:
        job = get_face_scan_manager().submit(get_store(), node_id, scan_kwargs)
        return _result(job)

    try:
        res = scan_node_and_match(get_store(), node_id, **scan_kwargs)
        return _result(res)
    except ExtractorNotConfiguredError as e:
        return _error(str(e), http_status=503)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"自动扫描与人脸比对失败: {e}")


@bp.route("/face/scan/batch", methods=["POST"])
def face_scan_batch():
    """
    批量自动收集人脸并比对流水线（支持传入框选的 node_ids，或传 graph_id 扫描全图非大V节点）。
    默认 async=true 返回 job_id 供前端通过 /face/scan/jobs/<job_id> 轮询进度。
    """
    body = request.get_json(force=True, silent=True) or {}
    raw_ids = body.get("node_ids")
    if raw_ids is not None and not isinstance(raw_ids, list):
        return _error("node_ids 必须为数组", http_status=400)
    graph_id = _parse_optional_int(body.get("graph_id"))
    if not raw_ids and graph_id is None:
        return _error("请提供待扫描的 node_ids 数组或合法的 graph_id", http_status=400)

    is_async = bool(body.get("async", True))
    scan_kwargs = {
        "graph_id": graph_id,
        "skip_celebrity": bool(body.get("skip_celebrity", not bool(raw_ids))),
        "celebrity_fans_threshold": clamp_int(
            body.get("celebrity_fans_threshold", 10000), 100, 10**8, 10000
        ),
        "max_nodes": clamp_int(body.get("max_nodes", 30), 1, 80, 30),
        "max_images_per_node": clamp_int(body.get("max_images_per_node", 8), 1, 30, 8),
        "include_videos": bool(body.get("include_videos", False)),
        "fetch_remote": bool(body.get("fetch_remote", True)),
        "refresh": bool(body.get("refresh", False)),
        "same_threshold": _parse_float(body.get("same_threshold"), DEFAULT_SAME_THRESHOLD),
        "coappear_threshold": _parse_float(
            body.get("coappear_threshold"), DEFAULT_COAPPEAR_THRESHOLD
        ),
        "persist_edges": bool(body.get("persist_edges", True)),
    }

    if is_async:
        job = get_face_scan_manager().submit_batch(get_store(), raw_ids, scan_kwargs)
        return _result(job)

    try:
        res = scan_nodes_and_match(get_store(), raw_ids, **scan_kwargs)
        return _result(res)
    except ExtractorNotConfiguredError as e:
        return _error(str(e), http_status=503)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"批量自动收集人脸与比对失败: {e}")


@bp.route("/face/scan/jobs/<job_id>")
def face_scan_job_status(job_id: str):
    """查询后台全自动人脸扫描任务进度与结果。"""
    job = get_face_scan_manager().get(job_id)
    if not job:
        return _error("扫描任务不存在或已过期", http_status=404)
    return _result(job)


@bp.route("/face/scan/jobs/<job_id>/cancel", methods=["POST"])
def face_scan_job_cancel(job_id: str):
    """协作中断指定的后台人脸扫描任务。"""
    job = get_face_scan_manager().cancel(job_id)
    if not job:
        return _error("扫描任务不存在或已过期", http_status=404)
    return _result(job)


@bp.route("/face/scan/cancel", methods=["POST"])
def face_scan_cancel():
    """批量协作中断后台人脸扫描任务（支持按 job_id / job_ids / graph_id 或中断全部进行中任务）。"""
    body = request.get_json(force=True, silent=True) or {}
    job_id = str(body.get("job_id") or "").strip()
    if job_id:
        job = get_face_scan_manager().cancel(job_id)
        if not job:
            return _error("扫描任务不存在或已过期", http_status=404)
        return _result({"cancelled": 1, "job_ids": [job_id], "job": job})

    raw_ids = body.get("job_ids")
    if raw_ids is not None and not isinstance(raw_ids, list):
        return _error("job_ids 必须为数组", http_status=400)
    graph_id = _parse_optional_int(body.get("graph_id"))
    res = get_face_scan_manager().cancel_active(graph_id=graph_id, job_ids=raw_ids)
    return _result(res)


@bp.route("/graph/neighbors")
def graph_neighbors():
    """基于 social_edges 索引查询指定节点的 k-hop 附近节点（可选限图谱/关系/方向）。"""
    node_id = request.args.get("node_id", "").strip()
    if not node_id:
        return _error("请提供 node_id（格式如 platform:uid）", http_status=400)
    hops = clamp_int(request.args.get("hops", 2), 1, 6, 2)
    limit = clamp_int(request.args.get("limit", 500), 1, 5000, 500)
    graph_id = _parse_optional_int(request.args.get("graph_id"))
    direction = request.args.get("direction", "both").strip() or "both"
    raw_rels = request.args.get("relations", "").strip()
    relations = [r.strip() for r in raw_rels.split(",") if r.strip()] or None

    neighbors = get_store().get_k_hop_neighbors(
        node_id,
        max_hops=hops,
        relations=relations,
        graph_id=graph_id,
        direction=direction,
        limit=limit,
    )
    return _result(
        {
            "node_id": node_id,
            "hops": hops,
            "graph_id": graph_id,
            "count": len(neighbors),
            "neighbors": neighbors,
        }
    )


# ==================== 人脸特征 CRUD ====================


@bp.route("/face/embeddings", methods=["POST"])
def face_embeddings_ingest():
    """
    写入一条或批量人脸特征向量（支持外部 CV 脚本/服务直接推送）。

    Body 支持：
      - 批量: {"items": [{node_id, embedding, media_url?, media_type?, face_index?, face_count?, ...}], "refresh_primary": true, "auto_match": false}
      - 单条: {node_id, embedding, ...}
    """
    body = request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return _error("请求体必须为 JSON 对象", http_status=400)

    if isinstance(body.get("items"), list):
        items = body["items"]
    elif "embedding" in body:
        items = [body]
    else:
        return _error("请提供 items 数组或单条 embedding 对象", http_status=400)

    if not items:
        return _error("待写入的人脸列表不能为空", http_status=400)
    if len(items) > 1000:
        return _error("单次最多批量写入 1000 条人脸特征", http_status=400)

    refresh_primary = bool(body.get("refresh_primary", True))
    auto_match = bool(body.get("auto_match", False))
    svc = _get_face_service()
    try:
        saved = svc.ingest_embeddings(items, refresh_primary=refresh_primary)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"写入人脸特征失败: {e}")

    payload: dict = {"saved_count": len(saved), "faces": saved}
    if auto_match and saved:
        scope = str(body.get("match_scope") or "neighbors").strip()
        hops = clamp_int(body.get("hops", 2), 1, 6, 2)
        graph_id = _parse_optional_int(body.get("graph_id"))
        same_th = _parse_float(body.get("same_threshold"), DEFAULT_SAME_THRESHOLD)
        co_th = _parse_float(body.get("coappear_threshold"), DEFAULT_COAPPEAR_THRESHOLD)
        touched_nodes = sorted({r["node_id"] for r in saved})
        match_edges = []
        for nid in touched_nodes:
            res = svc.match_node_faces(
                nid,
                scope=scope,
                hops=hops,
                graph_id=graph_id,
                same_threshold=same_th,
                coappear_threshold=co_th,
                persist_edges=True,
            )
            match_edges.extend(res.get("discovered_edges") or [])
        payload["discovered_edges"] = match_edges
    return _result(payload)


@bp.route("/face/embeddings")
def face_embeddings_list():
    """查询已存储的人脸特征元数据（可选按 node_id / graph_id / model_ver 过滤）。"""
    node_id = request.args.get("node_id", "").strip() or None
    graph_id = _parse_optional_int(request.args.get("graph_id"))
    model_ver = request.args.get("model_ver", "").strip() or None
    include_vec = request.args.get("include_vector", "").strip() in ("1", "true")
    limit = clamp_int(request.args.get("limit", 500), 1, 5000, 500)

    rows = get_store().list_face_embeddings(
        node_id=node_id,
        graph_id=graph_id,
        model_ver=model_ver,
        include_blob=include_vec,
        limit=limit,
    )
    if include_vec:
        for r in rows:
            blob = r.pop("embedding", None)
            if blob is not None:
                r["embedding"] = decode_embedding(bytes(blob), dim=int(r["dim"]))
    return _result({"count": len(rows), "faces": rows})


@bp.route("/face/embeddings/<int:face_id>", methods=["DELETE"])
def face_embeddings_delete(face_id: int):
    """删除单条人脸特征记录。"""
    if get_store().delete_face_embedding(face_id):
        return _result({"deleted": True, "id": face_id})
    return _error("人脸记录不存在", http_status=404)


# ==================== 可插拔 CV 提取 ====================


@bp.route("/face/extract", methods=["POST"])
def face_extract():
    """调用已注册的可插拔 FaceExtractor 为指定节点拉图提脸入库。"""
    body = request.get_json(force=True, silent=True) or {}
    node_id = str(body.get("node_id") or "").strip()
    if not node_id:
        return _error("缺少 node_id", http_status=400)
    media_items = body.get("media_items")
    if media_items is not None and not isinstance(media_items, list):
        return _error("media_items 必须为列表", http_status=400)
    auto_match = bool(body.get("auto_match", False))
    match_kwargs = {
        "scope": str(body.get("scope") or "neighbors").strip(),
        "hops": clamp_int(body.get("hops", 2), 1, 6, 2),
        "graph_id": _parse_optional_int(body.get("graph_id")),
        "same_threshold": _parse_float(body.get("same_threshold"), DEFAULT_SAME_THRESHOLD),
        "coappear_threshold": _parse_float(
            body.get("coappear_threshold"), DEFAULT_COAPPEAR_THRESHOLD
        ),
    }

    try:
        res = _get_face_service().extract_node_media(
            node_id,
            media_items=media_items,
            auto_match=auto_match,
            match_kwargs=match_kwargs,
        )
        return _result(res)
    except ExtractorNotConfiguredError as e:
        return _error(str(e), http_status=503)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"提取人脸失败: {e}")


# ==================== 人脸关系比对与以脸搜人 ====================


@bp.route("/face/match/node", methods=["POST"])
def face_match_node():
    """把指定节点下的人脸与 k-hop 附近节点 / 同图节点 / 全库节点比对并建边。"""
    body = request.get_json(force=True, silent=True) or {}
    node_id = str(body.get("node_id") or "").strip()
    if not node_id:
        return _error("缺少 node_id", http_status=400)
    scope = str(body.get("scope") or "neighbors").strip()
    hops = clamp_int(body.get("hops", 2), 1, 6, 2)
    graph_id = _parse_optional_int(body.get("graph_id"))
    model_ver = str(body.get("model_ver") or "").strip() or None
    cand_ids = body.get("candidate_node_ids")
    if cand_ids is not None and not isinstance(cand_ids, list):
        return _error("candidate_node_ids 必须为数组", http_status=400)
    same_th = _parse_float(body.get("same_threshold"), DEFAULT_SAME_THRESHOLD)
    co_th = _parse_float(body.get("coappear_threshold"), DEFAULT_COAPPEAR_THRESHOLD)
    persist_edges = bool(body.get("persist_edges", True))

    try:
        res = _get_face_service().match_node_faces(
            node_id,
            scope=scope,
            hops=hops,
            graph_id=graph_id,
            candidate_node_ids=cand_ids,
            model_ver=model_ver,
            same_threshold=same_th,
            coappear_threshold=co_th,
            persist_edges=persist_edges,
        )
        return _result(res)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"人脸关系比对失败: {e}")


@bp.route("/face/match/graph", methods=["POST"])
def face_match_graph():
    """对整张图谱内已提取人脸的节点做两两比对，批量生成 face_same / co_appear 关系边。"""
    body = request.get_json(force=True, silent=True) or {}
    graph_id = _parse_optional_int(body.get("graph_id"))
    if graph_id is None:
        return _error("缺少合法的 graph_id", http_status=400)
    model_ver = str(body.get("model_ver") or "").strip() or None
    same_th = _parse_float(body.get("same_threshold"), DEFAULT_SAME_THRESHOLD)
    co_th = _parse_float(body.get("coappear_threshold"), DEFAULT_COAPPEAR_THRESHOLD)
    persist_edges = bool(body.get("persist_edges", True))

    try:
        res = _get_face_service().match_graph_faces(
            graph_id,
            model_ver=model_ver,
            same_threshold=same_th,
            coappear_threshold=co_th,
            persist_edges=persist_edges,
        )
        return _result(res)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"全图人脸比对失败: {e}")


@bp.route("/face/search", methods=["POST"])
def face_search():
    """以脸搜人：传入向量（或已有 face_id），按范围（附近节点/图谱/全库）检索 Top-K 相似人脸。"""
    body = request.get_json(force=True, silent=True) or {}
    vec = body.get("embedding")
    model_ver = str(body.get("model_ver") or "").strip()
    exclude_ids = list(body.get("exclude_node_ids") or [])

    if vec is None and body.get("face_id") is not None:
        fid = _parse_optional_int(body.get("face_id"))
        if fid is None:
            return _error("face_id 格式非法", http_status=400)
        rec = get_store().get_face_embedding(fid, include_blob=True)
        if not rec:
            return _error("指定的 face_id 不存在", http_status=404)
        vec = decode_embedding(bytes(rec["embedding"]), dim=int(rec["dim"]))
        if not model_ver:
            model_ver = str(rec["model_ver"])
        if body.get("exclude_self", True) and rec["node_id"] not in exclude_ids:
            exclude_ids.append(rec["node_id"])

    if not isinstance(vec, list) or not vec:
        return _error("请提供 embedding 向量或有效的 face_id", http_status=400)

    graph_id = _parse_optional_int(body.get("graph_id"))
    node_ids = body.get("node_ids")
    anchor_node = str(body.get("node_id") or "").strip()
    if node_ids is None and anchor_node:
        hops = clamp_int(body.get("hops", 2), 1, 6, 2)
        nbs = get_store().get_k_hop_neighbors(
            anchor_node, max_hops=hops, graph_id=graph_id
        )
        node_ids = [item["node_id"] for item in nbs]

    min_sim = _parse_float(body.get("min_similarity"), DEFAULT_COAPPEAR_THRESHOLD)
    top_k = clamp_int(body.get("top_k", 20), 1, 200, 20)

    try:
        res = _get_face_service().search_similar_faces(
            vec,
            model_ver=model_ver or "default",
            graph_id=graph_id,
            node_ids=node_ids,
            exclude_node_ids=exclude_ids,
            min_similarity=min_sim,
            top_k=top_k,
        )
        return _result(res)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(f"人脸检索失败: {e}")
