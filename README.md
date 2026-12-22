<div align="center">

# Sight

**多源公开实体画像与社交关系图谱分析平台**

*Multi-Platform Public Entity Profiling, Timeline Diffing & Social Graph Analytics Platform*

[![CI](https://img.shields.io/github/actions/workflow/status/element-17/Sight/ci.yml?branch=master&style=flat-square&logo=githubactions&logoColor=white&label=CI)](https://github.com/element-17/Sight/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/element-17/Sight?style=flat-square&logo=github&logoColor=white&label=Release)](https://github.com/element-17/Sight/releases)
[![Auto Release](https://img.shields.io/github/actions/workflow/status/element-17/Sight/release.yml?branch=master&style=flat-square&logo=githubactions&logoColor=white&label=Auto%20Release)](https://github.com/element-17/Sight/actions/workflows/release.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1%2B-000000?style=flat-square&logo=flask&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?style=flat-square&logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-5.9-3178C6?style=flat-square&logo=typescript&logoColor=white)
![Vite](https://img.shields.io/badge/Vite-8-646CFF?style=flat-square&logo=vite&logoColor=white)
![ECharts](https://img.shields.io/badge/ECharts-6-AA344D?style=flat-square&logo=apacheecharts&logoColor=white)
![Zustand](https://img.shields.io/badge/Zustand-5-443E38?style=flat-square)
![SQLite](https://img.shields.io/badge/SQLite-FTS5%20%2B%20sqlite--vec-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/Tests-Vitest%20%2B%20Playwright-2EAD33?style=flat-square&logo=playwright&logoColor=white)

<br /><br />

<img src="docs/assets/sight-demo.gif" alt="Sight 核心流程演示：多平台关系图谱、AI 人物侧写、长期情报库与时间线" width="96%" />

<sub>核心流程演示：跨平台社交关系图谱 → LangGraph AI 深度侧写与 24h 作息统计 → 长期情报库与四维自动撞库 → 行为时间线 Diff（演示数据均为虚构示例）</sub>

</div>

---

## 界面预览

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/sight-graph.png" alt="交互式多平台社交关系图谱" width="100%" /><br />
      <sub><b>交互式社交关系图谱</b> · 跨平台同名归并、面部同人与智能剪枝核心圈</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/sight-agent.png" alt="AI Agent 深度人物侧写与 24h 作息分布" width="100%" /><br />
      <sub><b>AI 人物侧写工作台</b> · <code>[E#]</code> 零幻觉证据溯源、执行轨迹与 24h 作息热力</sub>
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center">
      <img src="docs/assets/sight-intel.png" alt="长期多目标情报库 Write-time Hybrid RAG" width="88%" /><br />
      <sub><b>长期多目标情报库（Write-time Hybrid RAG）</b> · FTS5 + <code>sqlite-vec</code> 混合检索、双时态演进与跨目标四维自动撞库</sub>
    </td>
  </tr>
</table>

---

## 项目简介

**Sight** 是一个面向多平台公开数据的**实体信息聚合、行为时序演化分析与社交关系图谱可视化平台**。通过统一的平台适配器架构，将分散在各公开社区与内容平台中的碎片化公开信息整合为可追溯、可对比、可交互的结构化视图，适用于开源开发者调研、创作者公开档案分析与跨平台关系网络研究。

### 核心能力

- **多源公开数据聚合**：抽象统一 `Adapter` 契约与 `AdapterPool` 多凭证租借轮询池，支持 8 个公开平台的实体检索与聚合查询，配合 30 分钟快照 TTL 与内容哈希去重机制降低重复请求与表膨胀。
- **时序快照 Diff 与行为演化时间线**：持久化各时间节点的公开状态快照，通过逐对集合 Diff 自动推断跨时段变更窗口，并以 `dedup_key` 幂等落库，支持统一时间线检索与导出。
- **交互式社交关系图谱**：后端按平台隔离异步展开队列（内置速率限制、连续失败 5 次自动熔断与 `skip` 断点续拉），前端基于 **ECharts 6** 增量轮询并动态渲染实体关联网络。
- **实时运行终端（SSE）**：通过 `log_hub` 环形缓冲实时镜像后端任务与适配器运行状态，借助 Server-Sent Events 推送至前端可视化终端。
- **AI Agent 原生多模态与智能剪枝图谱侧写（LangGraph + Gemini / Anthropic / OpenAI）**：基于 LangGraph `StateGraph` 与独立 SQLite Checkpointer（支持人工确认 `interrupt()` 与失败断点 `stream(None)` 原地续跑），同时支持 **Google Gemini 原生多模态**、**Anthropic Messages 协议** 与 **OpenAI 兼容接口**，支持一键拉取各协议模型列表；内置 **智能剪枝社交图谱探索器**（先过滤认证大 V、高粉公众账号与机构号，再对高分非大 V 候选做定向 2-hop 三角闭合互查并沉淀为可打开的 ECharts 剪枝子图）、本机防盗链媒体缓存、跨平台视觉基线及多视频公开内容对比工具，输出带 `[E#]` 图文证据溯源与零幻觉校验的深度侧写报告。
- **长期多目标情报库与 Write-time Hybrid RAG（SQLite FTS5 + sqlite-vec）**：将传统被动问答升级为**面向业务的主动情报工作台**——以一等公民 `Entity` 实体活档案聚合跨平台账号与 `same` 关系边；每次侧写完成或增量核验时自动执行 **Graphiti 风格双时态事实演进**（`valid_at` / `invalid_at` / `superseded_by`，完整保留画像演化轨迹与 Delta Revision）；通过 **四维跨库自动撞库引擎**（过滤大 V 后的共同非大 V 社交同圈、视觉 `face_same`/`co_appear` 撞脸同框、IDF 稀有线索词 + `sqlite-vec` 语义向量碰撞、未归档节点疑似跨平台小号一键归并）主动浮现暗线；内置 **多目标并排对比矩阵（含 BFS 最短社交路径）**、**以人搜人（Lookalike）**、**真实关系图谱社区聚类** 及 **全库三路 RRF 混合检索**（离线零配置开箱可用，配置可选 Embedding 模型后自动启用 `sqlite-vec` 稠密向量加速），并向 LangGraph Agent 暴露 `search_local_archive` 与 `check_entity_collisions` 工具。

---

## 支持平台

| 类别 | 已集成公开平台 |
| :--- | :--- |
| 开源与技术社区 | GitHub |
| 影音与内容社区 | 哔哩哔哩、抖音、小红书、微博 |
| 音乐与兴趣社区 | 网易云音乐、QQ 音乐、原神 |

---

## 架构与数据流

```mermaid
flowchart LR
    UI["前端 React 19 + TypeScript + ECharts 6<br/>平台视图 / 情报库 / 时间线 / 关系图谱 / AI 侧写 / 实时终端"]
    API["routes/api.py<br/>REST + SSE 统一入口"]
    POOL["AdapterPool<br/>多凭证租借轮询池"]
    ADP["平台适配器 ×8"]
    CRED["credentials/accounts.json"]
    NET["多平台公开接口"]
    SVC["services<br/>intel(FTS5+vec/撞库/演化) / face / timeline / expand_queue"]
    DB["data/store.py<br/>SQLite 持久化 (FTS5 + sqlite-vec)"]
    LOG["log_hub<br/>环形缓冲 → SSE"]

    UI -->|HTTP / SSE| API
    API --> POOL
    API --> SVC
    SVC --> POOL
    POOL --> ADP
    ADP --> CRED
    ADP --> NET
    API --> DB
    SVC --> DB
    ADP --> LOG
    LOG --> UI
```

### 核心查询与图谱展开流程

```mermaid
flowchart TD
    S["用户输入：关键词 / UID"] --> SE["适配器 search_user 跨平台检索"]
    S --> ALL["GET /api/{platform}/all 聚合拉取"]
    ALL --> FRESH{"SQLite 快照在<br/>30 分钟 TTL 内？"}
    FRESH -->|是| REUSE["直接复用快照"]
    FRESH -->|否| PULL["AdapterPool 租借凭证实时拉取"]
    PULL --> HASH{"内容哈希 == 上次快照？"}
    HASH -->|是| MARK["仅更新校验标记，防止表膨胀"]
    HASH -->|否| WRITE["写入新快照"]
    REUSE --> VIEW["平台视图展示"]
    WRITE --> VIEW
    WRITE --> TL["timeline：逐对快照集合 Diff<br/>推断变更时间窗口并幂等落库"]
    S --> G["关系图谱：跨平台实体归并"]
    G --> Q["异步展开队列：按平台隔离<br/>限速 + 连续失败 5 次熔断 + 断点续拉"]
    Q --> FF["关注 / 粉丝关系增量拉取"]
    FF --> DB["节点与边落库"]
    DB --> P["前端增量轮询并合入图谱"]
    P -.-> G
```

---

## 快速开始

### 方式一：直接下载预打包独立可执行版（推荐，免装 Python）

前往 [GitHub Releases](https://github.com/element-17/Sight/releases/latest) 下载对应系统压缩包，解压后直接运行即可（默认自动打开浏览器并监听 `http://127.0.0.1:5001`）：

- **Windows (x64)**：`Sight-v*-windows-x64.zip` → 双击 `Sight.exe`（或 `start.bat`）
- **macOS (Apple Silicon)**：`Sight-v*-macos-arm64.tar.gz` → 运行 `./Sight` 或双击 `start.command`
- **Linux (x64)**：`Sight-v*-linux-x64.tar.gz` → 运行 `./Sight` 或 `./start.sh`

> 凭证 (`credentials/`)、SQLite 数据库 (`data/`) 与日志 (`logs/`) 默认保存在可执行文件同级目录，也可通过 `SIGHT_DATA_DIR` 环境变量自定义；支持 `--port` / `--host` / `--no-browser` 参数。小红书与抖音部分 JS 签名接口需本机安装 Node.js 22+，其余平台零外部依赖。

### 方式二：源码运行

#### 环境要求

- **Python** `3.10+`
- **Node.js** `22.12+`（前端构建与运行时依赖）

#### 构建前端并启动服务

```bash
# 1. 构建前端生产产物至 app/web/（该目录不纳入 Git 追踪）
cd frontend
npm ci
npm run build
cd ..

# 2. 启动 Python 后端与托管界面
python -m venv .venv
.venv\Scripts\activate          # Windows；macOS/Linux 使用 source .venv/bin/activate
pip install -r requirements.txt
python run.py                   # 默认监听 http://127.0.0.1:5001
```

### 前端开发与测试

```bash
cd frontend
npm install
npm run dev                     # Vite 开发服务器（默认 5173）
npm run typecheck               # TypeScript 类型检查
npm test                        # Vitest 单元测试
npm run test:e2e                # Playwright 端到端测试
npm run build                   # 构建生产产物至 app/web/
```

### 自动打包与发版（CI/CD）

本项目通过 [`.github/workflows/release.yml`](.github/workflows/release.yml) 实现自动测试、跨平台打包与 Release 发布：

- **自动发版**：每次推送到 `master` 分支时，CI 自动运行后端单测、前端类型检查/单元测试/构建与 Playwright E2E 测试，随后在 Windows、macOS、Linux 三端使用 PyInstaller 打包独立可执行程序并执行真实启动冒烟测试，全部通过后自动创建版本标签、生成分组 Changelog 与 `SHA256SUMS.txt` 并发布 GitHub Release。
- **语义化版本规则**：基于 Conventional Commits 自动递增——含 `BREAKING CHANGE:` / `!:` 升主版本，含 `feat:` 升次版本，其余提交升修订号（如 `v0.1.0 → v0.2.0 / v0.2.1`）。
- **按需控制**：在提交信息中加入 `[skip release]` 可跳过本次发版；也可推送 `v*.*.*` 标签或直接在 GitHub Actions 页面手动触发（支持自定义版本号、预发布标记与 `dry_run` 演练模式）。

---

## 凭证配置

可选凭证统一保存在本地 `credentials/accounts.json`（已被 `.gitignore` 忽略），推荐直接在界面「图谱页状态条 → 配置凭证」弹窗中管理，也可按如下格式手动配置多凭证轮询池：

```json
{
  "netease": [
    { "id": "primary", "name": "主账号", "cookie": "k=v; k2=v2", "enabled": true },
    { "id": "acc_xxx", "name": "附加账号", "cookie": "k=v", "enabled": true }
  ]
}
```

- `id` 为 `primary` 的条目作为默认主凭证，其余启用的条目自动参与 `AdapterPool` 轮询并发。
- 未配置凭证也可正常启动服务，仅对应需鉴权的公开平台接口受限。

### LangSmith 追踪与 Studio 调试（可选）

应用启动时会自动加载运行目录下的 `.env`（进程已有环境变量优先，`.env` 已被 `.gitignore` 忽略）。参考 [`.env.example`](.env.example) 配置 `LANGSMITH_TRACING=true`、`LANGSMITH_API_KEY`、`LANGSMITH_PROJECT=sight` 后，即可自动追踪 LangGraph 全链路节点、单次工具调用（`tool` Span）与 Gemini 原生多模态调用（`llm` Span，仅记录媒体元信息与 Token 用量，不上传原始二进制流），并按 `session_id` 聚合多轮追问与中断恢复线程。

如需在 **LangSmith Studio** 中可视化查看状态图拓扑并单步调试节点，可安装 `pip install -U "langgraph-cli[inmem]"` 后执行 `langgraph dev --allow-blocking`（读取根目录 [`langgraph.json`](langgraph.json) 与 [`app/agent/studio.py`](app/agent/studio.py)；Windows 中文环境建议在 `.env` 或终端中设置 `PYTHONUTF8=1` 以规避上游 `langgraph-api` 的 GBK 解码问题）。

---

## 项目结构

```text
Sight/
├── app/
│   ├── agent/                   # LangGraph 人物侧写 StateGraph、Tools、确定性统计器、SSE Runner 与 LLM 配置
│   ├── routes/                  # 模块化 REST / SSE Blueprint 路由（统一异常转 JSON 边界）
│   ├── platforms/               # 适配器抽象基类、AdapterPool 池化管理与 8 平台实现
│   ├── services/                # intel/(FTS5+vec 混合检索/四维撞库/双时态演化/社区聚类)、face_*、timeline、social_expander、expand_queue、log_hub
│   ├── data/                    # SQLite 快照 / 时间线 / 规范化图谱 / 人脸向量 / 情报库实体与双时态事实存储
│   ├── credentials/             # 本地凭证管理
│   └── web/                     # 前端生产构建静态产物（npm run build 生成，Git 忽略）
├── frontend/src/                # React 19 + TS + Zustand + ECharts 6 前端源码
├── tests/                       # 后端契约与单元测试（GitHub Actions CI 自动执行）
├── docs/                        # API 契约、架构开发手册与调研文档
└── run.py                       # 应用入口
```

---

## 工程文档

- [`docs/API.md`](docs/API.md)：REST / SSE 接口契约总览
- [`docs/MANUAL.md`](docs/MANUAL.md)：平台适配器规范、错误边界约定与新平台接入指南
- [`docs/LOGGING.md`](docs/LOGGING.md)：统一日志模块架构、分级准则、脱敏规则与配置规范
- [`docs/BILIBILI_ARCHIVES.md`](docs/BILIBILI_ARCHIVES.md)：公开存档数据源调研与接入说明

---

## 开源致谢

本项目在多平台适配、向量检索、AI Agent 编排以及长期多目标情报库架构设计中直接复用或深度参考了以下优秀开源项目，特此致谢：

### 直接复用的核心开源组件

| 开源项目 | 许可 | 在 Sight 中的用途 |
| :--- | :--- | :--- |
| [asg017/sqlite-vec](https://github.com/asg017/sqlite-vec) | Apache-2.0 / MIT | 情报库 SQLite 内核级向量余弦相似度检索扩展（`vec_distance_cosine`），未安装时无缝降级 NumPy / 纯 Python |
| [SQLite FTS5](https://www.sqlite.org/fts5.html) | Public Domain | 内置 `trigram` 全文倒排索引与 BM25 排序，零外部依赖支撑中英文全历史快照与证据混合检索 |
| [langchain-ai/langgraph](https://github.com/langchain-ai/langgraph) | MIT | AI 侧写智能体状态图编排、人工确认 `interrupt()` 中断与 SQLite 断点续跑 |
| [apache/echarts](https://github.com/apache/echarts) | Apache-2.0 | 交互式社交关系图谱与 24h 作息热力可视化渲染 |

### 架构思想与平台适配参考

| 上游项目 | 许可 | 借鉴与参考说明 |
| :--- | :--- | :--- |
| [getzep/graphiti](https://github.com/getzep/graphiti) | Apache-2.0 | 参考其双时态知识图谱（`valid_at` / `invalid_at` / `superseded_by`）与写入时事实演进/冲突失效机制，实现实体活档案增量演化 |
| [openaleph/openaleph](https://github.com/openaleph/openaleph) & [alephdata/followthemoney](https://github.com/alephdata/followthemoney) | MIT | 参考其统一 `Entity` 实体档案模型与入库自动交叉撞库（Cross-Referencing）工作流设计 |
| [OpenCTI-Platform/opencti](https://github.com/OpenCTI-Platform/opencti) | Apache-2.0 | 参考其事件驱动自动富化（Enrichment）与跨节点隐性关联自动写边推理架构 |
| [microsoft/graphrag](https://github.com/microsoft/graphrag) | MIT | 参考其基于图谱社区发现（Community Detection）生成宏观圈层画像的思路，结合 Sight 真实社交边实现隐性圈层聚类 |
| [cv-cat/DouYin_Spider](https://github.com/cv-cat/DouYin_Spider) | — | 抖音公开接口适配参考与问题修复 |
| [cv-cat/Spider_XHS](https://github.com/cv-cat/Spider_XHS) | — | 小红书公开接口适配参考 |
| [nghuyong/WeiboSpider](https://github.com/nghuyong/WeiboSpider) | MIT | 微博关注/粉丝列表请求构造参考 |

---

## 免责声明

本项目仅用于**全栈工程架构、多源数据聚合、图谱可视化与智能体分析技术的学习与研究**。使用本项目时请仅访问合法公开信息，严格遵守各平台服务条款、访问频率限制及相关隐私保护法律法规，严禁用于任何侵犯他人隐私或违反平台规则的用途。
