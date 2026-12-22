"""
进程内日志中枢 —— 线程安全环形缓冲，作为统一日志系统的前端实时流通道。

架构说明：
- 默认由 `app.logging_config.setup_logging()` 将 `LogHub` 注册为 loguru 的内存 Sink，
  每条日志直接携带真实级别（debug / info / success / warn / error）与规范模块 source，
  不再依赖劫持 sys.stdout/sys.stderr 与关键字猜词。
- 仍保留 `install_tee()` 与 `_infer_level()` 供历史脚本显式调用时向后兼容。
- 前端通过 `/api/logs/recent` 与 `/api/logs/stream`（SSE）增量拉取与实时订阅。
"""
from __future__ import annotations

import os
import sys
import threading
from collections import deque
from datetime import datetime
from typing import Iterable

MAX_ENTRIES = 2000

# 进程标识：前端据此检测后端重启（seq 会归零，需清空重同步）
BOOT_ID = os.urandom(4).hex()

VALID_HUB_LEVELS = ("debug", "info", "success", "warn", "error")

_LEVEL_ALIASES = {
    "trace": "debug",
    "debug": "debug",
    "info": "info",
    "success": "success",
    "ok": "success",
    "warn": "warn",
    "warning": "warn",
    "error": "error",
    "err": "error",
    "critical": "error",
    "fatal": "error",
}

# 兼容路径：仅在外部直接调用 install_tee() 捕获未迁移 print 时作为兜底推断
_ERROR_KEYWORDS = ("FAIL", "失败", "错误", "异常", "Exception", "Traceback", "ERROR")
_WARN_KEYWORDS = ("熔断", "重试", "警告", "WARN", "频率限制", "未登录", "回退", "未通过验证", "过期")

_NOISE_PATTERNS = (
    "GET /api/graph/expand/status",
    "GET /api/logs/recent",
    "GET /api/logs/stream",
    "GET /api/logs/meta",
)


def normalize_hub_level(level: str | None) -> str:
    """将各种级别写法归一化为前端日志面板支持的 5 档级别。"""
    if not level:
        return "info"
    return _LEVEL_ALIASES.get(str(level).strip().lower(), "info")


def _infer_level(text: str) -> str:
    """从裸文本粗略推断日志级别（仅用于 legacy _Tee 兜底）。"""
    if any(k in text for k in _ERROR_KEYWORDS):
        return "error"
    if any(k in text for k in _WARN_KEYWORDS):
        return "warn"
    return "info"


def _matches_filters(
    entry: dict,
    *,
    levels: set[str] | None = None,
    source: str | None = None,
) -> bool:
    if levels and entry.get("level") not in levels:
        return False
    if source:
        entry_src = str(entry.get("source") or "").lower()
        if source not in entry_src:
            return False
    return True


def parse_level_filter(raw: str | Iterable[str] | None) -> set[str] | None:
    """解析逗号分隔或集合形式的 level 过滤参数。"""
    if not raw:
        return None
    if isinstance(raw, str):
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
    else:
        tokens = [str(t).strip() for t in raw if str(t).strip()]
    if not tokens:
        return None
    normalized = {normalize_hub_level(t) for t in tokens}
    return normalized or None


class LogHub:
    """线程安全的日志环形缓冲，自增 seq 供增量拉取与 SSE 续传去重。"""

    def __init__(self, maxlen: int = MAX_ENTRIES):
        self._buf: deque[dict] = deque(maxlen=maxlen)
        self._cond = threading.Condition()
        self._seq = 0
        self.capacity = maxlen

    def publish(
        self,
        text: str,
        level: str = "info",
        source: str = "system",
        ts: str | None = None,
    ) -> dict:
        timestamp = ts or datetime.now().strftime("%m-%d %H:%M:%S")
        normalized_level = normalize_hub_level(level)
        with self._cond:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": timestamp,
                "level": normalized_level,
                "source": source or "system",
                "text": str(text).rstrip(),
                "boot": BOOT_ID,
            }
            self._buf.append(entry)
            self._cond.notify_all()
        return entry

    def since(
        self,
        after_seq: int,
        *,
        levels: set[str] | None = None,
        source: str | None = None,
    ) -> list[dict]:
        src_filter = (source or "").strip().lower() or None
        with self._cond:
            return [
                e
                for e in self._buf
                if e["seq"] > after_seq
                and _matches_filters(e, levels=levels, source=src_filter)
            ]

    def wait_since(
        self,
        after_seq: int,
        timeout: float = 15.0,
        *,
        levels: set[str] | None = None,
        source: str | None = None,
    ) -> list[dict]:
        """阻塞等待新日志；超时返回空列表（SSE 用它发 keepalive）。"""
        src_filter = (source or "").strip().lower() or None
        with self._cond:
            matched = [
                e
                for e in self._buf
                if e["seq"] > after_seq
                and _matches_filters(e, levels=levels, source=src_filter)
            ]
            if matched:
                return matched
            if not self._cond.wait(timeout):
                return []
            return [
                e
                for e in self._buf
                if e["seq"] > after_seq
                and _matches_filters(e, levels=levels, source=src_filter)
            ]

    def size(self) -> int:
        with self._cond:
            return len(self._buf)

    def clear(self) -> None:
        with self._cond:
            self._buf.clear()


class _Tee:
    """兼容旧调用：把写入镜像到 LogHub 的行缓冲代理（新架构默认不启用）。"""

    def __init__(self, original, hub: LogHub, source: str):
        self._original = original
        self._hub = hub
        self._source = source
        self._lock = threading.Lock()
        self._pending = ""

    def write(self, s):
        try:
            self._original.write(s)
            self._original.flush()
        except Exception:
            pass
        with self._lock:
            self._pending += s
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                stripped = line.strip()
                if not stripped:
                    continue
                if self._source == "stderr" and any(k in stripped for k in _NOISE_PATTERNS):
                    continue
                self._hub.publish(stripped, level=_infer_level(stripped), source=self._source)
        return len(s)

    def flush(self):
        try:
            self._original.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._original, name)


_hub: LogHub | None = None
_hub_lock = threading.Lock()


def get_log_hub() -> LogHub:
    global _hub
    with _hub_lock:
        if _hub is None:
            _hub = LogHub()
        return _hub


def install_tee():
    """兼容旧接口：接管 sys.stdout / sys.stderr（新架构推荐改用 app.logging_config.setup_logging）。"""
    if getattr(sys, "_sight_log_tee_installed", False):
        return
    sys._sight_log_tee_installed = True
    hub = get_log_hub()
    sys.stdout = _Tee(sys.stdout, hub, "console")
    sys.stderr = _Tee(sys.stderr, hub, "stderr")
