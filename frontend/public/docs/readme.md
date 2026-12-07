# AuditAI · AI Agent 审计协作平台

[English](readme.en.md) · [中文](readme.md) · [项目用途](#overview) · [系统架构](#architecture) · [工程难点](#engineering-challenges) · [技术栈](#tech-stack) · [源码导览](#source-guide) · [部署与开发](#running-locally)

> 面向审计证据整理与底稿起草的全栈 AI 应用：将原始材料转为可复核的结构化事实，再结合选定事实、模板和审计人员指令生成底稿或报告草稿。

项目把文档处理、LLM 调用、后台任务、人工复核、版本记录和业务数据管理串成一套工作流。工程重点是让较慢且输出不确定的模型请求，能够在可观察、可重试、有来源依据的应用流程中工作。

<a id="overview"></a>
## 项目是做什么的

审计材料通常分散在财务报表、合同、会计记录、内控制度、函证和扫描件中。审计人员需要反复阅读、摘录、核对来源，再把不同文件中的信息组织成底稿。直接让模型阅读全部材料并生成一篇报告，会遇到上下文过长、来源难查、输出不稳定和人工修改难保留等问题。

AuditAI 将工作拆为“项目 → 证据 → 候选事实 → 人工复核 → 底稿 → 修订与跟进”。用户决定解析重点、选取哪些事实与知识库内容、需要什么格式，并对最终内容负责。

| 读者关心的问题 | 项目中的具体实现 |
|---|---|
| 谁使用 | 需要整理材料和起草工作底稿的审计人员，以及复核材料、跟进任务的使用者。 |
| 输入什么 | PDF、DOCX、图片和文本材料；解析指令；用户维护的模板、范例和 Agent 策略。 |
| 输出什么 | 带来源信息的候选事实、底稿或报告章节草稿、生成依据附录、修订历史和补材料任务。 |
| 技术重点 | React/TypeScript 前端、FastAPI API、PostgreSQL 数据建模、Celery/Redis 后台任务，以及受预算控制的 LLM 工作流。 |
| 人工负责什么 | 核验事实、判断证据是否充分、选择适用准则和审计程序、复核并决定是否使用生成内容。 |

### 一个具体场景

以收入审计材料整理为例：上传一份销售合同、一组凭证说明和一份内控制度后，使用者可以要求系统分别提取合同主体、期间、金额、审批要求和例外情况。系统保存候选事实及来源；审计人员核对后，选择相关事实，要求生成“审计目标、证据摘要、待核实差异、后续程序建议”四部分底稿草稿。

如果某个金额存在异议，可以回到原事实填写修正意见并触发重解析，再调整底稿。这个场景说明的是可使用的工作方式，不代表系统已对真实客户完成审计，也不代表模型建议的程序已经执行。

<a id="workflow"></a>
## 核心工作流与功能

```text
建立审计项目
  → 上传证据材料
  → 手动触发 AI 解析，选择解析指令与参考内容
  → 审核、编辑、确认事实，或提出异议并重解析
  → 选择事实、模板和生成策略，起草底稿或报告章节
  → 人工复核、AI 重写、翻译和版本比较
  → 导出草稿，跟进补材料与复核任务
```

| 模块 | 已实现能力 |
|---|---|
| 审计项目 | 类型与状态管理、联系人信息、搜索、排序、分页、软删除与恢复；审计名称通过显示映射兼容现有数据。 |
| 证据文件 | 原文件上传与下载、内置和自定义分类、手动解析、文本提取与 OCR 回退、解析结果导出。 |
| 事实工作台 | 一份文件对应多条事实；编辑、确认、翻译、异议重解析，以及补材料任务。 |
| 底稿生成 | 选择事实与知识库参考、自定义标题和结构、策略化生成、全文 AI 重写、修订快照；支持 Markdown、Word 和文本导出。 |
| 知识库 | 用户自己的解析提示词、底稿模板、范例和 Agent 策略；按标题和标签筛选，按入口限制可选类型。 |
| 任务与运行记录 | 跨项目待办、项目内任务、Agent 排队/处理中/完成/失败状态、输入输出、诊断、耗时及错误记录。 |
| 应用体验 | 中英文界面、明暗主题、操作告警与历史、后台用户/项目管理；后台结果通过查询刷新及部分 WebSocket 事件更新。 |

这里的 Agent 是负责提取、组织事实、起草和重写的应用组件，由明确的业务步骤调用；项目没有实现一个自主协商的多智能体系统。

<a id="architecture"></a>
## 系统架构

```mermaid
flowchart LR
    User["审计人员 / 复核者"] --> UI["React + TypeScript"]
    UI --> API["FastAPI · REST API"]
    API <--> DB[("PostgreSQL · 业务与任务状态")]
    API <--> Store["S3 兼容对象存储 · 原文件"]
    API --> Queue["Redis · Celery 任务队列"]
    Queue --> Worker["Celery Worker · 解析与生成"]
    Worker <--> DB
    Worker <--> Store
    Worker --> LLM["HTTPX · OpenAI 兼容模型接口"]
    API <--> Cache["Redis · 缓存与事件通知"]
    Worker --> Cache
    Cache --> Events["WebSocket 事件 + 页面查询刷新"]
    Events --> UI
```

API 处理用户交互、访问校验和任务提交；Worker 执行较长的文件解析、事实重解析、底稿生成和重写。PostgreSQL 保存业务对象与任务状态，Redis 承担队列、短期缓存和事件通知，原文件优先进入 S3 兼容存储。图中的 Redis 节点表示不同职责，并不要求部署多个 Redis 实例。

这是一套前后端分离、API 与 Worker 分进程的应用。Docker Compose 编排本地或单机服务，生产配置提供 Caddy 反向代理与 HTTPS 入口。

<a id="engineering-challenges"></a>
## 工程难点与解决方案

### 1. 异构材料解析：既要尽量保留信息，又要控制输入规模

**难点：** 可复制文本 PDF、扫描件和 Word 的处理方式不同；长材料一次送给模型，容易超出预算，简单截断又可能遗漏尾部信息。

**实现：** 使用 PyMuPDF 提取 PDF 文本，文本不足时尝试 Tesseract OCR；DOCX 使用 python-docx。长文本按字符预算分块并保留重叠，配置最大分块数与输出事实数；合并结果时去重。空结果或低产出场景可触发额外提取，运行记录显示文本质量、分块、截断与潜在遗漏提示。

**取舍：** 分块上限约束了模型请求量，也可能限制覆盖范围。“覆盖率”来自候选行、年份、章节和事实数量的启发式检查，不是经过标注集验证的抽取准确率。

源码：[事实提取与解析诊断](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/fact_extractor.py) · [解析 Worker](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/document_tasks.py) · [解析相关回归场景](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_document_download.py)

### 2. 长耗时任务：页面离开、重复点击和 Worker 失败都要有明确状态

**难点：** 模型请求可能持续较长时间；把它完全绑定在页面请求里，会使用户难以判断任务是否仍在执行。重复提交和长期停留在处理中也会带来额外调用与界面锁定。

**实现：** API 先保存 `AgentTask`，再通过 Celery 派发；业务记录区分排队、处理、完成和失败。相关入口检查已有活动任务，部分操作结合数据库行锁或 Redis 锁。提交和查询路径调用超时回收逻辑，释放陈旧任务；Worker 在写回相关结果前检查任务是否仍有效。前端刷新任务状态，并保留失败原因供重新发起时参考。

**取舍：** 活动任务检查和锁用于抑制重复操作，并不构成通用的 exactly-once 执行保证；超时回收也不等于强制终止外部模型请求。

源码：[任务提交](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/drafts.py) · [陈旧任务回收](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/agent_tasks.py) · [Worker 生命周期](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/agent_tasks.py) · [回收逻辑测试](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_agent_task_release.py)

### 3. 生成依据可回查：让人工能够复核“这段内容从哪里来”

**难点：** 一篇底稿可能组合多份文件中的事实。只保存最终文字，会丢失来源、使用了哪些事实、如何修改以及为什么重写等上下文。

**实现：** 事实关联来源文件，并在有数据时保留页码、位置和原文摘录。生成时构建引用事实与文件清单，附在草稿后供复核；重解析结合原事实、来源上下文和异议意见。草稿修改与重写保存内容快照、版本号、编辑角色和变更信息，运行记录保存输入输出与诊断。

**取舍：** 来源字段与生成依据帮助人核对材料，不是自动正确性证明。当前推荐先确认事实再生成，但并未在所有生成路径强制阻断未确认事实；最终使用前仍需要人工核验。

源码：[引用依据与版本写入](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/agent_tasks.py) · [事实与异议接口](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/facts.py) · [草稿修订模型](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/models/draft.py) · [溯源辅助函数测试](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_traceability_helpers.py)

### 4. 模型上下文与输出稳定性：把可变的远程服务包进可控接口

**难点：** 大量事实、长提示词和多份模板会同时争用模型上下文；不同服务的响应形态、推理标签、空输出和网络超时也会影响后续处理。

**实现：** 限制事实数量、单条事实和摘录长度、参考资料数量、用户指令长度及输出 token 数。统一的 HTTPX 适配层调用 OpenAI 兼容 `/chat/completions` 接口，解析可见文本、清理 `<think>` 标签并拒绝空输出。缓存键综合模型、端点、提示词和生成参数，使用 SHA-256 摘要和短 TTL 缓存减少相同请求的重复调用。

**取舍：** 字符预算是实用上限控制，不是精确 tokenizer；当前实现依赖端点兼容性，不包含原生供应商 SDK 路由或自动跨供应商故障切换。

源码：[统一模型适配层](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/llm/provider.py) · [生成上下文组织](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/draft_generator.py) · [预算配置](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/config.py) · [长输入回归场景](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_draft_sections.py)

### 5. 数据与运行状态的一致性：异步写入之后，页面要看到正确对象

**难点：** 项目、文件、事实、草稿和任务相互关联；后台操作结束后，数据库、列表缓存和浏览器中的状态可能不同步，只有“成功”提示也不足以说明哪个对象改变了。

**实现：** SQLAlchemy 建模业务关联，Alembic 管理迁移，列表采用排序、分页及针对访问模式的索引。Redis 列表缓存使用短 TTL，并在相关变更后主动失效；前端使用 TanStack Query 管理查询刷新，Zustand 管理登录等本地状态。运行记录和告警尽量显示文件名、事实摘要、草稿标题与项目上下文。

**取舍：** 查询缓存失败可回退到数据库，但 Celery 队列仍依赖 Redis。WebSocket 是部分事件通知通道，不替代持久化任务状态或查询刷新。

源码：[缓存层](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/cache.py) · [数据库迁移](https://github.com/fangnster/audit-ai-platform/tree/main/backend/migrations/versions) · [Agent 运行记录界面](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/pages/AgentRunsPage.tsx) · [通知历史](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/utils/notificationHistory.ts)

### 6. 应用边界与可维护性：把 AI 能力放进完整的业务系统

**难点：** 文档与事实属于具体项目，模板属于用户；仅有模型调用不足以支撑文件管理、访问控制、删除恢复和故障定位。

**实现：** REST 业务入口使用 JWT 用户身份与项目成员/对象访问检查，知识库按用户归属筛选，系统后台使用管理员标记。数据采用软删除与恢复；原文件通过存储抽象处理，对象存储不可用时存在受大小限制的数据库文件回退路径。请求日志包含请求 ID 与耗时，Agent 记录保留可读输入、结果与错误上下文。

**取舍：** 这些是代码中已有的访问与运维机制，不代表已经完成全面安全审计或企业级合规认证；团队级知识库共享与完整组织权限仍未实现。

源码：[业务访问依赖](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/deps.py) · [文件存储与下载](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/documents.py) · [用户知识库](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/knowledge.py) · [请求日志](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/main.py)

<a id="tech-stack"></a>
## 技术栈及选型职责

| 层次 | 技术 | 在项目中解决的问题 |
|---|---|---|
| 前端 | React 18、TypeScript、Vite | 组件化页面、接口数据类型与前端构建。 |
| 前端数据与交互 | TanStack Query、Zustand、Axios、React Router | 服务端查询缓存和失效、本地登录状态、请求封装与页面路由。 |
| 语言与体验 | i18next、react-i18next、react-hot-toast | 中英文界面、操作反馈与告警历史。 |
| API | Python、FastAPI、Pydantic、Uvicorn | 异步 REST 接口、请求校验、依赖注入与 OpenAPI 文档；部署以 Python 3.11 为目标。 |
| 数据层 | PostgreSQL 16、SQLAlchemy 2、asyncpg、Alembic | 关系模型、JSONB 元数据、异步数据访问、索引与版本化迁移。 |
| 后台任务 | Celery、Redis 7 | 解析与生成队列、Worker 分工、任务重试配置、缓存与 Pub/Sub。 |
| 模型集成 | HTTPX、可配置的 OpenAI 兼容端点 | MiniMax、OpenAI 兼容服务或 Ollama 等端点接入；实际兼容性由配置的网关和模型决定。 |
| 文档处理 | PyMuPDF、python-docx、Tesseract/pytesseract、Pillow | PDF/DOCX 文本提取、扫描件 OCR、Word 草稿导出。 |
| 文件存储 | Boto3、MinIO、S3 兼容存储 | 本地与云端原文件存储；可接入 Cloudflare R2 等兼容服务。 |
| 交付与验证 | Docker、Docker Compose、Caddy、pytest、pytest-asyncio、GitHub Actions | 服务编排、反向代理、回归测试与前端构建检查。 |

知识库检索目前按标题和标签匹配，所选内容再进入模型上下文；当前版本没有实现 embedding 或向量检索。技术清单以本仓库实际依赖和调用路径为准。

<a id="source-guide"></a>
## 从哪里开始读源码

| 想了解的能力 | 推荐入口 |
|---|---|
| 从页面操作到 API | [前端请求封装](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/api.ts)、[项目详情](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/pages/CaseDetailPage.tsx)、[后端路由](https://github.com/fangnster/audit-ai-platform/tree/main/backend/app/routers) |
| 原文件如何变成事实 | [文档接口](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/documents.py) → [解析任务](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/document_tasks.py) → [提取 Agent](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/fact_extractor.py) |
| 多份证据如何进入底稿 | [生成接口](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/drafts.py) → [生成 Worker](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/agent_tasks.py) → [上下文与生成计划](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/draft_generator.py) |
| 超时、缓存与失败怎么处理 | [任务回收](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/agent_tasks.py)、[缓存服务](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/cache.py)、[模型适配](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/llm/provider.py) |
| 数据模型与回归场景 | [模型](https://github.com/fangnster/audit-ai-platform/tree/main/backend/app/models)、[迁移](https://github.com/fangnster/audit-ai-platform/tree/main/backend/migrations/versions)、[测试](https://github.com/fangnster/audit-ai-platform/tree/main/backend/tests)、[CI 定义](https://github.com/fangnster/audit-ai-platform/blob/main/.github/workflows/ci.yml) |

项目可用于讨论的工程主题包括：异步 API 与后台 Worker 的职责划分、LLM 输入预算与失败处理、异构文档提取、跨文档证据组织、版本快照与复核体验，以及前后端状态同步。

## 项目现状与边界

- 当前版本提供可运行的应用工作流和工程实现，不自动实施审计程序、出具审计意见或证明符合某项准则。
- 模型自报置信度和解析覆盖提示不等于经过校准的准确率；仓库未提供可据此声明的生产吞吐量、审计准确率或节省工时基准。
- 组织名称目前是资料与兼容字段，知识库主要按用户隔离；完整团队协作权限、客户门户和团队知识共享属于后续扩展。
- 实现说明以仓库当前可见源码为准，后续扩展与评估目标不作为当前功能成果。有关数据与命名兼容、原始程序归档，见[双语说明](naming-and-backup.md)。

## 进一步阅读

- [English project overview and setup](readme.en.md)
- [中文技术实现](implementation.md) · [English implementation guide](implementation.en.md)
- [中文操作手册](audit-user-manual.md) · [English user guide](audit-user-manual.en.md)
- [产品范围](product-requirements.md) · [V1 平台说明](platform-v1.md)
- [本地部署](deployment-local-economical.md) · [远程部署](deployment-remote-economical.md) · [维护手册](remote-maintenance-runbook.md)

应用 `/docs/` 页面对应的说明镜像保存在 `frontend/public/docs/`。

---

<a id="running-locally"></a>

## 环境要求

| 工具 | 最低版本 | 说明 |
|------|---------|------|
| Docker | 24.0+ | 必须 |
| Docker Compose | 2.20+ | 必须 |
| Git | 2.x | 必须 |
| Node.js | 20.x | 前端开发时需要 |
| Python | 3.11+ | 后端本地开发时需要 |

---

## 快速启动（Docker，推荐）

### 第一步：克隆项目

```bash
git clone https://github.com/fangnster/audit-ai-platform.git
cd audit-ai-platform
```

### 第二步：配置环境变量

```bash
cp .env.example .env
```

用文本编辑器打开 `.env`，填入以下必要配置：

```env
# 必填：至少配置一个 LLM Provider
LLM_PROVIDER=minimax
LLM_MODEL=MiniMax-M2.7
LLM_BASE_URL=https://api.minimax.chat/v1
LLM_API_KEY=xxxxxxxxxxxxxxxx

# 必填：修改为安全的密钥
SECRET_KEY=your-super-secret-key-at-least-32-chars
```

> 其余配置（数据库、Redis、MinIO）在 Docker 环境中已由 `docker-compose.yml` 自动配置，无需修改。

### 第三步：启动所有服务

```bash
docker compose up -d
```

首次启动会自动拉取镜像并构建，约需 3-5 分钟。

### 第四步：执行数据库迁移

```bash
docker compose exec api alembic upgrade head
```

这将创建所有数据库表并插入系统预设文件分类；界面显示审计证据、财务报表、内部控制等审计名称，底层分类键继续兼容原数据。

### 第五步：验证服务状态

```bash
docker compose ps
```

所有服务应显示 `running`：

```
NAME        STATUS
api         running   (port 8000)
worker      running
postgres    running   (port 5432)
redis       running   (port 6379)
minio       running   (port 9000, 9001)
frontend    running   (port 5173)
```

### 第六步：访问服务

| 服务 | 地址 | 说明 |
|------|------|------|
| **API 文档（Swagger）** | http://localhost:8000/api/docs | 交互式 API 文档 |
| **API 文档（Redoc）** | http://localhost:8000/api/redoc | 阅读友好版 |
| **前端界面** | http://localhost:5173 | React 应用 |
| **MinIO 控制台** | http://localhost:9001 | 文件存储管理（minioadmin/minioadmin123；仅本地开发默认值） |
| **健康检查** | http://localhost:8000/health | 服务状态 |
| **就绪检查** | http://localhost:8000/health/ready | 数据库/Redis 状态 |

---

## 本地开发（不使用 Docker）

适合需要频繁调试后端代码的场景。

### 启动基础服务（PostgreSQL + Redis + MinIO）

```bash
# 只启动数据库相关服务，后端在本地运行
docker compose up -d postgres redis minio
```

### 后端本地运行

```bash
cd backend

# 创建虚拟环境
python3 -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate

# 安装依赖
pip install -r requirements.txt

# 配置本地环境变量（修改数据库地址为 localhost）
cp ../.env.example .env
# 将 .env 中的 DATABASE_URL 改为:
# DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/immigration_db
# REDIS_URL=redis://localhost:6379/0

# 执行数据库迁移
alembic upgrade head

# 可选：配置系统管理员邮箱，多个邮箱用英文逗号分隔。
# 匹配邮箱的用户注册或登录后会获得系统后台入口。
# SYSTEM_ADMIN_EMAILS=admin@example.com

# 启动 FastAPI（热重载模式）
uvicorn app.main:app --reload --port 8000
```

### 启动 Celery Worker（另一个终端）

```bash
cd backend
source .venv/bin/activate
celery -A app.workers.celery_app worker --loglevel=info
```

### 前端本地运行（另一个终端）

```bash
cd frontend

# 安装依赖
npm install

# 启动开发服务器
npm run dev
```

---

## 数据库操作

更多上线与远程维护流程见：[远程维护与 CI/CD 运维档案](remote-maintenance-runbook.md)。

数据库结构以 Alembic 迁移为准：`backend/migrations/versions/*.py`。当前结构快照仅作阅读和归档参考，见 [docs/database/schema.sql](database/schema.sql)。

### 配置第一个系统管理员

在后端环境变量中设置 `SYSTEM_ADMIN_EMAILS`，然后让该邮箱用户注册或重新登录：

```bash
SYSTEM_ADMIN_EMAILS=admin@example.com
```

管理员登录后可在侧边栏进入“系统后台”，管理用户启停和系统管理员权限。

### 查看当前迁移状态

```bash
docker compose exec api alembic current
```

### 回滚到上一版本

```bash
docker compose exec api alembic downgrade -1
```

### 创建新的迁移文件

```bash
docker compose exec api alembic revision --autogenerate -m "add new feature"
```

### 连接数据库（psql）

```bash
docker compose exec postgres psql -U postgres -d immigration_db
```

---

## 运行测试

```bash
# 后端全量测试
cd backend
pip install -r requirements-dev.txt
pytest tests/ -v --tb=short

# 前端构建
cd ../frontend
npm ci
npm run build
```

上线前至少做一轮冒烟测试：管理员登录、创建审计项目、上传小文件并后台解析、在 Agent 运行记录查看解析结果、确认事实、选择少量事实生成报告、查看 Worker 日志无持续错误。

---

## 常用命令速查

```bash
# 查看所有服务日志
docker compose logs -f

# 只看 API 日志
docker compose logs -f api

# 只看 Celery Worker 日志
docker compose logs -f worker

# 就绪检查（数据库 + Redis）
curl http://localhost:8000/health/ready

# 重启 API 服务（修改代码后）
docker compose restart api

# 停止所有服务（保留数据）
docker compose stop

# 完全清除（包括数据库数据）⚠️ 慎用
docker compose down -v
```

线上排查提示：

- API 请求日志包含 `request_id`、路径、状态码和耗时。
- Agent Worker 日志包含任务开始、完成、失败和重试；失败原因会写入 `agent_tasks.error_message`。
- 文件解析、事实重解析、审计底稿生成和 AI 重写都会写入审计项目内「Agent 运行记录」。记录中展示文件名、事实名、策略名、知识库标题等可读上下文，而不是只展示机器 ID。
- 系统会自动释放超过保护时间仍停留在 `queued/processing` 的 Agent 任务，释放后按钮可重新触发，旧 Worker 返回时不会覆盖新结果。
- Redis 用于队列、列表缓存和 LLM 短 TTL 缓存；Redis 异常时页面缓存会降级，但 Celery 队列会受影响。
- 文档、事实、任务、报告、审计项目和会话接口会按审计项目成员校验权限，避免跨审计项目读写。

---

## 部署方案

当前推荐用 Docker Compose 做最直接、最经济的部署：

- 远程部署：单台 VPS 或便宜托管云服务组合，见 [远程部署方案](deployment-remote-economical.md)。
- 本地部署：办公室电脑/内网服务器 + Docker Compose，并配置大模型调用，见 [本地部署方案](deployment-local-economical.md)。
- 审计人员使用说明：见 [审计操作手册](audit-user-manual.md)。

生产远程部署使用 `docker-compose.prod.yml` 和 `deploy/Caddyfile.prod`；开发和本机快速试用继续使用 `docker-compose.yml`。

---

## 目录结构

```
audit-ai-platform/
├── backend/                    # FastAPI 后端
│   ├── app/
│   │   ├── main.py             # 应用入口
│   │   ├── config.py           # 环境配置
│   │   ├── models/             # 数据库模型（13张表）
│   │   ├── routers/            # API 路由（9个模块）
│   │   ├── middleware/         # JWT 认证、多租户、i18n
│   │   ├── agents/             # AI Agent 模块
│   │   ├── llm/                # LLM 多模型抽象层
│   │   └── workers/            # Celery 异步任务
│   ├── migrations/             # Alembic 数据库迁移
│   ├── tests/                  # 测试文件
│   ├── requirements.txt         # 运行时依赖
│   └── requirements-dev.txt     # 本地测试依赖
├── frontend/                   # React 前端
├── docs/                       # 需求、实现、部署、运维、数据库快照和用户手册
├── deploy/                     # 生产反向代理配置
├── docker-compose.yml          # 本地开发环境
├── docker-compose.prod.yml     # 单机生产部署
├── .env.example                # 环境变量模板
├── .github/workflows/ci.yml    # CI/CD 流水线
└── README.md                   # 本文档
```

---

## 常见问题

**Q: `docker compose up` 报端口冲突？**
```bash
# 检查占用端口的进程
lsof -i :5432   # PostgreSQL
lsof -i :6379   # Redis
lsof -i :8000   # API
# 修改 docker-compose.yml 中对应的端口映射
```

**Q: 数据库迁移报错 `relation already exists`？**
```bash
# 标记当前状态为最新，跳过已存在的表
docker compose exec api alembic stamp head
```

**Q: LLM 调用失败？**
- 确认 `.env` 中已填入有效的 API Key
- 检查网络是否能访问对应的 LLM 服务
- 如需本地大模型，将 `.env` 设置为 `LLM_PROVIDER=ollama`、`LLM_MODEL=llama3.1:8b`、`LLM_BASE_URL=http://host.docker.internal:11434/v1`，并确保 Ollama 已启动且模型已下载

**Q: MinIO 文件上传失败？**
```bash
# 手动创建存储桶
docker compose exec minio mc alias set local http://localhost:9000 minioadmin minioadmin123
docker compose exec minio mc mb local/immigration-docs
```

---

## 联系与支持

- **产品需求文档**：见 [docs/product_requirements.md](product-requirements.md)
- **技术实现文档**：见 [docs/implementation.md](implementation.md)
- **API 文档**：http://localhost:8000/api/docs（启动后访问）
