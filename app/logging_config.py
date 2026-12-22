"""
Sight 统一日志配置模块（基于 loguru + 标准库 logging 桥接）

提供全项目唯一的日志入口与多通道分发：
1. 控制台（Console）：简洁对齐格式，默认 INFO，屏蔽高频轮询与成功态 HTTP 噪音
2. 内存日志中枢（LogHub）：直连前端「运行日志」SSE 面板，携带真实级别与模块 source
3. 主运行日志（logs/sight.log）：默认 DEBUG 落盘，含源码定位，支持按大小轮转与保留期清理
4. 错误汇总日志（logs/error.log）：仅 ERROR+，延迟建文件，backtrace=True 且 diagnose=False 防敏感变量泄露
5. 抓取审计日志（logs/fetch_YYYYMMDD.log）：按天轮转的单行摘要日志，供回溯外部平台抓取耗时与结果

所有日志在统一 patcher 中自动补齐规范化 source 并对常见凭证/密钥字段进行脱敏。
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from loguru import logger as _loguru_logger

from app.paths import get_runtime_dir
from app.services.log_hub import get_log_hub

# 东八区时间（用于抓取审计文件格式与展示）
CST = timezone(timedelta(hours=8))

# 进程启动时捕获原始终端流，避免后续被外部包装后发生循环写入
_RAW_STDERR = sys.stderr
_RAW_STDOUT = sys.stdout

_CONFIG_LOCK = threading.Lock()
_CONFIGURED = False
_SINK_IDS: list[int] = []
_CURRENT_CONFIG: dict[str, Any] = {}

_VALID_LEVELS = {
    "TRACE": "TRACE",
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "SUCCESS": "SUCCESS",
    "WARN": "WARNING",
    "WARNING": "WARNING",
    "ERROR": "ERROR",
    "CRITICAL": "CRITICAL",
}

_LOGURU_TO_HUB_LEVEL = {
    "TRACE": "debug",
    "DEBUG": "debug",
    "INFO": "info",
    "SUCCESS": "success",
    "WARNING": "warn",
    "ERROR": "error",
    "CRITICAL": "error",
}

# 第三方库默认静默至 WARNING，避免 TLS/连接池/SDK 内部调试日志刷屏
_NOISY_STDLIB_LOGGERS = (
    "urllib3",
    "requests",
    "httpcore",
    "httpx",
    "asyncio",
    "charset_normalizer",
    "PIL",
    "playwright",
    "openai",
    "anthropic",
    "google",
    "google_genai",
    "langchain",
    "langchain_core",
    "langgraph",
    "langsmith",
    "onnxruntime",
)

# 高频轮询与静态资源路径：正常 2xx/3xx 访问直接静默丢弃
_ACCESS_NOISE_PREFIXES = (
    "/api/logs/recent",
    "/api/logs/stream",
    "/api/logs/meta",
    "/api/graph/expand/status",
    "/api/face/scan/jobs/",
    "/assets/",
    "/favicon.svg",
)

_ACCESS_NOISE_REGEXES = (
    re.compile(r"^/api/agent/sessions/[^/?]+/(events|stream)(?:\?|$)"),
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[mK]")
_WERKZEUG_ACCESS_RE = re.compile(
    r'"([A-Z]+)\s+([^"\s]+)\s+HTTP/[\d.]+"\s+(\d{3})\s+(\S+)'
)

# 敏感凭证脱敏规则（仅匹配高风险密钥/Cookie 字段，避免误伤 uid/session_id 等排查信息）
_SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer <token>
    (
        re.compile(r"(?i)(Authorization\s*[:=]\s*Bearer\s+)([^\s,;\"']{6,})"),
        r"\1***",
    ),
    # Cookie header 整段值
    (
        re.compile(r"(?i)(Cookie\s*:\s*)([^\r\n]{8,})"),
        r"\1***",
    ),
    # 常见平台登录 Cookie / 密钥键值对
    (
        re.compile(
            r"(?i)\b(SESSDATA|MUSIC_U|BDUSS|STOKEN|SUB|SUBP|qm_keyst|p_skey|skey|"
            r"web_session|sessionid_ss|passport_csrf_token|api_key|apikey|"
            r"access_token|refresh_token|secret_key|LANGSMITH_API_KEY|"
            r"GEMINI_API_KEY|ANTHROPIC_API_KEY|OPENAI_API_KEY)"
            r"(\s*[:=]\s*[\"']?)([^\"'\s,;}{]{6,})([\"']?)"
        ),
        r"\1\2***\4",
    ),
    # 常见云服务/模型 API Key 前缀
    (
        re.compile(r"\b(sk-[A-Za-z0-9_-]{6})[A-Za-z0-9_-]{10,}\b"),
        r"\1***",
    ),
    (
        re.compile(r"\b(lsv2_(?:pt|sk)_[A-Za-z0-9]{4})[A-Za-z0-9_]{8,}\b"),
        r"\1***",
    ),
    (
        re.compile(r"\b(AIza[0-9A-Za-z_-]{4})[0-9A-Za-z_-]{12,}\b"),
        r"\1***",
    ),
)

# 模块名 -> 规范 source 的静态映射前缀
_MODULE_SOURCE_MAP: tuple[tuple[str, str], ...] = (
    ("app.agent", "agent"),
    ("app.credentials", "credentials"),
    ("app.data", "data"),
    ("app.routes.logs_routes", "route.logs"),
    ("app.routes.platform_routes", "route.platform"),
    ("app.routes.timeline_routes", "route.timeline"),
    ("app.routes.graph_routes", "route.graph"),
    ("app.routes.agent_routes", "route.agent"),
    ("app.routes.intel_routes", "route.intel"),
    ("app.routes.face_routes", "route.face"),
    ("app.routes.account_routes", "route.account"),
    ("app.routes", "route"),
    ("ref_xhs_core", "platform.xhs"),
    ("ref_xhs_pc", "platform.xhs"),
    ("ref_apis", "platform.xhs"),
    ("ref_utils", "platform.xhs"),
    ("werkzeug", "http"),
    ("flask", "http"),
)


def normalize_level(raw: str | None, default: str = "INFO") -> str:
    """将日志级别字符串规范为 loguru 标准级别名。"""
    if not raw:
        return default
    return _VALID_LEVELS.get(str(raw).strip().upper(), default)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def redact_sensitive(text: str) -> str:
    """对日志文本中的 Cookie、Bearer Token 与 API Key 进行就地脱敏。"""
    if not text:
        return text
    masked = text
    for pattern, repl in _SENSITIVE_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def infer_source(module_name: str | None) -> str:
    """根据 Python 模块名自动推导规范的 source 标签。"""
    name = (module_name or "").strip()
    if not name or name == "__main__":
        return "system"

    # app.platforms.<pid>.* -> platform.<pid>
    if name.startswith("app.platforms."):
        parts = name.split(".")
        if len(parts) >= 3 and parts[2] not in ("base", "pool", "__init__"):
            return f"platform.{parts[2]}"
        return "platform"

    # app.services.<svc>.* -> service.<svc>
    if name.startswith("app.services."):
        parts = name.split(".")
        if len(parts) >= 3:
            return f"service.{parts[2]}"
        return "service"

    for prefix, mapped in _MODULE_SOURCE_MAP:
        if name == prefix or name.startswith(prefix + "."):
            return mapped

    if name.startswith("app."):
        parts = name.split(".")
        return parts[1] if len(parts) > 1 else "system"

    return name.split(".")[0]


def _patch_record(record: dict[str, Any]) -> None:
    """统一 loguru record 预处理：补全 source、脱敏 message、标准化 extra 字段。"""
    extra = record["extra"]
    if not extra.get("source"):
        extra["source"] = infer_source(record.get("name"))
    extra["source_padded"] = _format_source_width(str(extra["source"]), 18)
    record["message"] = redact_sensitive(str(record["message"]))


def _format_source_width(source: str, width: int = 18) -> str:
    if len(source) <= width:
        return source.ljust(width)
    return source[: width - 1] + "…"


def _is_access_noise(path: str) -> bool:
    for prefix in _ACCESS_NOISE_PREFIXES:
        if path.startswith(prefix):
            return True
    for pat in _ACCESS_NOISE_REGEXES:
        if pat.match(path):
            return True
    return False


def _unwrap_stream(stream):
    """若流被旧 _Tee 包装过，取出底层原始流防止循环镜像。"""
    seen: set[int] = set()
    cur = stream
    while cur is not None and id(cur) not in seen and hasattr(cur, "_original"):
        seen.add(id(cur))
        cur = getattr(cur, "_original", None)
    return cur


def _console_stream():
    """选择当前可用的原始终端输出流，兼容打包无 stderr 或测试替换场景。"""
    stream = _unwrap_stream(sys.stderr) or _unwrap_stream(_RAW_STDERR)
    if stream is None:
        stream = _unwrap_stream(sys.stdout) or _unwrap_stream(_RAW_STDOUT)
    return stream


def _should_use_color(stream) -> bool:
    raw = os.environ.get("SIGHT_LOG_COLOR", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    if os.environ.get("NO_COLOR") is not None:
        return False
    try:
        return bool(stream and hasattr(stream, "isatty") and stream.isatty())
    except Exception:
        return False


def _is_running_under_tests() -> bool:
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or "unittest" in sys.modules
        and any("test" in arg.lower() for arg in sys.argv[:3])
    )


class InterceptHandler(logging.Handler):
    """将 Python 标准库 logging 桥接到 loguru，并对 Werkzeug 访问日志进行结构化降噪。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)

        # Werkzeug 特殊降噪与状态码分级
        if record.name == "werkzeug":
            cleaned = _ANSI_ESCAPE_RE.sub("", msg).strip()
            if not cleaned:
                return
            match = _WERKZEUG_ACCESS_RE.search(cleaned)
            if match:
                method, path, status_str, _size = match.groups()
                status_code = int(status_str)
                if status_code < 400 and _is_access_noise(path):
                    return
                access_enabled = bool(_CURRENT_CONFIG.get("access_log", False))
                if status_code >= 500:
                    target_level: str | int = "ERROR"
                elif status_code >= 400:
                    target_level = "WARNING"
                elif access_enabled:
                    target_level = "INFO"
                else:
                    target_level = "DEBUG"
                _loguru_logger.bind(source="http").opt(exception=record.exc_info).log(
                    target_level, f"{method} {path} -> {status_code}"
                )
                return

            # Werkzeug 开发服务器启动告警过于冗长，降为 DEBUG
            if (
                "This is a development server" in cleaned
                or "Press CTRL+C to quit" in cleaned
                or cleaned.startswith("* Debug mode:")
                or cleaned.startswith("* Serving Flask app")
            ):
                _loguru_logger.bind(source="http").debug(cleaned.lstrip("* ").strip())
                return
            if cleaned.startswith("* "):
                cleaned = cleaned[2:].strip()
            msg = cleaned

        try:
            level: str | int = _loguru_logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # 计算调用栈深度，保留真实调用模块定位
        frame = sys._getframe(1)
        depth = 1
        while frame and (
            frame.f_code.co_filename == logging.__file__
            or frame.f_code.co_filename == __file__
        ):
            frame = frame.f_back
            depth += 1

        source = infer_source(record.name)
        _loguru_logger.bind(source=source).opt(
            depth=depth, exception=record.exc_info
        ).log(level, msg)


def _hub_sink(message) -> None:
    """将 loguru 日志推送到进程内 LogHub（供前端「运行日志」SSE 面板实时展示）。"""
    record = message.record
    extra = record["extra"]
    if extra.get("hub") is False:
        return

    level_name = record["level"].name
    hub_level = _LOGURU_TO_HUB_LEVEL.get(level_name, "info")
    source = str(extra.get("source") or infer_source(record.get("name")))
    text = str(record["message"]).rstrip()
    if record.get("exception") is not None:
        exc_type, exc_val, _exc_tb = record["exception"]
        if exc_type is not None:
            exc_line = f"{exc_type.__name__}: {exc_val}"
            if exc_line not in text:
                text = f"{text} | {exc_line}" if text else exc_line
    if not text:
        return

    ts = record["time"].strftime("%m-%d %H:%M:%S")
    get_log_hub().publish(text, level=hub_level, source=source, ts=ts)


def _console_filter(record: dict[str, Any]) -> bool:
    extra = record["extra"]
    if extra.get("console") is False:
        return False
    if extra.get("audit") == "fetch" and extra.get("console") is not True:
        # 抓取审计行自身已有专门的人类可读日志或直出控制；默认允许输出
        return True
    return True


def _file_filter(record: dict[str, Any]) -> bool:
    return record["extra"].get("file") is not False


def _fetch_audit_filter(record: dict[str, Any]) -> bool:
    return record["extra"].get("audit") == "fetch"


def _install_stdlib_bridge(access_log: bool) -> None:
    """安装标准库 logging 拦截器并抑制第三方库噪音。"""
    handler = InterceptHandler()
    root_logger = logging.getLogger()
    root_logger.handlers = [handler]
    root_logger.setLevel(logging.NOTSET)

    for noisy in _NOISY_STDLIB_LOGGERS:
        lib_logger = logging.getLogger(noisy)
        lib_logger.handlers = []
        lib_logger.propagate = True
        lib_logger.setLevel(logging.WARNING)

    werkzeug_logger = logging.getLogger("werkzeug")
    werkzeug_logger.handlers = []
    werkzeug_logger.propagate = True
    werkzeug_logger.setLevel(logging.INFO)

    flask_logger = logging.getLogger("flask.app")
    flask_logger.handlers = []
    flask_logger.propagate = True
    flask_logger.setLevel(logging.INFO if access_log else logging.WARNING)


def setup_logging(
    *,
    force: bool = False,
    level: str | None = None,
    file_level: str | None = None,
    hub_level: str | None = None,
    enable_file: bool | None = None,
    access_log: bool | None = None,
    log_dir: Path | str | None = None,
    rotation: str | None = None,
    retention: str | None = None,
    console_stream: Any = None,
) -> dict[str, Any]:
    """
    初始化全局统一日志系统（幂等；除非传入 force=True，否则重复调用直接返回当前配置）。
    """
    global _CONFIGURED, _SINK_IDS, _CURRENT_CONFIG

    with _CONFIG_LOCK:
        if _CONFIGURED and not force:
            return dict(_CURRENT_CONFIG)

        resolved_console_level = normalize_level(
            level or os.environ.get("SIGHT_LOG_LEVEL"), default="INFO"
        )
        resolved_file_level = normalize_level(
            file_level or os.environ.get("SIGHT_LOG_FILE_LEVEL"), default="DEBUG"
        )
        resolved_hub_level = normalize_level(
            hub_level or os.environ.get("SIGHT_LOG_HUB_LEVEL"), default="DEBUG"
        )
        if enable_file is None:
            env_file = os.environ.get("SIGHT_LOG_ENABLE_FILE")
            if env_file is not None and env_file.strip():
                resolved_enable_file = _env_bool("SIGHT_LOG_ENABLE_FILE", True)
            else:
                resolved_enable_file = not _is_running_under_tests()
        else:
            resolved_enable_file = bool(enable_file)

        resolved_access_log = (
            _env_bool("SIGHT_LOG_ACCESS", False)
            if access_log is None
            else bool(access_log)
        )
        resolved_rotation = (
            rotation or os.environ.get("SIGHT_LOG_ROTATION", "").strip() or "10 MB"
        )
        resolved_retention = (
            retention or os.environ.get("SIGHT_LOG_RETENTION", "").strip() or "14 days"
        )
        resolved_log_dir = (
            Path(log_dir).expanduser().resolve()
            if log_dir is not None
            else (get_runtime_dir() / "logs")
        )

        # 移除旧 sinks 并注册统一 patcher
        _loguru_logger.remove()
        _SINK_IDS = []
        _loguru_logger.configure(patcher=_patch_record)

        # 1. 控制台 Sink
        stream = console_stream if console_stream is not None else _console_stream()
        if stream is not None:
            colorize = _should_use_color(stream)
            console_fmt = (
                "<dim>{time:HH:mm:ss}</dim> | "
                "<level>{level: <7}</level> | "
                "<cyan>{extra[source_padded]}</cyan> | "
                "<level>{message}</level>"
            )
            _SINK_IDS.append(
                _loguru_logger.add(
                    stream,
                    level=resolved_console_level,
                    format=console_fmt,
                    colorize=colorize,
                    filter=_console_filter,
                    backtrace=False,
                    diagnose=False,
                    enqueue=False,
                )
            )

        # 2. 内存日志中枢 Sink（推送给前端 SSE 面板）
        _SINK_IDS.append(
            _loguru_logger.add(
                _hub_sink,
                level=resolved_hub_level,
                format="{message}",
                colorize=False,
                backtrace=False,
                diagnose=False,
                enqueue=False,
            )
        )

        # 3/4/5. 文件 Sinks（主日志 + 错误日志 + 按天抓取审计日志）
        if resolved_enable_file:
            resolved_log_dir.mkdir(parents=True, exist_ok=True)
            file_fmt = (
                "{time:YYYY-MM-DD HH:mm:ss.SSS} | "
                "{level: <7} | "
                "{extra[source]: <18} | "
                "{name}:{function}:{line} | "
                "{message}"
            )
            _SINK_IDS.append(
                _loguru_logger.add(
                    str(resolved_log_dir / "sight.log"),
                    level=resolved_file_level,
                    format=file_fmt,
                    encoding="utf-8",
                    rotation=resolved_rotation,
                    retention=resolved_retention,
                    filter=_file_filter,
                    backtrace=True,
                    diagnose=False,
                    delay=True,
                    enqueue=False,
                )
            )
            _SINK_IDS.append(
                _loguru_logger.add(
                    str(resolved_log_dir / "error.log"),
                    level="ERROR",
                    format=file_fmt,
                    encoding="utf-8",
                    rotation=resolved_rotation,
                    retention=resolved_retention,
                    filter=_file_filter,
                    backtrace=True,
                    diagnose=False,
                    delay=True,
                    enqueue=False,
                )
            )
            _SINK_IDS.append(
                _loguru_logger.add(
                    str(resolved_log_dir / "fetch_{time:YYYYMMDD}.log"),
                    level="INFO",
                    format="{extra[fetch_line]}",
                    encoding="utf-8",
                    rotation="00:00",
                    retention=resolved_retention,
                    filter=_fetch_audit_filter,
                    backtrace=False,
                    diagnose=False,
                    delay=True,
                    enqueue=False,
                )
            )

        _CURRENT_CONFIG = {
            "configured": True,
            "console_level": resolved_console_level,
            "file_level": resolved_file_level,
            "hub_level": resolved_hub_level,
            "enable_file": resolved_enable_file,
            "access_log": resolved_access_log,
            "rotation": resolved_rotation,
            "retention": resolved_retention,
            "log_dir": str(resolved_log_dir),
        }
        _install_stdlib_bridge(resolved_access_log)
        _CONFIGURED = True
        return dict(_CURRENT_CONFIG)


def reset_logging_for_tests() -> None:
    """仅供单元测试使用：重置配置状态并卸载全部 loguru sinks。"""
    global _CONFIGURED, _SINK_IDS, _CURRENT_CONFIG
    with _CONFIG_LOCK:
        _loguru_logger.remove()
        _SINK_IDS = []
        _CONFIGURED = False
        _CURRENT_CONFIG = {}


def get_logger(source: str):
    """获取绑定了规范 source 标签的 logger 实例。"""
    return _loguru_logger.bind(source=source)


def get_logging_status() -> dict[str, Any]:
    """返回当前生效的日志配置与日志文件清单（供启动检查与 /api/logs/meta 使用）。"""
    with _CONFIG_LOCK:
        cfg = dict(_CURRENT_CONFIG) if _CURRENT_CONFIG else {
            "configured": False,
            "console_level": normalize_level(os.environ.get("SIGHT_LOG_LEVEL"), "INFO"),
            "file_level": normalize_level(os.environ.get("SIGHT_LOG_FILE_LEVEL"), "DEBUG"),
            "hub_level": normalize_level(os.environ.get("SIGHT_LOG_HUB_LEVEL"), "DEBUG"),
            "enable_file": _env_bool("SIGHT_LOG_ENABLE_FILE", True),
            "access_log": _env_bool("SIGHT_LOG_ACCESS", False),
            "rotation": os.environ.get("SIGHT_LOG_ROTATION", "").strip() or "10 MB",
            "retention": os.environ.get("SIGHT_LOG_RETENTION", "").strip() or "14 days",
            "log_dir": str(get_runtime_dir() / "logs"),
        }

    files: list[dict[str, Any]] = []
    log_dir = Path(cfg["log_dir"])
    if log_dir.is_dir():
        try:
            for item in sorted(
                log_dir.glob("*.log*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:20]:
                if not item.is_file():
                    continue
                st = item.stat()
                files.append(
                    {
                        "name": item.name,
                        "size": st.st_size,
                        "updated_at": datetime.fromtimestamp(st.st_mtime, tz=CST).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    }
                )
        except OSError:
            pass

    hub = get_log_hub()
    cfg["buffer_size"] = hub.size()
    cfg["buffer_capacity"] = hub.capacity
    cfg["files"] = files
    return cfg


def _install_bootstrap_handler() -> None:
    """模块导入期安装轻量控制台默认 Sink（不锁定 _CONFIGURED、不落盘），
    避免在调用 setup_logging() 之前（如独立脚本或 langgraph dev）回退到 loguru 原始杂乱格式。"""
    with _CONFIG_LOCK:
        if _CONFIGURED:
            return
        _loguru_logger.remove()
        _loguru_logger.configure(patcher=_patch_record)
        stream = _console_stream()
        if stream is not None:
            _loguru_logger.add(
                stream,
                level=normalize_level(os.environ.get("SIGHT_LOG_LEVEL"), "INFO"),
                format=(
                    "<dim>{time:HH:mm:ss}</dim> | "
                    "<level>{level: <7}</level> | "
                    "<cyan>{extra[source_padded]}</cyan> | "
                    "<level>{message}</level>"
                ),
                colorize=_should_use_color(stream),
                filter=_console_filter,
                backtrace=False,
                diagnose=False,
                enqueue=False,
            )


_install_bootstrap_handler()

