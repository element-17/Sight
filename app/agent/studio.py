"""
LangSmith Studio / LangGraph Studio（`langgraph dev`）图入口。

与 `app/agent/runner.py` 的生产运行器不同：
- 不传自定义 `SqliteSaver` checkpointer，由 `langgraph dev` 内置持久化层接管线程状态与 `interrupt()` 断点恢复；
- 复用 Sight 当前运行目录的 `DataStore`（默认 `data/snapshots.db`，可通过 `SIGHT_DATA_DIR` 隔离）与 `credentials/`，
  因此在 Studio 中可直接查看完整节点连线拓扑，并按真实本地快照 / 凭证单步调试。

启动方式：
    .\\.venv\\Scripts\\langgraph.exe dev --allow-blocking
"""
from __future__ import annotations

from typing import Any, Optional

from app.agent.graph import compile_profile_graph
from app.data.store import DataStore
from app.paths import load_runtime_env

_STUDIO_STORE: Optional[DataStore] = None


def _get_studio_store() -> DataStore:
    global _STUDIO_STORE
    if _STUDIO_STORE is None:
        _STUDIO_STORE = DataStore()
    return _STUDIO_STORE


def make_graph(config: Optional[dict[str, Any]] = None):
    """
    LangGraph CLI 工厂入口（`langgraph.json` -> `./app/agent/studio.py:make_graph`）。
    延迟加载 `.env` 与 `DataStore`，避免模块导入时产生数据库副作用。
    """
    _ = config
    load_runtime_env()
    return compile_profile_graph(_get_studio_store(), checkpointer=None)
