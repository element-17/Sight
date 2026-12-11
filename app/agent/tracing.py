"""
LangSmith 追踪统一封装模块。

设计原则（与项目多模态/防盗链/离线测试诉求一致）：
1. 零侵入降级：未开启追踪（或未安装 langsmith）时直接执行原函数，零网络请求与零额外开销；
2. 环境变量兼容：自动兼容 `LANGSMITH_*` 与 `LANGCHAIN_*` 命名空间，支持 `.env` 加载后刷新 LangSmith 内部缓存；
3. 细粒度可观测性：
   - 为 `runner.py` 构造带 `run_name`、`tags`、`metadata`、`configurable.thread_id` 的 LangGraph 运行配置；
   - 为 `tools.py` 的单次工具调用补全 `run_type="tool"` 子 Span（仅记录清洗后的入参和摘要输出）；
   - 为 `multimodal.py` 的原生 `google-genai` SDK 调用补全 `run_type="llm"` 子 Span（只记录媒体元信息与 token 用量，不上传图片/视频二进制流）；
4. 安全退出：进程退出前在明确时限内（`SIGHT_TRACE_FLUSH_TIMEOUT_MS`，默认 3000ms）刷出队列，绝不阻塞退出。
"""
from __future__ import annotations

import atexit
import os
from typing import Any, Callable, Optional, Sequence, TypeVar

T = TypeVar("T")

DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"
DEFAULT_LANGSMITH_PROJECT = "sight"
DEFAULT_FLUSH_TIMEOUT_MS = 3000

_TRUTH_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

_ATEXIT_REGISTERED = False


def _ensure_atexit_flush() -> None:
    global _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(flush_tracing)
        _ATEXIT_REGISTERED = True


def _first_non_empty_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip()
    return ""


def _parse_bool_flag(raw: str) -> Optional[bool]:
    s = (raw or "").strip().lower()
    if s in _TRUTH_VALUES:
        return True
    if s in _FALSE_VALUES:
        return False
    return None


def clear_langsmith_env_cache() -> None:
    """清除 `langsmith.utils.get_env_var` 的 lru_cache，使动态加载的 `.env` 立即生效。"""
    try:
        from langsmith import utils as ls_utils

        cache_clear = getattr(ls_utils.get_env_var, "cache_clear", None)
        if callable(cache_clear):
            cache_clear()
    except Exception:
        pass


def normalize_tracing_env() -> None:
    """
    规范化 LangSmith 追踪开关值并刷新缓存。
    LangSmith SDK 严格判断 `== "true"`，若用户在 `.env` 中写了 `True` / `1` / `yes`，自动转为 `"true"`；
    若已启用追踪且未指定项目名，默认设置为 `sight`。
    """
    for var_name in (
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING",
        "LANGCHAIN_TRACING_V2",
    ):
        raw = os.environ.get(var_name)
        if raw is None or not raw.strip():
            continue
        parsed = _parse_bool_flag(raw)
        if parsed is True and raw != "true":
            os.environ[var_name] = "true"
        elif parsed is False and raw != "false":
            os.environ[var_name] = "false"

    flag_raw = _first_non_empty_env(
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING",
    )
    if _parse_bool_flag(flag_raw) is True:
        if not _first_non_empty_env("LANGSMITH_PROJECT", "LANGCHAIN_PROJECT"):
            os.environ["LANGSMITH_PROJECT"] = DEFAULT_LANGSMITH_PROJECT
        _ensure_atexit_flush()

    clear_langsmith_env_cache()


def get_tracing_status() -> dict[str, Any]:
    """返回当前 LangSmith 追踪配置状态（脱敏，不含 API Key 明文）。"""
    flag_raw = _first_non_empty_env(
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING",
    )
    flag_enabled = _parse_bool_flag(flag_raw) is True
    api_key = _first_non_empty_env("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY")
    has_api_key = bool(api_key)
    project = (
        _first_non_empty_env("LANGSMITH_PROJECT", "LANGCHAIN_PROJECT")
        or DEFAULT_LANGSMITH_PROJECT
    )
    endpoint = (
        _first_non_empty_env("LANGSMITH_ENDPOINT", "LANGCHAIN_ENDPOINT")
        or DEFAULT_LANGSMITH_ENDPOINT
    )
    return {
        "enabled": flag_enabled and has_api_key,
        "flag_enabled": flag_enabled,
        "has_api_key": has_api_key,
        "project": project,
        "endpoint": endpoint,
    }


def is_tracing_active() -> bool:
    """当前上下文或全局环境变量下是否启用了 LangSmith 追踪（兼容 `tracing_context`）。"""
    try:
        from langsmith.utils import tracing_is_enabled

        return bool(tracing_is_enabled())
    except Exception:
        return False


def _sanitize_value(value: Any, *, max_str: int = 800, max_items: int = 30, depth: int = 0) -> Any:
    """将任意入参裁剪为安全、紧凑的 JSON 友好结构，避免大文本或不可序列化对象拖慢上报。"""
    if depth >= 4:
        return str(value)[:max_str]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= max_str else f"{value[:max_str]}…(len={len(value)})"
    if isinstance(value, (bytes, bytearray)):
        return f"<bytes len={len(value)}>"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_items:
                out["__truncated__"] = f"+{len(value) - max_items} keys"
                break
            out[str(k)] = _sanitize_value(v, max_str=max_str, max_items=max_items, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        trimmed = [
            _sanitize_value(v, max_str=max_str, max_items=max_items, depth=depth + 1)
            for v in seq[:max_items]
        ]
        if len(seq) > max_items:
            trimmed.append(f"...(+{len(seq) - max_items} items)")
        return trimmed
    return str(value)[:max_str]


def build_graph_run_config(
    session_id: str,
    *,
    kind: str,
    action: str = "run",
    title: str = "",
    target_query: str = "",
    platforms: Optional[Sequence[str]] = None,
    graph_id: Optional[int] = None,
    provider: str = "",
    model: str = "",
) -> dict[str, Any]:
    """
    构造 LangGraph `compiled.stream(..., config=...)` 运行配置：
    - 保留 `configurable.thread_id = session_id`（支持 SqliteSaver 断点与 LangSmith Threads 聚合）；
    - 注入语义化 `run_name`、`tags` 与 `metadata`，便于在 LangSmith 面板中按会话/任务/模型检索。
    """
    if kind == "followup":
        run_name = "sight.followup"
    elif action == "resume":
        run_name = "sight.profile.resume"
    elif action == "continue":
        run_name = "sight.profile.continue"
    else:
        run_name = "sight.profile"

    tags: list[str] = ["sight", f"kind:{kind}", f"action:{action}"]
    if provider:
        tags.append(f"provider:{provider}")
    if model:
        tags.append(f"model:{model}")

    clean_platforms = sorted({str(p).strip() for p in (platforms or []) if str(p).strip()})
    metadata: dict[str, Any] = {
        "session_id": session_id,
        "thread_id": session_id,
        "kind": kind,
        "action": action,
    }
    if title:
        metadata["title"] = title[:120]
    if target_query:
        metadata["target_query"] = target_query[:120]
    if clean_platforms:
        metadata["platforms"] = clean_platforms
    if graph_id is not None:
        metadata["graph_id"] = graph_id
    if provider:
        metadata["provider"] = provider
    if model:
        metadata["model"] = model

    if is_tracing_active():
        _ensure_atexit_flush()

    return {
        "configurable": {"thread_id": session_id},
        "run_name": run_name,
        "tags": tags,
        "metadata": metadata,
    }


def trace_tool_call(
    tool_name: str,
    tool_args: dict[str, Any],
    fn: Callable[[], T],
    *,
    metadata: Optional[dict[str, Any]] = None,
    describe_output: Optional[Callable[[T], dict[str, Any]]] = None,
) -> T:
    """
    将单次工具分发包装为 LangSmith `run_type="tool"` 子 Span。
    未启用追踪时直接执行原函数，不产生任何网络开销。
    """
    if not is_tracing_active():
        return fn()

    try:
        from langsmith import traceable
    except Exception:
        return fn()

    _ensure_atexit_flush()
    safe_args = _sanitize_value(tool_args or {})
    run_meta = {"tool_name": tool_name, **(metadata or {})}

    def _process_inputs(_raw: dict[str, Any]) -> dict[str, Any]:
        return {"tool": tool_name, "args": safe_args}

    def _process_outputs(raw: Any) -> dict[str, Any]:
        if raw is None:
            return {}
        if describe_output is not None:
            try:
                return _sanitize_value(describe_output(raw), max_str=1600)
            except Exception:
                return {}
        return {"output": _sanitize_value(raw, max_str=1600)}

    @traceable(
        name=tool_name or "sight_tool",
        run_type="tool",
        tags=["sight", "tool", f"tool:{tool_name}"],
        metadata=run_meta,
        process_inputs=_process_inputs,
        process_outputs=_process_outputs,
    )
    def _traced_invoke(_args: dict[str, Any]) -> T:
        return fn()

    return _traced_invoke(safe_args)


def extract_gemini_usage(resp: Any) -> Optional[dict[str, int]]:
    """从原生 `google-genai` 响应对象中提取标准 LangSmith `usage_metadata`。"""
    usage = getattr(resp, "usage_metadata", None)
    if usage is None:
        return None
    in_tok = getattr(usage, "prompt_token_count", None)
    out_tok = getattr(usage, "candidates_token_count", None)
    tot_tok = getattr(usage, "total_token_count", None)
    result: dict[str, int] = {}
    if isinstance(in_tok, int) and in_tok >= 0:
        result["input_tokens"] = in_tok
    if isinstance(out_tok, int) and out_tok >= 0:
        result["output_tokens"] = out_tok
    if isinstance(tot_tok, int) and tot_tok >= 0:
        result["total_tokens"] = tot_tok
    elif "input_tokens" in result and "output_tokens" in result:
        result["total_tokens"] = result["input_tokens"] + result["output_tokens"]
    return result or None


def trace_gemini_multimodal(
    name: str,
    *,
    model: str,
    prompt: str,
    media_summary: list[dict[str, Any]],
    fn: Callable[[], tuple[str, Any]],
    metadata: Optional[dict[str, Any]] = None,
    extra_tags: Optional[Sequence[str]] = None,
) -> str:
    """
    将原生 `google-genai` SDK 的多模态调用包装为 LangSmith `run_type="llm"` 子 Span。

    - 只上传文本 prompt、输出文本、媒体元数据（label/platform/mime_type/size_bytes）与 token 用量；
    - 绝不上传图片或视频二进制字节流；
    - `fn()` 应返回 `(analysis_text, raw_genai_response)`，本函数返回 `analysis_text`。
    """
    if not is_tracing_active():
        analysis_text, _ = fn()
        return analysis_text

    try:
        from langsmith import get_current_run_tree, traceable
    except Exception:
        analysis_text, _ = fn()
        return analysis_text

    _ensure_atexit_flush()
    tags = ["sight", "multimodal", "provider:gemini", *(extra_tags or ())]
    run_meta = {
        "ls_provider": "google_genai",
        "ls_model_name": model,
        "provider": "gemini",
        "model": model,
        "media_count": len(media_summary),
        **(metadata or {}),
    }
    safe_inputs = {
        "model": model,
        "prompt": _sanitize_value(prompt, max_str=4000),
        "media": _sanitize_value(media_summary, max_str=300),
    }

    def _process_inputs(_raw: dict[str, Any]) -> dict[str, Any]:
        return safe_inputs

    def _process_outputs(raw: Any) -> dict[str, Any]:
        if raw is None:
            return {}
        return {
            "output": _sanitize_value(str(raw), max_str=6000),
            "provider": "gemini",
            "model": model,
        }

    @traceable(
        name=name,
        run_type="llm",
        tags=tags,
        metadata=run_meta,
        process_inputs=_process_inputs,
        process_outputs=_process_outputs,
    )
    def _traced_call(_payload: dict[str, Any]) -> str:
        analysis_text, raw_resp = fn()
        usage = extract_gemini_usage(raw_resp)
        if usage:
            rt = get_current_run_tree()
            if rt is not None:
                try:
                    rt.set(usage_metadata=usage)
                except Exception:
                    pass
        return analysis_text

    return _traced_call(safe_inputs)


def flush_tracing(timeout_s: Optional[float] = None) -> None:
    """进程退出或关闭运行器前，在明确时限内刷出 LangSmith 缓冲队列，超时直接返回不阻塞。"""
    if timeout_s is None:
        raw_ms = os.environ.get("SIGHT_TRACE_FLUSH_TIMEOUT_MS", "").strip()
        try:
            ms = int(raw_ms) if raw_ms else DEFAULT_FLUSH_TIMEOUT_MS
        except ValueError:
            ms = DEFAULT_FLUSH_TIMEOUT_MS
        timeout_s = max(0.1, ms / 1000.0)

    try:
        from langsmith import run_trees as rt

        client = getattr(rt, "_CLIENT", None)
        if client is not None and hasattr(client, "flush"):
            try:
                client.flush(timeout=timeout_s)
            except TypeError:
                # 兼容旧版不支持 timeout 参数的 flush()
                client.flush()
    except Exception:
        pass
