"""
本地工业级 ONNX 人脸检测、5 点对齐与 512 维特征提取引擎

技术栈（2026 生产黄金组合，零 Cython 编译依赖，全平台 CPU 直接运行）：
  - 检测模型：InsightFace SCRFD-10GF (`det_10g.onnx`, ~16.9 MB) — 高精度多尺度检测 + 5 点关键点
  - 识别模型：InsightFace ArcFace WebFace600K-R50 (`w600k_r50.onnx`, ~174 MB) — 512 维 L2 归一化特征
  - 推理运行时：ONNX Runtime + OpenCV (headless) + NumPy

附加能力：
  - 多镜像自动按需下载（hf-mirror / huggingface / LPDoctor）与原子落盘；
  - 5 点相似变换（Umeyama / estimateAffinePartial2D）严格对齐官方 112x112 ArcFace 坐标；
  - 自动裁剪保存带留白的高清人像缩略图至 `<runtime_dir>/data/face_crops/`，供前端核验对比；
  - 支持短视频均匀抽帧提取人像并自动合并同视频重复出镜人脸。
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path
from typing import Any, Optional

import requests

from app.paths import get_runtime_dir
from app.services.face_service import (
    DetectedFace,
    get_face_extractor,
    register_face_extractor,
)

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
    import onnxruntime as ort  # type: ignore

    CV_RUNTIME_AVAILABLE = True
    CV_RUNTIME_ERROR = ""
except ImportError as _imp_err:  # pragma: no cover
    cv2 = None
    np = None
    ort = None
    CV_RUNTIME_AVAILABLE = False
    CV_RUNTIME_ERROR = str(_imp_err)

MODEL_PACK_NAME = os.environ.get("SIGHT_FACE_MODEL_PACK", "buffalo_l").strip() or "buffalo_l"
DEFAULT_MODEL_VER = f"{MODEL_PACK_NAME}:w600k_r50"

# InsightFace 官方 face_align.py 标准 112x112 5 点参考坐标
# [左眼, 右眼, 鼻尖, 左嘴角, 右嘴角]
ARCFACE_DST_112 = (
    [38.2946, 51.6963],
    [73.5318, 51.5014],
    [56.0252, 71.7366],
    [41.5493, 92.3655],
    [70.7299, 92.2041],
)

MODEL_FILES_SPEC: dict[str, dict[str, Any]] = {
    "det_10g.onnx": {
        "min_bytes": 10_000_000,
        "urls": [
            "https://hf-mirror.com/globalnebula/insightface-buffalo-l-onnx/resolve/main/scrfd_10g.onnx",
            "https://huggingface.co/globalnebula/insightface-buffalo-l-onnx/resolve/main/scrfd_10g.onnx",
            "https://huggingface.co/LPDoctor/insightface/resolve/main/models/buffalo_l/det_10g.onnx",
        ],
    },
    "w600k_r50.onnx": {
        "min_bytes": 100_000_000,
        "urls": [
            "https://hf-mirror.com/globalnebula/insightface-buffalo-l-onnx/resolve/main/arcface_w600k_r50.onnx",
            "https://huggingface.co/globalnebula/insightface-buffalo-l-onnx/resolve/main/arcface_w600k_r50.onnx",
            "https://huggingface.co/LPDoctor/insightface/resolve/main/models/buffalo_l/w600k_r50.onnx",
        ],
    },
}

_download_lock = threading.Lock()


# ==================== 路径与人像缩略图管理 ====================


def get_face_model_dir() -> Path:
    d = get_runtime_dir() / "data" / "models" / MODEL_PACK_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_face_crops_dir() -> Path:
    d = get_runtime_dir() / "data" / "face_crops"
    d.mkdir(parents=True, exist_ok=True)
    return d


def compute_crop_id(media_hash: str, face_index: int, model_ver: str) -> str:
    raw = f"{media_hash}:{int(face_index)}:{model_ver}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def save_face_crop(
    bgr_img: Any,
    bbox: list[float],
    crop_id: str,
    *,
    pad_ratio: float = 0.35,
    max_side: int = 160,
) -> str:
    """将检测到的人脸带留白裁剪为正方形缩略图并保存为 JPEG，返回 crop_id。"""
    if not CV_RUNTIME_AVAILABLE or bgr_img is None or len(bbox) < 4:
        return ""
    h, w = bgr_img.shape[:2]
    if h <= 0 or w <= 0:
        return ""
    x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
    bw = max(1.0, x2 - x1)
    bh = max(1.0, y2 - y1)
    side = max(bw, bh) * (1.0 + 2.0 * pad_ratio)
    cx = (x1 + x2) * 0.5
    cy = (y1 + y2) * 0.5
    nx1 = max(0, int(round(cx - side * 0.5)))
    ny1 = max(0, int(round(cy - side * 0.5)))
    nx2 = min(w, int(round(cx + side * 0.5)))
    ny2 = min(h, int(round(cy + side * 0.5)))
    if nx2 <= nx1 + 4 or ny2 <= ny1 + 4:
        return ""

    crop = bgr_img[ny1:ny2, nx1:nx2]
    ch, cw = crop.shape[:2]
    if max(ch, cw) > max_side:
        scale = max_side / float(max(ch, cw))
        crop = cv2.resize(
            crop,
            (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
            interpolation=cv2.INTER_AREA,
        )

    crops_dir = get_face_crops_dir()
    dest = crops_dir / f"{crop_id}.jpg"
    ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        return ""
    tmp = crops_dir / f"{crop_id}.jpg.part"
    try:
        tmp.write_bytes(buf.tobytes())
        tmp.replace(dest)
        return crop_id
    except Exception:
        tmp.unlink(missing_ok=True)
        return ""


def lookup_face_crop(crop_id: str) -> Optional[Path]:
    """严格 24 位十六进制 crop_id 校验（防路径穿越），返回本地人像缩略图路径。"""
    cid = str(crop_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{24}", cid):
        return None
    crops_dir = get_face_crops_dir()
    target = crops_dir / f"{cid}.jpg"
    if not target.is_file():
        return None
    if target.resolve().parent != crops_dir.resolve():
        return None
    return target


# ==================== 模型检查与多源下载 ====================


def get_model_status() -> dict[str, Any]:
    model_dir = get_face_model_dir()
    files_info: dict[str, dict[str, Any]] = {}
    all_ready = True
    for fname, spec in MODEL_FILES_SPEC.items():
        p = model_dir / fname
        size = p.stat().st_size if p.is_file() else 0
        ready = size >= int(spec["min_bytes"])
        if not ready:
            all_ready = False
        files_info[fname] = {
            "path": str(p),
            "ready": ready,
            "size_bytes": size,
        }
    return {
        "cv_runtime_available": CV_RUNTIME_AVAILABLE,
        "cv_runtime_error": CV_RUNTIME_ERROR,
        "model_pack": MODEL_PACK_NAME,
        "model_ver": DEFAULT_MODEL_VER,
        "models_ready": all_ready,
        "model_dir": str(model_dir),
        "files": files_info,
    }


def ensure_models_downloaded(
    *,
    progress_cb=None,
) -> dict[str, Path]:
    """确保 SCRFD-10GF 与 ArcFace w600k_r50 ONNX 模型已下载就绪，返回本地路径映射。"""
    model_dir = get_face_model_dir()
    paths: dict[str, Path] = {}

    with _download_lock:
        for fname, spec in MODEL_FILES_SPEC.items():
            dest = model_dir / fname
            min_bytes = int(spec["min_bytes"])
            if dest.is_file() and dest.stat().st_size >= min_bytes:
                paths[fname] = dest
                continue

            if progress_cb:
                progress_cb(f"正在下载视觉模型 {fname}…")

            last_err: Optional[Exception] = None
            downloaded = False
            for url in spec["urls"]:
                tmp = model_dir / f"{fname}.part"
                try:
                    with requests.get(
                        url,
                        stream=True,
                        timeout=(10, 180),
                        allow_redirects=True,
                    ) as resp:
                        resp.raise_for_status()
                        total = 0
                        with open(tmp, "wb") as f:
                            for chunk in resp.iter_content(chunk_size=262144):
                                if chunk:
                                    f.write(chunk)
                                    total += len(chunk)
                    if total < min_bytes:
                        raise RuntimeError(
                            f"下载体积异常 ({total} < {min_bytes} bytes)"
                        )
                    tmp.replace(dest)
                    paths[fname] = dest
                    downloaded = True
                    break
                except Exception as exc:
                    tmp.unlink(missing_ok=True)
                    last_err = exc

            if not downloaded:
                raise RuntimeError(
                    f"模型 {fname} 所有镜像均下载失败: {last_err}"
                )

    return paths


# ==================== SCRFD + ArcFace 推理实现 ====================


def _nms(boxes: Any, scores: Any, iou_thresh: float = 0.4) -> list[int]:
    """向量化非极大值抑制（NMS）。"""
    if len(boxes) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1 + 1.0) * np.maximum(0.0, y2 - y1 + 1.0)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1.0)
        h = np.maximum(0.0, yy2 - yy1 + 1.0)
        inter = w * h
        ovr = inter / np.maximum(1e-6, areas[i] + areas[order[1:]] - inter)
        inds = np.where(ovr <= iou_thresh)[0]
        order = order[inds + 1]
    return keep


def _estimate_face_quality(bgr_img: Any, bbox: list[float], aligned_112: Any) -> float:
    """结合人脸像素尺寸与 Laplacian 清晰度方差计算综合质量分 [0.15, 1.0]。"""
    bw = max(1.0, float(bbox[2]) - float(bbox[0]))
    bh = max(1.0, float(bbox[3]) - float(bbox[1]))
    min_dim = min(bw, bh)
    # >= 96px 满分，24px ~ 0.25
    size_score = min(1.0, max(0.2, min_dim / 96.0))

    gray = cv2.cvtColor(aligned_112, cv2.COLOR_BGR2GRAY)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    # 清晰人脸 Laplacian 方差通常 >= 80；极度模糊 < 15
    sharp_score = min(1.0, max(0.15, lap_var / 120.0))

    return round(float(0.55 * size_score + 0.45 * sharp_score), 4)


def _align_face_112(bgr_img: Any, kps: Any) -> Any:
    """基于 5 点关键点相似变换将人脸对齐至官方 112x112 ArcFace 规范坐标。"""
    dst = np.array(ARCFACE_DST_112, dtype=np.float32)
    src = np.asarray(kps, dtype=np.float32).reshape(5, 2)
    m, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.LMEDS)
    if m is None:
        m, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC)
    if m is None:
        # 极端退化兜底：直接缩放
        return cv2.resize(bgr_img, (112, 112), interpolation=cv2.INTER_LINEAR)
    return cv2.warpAffine(bgr_img, m, (112, 112), borderValue=0.0)


class InsightFaceOnnxExtractor:
    """
    基于 SCRFD-10GF + ArcFace WebFace600K-R50 的本地 ONNX 人脸提取器。
    实现 FaceExtractor 协议，同时支持图片字节流、BGR 矩阵与视频关键帧提取。
    """

    model_ver: str = DEFAULT_MODEL_VER

    def __init__(
        self,
        *,
        det_size: int = 640,
        det_thresh: float = 0.55,
        nms_thresh: float = 0.40,
        min_face_px: int = 24,
        max_faces_per_image: int = 12,
        auto_download: bool = True,
    ):
        self.det_size = int(det_size)
        self.det_thresh = float(det_thresh)
        self.nms_thresh = float(nms_thresh)
        self.min_face_px = int(min_face_px)
        self.max_faces_per_image = int(max_faces_per_image)
        self._auto_download = auto_download
        self._init_lock = threading.Lock()
        self._det_sess = None
        self._rec_sess = None
        self._det_input_name = ""
        self._rec_input_name = ""
        self._center_cache: dict[tuple[int, int, int], Any] = {}

    def _ensure_sessions(self, *, progress_cb=None) -> None:
        if self._det_sess is not None and self._rec_sess is not None:
            return
        if not CV_RUNTIME_AVAILABLE:
            raise RuntimeError(
                f"缺少本地 CV 依赖（numpy / opencv-python-headless / onnxruntime）: {CV_RUNTIME_ERROR}"
            )
        with self._init_lock:
            if self._det_sess is not None and self._rec_sess is not None:
                return
            model_dir = get_face_model_dir()
            det_path = model_dir / "det_10g.onnx"
            rec_path = model_dir / "w600k_r50.onnx"
            if not (det_path.is_file() and rec_path.is_file()):
                if not self._auto_download:
                    raise RuntimeError("ONNX 人脸模型文件不存在，请先调用模型下载接口")
                paths = ensure_models_downloaded(progress_cb=progress_cb)
                det_path = paths["det_10g.onnx"]
                rec_path = paths["w600k_r50.onnx"]

            sess_opts = ort.SessionOptions()
            sess_opts.intra_op_num_threads = max(1, min(4, os.cpu_count() or 2))
            providers = ["CPUExecutionProvider"]
            self._det_sess = ort.InferenceSession(
                str(det_path), sess_options=sess_opts, providers=providers
            )
            self._rec_sess = ort.InferenceSession(
                str(rec_path), sess_options=sess_opts, providers=providers
            )
            self._det_input_name = self._det_sess.get_inputs()[0].name
            self._rec_input_name = self._rec_sess.get_inputs()[0].name

    def prepare(self, *, progress_cb=None) -> dict[str, Any]:
        """显式预下载并预热 ONNX Session。"""
        self._ensure_sessions(progress_cb=progress_cb)
        return get_model_status()

    def _anchor_centers(self, height: int, width: int, stride: int, num_anchors: int) -> Any:
        key = (height, width, stride)
        cached = self._center_cache.get(key)
        if cached is not None:
            return cached
        centers = np.stack(np.mgrid[:height, :width][::-1], axis=-1).astype(np.float32)
        centers = (centers * stride).reshape((-1, 2))
        if num_anchors > 1:
            centers = np.stack([centers] * num_anchors, axis=1).reshape((-1, 2))
        self._center_cache[key] = centers
        return centers

    def _detect_bgr(self, bgr_img: Any) -> tuple[Any, Any, Any]:
        """运行 SCRFD-10GF 检测，返回 (boxes[N,4], scores[N], kps[N,5,2])（原图坐标系）。"""
        self._ensure_sessions()
        im_h, im_w = bgr_img.shape[:2]
        input_size = self.det_size

        im_ratio = float(im_h) / float(im_w)
        if im_ratio > 1.0:
            new_h = input_size
            new_w = max(1, int(round(new_h / im_ratio)))
        else:
            new_w = input_size
            new_h = max(1, int(round(new_w * im_ratio)))
        det_scale = float(new_h) / float(im_h)

        resized = cv2.resize(bgr_img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        det_img = np.zeros((input_size, input_size, 3), dtype=np.uint8)
        det_img[:new_h, :new_w, :] = resized

        blob = cv2.dnn.blobFromImage(
            det_img,
            1.0 / 128.0,
            (input_size, input_size),
            (127.5, 127.5, 127.5),
            swapRB=True,
        )
        outs = self._det_sess.run(None, {self._det_input_name: blob})

        # SCRFD-10GF 标准 9 输出：3 尺度 (stride 8/16/32) × [scores, bboxes, kps]
        fmc = 3
        strides = (8, 16, 32)
        num_anchors = 2

        scores_list: list[Any] = []
        bboxes_list: list[Any] = []
        kps_list: list[Any] = []

        for idx, stride in enumerate(strides):
            scores = outs[idx].reshape(-1)
            bbox_preds = outs[idx + fmc].reshape(-1, 4) * stride
            kps_preds = outs[idx + fmc * 2].reshape(-1, 10) * stride

            fm_h = input_size // stride
            fm_w = input_size // stride
            centers = self._anchor_centers(fm_h, fm_w, stride, num_anchors)

            pos_inds = np.where(scores >= self.det_thresh)[0]
            if pos_inds.size == 0:
                continue

            pos_scores = scores[pos_inds]
            c_xy = centers[pos_inds]
            bp = bbox_preds[pos_inds]
            kp = kps_preds[pos_inds]

            x1 = c_xy[:, 0] - bp[:, 0]
            y1 = c_xy[:, 1] - bp[:, 1]
            x2 = c_xy[:, 0] + bp[:, 2]
            y2 = c_xy[:, 1] + bp[:, 3]
            boxes = np.stack([x1, y1, x2, y2], axis=-1)

            kps = np.empty((pos_inds.size, 5, 2), dtype=np.float32)
            for p_idx in range(5):
                kps[:, p_idx, 0] = c_xy[:, 0] + kp[:, p_idx * 2]
                kps[:, p_idx, 1] = c_xy[:, 1] + kp[:, p_idx * 2 + 1]

            scores_list.append(pos_scores)
            bboxes_list.append(boxes)
            kps_list.append(kps)

        if not scores_list:
            return (
                np.zeros((0, 4), dtype=np.float32),
                np.zeros((0,), dtype=np.float32),
                np.zeros((0, 5, 2), dtype=np.float32),
            )

        all_scores = np.concatenate(scores_list, axis=0)
        all_boxes = np.concatenate(bboxes_list, axis=0) / det_scale
        all_kps = np.concatenate(kps_list, axis=0) / det_scale

        # 裁剪至原图边界
        all_boxes[:, 0] = np.clip(all_boxes[:, 0], 0, im_w - 1)
        all_boxes[:, 1] = np.clip(all_boxes[:, 1], 0, im_h - 1)
        all_boxes[:, 2] = np.clip(all_boxes[:, 2], 0, im_w - 1)
        all_boxes[:, 3] = np.clip(all_boxes[:, 3], 0, im_h - 1)

        keep = _nms(all_boxes, all_scores, self.nms_thresh)
        all_boxes = all_boxes[keep]
        all_scores = all_scores[keep]
        all_kps = all_kps[keep]

        # 过滤过小背景噪点脸，并按面积 * 置信度倒序保留前 max_faces_per_image 张
        valid: list[int] = []
        for i in range(len(all_boxes)):
            bw = float(all_boxes[i, 2] - all_boxes[i, 0])
            bh = float(all_boxes[i, 3] - all_boxes[i, 1])
            if min(bw, bh) >= self.min_face_px:
                valid.append(i)

        if not valid:
            return (
                np.zeros((0, 4), dtype=np.float32),
                np.zeros((0,), dtype=np.float32),
                np.zeros((0, 5, 2), dtype=np.float32),
            )

        valid.sort(
            key=lambda i: (
                float(all_boxes[i, 2] - all_boxes[i, 0])
                * float(all_boxes[i, 3] - all_boxes[i, 1])
                * float(all_scores[i])
            ),
            reverse=True,
        )
        valid = valid[: self.max_faces_per_image]
        return all_boxes[valid], all_scores[valid], all_kps[valid]

    def _embed_aligned_batch(self, aligned_list: list[Any]) -> Any:
        """对一批 112x112 BGR 对齐人脸批量提取 512 维 L2 归一化 ArcFace 特征。"""
        if not aligned_list:
            return np.zeros((0, 512), dtype=np.float32)
        blob = cv2.dnn.blobFromImages(
            aligned_list,
            1.0 / 127.5,
            (112, 112),
            (127.5, 127.5, 127.5),
            swapRB=True,
        )
        raw = self._rec_sess.run(None, {self._rec_input_name: blob})[0]
        raw = np.asarray(raw, dtype=np.float32).reshape(len(aligned_list), -1)
        norms = np.linalg.norm(raw, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-12)
        return raw / norms

    def extract_from_bgr(
        self,
        bgr_img: Any,
        *,
        media_hash: str = "",
        save_crops: bool = True,
    ) -> list[DetectedFace]:
        """从单张 OpenCV BGR 图像提取所有人脸特征与可选裁剪缩略图。"""
        if bgr_img is None or getattr(bgr_img, "size", 0) == 0:
            return []
        boxes, scores, kps = self._detect_bgr(bgr_img)
        total = len(boxes)
        if total == 0:
            return []

        aligned_list = [_align_face_112(bgr_img, kps[i]) for i in range(total)]
        embeddings = self._embed_aligned_batch(aligned_list)

        results: list[DetectedFace] = []
        for idx in range(total):
            bbox = [round(float(v), 1) for v in boxes[idx].tolist()]
            det_score = round(float(scores[idx]), 4)
            quality = _estimate_face_quality(bgr_img, bbox, aligned_list[idx])
            crop_id = ""
            if save_crops and media_hash:
                cid = compute_crop_id(media_hash, idx, self.model_ver)
                crop_id = save_face_crop(bgr_img, bbox, cid)
            meta: dict[str, Any] = {}
            if crop_id:
                meta["crop_id"] = crop_id
            results.append(
                DetectedFace(
                    embedding=embeddings[idx].tolist(),
                    bbox=bbox,
                    det_score=det_score,
                    quality_score=quality,
                    face_index=idx,
                    face_count=total,
                    meta=meta,
                )
            )
        return results

    def extract_from_bytes(
        self,
        image_bytes: bytes,
        *,
        media_hash: str = "",
        save_crops: bool = True,
    ) -> list[DetectedFace]:
        """实现 FaceExtractor 协议：从图片字节流解码并提取全部人脸特征。"""
        if not CV_RUNTIME_AVAILABLE:
            raise RuntimeError(f"缺少本地 CV 依赖: {CV_RUNTIME_ERROR}")
        if not image_bytes:
            return []
        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError("无法解码图片字节流（可能不是有效图片格式）")
        mhash = media_hash or hashlib.sha256(image_bytes).hexdigest()[:32]
        return self.extract_from_bgr(bgr, media_hash=mhash, save_crops=save_crops)

    def extract_from_video_path(
        self,
        video_path: Path,
        *,
        media_hash: str = "",
        max_frames: int = 4,
        dedup_sim: float = 0.78,
        save_crops: bool = True,
    ) -> list[DetectedFace]:
        """
        从本地视频均匀抽取关键帧（避开首尾黑帧）提取人脸，并对同视频内重复出镜人脸去重。
        """
        if not CV_RUNTIME_AVAILABLE:
            raise RuntimeError(f"缺少本地 CV 依赖: {CV_RUNTIME_ERROR}")
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return []

        candidates: list[tuple[DetectedFace, Any, list[float]]] = []
        try:
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if frame_count <= 0:
                positions = [0]
            elif max_frames <= 1:
                positions = [int(frame_count * 0.35)]
            else:
                ratios = np.linspace(0.15, 0.85, max_frames)
                positions = sorted({max(0, min(frame_count - 1, int(frame_count * r))) for r in ratios})

            for f_pos in positions:
                cap.set(cv2.CAP_PROP_POS_FRAMES, f_pos)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                faces = self.extract_from_bgr(frame, media_hash="", save_crops=False)
                for face in faces:
                    face.meta["video_frame"] = int(f_pos)
                    candidates.append((face, frame, face.bbox))
        finally:
            cap.release()

        if not candidates:
            return []

        # 按质量*检测分降序去重：同一人多帧出现仅保留最佳清晰帧
        candidates.sort(
            key=lambda x: float(x[0].det_score) * float(x[0].quality_score),
            reverse=True,
        )
        kept: list[tuple[DetectedFace, Any, list[float], Any]] = []
        for face, frame, bbox in candidates:
            vec = np.asarray(face.embedding, dtype=np.float32)
            is_dup = False
            for _, _, _, prev_vec in kept:
                if float(np.dot(vec, prev_vec)) >= dedup_sim:
                    is_dup = True
                    break
            if not is_dup:
                kept.append((face, frame, bbox, vec))

        total_distinct = len(kept)
        final_faces: list[DetectedFace] = []
        for idx, (face, frame, bbox, _) in enumerate(kept):
            face.face_index = idx
            face.face_count = max(face.face_count, total_distinct)
            if save_crops and media_hash:
                cid = compute_crop_id(media_hash, idx, self.model_ver)
                saved_cid = save_face_crop(frame, bbox, cid)
                if saved_cid:
                    face.meta["crop_id"] = saved_cid
            final_faces.append(face)
        return final_faces


def ensure_default_face_extractor() -> Optional[InsightFaceOnnxExtractor]:
    """若当前未注册提取器且本地 CV 运行时可用，自动注册默认的 InsightFace ONNX 提取器。"""
    existing = get_face_extractor()
    if existing is not None:
        return existing  # type: ignore[return-value]
    if not CV_RUNTIME_AVAILABLE:
        return None
    extractor = InsightFaceOnnxExtractor()
    register_face_extractor(extractor)
    return extractor
