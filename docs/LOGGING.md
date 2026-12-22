# Sight 日志模块设计规范

本规范定义 Sight 后端统一日志架构、模块命名、级别准则、格式约定、落盘轮转、安全脱敏与前端实时日志消费契约，作为全项目日常开发与代码审查的唯一日志标准。

---

## 1. 设计目标与核心原则

1. **单一入口**：全项目统一通过 `app/logging_config.py`（基于 `loguru`）输出日志，禁止在非 `__main__` 业务代码中使用裸 `print()`、散落 `open(..., "a")` 写野日志文件或自行 `logging.basicConfig()`。
2. **三端同源**：控制台终端、前端「运行日志」SSE 面板、磁盘日志文件全部由同一套 `loguru` Pipeline 分发，保证级别、来源与脱敏结果一致。
3. **默认安静、落盘详尽**：
   - 控制台默认仅输出 `INFO` 及以上，并屏蔽高频轮询与成功态 HTTP 访问行，保持终端清爽；
   - 主日志文件 `logs/sight.log` 默认记录 `DEBUG` 及以上且包含源码定位，方便事后溯源；
   - 内存缓冲 `LogHub` 默认保留 `DEBUG` 及以上（上限 2000 条），前端面板默认展示「常规（INFO+）」并支持一键切换查看「含调试 / 警告+ / 仅错误」。
4. **安全优先**：统一脱敏 Cookie / Bearer Token / API Key，所有文件 Sink 强制 `diagnose=False`，防止异常堆栈局部变量泄露登录态或模型密钥。
5. **便携与测试隔离**：日志目录统一经 `app.paths.get_runtime_dir() / "logs"` 解析（兼容源码与 PyInstaller 独立包）；在 `unittest` / `pytest` 环境下默认关闭文件落盘，避免污染仓库 `logs/` 目录。

---

## 2. 架构与数据流

```mermaid
flowchart LR
    B["业务模块 get_logger(source)"] --> P["loguru 统一管线<br/>patcher: 补全 source + 敏感脱敏"]
    S["标准库 logging<br/>Flask / Werkzeug / httpx / urllib3"] --> I["InterceptHandler<br/>HTTP 状态码分级 + 轮询降噪"]
    I --> P
    R["移植采集代码<br/>from loguru import logger"] --> P
    F["routes/common.py<br/>_log_fetch()"] --> P

    P --> C["Console Sink<br/>默认 INFO · 对齐彩色"]
    P --> H["LogHub Sink<br/>默认 DEBUG · 2000 条环形缓冲"]
    P --> M["logs/sight.log<br/>默认 DEBUG · 按大小轮转"]
    P --> E["logs/error.log<br/>仅 ERROR+ · delay 创建"]
    P --> A["logs/fetch_YYYYMMDD.log<br/>audit=fetch · 按天轮转"]

    H --> API["GET /api/logs/recent<br/>GET /api/logs/stream (SSE)<br/>GET /api/logs/meta"]
    API --> UI["前端 TerminalPanel.tsx<br/>级别过滤 + 来源着色 + 复制"]
```

### 核心实现文件

| 模块 | 路径 | 职责 |
|---|---|---|
| 统一日志配置 | `app/logging_config.py` | `setup_logging()`、`get_logger()`、`get_logging_status()`、`InterceptHandler`、敏感脱敏与多 Sink 装配 |
| 进程内日志中枢 | `app/services/log_hub.py` | 线程安全环形缓冲 `LogHub`、级别归一化与多条件筛选，支撑 SSE 实时流 |
| 日志 HTTP / SSE 路由 | `app/routes/logs_routes.py` | `/api/logs/recent`、`/api/logs/stream`、`/api/logs/meta` |
| 抓取审计入口 | `app/routes/common.py` | `_log_fetch()` 统一路由至 `fetch:{platform}` 与按天抓取审计文件 |
| 配置常量与环境变量 | `app/config.py` / `.env.example` | 集中声明 `SIGHT_LOG_*` 配置项与默认值 |
| 前端日志面板 | `frontend/src/components/TerminalPanel.tsx` | 级别过滤芯片组、关键字搜索、来源模块配色、无障碍状态播报与复制 |

---

## 3. 模块来源（`source`）命名规范

所有日志必须携带规范的 `source` 标签（小写英文 + 点号分层），通过 `get_logger("<source>")` 绑定；**消息体中不再手动重复写 `[B站]`、`[Timeline]`、`[ExpandQueue]` 等中文/英文中括号前缀**。

| 分类 | `source` 格式 | 示例 | 说明 |
|---|---|---|---|
| 启动与系统 | `startup` / `system` | `startup` | `run.py` 启动探测、环境与服务生命周期 |
| HTTP 接入层 | `http` | `http` | Werkzeug / Flask 访问日志（4xx→WARN、5xx→ERROR） |
| 平台适配器 | `platform.<platform_id>` | `platform.bilibili`、`platform.douyin`、`platform.xhs` | 8 大平台适配器及移植采集代码（自动按包路径映射） |
| 平台抓取审计 | `fetch:<platform_id>` | `fetch:netease`、`fetch:multi` | `/api/all` 与 `/api/timeline` 聚合抓取结果与耗时 |
| 业务服务 | `service.<name>` | `service.timeline`、`service.expand`、`service.web_login`、`service.qqmusic_qr` | `app/services/` 下各领域服务 |
| 路由层 | `route.<name>` | `route.timeline`、`route.platform` | 路由层特有事件 |
| 数据存储 | `data` / `data.<name>` | `data.store` | SQLite 快照、图谱、情报库读写 |
| 凭证管理 | `credentials` | `credentials` | `accounts.json` 读写与状态异常 |
| AI Agent | `agent` / `agent.<submod>` | `agent`、`agent.config` | LangGraph 执行阶段、工具进度、LLM 配置加载 |

> 对于直接 `from loguru import logger` 的历史/第三方移植代码（如 `app/platforms/douyin/ref_*`、`app/platforms/xhs/ref_*`），`app/logging_config.py` 的 `infer_source()` 会自动根据模块路径映射到对应 `platform.<id>`，无需侵入式改造上游移植文件。

---

## 4. 日志级别定义与使用准则

| 级别 | 控制台默认 | 主文件默认 | 前端标签 | 适用场景 | 禁止事项 |
|---|---|---|---|---|---|
| `DEBUG` | 隐藏 | 落盘 | `DBG` | 缓存/快照命中、单次拉取条数明细、Cookie 字段数量、中间解析统计、2xx/3xx 常规 HTTP 访问 | 不得把真实异常或用户需要感知的失败降级到 DEBUG |
| `INFO` | 输出 | 落盘 | `INF` | 服务启动检查摘要、时间线构建总结果、任务恢复数量、独立浏览器登录拉起、Agent 关键阶段推进 | 禁止在循环体或单平台多子步骤中连续刷出大量 INFO |
| `SUCCESS` | 输出 | 落盘 | `OK ` | 平台连通校验通过、服务面板就绪、浏览器登录凭证保存成功、`/api/all` 或 `/api/timeline` 抓取完成 | 仅用于明确里程碑或聚合操作成功 |
| `WARNING` | 输出 | 落盘 | `WRN` | 可恢复异常与退避重试（HTTP 412/429、B 站 `-799`、SSL 降级 curl）、缺少 Cookie、部分模块加载失败、队列熔断暂停、4xx HTTP 响应 | 不可忽略的崩溃性错误不要只记 WARNING |
| `ERROR` | 输出 | 落盘 + `error.log` | `ERR` | 重试耗尽后的最终失败、数据库落库失败、关键任务异常中断、5xx HTTP 响应、子进程异常退出 | 记录异常堆栈优先使用 `logger.exception(...)` |
| `CRITICAL` | 输出 | 落盘 + `error.log` | `ERR` | 进程无法继续运行的致命故障 | 日常业务错误不得滥用 CRITICAL |

---

## 5. 输出通道与格式规范

### 5.1 控制台（Console Sink）
采用等宽定长对齐格式，默认按 TTY 自动决定是否启用 ANSI 彩色（可通过 `SIGHT_LOG_COLOR` 强制开关）：

```text
HH:mm:ss | LEVEL   | source             | message
```

示例：
```text
22:45:10 | INFO    | startup            | Sight (v0.2.0) · 多源实体画像与关系图谱平台启动检查
22:45:11 | SUCCESS | startup            | ✓ 哔哩哔哩: DemoUser (UID: 123456)
22:45:14 | WARNING | platform.bilibili  | 频率限制 (-799)，等待 4.5s 重试... endpoint=/x/space/arc/search
22:45:16 | SUCCESS | fetch:netease      | GET /all uid=1619827859 OK (342.1ms)
```

### 5.2 主运行日志（`logs/sight.log`）
记录完整日期、毫秒、来源及精确源码位置（`module:function:line`）：

```text
YYYY-MM-DD HH:mm:ss.SSS | LEVEL   | source             | module:function:line | message
```

### 5.3 错误汇总日志（`logs/error.log`）
- 与 `sight.log` 相同格式，仅接收 `ERROR` 及以上级别；
- 启用 `delay=True`（无错误时不创建空文件）；
- 启用 `backtrace=True, diagnose=False`（记录调用栈但不展开可能含 Cookie/Key 的局部变量值）。

### 5.4 抓取审计日志（`logs/fetch_YYYYMMDD.log`）
由 `_log_fetch()` 触发，按天零点轮转、延迟创建，保留单行定宽竖线表格格式，方便 grep / awk 统计耗时与成功率：

```text
2026-12-22 22:45:16 | GET /all | netease  | uid=1619827859      | OK   |   342.1ms
2026-12-22 22:45:20 | GET /all | weibo    | uid=6136329850      | FAIL |     4.2ms | auth_expired: ...
```

### 5.5 内存日志中枢（`LogHub` / SSE JSON 契约）
每条推送给前端的 JSON 对象结构如下：

```json
{
  "seq": 42,
  "boot": "a1b2c3d4",
  "ts": "12-22 22:45:16",
  "level": "success",
  "source": "fetch:netease",
  "text": "GET /all uid=1619827859 OK (342.1ms)"
}
```

- `level` 严格归一化为 `"debug" | "info" | "success" | "warn" | "error"`；
- `boot` 为当前进程随机标识，后端重启后 `boot` 变更且 `seq` 归零，前端据此自动清空旧缓冲并重新同步。

---

## 6. 落盘、轮转与清理策略

| 文件 | 路径解析 | 触发轮转 | 保留周期 | 延迟创建 (`delay`) |
|---|---|---|---|---|
| 主运行日志 | `<runtime_dir>/logs/sight.log` | 默认 `10 MB` (`SIGHT_LOG_ROTATION`) | 默认 `14 days` (`SIGHT_LOG_RETENTION`) | 是 |
| 错误日志 | `<runtime_dir>/logs/error.log` | 默认 `10 MB` (`SIGHT_LOG_ROTATION`) | 默认 `14 days` (`SIGHT_LOG_RETENTION`) | 是 |
| 抓取审计日志 | `<runtime_dir>/logs/fetch_YYYYMMDD.log` | 每日 `00:00` | 默认 `14 days` (`SIGHT_LOG_RETENTION`) | 是 |

- `<runtime_dir>` 由 `app.paths.get_runtime_dir()` 决定：环境变量 `SIGHT_DATA_DIR` > PyInstaller 打包后的可执行文件同级目录 > 源码仓库根目录。
- 在自动化测试（`unittest` / `pytest`）下若未显式设置 `SIGHT_LOG_ENABLE_FILE=true`，文件落盘默认关闭，测试可在 `tmp_path` / `tempfile` 中通过 `setup_logging(force=True, enable_file=True, log_dir=...)` 独立验证落盘行为。

---

## 7. 噪音控制与安全脱敏规范

### 7.1 HTTP 与第三方库降噪
1. **高频轮询静默**：以下路径返回 `< 400` 时直接丢弃，不入控制台、不入 `LogHub`、不落盘：
   - `/api/logs/recent`、`/api/logs/stream`、`/api/logs/meta`
   - `/api/graph/expand/status`
   - `/api/face/scan/jobs/*`
   - `/api/agent/sessions/<id>/events`、`/api/agent/sessions/<id>/stream`
   - `/assets/*`、`/favicon.svg`
2. **HTTP 状态码分级**：其余 Werkzeug 访问日志剥离 ANSI 码后简化为 `METHOD /path -> STATUS`：
   - `5xx` → `ERROR`
   - `4xx` → `WARNING`
   - `2xx / 3xx` → 默认 `DEBUG`（设 `SIGHT_LOG_ACCESS=true` 时提升为 `INFO`）
3. **第三方库抑制**：`urllib3`、`requests`、`httpcore`、`httpx`、`asyncio`、`charset_normalizer`、`PIL`、`playwright`、`openai`、`anthropic`、`google`、`google_genai`、`langchain*`、`langgraph`、`langsmith`、`onnxruntime` 均默认抑制到 `WARNING`。

### 7.2 敏感信息自动脱敏
`app/logging_config.py` 的 `redact_sensitive()` 在统一 patcher 中自动执行，覆盖：
- `Authorization: Bearer <token>` → `Authorization: Bearer ***`
- `Cookie: <raw>` → `Cookie: ***`
- 平台登录态与密钥字段（`SESSDATA`、`MUSIC_U`、`BDUSS`、`STOKEN`、`SUB`、`SUBP`、`qm_keyst`、`p_skey`、`skey`、`web_session`、`sessionid_ss`、`passport_csrf_token`、`api_key`、`apikey`、`access_token`、`refresh_token`、`secret_key`、`LANGSMITH_API_KEY`、`GEMINI_API_KEY`、`ANTHROPIC_API_KEY`、`OPENAI_API_KEY`）的值替换为 `***`
- 常见密钥前缀（`sk-...`、`lsv2_pt_...`、`lsv2_sk_...`、`AIza...`）自动保留短前缀并打码

**开发硬性约定**：不得主动在日志中拼接 Cookie 片段（包括 `sid[:10]` 等截断明文），如需记录凭证存在性请使用布尔值或字段个数（例如 `cookies=18, has_session=True`）。

---

## 8. 环境变量配置表

以下变量均可在根目录 `.env` 或系统环境变量中配置（进程环境变量优先）：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `SIGHT_LOG_LEVEL` | `INFO` | 控制台最低输出级别（`TRACE/DEBUG/INFO/SUCCESS/WARNING/ERROR/CRITICAL`） |
| `SIGHT_LOG_FILE_LEVEL` | `DEBUG` | `logs/sight.log` 最低落盘级别 |
| `SIGHT_LOG_HUB_LEVEL` | `DEBUG` | 内存 `LogHub`（前端 SSE 面板数据源）最低收集级别 |
| `SIGHT_LOG_ENABLE_FILE` | `true`（测试环境默认 `false`） | 是否开启文件落盘 |
| `SIGHT_LOG_ACCESS` | `false` | 是否在控制台输出正常 `2xx/3xx` HTTP 访问日志（`4xx/5xx` 始终输出） |
| `SIGHT_LOG_ROTATION` | `10 MB` | `sight.log` / `error.log` 轮转阈值（支持 loguru 格式，如 `20 MB`、`00:00`） |
| `SIGHT_LOG_RETENTION` | `14 days` | 历史日志文件保留周期 |
| `SIGHT_LOG_COLOR` | 自动检测 TTY | 显式设为 `true` / `false` 强制开启或关闭控制台彩色 |

---

## 9. 开发者接入指南与审查清单

### 推荐写法

```python
from app.logging_config import get_logger

logger = get_logger("platform.bilibili")

def fetch_profile(uid: str):
    logger.debug(f"开始拉取用户资料 uid={uid}")
    try:
        data = request_api(uid)
        logger.debug(f"用户资料拉取完成 uid={uid}")
        return data
    except RateLimitError as e:
        logger.warning(f"触发频率限制，退避重试 uid={uid}: {e}")
        raise
    except Exception:
        logger.exception(f"拉取用户资料发生未预期异常 uid={uid}")
        raise
```

### 通道微调（按需）
仅在极少数特殊场景可通过 `bind(...)` 精细控制单条日志的落点：
- `logger.bind(hub=False).info(...)`：仅控制台与文件，不推前端面板；
- `logger.bind(console=False).debug(...)`：仅文件与前端，不打控制台；
- `logger.bind(file=False).info(...)`：不落盘。

### 代码审查清单（PR / 提交前自检）
- [ ] `app/` 与 `run.py` 非 `if __name__ == "__main__":` 代码中无新增裸 `print()`（`tests/test_logging_system.py` 已内置 AST 回归检查）；
- [ ] 使用 `get_logger("<规范 source>")`，消息正文不重复写 `[模块名]` 前缀；
- [ ] 高频缓存命中 / 单项计数使用 `debug`，不要刷屏 `info`；
- [ ] 日志中不包含完整或截断的 Cookie / Token / API Key；
- [ ] 不在 `tmp/` 等目录手动 `open(..., "w")` 写零散错误日志。

---

## 10. 接口与前端面板说明

### 后端接口（均挂在 `/api` 前缀下）
- `GET /api/logs/recent?after=0&limit=500&level=warn,error&source=platform`：增量拉取内存日志尾部，`level`（逗号分隔）与 `source`（子串匹配）为可选过滤参数。
- `GET /api/logs/stream?after=0&level=...&source=...`：SSE 实时日志流，15 秒无新日志发送 `: keepalive`。
- `GET /api/logs/meta`：返回当前日志配置（生效级别、轮转/保留策略、缓冲容量及 `logs/` 目录下最近 20 个文件摘要）。

### 前端「运行日志」面板（`TerminalPanel.tsx`）
- **级别过滤模式**：默认选中「常规」（隐藏 `DBG` 保持清爽），支持一键切换「警告+」、「仅错误」、「含调试」，并实时展示错误/警告/调试计数徽标；
- **多维搜索**：输入框同时匹配日志正文、模块 `source` 与级别名；
- **清晰排版与复制**：每行按 `时间 + 级别短标 (DBG/INF/OK/WRN/ERR) + 来源模块着色 + 正文` 渲染，复制按钮输出 `[ts] [LEVEL] [source] text` 规范文本，支持无剪贴板权限环境降级复制与屏幕阅读器状态播报。
