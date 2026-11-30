"""
全自动「采集作品媒体 → 本地 ONNX 提脸存人像 → 邻域/全图比对建边」编排流水线

串联项目现有多平台抓取与新视觉图谱底座：
1. collect_node_media_items():
   - 优先命中 snapshots 新鲜缓存；缺失时调用 fetch_platform_all(include_social=False, include_records=False)
     自动拉取账号资料、作品列表与动态；抖音自动优先使用 sec_uid。
   - 复用 extract_media_catalog() 按高价值优先级提取头像、作品图文、作品封面、动态配图及可选短视频。
2. scan_node_and_match():
   - 自动按需加载/下载本地 SCRFD-10GF + ArcFace ONNX 模型；
   - 自动扫描目标节点及可选 k-hop 非大V附近节点，提取人脸向量与裁剪缩略图入库并标定主脸；
   - 自动比对并持久化 face_same / co_appear 关系边（附带双方裁剪人像预览链接与证据）。
3. FaceScanJobManager:
   - 轻量后台守护线程异步任务管理器，供前端实时轮询阶段进度而免受 HTTP 超时限制。
"""
from __future__ import annotations

from collections import OrderedDict
import threading
import time
import uuid
from typing import Any, Callable, Optional

from app.agent.tools import extract_media_catalog
from app.data.store import DataStore
from app.services.face_extractor import ensure_default_face_extractor
from app.services.face_service import (
    DEFAULT_COAPPEAR_THRESHOLD,
    DEFAULT_SAME_THRESHOLD,
    ExtractorNotConfiguredError,
    FaceExtractor,
    FaceGraphService,
    get_face_extractor,
)
from app.services.platform_fetcher import (
    AllModulesFailedError,
    AuthExpiredError,
    fetch_platform_all,
    find_latest_real_snapshot,
)

# 支持拉取作品/动态图片的平台
MEDIA_FETCH_PLATFORMS = frozenset(
    {"douyin", "xhs", "bilibili", "weibo", "netease", "qqmusic", "github"}
)

ProgressCallback = Callable[[str, dict[str, Any]], None]


def _load_cached_platform_payload(
    store: DataStore,
    platform: str,
    uid: str,
    fallback_uid: str = "",
) -> dict[str, Any]:
    """从 snapshots 历史快照兜底拼装单平台 payload。"""
    candidates = [uid]
    if fallback_uid and fallback_uid != uid:
        candidates.append(fallback_uid)

    profile = None
    playlists: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []

    for candidate in candidates:
        if profile is None:
            profile = find_latest_real_snapshot(store, platform, candidate, "profile")
        if not playlists:
            snap_pl = find_latest_real_snapshot(
                store, platform, candidate, "playlists", require_items=True
            )
            if snap_pl:
                playlists = list(snap_pl.get("items") or [])
        if not events:
            snap_ev = find_latest_real_snapshot(
                store, platform, candidate, "events", require_items=True
            )
            if snap_ev:
                events = list(snap_ev.get("items") or [])

    return {
        "platform": platform,
        "uid": uid,
        "profile": profile,
        "playlists": playlists,
        "events": events,
    }


def collect_node_media_items(
    store: DataStore,
    node_id: str,
    *,
    fetch_remote: bool = True,
    refresh: bool = False,
    max_images: int = 12,
    include_videos: bool = False,
    max_videos: int = 2,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    自动收集某个账号节点的头像、作品配图/封面、动态图片及可选短视频列表。

    Returns:
        (media_items, warnings)
        media_items 每项格式: {"url", "media_type", "kind", "meta"}
    """
    nid = str(node_id or "").strip()
    if not nid or ":" not in nid:
        return [], ["node_id 格式无效，应为 platform:uid"]

    platform, uid = nid.split(":", 1)
    node = store.get_social_node(nid) or {}
    sec_uid = str(node.get("sec_uid") or "").strip()
    # 抖音抓取资料与作品优先使用 sec_uid（部分数字 uid 在未缓存时会解析失败）
    fetch_uid = sec_uid if (platform == "douyin" and sec_uid) else uid

    warnings: list[str] = []
    payload: Optional[dict[str, Any]] = None

    if fetch_remote and platform in MEDIA_FETCH_PLATFORMS:
        try:
            payload, partial_errs = fetch_platform_all(
                platform,
                fetch_uid,
                store,
                refresh=refresh,
                include_social=False,
                include_records=False,
            )
            for err in partial_errs[:3]:
                warnings.append(err)
        except AuthExpiredError as e:
            warnings.append(f"{platform} 登录态已失效，回退本地缓存与头像: {e}")
        except (AllModulesFailedError, KeyError) as e:
            warnings.append(f"{platform} 实时拉取作品失败，回退本地缓存与头像: {e}")
        except Exception as e:
            warnings.append(f"{platform} 采集异常，回退本地缓存与头像: {e}")

    if payload is None:
        payload = _load_cached_platform_payload(
            store, platform, fetch_uid, fallback_uid=uid
        )

    catalog = extract_media_catalog(platform, uid, payload)

    media_items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _add_image(url: str, media_type: str, meta: Optional[dict[str, Any]] = None) -> bool:
        if len(media_items) >= max_images:
            return False
        u = str(url or "").strip()
        if not u or u in seen_urls:
            return False
        seen_urls.add(u)
        media_items.append(
            {
                "url": u,
                "media_type": media_type,
                "kind": "image",
                "meta": meta or {},
            }
        )
        return True

    # 1. 头像优先级最高（最能代表账号本人主脸）
    avatar_url = str(catalog.get("avatar_url") or node.get("avatar_url") or "").strip()
    if avatar_url:
        _add_image(avatar_url, "avatar", {"source": "profile_avatar"})

    # 2. 作品图文配图（小红书图文、抖音图集、微博图集等）
    items_map: dict[str, dict[str, Any]] = catalog.get("items") or {}
    for item in items_map.values():
        if len(media_items) >= max_images:
            break
        title = str(item.get("title") or "")[:80]
        src_url = str(item.get("url") or "")
        item_id = str(item.get("item_id") or "")
        # 每条作品最多取前 4 张图，避免单条长图集占满全部配额
        for img_u in (item.get("images") or [])[:4]:
            _add_image(
                img_u,
                "post",
                {"title": title, "item_id": item_id, "source_url": src_url},
            )

    # 3. 作品封面（抖音视频、B站视频、小红书笔记封面）
    for item in items_map.values():
        if len(media_items) >= max_images:
            break
        cover_u = str(item.get("cover_url") or "").strip()
        if cover_u:
            _add_image(
                cover_u,
                "cover",
                {
                    "title": str(item.get("title") or "")[:80],
                    "item_id": str(item.get("item_id") or ""),
                    "source_url": str(item.get("url") or ""),
                },
            )

    # 4. 动态配图与动态封面
    for ev in catalog.get("events") or []:
        if len(media_items) >= max_images:
            break
        ev_meta = {
            "title": str(ev.get("content") or "")[:80],
            "event_id": str(ev.get("event_id") or ""),
            "source_url": str(ev.get("url") or ""),
        }
        for pic_u in (ev.get("pics") or [])[:3]:
            _add_image(pic_u, "post", ev_meta)
        ev_cover = str(ev.get("cover_url") or "").strip()
        if ev_cover:
            _add_image(ev_cover, "cover", ev_meta)

    # 5. 可选：短视频直链关键帧抽脸
    if include_videos and max_videos > 0:
        vid_added = 0
        for item in items_map.values():
            if vid_added >= max_videos:
                break
            v_url = str(item.get("video_url") or "").strip()
            if not v_url or v_url in seen_urls:
                continue
            seen_urls.add(v_url)
            media_items.append(
                {
                    "url": v_url,
                    "media_type": "frame",
                    "kind": "video",
                    "meta": {
                        "title": str(item.get("title") or "")[:80],
                        "item_id": str(item.get("item_id") or ""),
                        "source_url": str(item.get("url") or ""),
                    },
                }
            )
            vid_added += 1

    return media_items, warnings


def _select_scan_targets(
    store: DataStore,
    root_node_id: str,
    *,
    include_neighbors: bool,
    neighbor_hops: int,
    max_neighbor_nodes: int,
    graph_id: Optional[int],
    skip_celebrity: bool,
    celebrity_fans_threshold: int,
    model_ver: str,
) -> list[dict[str, Any]]:
    """构造待扫描节点列表：目标节点排第 1，其次筛选附近普通账号（优先尚未提脸的节点）。"""
    root_node = store.get_social_node(root_node_id) or {"node_id": root_node_id, "nickname": root_node_id}
    targets: list[dict[str, Any]] = [
        {"node_id": root_node_id, "hop": 0, "nickname": str(root_node.get("nickname") or root_node_id)}
    ]
    if not include_neighbors or max_neighbor_nodes <= 0:
        return targets

    neighbors = store.get_k_hop_neighbors(
        root_node_id,
        max_hops=neighbor_hops,
        graph_id=graph_id,
        limit=200,
    )
    filtered: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    for nb in neighbors:
        nid = nb["node_id"]
        node = nb.get("node") or {}
        fans = int(node.get("fans") or 0)
        verified = bool(node.get("verified"))
        if skip_celebrity and (verified or fans >= celebrity_fans_threshold):
            continue
        has_faces = 1 if store.get_existing_face_media_hashes(nid, model_ver=model_ver) else 0
        # 优先扫描：跳数近 > 还没提过脸 > 粉丝数小（更可能是普通熟人/本人小号）
        sort_key = (int(nb["hop"]), has_faces, fans)
        filtered.append(
            (
                sort_key,
                {
                    "node_id": nid,
                    "hop": int(nb["hop"]),
                    "nickname": str(node.get("nickname") or nid),
                },
            )
        )

    filtered.sort(key=lambda pair: pair[0])
    for _, item in filtered[:max_neighbor_nodes]:
        targets.append(item)
    return targets


def scan_node_and_match(
    store: DataStore,
    node_id: str,
    *,
    graph_id: Optional[int] = None,
    include_neighbors: bool = True,
    neighbor_hops: int = 1,
    max_neighbor_nodes: int = 6,
    skip_celebrity: bool = True,
    celebrity_fans_threshold: int = 10000,
    max_images_per_node: int = 10,
    include_videos: bool = False,
    fetch_remote: bool = True,
    refresh: bool = False,
    match_scope: str = "neighbors",
    match_hops: int = 2,
    same_threshold: float = DEFAULT_SAME_THRESHOLD,
    coappear_threshold: float = DEFAULT_COAPPEAR_THRESHOLD,
    persist_edges: bool = True,
    extractor: Optional[FaceExtractor] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """
    全自动一键流水线：
    自动准备 CV 模型 → 采集目标节点（及可选附近节点）的头像与作品图片 → 提脸存人像 → 邻域/全图比对并持久化关系边。
    """
    root = str(node_id or "").strip()
    if not root or ":" not in root:
        raise ValueError("缺少合法的 node_id（格式如 platform:uid）")

    ext = extractor or get_face_extractor() or ensure_default_face_extractor()
    if ext is None:
        raise ExtractorNotConfiguredError(
            "本地 CV 运行时未安装（请安装 numpy / opencv-python-headless / onnxruntime）"
        )

    def _is_cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    def _emit(stage: str, extra: Optional[dict[str, Any]] = None) -> None:
        if progress_cb and not _is_cancelled():
            progress_cb(stage, extra or {})

    if _is_cancelled():
        return {
            "node_id": root,
            "graph_id": graph_id,
            "model_ver": ext.model_ver,
            "backend": FaceGraphService(store).backend_name,
            "scanned_nodes": 0,
            "processed_media": 0,
            "new_faces": 0,
            "root_faces_count": len(store.list_face_embeddings(node_id=root, model_ver=ext.model_ver)),
            "candidate_nodes": 0,
            "candidate_faces": 0,
            "discovered_edges": [],
            "node_reports": [],
            "cancelled": True,
            "message": "任务已中断",
        }

    _emit("正在加载本地视觉人脸模型（首次运行将自动下载 ONNX 模型）…")
    prepare_fn = getattr(ext, "prepare", None)
    if callable(prepare_fn):
        prepare_fn(progress_cb=lambda msg: _emit(msg))

    targets = _select_scan_targets(
        store,
        root,
        include_neighbors=include_neighbors,
        neighbor_hops=neighbor_hops,
        max_neighbor_nodes=max_neighbor_nodes,
        graph_id=graph_id,
        skip_celebrity=skip_celebrity,
        celebrity_fans_threshold=celebrity_fans_threshold,
        model_ver=ext.model_ver,
    )

    svc = FaceGraphService(store)
    node_reports: list[dict[str, Any]] = []
    total_nodes = len(targets)
    total_media = 0
    total_faces = 0
    scanned_ids: list[str] = []
    cancelled = False

    for idx, target in enumerate(targets, start=1):
        if _is_cancelled():
            cancelled = True
            break
        tid = target["node_id"]
        tnick = target["nickname"]
        _emit(
            f"正在采集「{tnick}」的头像与作品并提取人像 ({idx}/{total_nodes})…",
            {
                "done_nodes": idx - 1,
                "total_nodes": total_nodes,
                "current_node": tid,
                "extracted_faces": total_faces,
                "processed_media": total_media,
            },
        )
        media_items, warnings = collect_node_media_items(
            store,
            tid,
            fetch_remote=fetch_remote,
            refresh=refresh,
            max_images=max_images_per_node,
            include_videos=include_videos,
        )
        if _is_cancelled():
            cancelled = True
            break
        ext_res = svc.extract_node_media(
            tid,
            media_items=media_items,
            extractor=ext,
            skip_existing=not refresh,
            refresh_primary=True,
            auto_match=False,
            cancel_check=cancel_check,
        )
        total_media += int(ext_res.get("processed_media") or 0)
        total_faces += int(ext_res.get("extracted_faces") or 0)
        scanned_ids.append(tid)
        existing_total = len(store.list_face_embeddings(node_id=tid, model_ver=ext.model_ver))
        node_reports.append(
            {
                "node_id": tid,
                "nickname": tnick,
                "hop": target["hop"],
                "collected_media": len(media_items),
                "processed_media": int(ext_res.get("processed_media") or 0),
                "skipped_media": int(ext_res.get("skipped_media") or 0),
                "new_faces": int(ext_res.get("extracted_faces") or 0),
                "total_faces": existing_total,
                "warnings": warnings,
                "errors": (ext_res.get("errors") or [])[:5],
            }
        )
        if ext_res.get("cancelled") or _is_cancelled():
            cancelled = True
            break

    if cancelled or _is_cancelled():
        root_faces = store.list_face_embeddings(node_id=root, model_ver=ext.model_ver)
        return {
            "node_id": root,
            "graph_id": graph_id,
            "model_ver": ext.model_ver,
            "backend": svc.backend_name,
            "scanned_nodes": len(node_reports),
            "processed_media": total_media,
            "new_faces": total_faces,
            "root_faces_count": len(root_faces),
            "candidate_nodes": 0,
            "candidate_faces": 0,
            "discovered_edges": [],
            "node_reports": node_reports,
            "cancelled": True,
            "message": f"任务已中断（已完成 {len(node_reports)}/{total_nodes} 个节点，新提 {total_faces} 张人像）",
        }

    _emit(
        "正在执行人脸特征矩阵比对与关系推理…",
        {
            "done_nodes": total_nodes,
            "total_nodes": total_nodes,
            "extracted_faces": total_faces,
            "processed_media": total_media,
        },
    )

    # 1. 以目标节点为核心，与附近节点 / 同图 / 全局做比对
    effective_scope = match_scope
    if effective_scope == "graph" and graph_id is None:
        effective_scope = "neighbors"
    root_match = svc.match_node_faces(
        root,
        scope=effective_scope,
        hops=match_hops,
        graph_id=graph_id,
        model_ver=ext.model_ver,
        same_threshold=same_threshold,
        coappear_threshold=coappear_threshold,
        persist_edges=persist_edges,
    )

    edge_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for e in root_match.get("discovered_edges") or []:
        edge_map[(e["source"], e["target"], e["relation"])] = e

    # 2. 若本轮扫描了多个节点，再顺带互比这批节点之间（挖掘邻居之间的跨平台同人/合照）
    if len(scanned_ids) >= 2:
        batch_faces = store.list_face_embeddings(
            node_ids=scanned_ids,
            model_ver=ext.model_ver,
            include_blob=True,
            limit=20000,
        )
        if len({f["node_id"] for f in batch_faces}) >= 2:
            extra_edges = svc._compute_pairwise_relations(
                batch_faces,
                batch_faces,
                hop_lookup={},
                same_threshold=same_threshold,
                coappear_threshold=coappear_threshold,
                persist_edges=persist_edges,
                symmetric_self_compare=True,
            )
            for e in extra_edges:
                key = (e["source"], e["target"], e["relation"])
                prev = edge_map.get(key)
                if prev is None or float(e["confidence"]) > float(prev["confidence"]):
                    edge_map[key] = e

    discovered_edges = sorted(
        edge_map.values(),
        key=lambda e: (-float(e["confidence"]), e["source"], e["target"]),
    )
    root_faces = store.list_face_embeddings(node_id=root, model_ver=ext.model_ver)

    return {
        "node_id": root,
        "graph_id": graph_id,
        "model_ver": ext.model_ver,
        "backend": svc.backend_name,
        "scanned_nodes": len(node_reports),
        "processed_media": total_media,
        "new_faces": total_faces,
        "root_faces_count": len(root_faces),
        "candidate_nodes": int(root_match.get("candidate_nodes") or 0),
        "candidate_faces": int(root_match.get("candidate_faces") or 0),
        "discovered_edges": discovered_edges,
        "node_reports": node_reports,
        "message": root_match.get("message") or "",
    }


def scan_nodes_and_match(
    store: DataStore,
    node_ids: Optional[list[str]] = None,
    *,
    graph_id: Optional[int] = None,
    skip_celebrity: bool = True,
    celebrity_fans_threshold: int = 10000,
    max_nodes: int = 30,
    max_images_per_node: int = 8,
    include_videos: bool = False,
    fetch_remote: bool = True,
    refresh: bool = False,
    same_threshold: float = DEFAULT_SAME_THRESHOLD,
    coappear_threshold: float = DEFAULT_COAPPEAR_THRESHOLD,
    persist_edges: bool = True,
    extractor: Optional[FaceExtractor] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """
    批量全自动流水线（面向全图一键扫描或框选多节点批量扫描）：
    自动加载 ONNX 模型 → 逐节点采集头像/作品并提取人脸特征 → 组内及全图矩阵两两比对并持久化视觉关系边。
    """
    ext = extractor or get_face_extractor() or ensure_default_face_extractor()
    if ext is None:
        raise ExtractorNotConfiguredError(
            "本地 CV 运行时未安装（请安装 numpy / opencv-python-headless / onnxruntime）"
        )

    def _is_cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    def _emit(stage: str, extra: Optional[dict[str, Any]] = None) -> None:
        if progress_cb and not _is_cancelled():
            progress_cb(stage, extra or {})

    if _is_cancelled():
        return {
            "node_id": "",
            "graph_id": graph_id,
            "model_ver": ext.model_ver,
            "backend": FaceGraphService(store).backend_name,
            "scanned_nodes": 0,
            "processed_media": 0,
            "new_faces": 0,
            "root_faces_count": 0,
            "candidate_nodes": 0,
            "candidate_faces": 0,
            "discovered_edges": [],
            "node_reports": [],
            "cancelled": True,
            "message": "任务已中断",
        }

    _emit("正在加载本地视觉人脸模型（首次运行将自动下载 ONNX 模型）…")
    prepare_fn = getattr(ext, "prepare", None)
    if callable(prepare_fn):
        prepare_fn(progress_cb=lambda msg: _emit(msg))

    # 确定待扫描节点集合：优先调用方显式指定的 node_ids，缺省时按 graph_id 读全图节点
    raw_ids = list(node_ids or [])
    if not raw_ids and graph_id is not None:
        raw_ids = store.get_graph_node_ids(graph_id)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        nid = str(raw or "").strip()
        if not nid or ":" not in nid or nid.startswith("keyword:") or nid in seen:
            continue
        seen.add(nid)
        deduped.append(nid)

    ranked: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    for order_idx, nid in enumerate(deduped):
        node = store.get_social_node(nid) or {}
        fans = int(node.get("fans") or 0)
        verified = bool(node.get("verified"))
        if skip_celebrity and (verified or fans >= celebrity_fans_threshold):
            continue
        has_faces = 1 if store.get_existing_face_media_hashes(nid, model_ver=ext.model_ver) else 0
        # 优先扫描未提过脸的账号，其次保留原始相对顺序与粉丝量排序
        ranked.append(
            (
                (has_faces, fans if skip_celebrity else 0, order_idx),
                {
                    "node_id": nid,
                    "nickname": str(node.get("nickname") or nid),
                },
            )
        )
    ranked.sort(key=lambda pair: pair[0])
    targets = [item for _, item in ranked[: max(1, int(max_nodes or 30))]]

    if not targets:
        return {
            "node_id": "",
            "graph_id": graph_id,
            "model_ver": ext.model_ver,
            "backend": FaceGraphService(store).backend_name,
            "scanned_nodes": 0,
            "processed_media": 0,
            "new_faces": 0,
            "root_faces_count": 0,
            "candidate_nodes": 0,
            "candidate_faces": 0,
            "discovered_edges": [],
            "node_reports": [],
            "message": "没有符合条件的待扫描账号节点",
        }

    svc = FaceGraphService(store)
    node_reports: list[dict[str, Any]] = []
    total_nodes = len(targets)
    total_media = 0
    total_faces = 0
    scanned_ids: list[str] = []
    cancelled = False

    for idx, target in enumerate(targets, start=1):
        if _is_cancelled():
            cancelled = True
            break
        tid = target["node_id"]
        tnick = target["nickname"]
        _emit(
            f"正在采集「{tnick}」的头像与作品并提取人像 ({idx}/{total_nodes})…",
            {
                "done_nodes": idx - 1,
                "total_nodes": total_nodes,
                "current_node": tid,
                "extracted_faces": total_faces,
                "processed_media": total_media,
            },
        )
        media_items, warnings = collect_node_media_items(
            store,
            tid,
            fetch_remote=fetch_remote,
            refresh=refresh,
            max_images=max_images_per_node,
            include_videos=include_videos,
        )
        if _is_cancelled():
            cancelled = True
            break
        ext_res = svc.extract_node_media(
            tid,
            media_items=media_items,
            extractor=ext,
            skip_existing=not refresh,
            refresh_primary=True,
            auto_match=False,
            cancel_check=cancel_check,
        )
        total_media += int(ext_res.get("processed_media") or 0)
        total_faces += int(ext_res.get("extracted_faces") or 0)
        scanned_ids.append(tid)
        existing_total = len(store.list_face_embeddings(node_id=tid, model_ver=ext.model_ver))
        node_reports.append(
            {
                "node_id": tid,
                "nickname": tnick,
                "collected_media": len(media_items),
                "processed_media": int(ext_res.get("processed_media") or 0),
                "skipped_media": int(ext_res.get("skipped_media") or 0),
                "new_faces": int(ext_res.get("extracted_faces") or 0),
                "total_faces": existing_total,
                "warnings": warnings,
                "errors": (ext_res.get("errors") or [])[:5],
            }
        )
        if ext_res.get("cancelled") or _is_cancelled():
            cancelled = True
            break

    if cancelled or _is_cancelled():
        return {
            "node_id": scanned_ids[0] if len(scanned_ids) == 1 else "",
            "graph_id": graph_id,
            "model_ver": ext.model_ver,
            "backend": svc.backend_name,
            "scanned_nodes": len(node_reports),
            "processed_media": total_media,
            "new_faces": total_faces,
            "root_faces_count": total_faces,
            "candidate_nodes": 0,
            "candidate_faces": 0,
            "discovered_edges": [],
            "node_reports": node_reports,
            "cancelled": True,
            "message": f"任务已中断（已完成 {len(node_reports)}/{total_nodes} 个节点，新提 {total_faces} 张人像）",
        }

    _emit(
        "正在执行批量人脸特征矩阵比对与关系推理…",
        {
            "done_nodes": total_nodes,
            "total_nodes": total_nodes,
            "extracted_faces": total_faces,
            "processed_media": total_media,
        },
    )

    edge_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    candidate_nodes = 0
    candidate_faces = 0
    message = ""

    # 1. 若在已保存图谱内执行，让本批扫描节点与全图已录入人脸做交叉比对（含组内两两比对）
    if graph_id is not None:
        graph_match = svc.match_graph_faces(
            graph_id,
            model_ver=ext.model_ver,
            same_threshold=same_threshold,
            coappear_threshold=coappear_threshold,
            persist_edges=persist_edges,
        )
        candidate_nodes = int(graph_match.get("nodes_with_faces") or 0)
        candidate_faces = int(graph_match.get("scanned_faces") or 0)
        message = str(graph_match.get("message") or "")
        for e in graph_match.get("discovered_edges") or []:
            edge_map[(e["source"], e["target"], e["relation"])] = e

    # 2. 兜底/补充：对本批扫描的节点做组内两两比对（覆盖尚未写入 graph_members 的节点）
    if len(scanned_ids) >= 2:
        batch_faces = store.list_face_embeddings(
            node_ids=scanned_ids,
            model_ver=ext.model_ver,
            include_blob=True,
            limit=30000,
        )
        distinct_batch = {f["node_id"] for f in batch_faces}
        candidate_nodes = max(candidate_nodes, len(distinct_batch))
        candidate_faces = max(candidate_faces, len(batch_faces))
        if len(distinct_batch) >= 2:
            extra_edges = svc._compute_pairwise_relations(
                batch_faces,
                batch_faces,
                hop_lookup={},
                same_threshold=same_threshold,
                coappear_threshold=coappear_threshold,
                persist_edges=persist_edges,
                symmetric_self_compare=True,
            )
            for e in extra_edges:
                key = (e["source"], e["target"], e["relation"])
                prev = edge_map.get(key)
                if prev is None or float(e["confidence"]) > float(prev["confidence"]):
                    edge_map[key] = e

    discovered_edges = sorted(
        edge_map.values(),
        key=lambda e: (-float(e["confidence"]), e["source"], e["target"]),
    )

    return {
        "node_id": scanned_ids[0] if len(scanned_ids) == 1 else "",
        "graph_id": graph_id,
        "model_ver": ext.model_ver,
        "backend": svc.backend_name,
        "scanned_nodes": len(node_reports),
        "processed_media": total_media,
        "new_faces": total_faces,
        "root_faces_count": total_faces,
        "candidate_nodes": candidate_nodes,
        "candidate_faces": candidate_faces,
        "discovered_edges": discovered_edges,
        "node_reports": node_reports,
        "message": message,
    }


# ==================== 后台异步扫描任务管理器 ====================


class FaceScanJobManager:
    """管理异步全自动扫描任务的内存注册表（保留最近 50 条进度与结果，支持协作中断）。"""

    MAX_JOBS = 50

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancel_events: dict[str, threading.Event] = {}

    def _register_job(self, job_id: str, job: dict[str, Any]) -> threading.Event:
        cancel_ev = threading.Event()
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_ev
            while len(self._jobs) > self.MAX_JOBS:
                old_id, _ = self._jobs.popitem(last=False)
                self._cancel_events.pop(old_id, None)
        return cancel_ev

    def submit(
        self,
        store: DataStore,
        node_id: str,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:16]
        now = time.time()
        job: dict[str, Any] = {
            "job_id": job_id,
            "node_id": node_id,
            "graph_id": kwargs.get("graph_id"),
            "status": "queued",
            "stage": "任务已提交，准备启动…",
            "progress": {
                "done_nodes": 0,
                "total_nodes": 1,
                "extracted_faces": 0,
                "processed_media": 0,
            },
            "result": None,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        cancel_ev = self._register_job(job_id, job)

        def _on_progress(stage: str, extra: dict[str, Any]) -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if not j or cancel_ev.is_set() or j["status"] == "cancelled":
                    return
                j["stage"] = stage
                if extra:
                    j["progress"].update(extra)
                j["updated_at"] = time.time()

        def _worker() -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if not j:
                    return
                if cancel_ev.is_set() or j["status"] == "cancelled":
                    j["status"] = "cancelled"
                    j["stage"] = "任务已中断"
                    j["updated_at"] = time.time()
                    return
                j["status"] = "running"
                j["updated_at"] = time.time()
            try:
                res = scan_node_and_match(
                    store,
                    node_id,
                    progress_cb=_on_progress,
                    cancel_check=cancel_ev.is_set,
                    **kwargs,
                )
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j:
                        if cancel_ev.is_set() or res.get("cancelled"):
                            j["status"] = "cancelled"
                            j["stage"] = res.get("message") or "扫描任务已中断"
                            j["result"] = res
                        else:
                            j["status"] = "done"
                            j["stage"] = "扫描与比对完成"
                            j["result"] = res
                        j["updated_at"] = time.time()
            except Exception as exc:
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j:
                        if cancel_ev.is_set() or j["status"] == "cancelled":
                            j["status"] = "cancelled"
                            j["stage"] = "扫描任务已中断"
                        else:
                            j["status"] = "failed"
                            j["stage"] = "扫描失败"
                            j["error"] = str(exc)
                        j["updated_at"] = time.time()

        t = threading.Thread(target=_worker, name=f"face-scan-{job_id}", daemon=True)
        t.start()
        return self.get(job_id) or job

    def submit_batch(
        self,
        store: DataStore,
        node_ids: Optional[list[str]],
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:16]
        now = time.time()
        total_hint = len(node_ids or []) or 1
        job: dict[str, Any] = {
            "job_id": job_id,
            "node_id": "__batch__",
            "graph_id": kwargs.get("graph_id"),
            "status": "queued",
            "stage": "批量人脸扫描任务已提交，准备启动…",
            "progress": {
                "done_nodes": 0,
                "total_nodes": total_hint,
                "extracted_faces": 0,
                "processed_media": 0,
            },
            "result": None,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        cancel_ev = self._register_job(job_id, job)

        def _on_progress(stage: str, extra: dict[str, Any]) -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if not j or cancel_ev.is_set() or j["status"] == "cancelled":
                    return
                j["stage"] = stage
                if extra:
                    j["progress"].update(extra)
                j["updated_at"] = time.time()

        def _worker() -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if not j:
                    return
                if cancel_ev.is_set() or j["status"] == "cancelled":
                    j["status"] = "cancelled"
                    j["stage"] = "批量人脸扫描任务已中断"
                    j["updated_at"] = time.time()
                    return
                j["status"] = "running"
                j["updated_at"] = time.time()
            try:
                res = scan_nodes_and_match(
                    store,
                    node_ids,
                    progress_cb=_on_progress,
                    cancel_check=cancel_ev.is_set,
                    **kwargs,
                )
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j:
                        if cancel_ev.is_set() or res.get("cancelled"):
                            j["status"] = "cancelled"
                            j["stage"] = res.get("message") or "批量人脸扫描任务已中断"
                            j["result"] = res
                        else:
                            j["status"] = "done"
                            j["stage"] = "批量扫描与比对完成"
                            j["result"] = res
                        j["updated_at"] = time.time()
            except Exception as exc:
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j:
                        if cancel_ev.is_set() or j["status"] == "cancelled":
                            j["status"] = "cancelled"
                            j["stage"] = "批量人脸扫描任务已中断"
                        else:
                            j["status"] = "failed"
                            j["stage"] = "批量扫描失败"
                            j["error"] = str(exc)
                        j["updated_at"] = time.time()

        t = threading.Thread(target=_worker, name=f"face-batch-{job_id}", daemon=True)
        t.start()
        return self.get(job_id) or job

    def cancel(self, job_id: str) -> Optional[dict[str, Any]]:
        """协作中断单个后台人脸扫描任务。"""
        jid = str(job_id or "").strip()
        with self._lock:
            j = self._jobs.get(jid)
            if not j:
                return None
            ev = self._cancel_events.get(jid)
            if ev is not None:
                ev.set()
            if j["status"] == "queued":
                j["status"] = "cancelled"
                j["stage"] = "任务已中断"
                j["updated_at"] = time.time()
            elif j["status"] == "running":
                j["stage"] = "正在中断当前任务…"
                j["updated_at"] = time.time()
            return {
                **j,
                "progress": dict(j["progress"]),
            }

    def cancel_active(
        self,
        *,
        graph_id: Optional[int] = None,
        job_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """协作中断指定 job_ids / graph_id（或全部）正在排队或运行的人脸扫描任务。"""
        target_set = {str(x).strip() for x in (job_ids or []) if str(x).strip()}
        cancelled_ids: list[str] = []
        now = time.time()
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] not in ("queued", "running"):
                    continue
                if target_set and jid not in target_set:
                    continue
                if not target_set and graph_id is not None and j.get("graph_id") != graph_id:
                    continue
                ev = self._cancel_events.get(jid)
                if ev is not None:
                    ev.set()
                if j["status"] == "queued":
                    j["status"] = "cancelled"
                    j["stage"] = "任务已中断"
                else:
                    j["stage"] = "正在中断当前任务…"
                j["updated_at"] = now
                cancelled_ids.append(jid)
        return {"cancelled": len(cancelled_ids), "job_ids": cancelled_ids}

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(str(job_id or "").strip())
            if not j:
                return None
            return {
                **j,
                "progress": dict(j["progress"]),
            }


_scan_manager_lock = threading.Lock()
_scan_manager: Optional[FaceScanJobManager] = None


def get_face_scan_manager() -> FaceScanJobManager:
    global _scan_manager
    with _scan_manager_lock:
        if _scan_manager is None:
            _scan_manager = FaceScanJobManager()
        return _scan_manager
