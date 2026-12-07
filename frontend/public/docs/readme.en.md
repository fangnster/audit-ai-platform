# AuditAI · AI Agent Audit Workspace

[English](readme.en.md) · [简体中文](readme.md) · [Overview](#overview) · [Architecture](#architecture) · [Engineering challenges](#engineering-challenges) · [Technology](#tech-stack) · [Source guide](#source-guide) · [Run locally](#running-locally)

> A full-stack AI application for organizing audit evidence and drafting working papers: turn source documents into reviewable, structured facts, then use selected facts, reference material and auditor instructions to produce a draft.

The application connects document processing, model calls, background jobs, human review, revision history and business data management. Its engineering focus is making slow and variable model responses usable inside an observable, retryable workflow with evidence references.

<a id="overview"></a>
## What the project does

Audit evidence often arrives as financial statements, contracts, accounting records, control policies, confirmations and scanned documents. Preparing a working paper involves reading those files, extracting relevant information, checking its source and connecting facts across documents. Sending the entire document collection to a model introduces context limits, inconsistent output and a difficult review process.

AuditAI breaks that work into **project → evidence → candidate facts → human review → draft → revisions and follow-up**. The user chooses the extraction focus, supporting facts, reference material and output structure, and remains responsible for the final content.

| Question | Concrete answer |
|---|---|
| Who uses it? | Audit practitioners organizing evidence and preparing working papers, and users reviewing materials or following up on tasks. |
| What goes in? | PDF, DOCX, image and text files; extraction instructions; user-maintained templates, examples and Agent strategies. |
| What comes out? | Candidate facts with source information, working-paper or report-section drafts, reference appendices, revision history and evidence follow-up tasks. |
| What is technically involved? | A React/TypeScript client, FastAPI APIs, PostgreSQL data modeling, Celery/Redis background processing and budgeted LLM workflows. |
| What remains a human decision? | Verifying facts, assessing evidence sufficiency, selecting applicable standards and audit procedures, and deciding whether to use the generated content. |

### A concrete use case

Consider preparing evidence for a revenue audit. A user uploads a sales contract, supporting voucher descriptions and a control policy, then asks the application to extract parties, periods, amounts, approval requirements and exceptions. Candidate facts are stored with their sources. After reviewing the evidence, the user selects relevant facts and requests a draft with four sections: audit objective, evidence summary, unresolved differences and suggested follow-up procedures.

If an amount is disputed, the user can return to that fact, provide a correction, trigger re-parsing and revise the draft. This is an illustrative workflow, not a claim that the application has audited a real client or performed the procedures it suggests.

<a id="workflow"></a>
## Workflow and implemented capabilities

```text
Create an audit project
  → Upload evidence
  → Manually start AI parsing with instructions and selected references
  → Review, edit and confirm facts, or dispute and re-parse them
  → Select facts, templates and a strategy; generate a working-paper/report draft
  → Review, rewrite, translate and compare revisions
  → Export the draft and track evidence requests or review tasks
```

| Area | Implemented capabilities |
|---|---|
| Projects | Types and statuses, contact details, search, sorting, pagination, soft deletion and recovery; display mappings preserve compatibility with stored type codes. |
| Evidence | Original-file upload/download, built-in and custom classifications, manual parsing, text extraction with OCR fallback, and parsed-result export. |
| Facts | Multiple facts per document, editing, confirmation, translation, objection-driven re-parsing and evidence follow-up tasks. |
| Drafting | Selected facts and knowledge references, custom titles and structure, strategy-guided generation, full-draft AI rewriting, revision snapshots, Markdown/Word/text export. |
| Knowledge | A user's own extraction prompts, drafting templates, examples and Agent strategies; title/tag filtering and entry-specific reference-type restrictions. |
| Tasks and run records | Cross-project to-dos, project tasks, queued/processing/completed/failed states, recorded inputs/outputs, diagnostics, latency and errors. |
| Application experience | Chinese/English interfaces, light/dark themes, alerts and history, administrator views; query refresh and selected WebSocket events update background results. |

“Agent” refers here to application components for extracting evidence, organizing facts, drafting and rewriting, invoked by explicit workflow steps. The repository does not implement an autonomous, negotiating multi-agent system.

<a id="architecture"></a>
## Architecture

```mermaid
flowchart LR
    User["Auditor / reviewer"] --> UI["React + TypeScript"]
    UI --> API["FastAPI · REST API"]
    API <--> DB[("PostgreSQL · business and task state")]
    API <--> Store["S3-compatible storage · original files"]
    API --> Queue["Redis · Celery broker"]
    Queue --> Worker["Celery Worker · parsing and generation"]
    Worker <--> DB
    Worker <--> Store
    Worker --> LLM["HTTPX · OpenAI-compatible model endpoint"]
    API <--> Cache["Redis · cache and notifications"]
    Worker --> Cache
    Cache --> Events["WebSocket events + query refresh"]
    Events --> UI
```

The API handles user interaction, access checks and job submission. Workers execute longer parsing, fact re-parsing, generation and rewriting operations. PostgreSQL stores business entities and task state; Redis provides the broker, short-lived caching and event notifications; original files primarily reside in S3-compatible storage. The Redis nodes describe separate responsibilities, not a requirement to deploy multiple Redis instances.

The frontend, API and Worker are separate application processes. Docker Compose orchestrates local or single-host services; production configuration includes Caddy for reverse proxying and HTTPS.

<a id="engineering-challenges"></a>
## Engineering challenges and implementation choices

### 1. Extracting heterogeneous evidence within a bounded input budget

**Challenge.** Text PDFs, scans and Word files need different extraction paths. A whole-document model request can exceed practical limits, while simple truncation can lose useful information near the end.

**Implementation.** PyMuPDF extracts PDF text, with a Tesseract OCR attempt when embedded text is insufficient; python-docx handles DOCX. Long text is split into overlapping, character-bounded chunks, with configurable chunk and fact limits. Results are deduplicated, and empty or low-yield cases can trigger additional extraction. Run diagnostics expose text quality, chunk counts, truncation and potential gaps.

**Trade-off.** The chunk cap bounds model requests but can limit document coverage. The displayed coverage signal is a heuristic based on candidate lines, years, sections and extracted fact counts, not measured extraction accuracy against a labeled dataset.

Source: [extraction and diagnostics](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/fact_extractor.py), [document Worker](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/document_tasks.py), [parsing regression scenarios](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_document_download.py).

### 2. Giving slow background jobs a recoverable lifecycle

**Challenge.** Model requests can outlive a page interaction. Users need to distinguish a running job from a failed one, while repeated clicks and jobs stuck in processing can consume additional calls or leave controls unavailable.

**Implementation.** The API persists an `AgentTask` before Celery dispatch. Records distinguish queued, processing, completed and failed states. Relevant submission paths check for active jobs; selected operations also use database row locks or Redis locks. Submission/query paths invoke stale-task recovery, and Workers check whether a task remains active before persisting relevant results. The client refreshes task state and retains readable failure details for a user-initiated retry.

**Trade-off.** Active-job checks and locks suppress duplicate actions; they are not a general exactly-once execution guarantee. Marking a stale job as failed does not itself terminate an external model request.

Source: [draft submission](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/drafts.py), [stale-task recovery](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/agent_tasks.py), [Worker lifecycle](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/agent_tasks.py), [recovery regression test](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_agent_task_release.py).

### 3. Making generated content inspectable through sources and revisions

**Challenge.** A draft can combine facts from several documents. Keeping only its final text loses the context needed to check sources, understand an objection or compare changes.

**Implementation.** Facts link to source documents and retain page/location details and quotations when available. Generation builds a fact/document reference appendix for review. Re-parsing combines the original fact, source context and the user's objection. Editing and rewriting store content snapshots, revision numbers, editor roles and change information; Agent records retain inputs, outputs and diagnostics.

**Trade-off.** References support human verification, not automatic correctness. Reviewing and confirming facts before drafting is the recommended workflow; the current implementation does not enforce an approved-facts-only gate on every generation path.

Source: [reference payloads and revision writes](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/agent_tasks.py), [fact/objection API](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/facts.py), [revision model](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/models/draft.py), [traceability helper tests](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_traceability_helpers.py).

### 4. Controlling model context and normalizing remote responses

**Challenge.** Large fact selections, long instructions and multiple templates compete for model context. Endpoint response shapes, reasoning tags, empty responses and timeouts also affect downstream processing.

**Implementation.** Configuration bounds fact counts, per-fact text and quotation lengths, reference counts, instruction lengths and output tokens. A shared HTTPX adapter calls an OpenAI-compatible `/chat/completions` endpoint, extracts visible text, removes `<think>` blocks and rejects empty output. A SHA-256 cache key incorporates the model, endpoint, prompts and generation parameters; a short TTL reduces repeated calls for identical requests.

**Trade-off.** Character limits are practical controls, not exact tokenization. Integration depends on endpoint compatibility; the current adapter does not provide native vendor-SDK routing or automatic cross-provider failover.

Source: [model adapter](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/llm/provider.py), [draft context assembly](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/draft_generator.py), [budget configuration](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/config.py), [large-input regression scenarios](https://github.com/fangnster/audit-ai-platform/blob/main/backend/tests/test_draft_sections.py).

### 5. Keeping application state useful after asynchronous writes

**Challenge.** Projects, files, facts, drafts and jobs are related. After a Worker finishes, database state, cached lists and the browser can diverge; a generic success message also fails to identify which object changed.

**Implementation.** SQLAlchemy models the relationships, Alembic versions the schema, and list endpoints use sorting, pagination and access-pattern-oriented indexes. Redis list caches have short TTLs and are invalidated after relevant mutations. TanStack Query manages query refresh; Zustand holds local state such as authentication. Run records and alert history show filenames, fact summaries, draft titles and project context where possible.

**Trade-off.** Cache failures can fall back to database queries, but Celery still requires Redis. WebSocket events supplement persistent task state and query refresh rather than replacing them.

Source: [cache service](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/cache.py), [migrations](https://github.com/fangnster/audit-ai-platform/tree/main/backend/migrations/versions), [Agent run interface](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/pages/AgentRunsPage.tsx), [notification history](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/utils/notificationHistory.ts).

### 6. Integrating AI into a maintainable business application

**Challenge.** Documents and facts belong to projects, reference material belongs to users, and the application also needs file lifecycle management, access checks and diagnosable failures.

**Implementation.** REST business routes use JWT identity plus project-membership/object checks. Knowledge queries filter by user ownership, and administrator routes require an administrator flag. Soft deletion/recovery supports business objects. File handling abstracts storage and includes a size-limited database fallback when object storage is unavailable. Request logs include IDs and latency; Agent records retain readable operation context and errors.

**Trade-off.** These are implemented application mechanisms, not a claim of a comprehensive security audit or enterprise compliance certification. Full organization-level permissions and shared team knowledge are not implemented.

Source: [access dependencies](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/deps.py), [file storage and download](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/documents.py), [user knowledge](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/knowledge.py), [request logging](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/main.py).

<a id="tech-stack"></a>
## Technology and its role

| Layer | Technology | Role in this project |
|---|---|---|
| Frontend | React 18, TypeScript, Vite | Component-based pages, typed frontend development and builds. |
| Client data and navigation | TanStack Query, Zustand, Axios, React Router | Server-state caching/invalidation, local authentication state, API requests and routing. |
| Language and feedback | i18next, react-i18next, react-hot-toast | Chinese/English UI, operation feedback and alert history. |
| API | Python, FastAPI, Pydantic, Uvicorn | Async REST endpoints, validation, dependency injection and OpenAPI documentation; deployment targets Python 3.11. |
| Persistence | PostgreSQL 16, SQLAlchemy 2, asyncpg, Alembic | Relational entities, JSONB metadata, async access, indexes and versioned migrations. |
| Background processing | Celery, Redis 7 | Parsing/generation queues, Worker separation, retry configuration, caching and Pub/Sub. |
| Model integration | HTTPX, configurable OpenAI-compatible endpoints | Integration with MiniMax, compatible services or Ollama, depending on the configured gateway/model. |
| Document processing | PyMuPDF, python-docx, Tesseract/pytesseract, Pillow | PDF/DOCX text extraction, scan OCR and Word draft export. |
| File storage | Boto3, MinIO, S3-compatible storage | Original files in local or cloud storage, including compatible services such as Cloudflare R2. |
| Delivery and validation | Docker, Docker Compose, Caddy, pytest, pytest-asyncio, GitHub Actions | Service orchestration, reverse proxying, regression tests and frontend build checks. |

Knowledge filtering currently matches titles and tags before selected material is added to the model context. Embeddings and vector retrieval are not implemented. The technology list describes the repository's actual dependencies and call paths.

<a id="source-guide"></a>
## Where to start reading the code

| Engineering question | Suggested entry points |
|---|---|
| How does a UI action reach the API? | [Frontend API client](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/api.ts), [project detail page](https://github.com/fangnster/audit-ai-platform/blob/main/frontend/src/pages/CaseDetailPage.tsx), [API routes](https://github.com/fangnster/audit-ai-platform/tree/main/backend/app/routers). |
| How does a file become facts? | [Document API](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/documents.py) → [parsing task](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/document_tasks.py) → [extraction Agent](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/fact_extractor.py). |
| How are facts from different files used in a draft? | [Generation API](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/routers/drafts.py) → [generation Worker](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/workers/agent_tasks.py) → [context and draft plan](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/agents/draft_generator.py). |
| How are timeouts, caching and failures handled? | [Task recovery](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/agent_tasks.py), [cache service](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/services/cache.py), [model adapter](https://github.com/fangnster/audit-ai-platform/blob/main/backend/app/llm/provider.py). |
| How are data changes and regressions represented? | [Models](https://github.com/fangnster/audit-ai-platform/tree/main/backend/app/models), [migrations](https://github.com/fangnster/audit-ai-platform/tree/main/backend/migrations/versions), [tests](https://github.com/fangnster/audit-ai-platform/tree/main/backend/tests), [CI definition](https://github.com/fangnster/audit-ai-platform/blob/main/.github/workflows/ci.yml). |

The implementation provides concrete discussion points for async API/Worker boundaries, LLM budgeting and failure handling, heterogeneous document extraction, cross-document evidence assembly, revision snapshots, human review and frontend/backend state synchronization.

## Current scope and boundaries

- This is a runnable application workflow and engineering implementation. It does not automatically perform audit procedures, issue an audit opinion or certify compliance with a standard.
- Model confidence and coverage diagnostics are not calibrated accuracy measurements. The repository does not provide production throughput, audit-accuracy or time-savings benchmarks supporting such claims.
- Organization names remain profile/compatibility data, and knowledge is primarily user-scoped. Full team permissions, a client portal and shared team knowledge remain extensions.
- Implementation notes describe the source available in this repository; planned extensions and evaluation targets are not presented as shipped features. See [naming and backup notes](naming-and-backup.md) for compatibility details and the original archive.

## Further reading

- [中文项目介绍与启动说明](readme.md)
- [Implementation guide](implementation.en.md) · [中文技术实现](implementation.md)
- [Audit user guide](audit-user-manual.en.md) · [中文操作手册](audit-user-manual.md)
- [Product scope](product-requirements.md) · [V1 overview](platform-v1.md)
- [Local deployment](deployment-local-economical.md) · [Production deployment](deployment-remote-economical.md) · [Maintenance runbook](remote-maintenance-runbook.md)

Documentation mirrors for the application's `/docs/` entry point live in `frontend/public/docs/`.

---

<a id="running-locally"></a>

## Quick start with Docker

Prerequisites: Git 2.x, Docker 24+ and Docker Compose 2.20+. Frontend development also uses Node.js 20.x; backend development uses Python 3.11+.

```bash
git clone https://github.com/fangnster/audit-ai-platform.git
cd audit-ai-platform
cp .env.example .env
```

Edit `.env` with a valid model configuration and a private application signing key:

```env
LLM_PROVIDER=minimax
LLM_MODEL=MiniMax-M2.7
LLM_BASE_URL=https://api.minimax.chat/v1
LLM_API_KEY=replace-with-your-provider-key
SECRET_KEY=replace-with-a-private-random-key-at-least-32-characters
```

Use the provider/model settings appropriate to your account. Docker Compose supplies the local PostgreSQL, Redis and MinIO service addresses.

```bash
docker compose up -d --build
docker compose exec api alembic upgrade head
docker compose ps
```

If the API is still starting, wait for it to become available before running the migration command. Alembic migrations are the source of truth for the schema; `docs/database/schema.sql` is a reference snapshot.

| Service | URL |
|---|---|
| Web application | <http://localhost:5173> |
| Swagger API documentation | <http://localhost:8000/api/docs> |
| ReDoc | <http://localhost:8000/api/redoc> |
| Health | <http://localhost:8000/health> |
| Database/Redis readiness | <http://localhost:8000/health/ready> |
| MinIO console | <http://localhost:9001> |

Local MinIO development credentials are `minioadmin` / `minioadmin123`. Production credentials must be configured separately.

To bootstrap a system administrator, set `SYSTEM_ADMIN_EMAILS=admin@example.com` in the backend environment, restart API and Worker if the environment changed, then register or sign in using that email address.

## Local development

Start infrastructure from the repository root:

```bash
docker compose up -d postgres redis minio
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp ../.env.example .env
```

Change local backend service addresses in `backend/.env`:

```env
DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/immigration_db
REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/1
CELERY_RESULT_BACKEND=redis://localhost:6379/2
STORAGE_ENDPOINT_URL=http://localhost:9000
```

Keep the model configuration and signing key configured in that file. Apply migrations and start the API:

```bash
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

In another terminal:

```bash
cd backend
source .venv/bin/activate
celery -A app.workers.celery_app worker --loglevel=info
```

Start the frontend in a third terminal:

```bash
cd frontend
npm ci
npm run dev
```

## Validation and routine commands

```bash
cd backend
pip install -r requirements-dev.txt
pytest tests/ -v --tb=short
```

From `frontend/`:

```bash
npm ci
npm run build
```

Before production use, smoke-test sign-in, project creation, a small evidence upload, background parsing, fact confirmation, one draft section and the Agent run records.

From the repository root:

```bash
docker compose logs -f api worker
curl http://localhost:8000/health/ready
docker compose exec api alembic current
docker compose exec postgres psql -U postgres -d immigration_db
docker compose stop
```

Production uses `docker-compose.prod.yml` and `deploy/Caddyfile.prod`. Deploy both API and Worker; asynchronous operations need the Worker and Redis. Restart both services after changing server-side model configuration.

## Compatibility and the original archive

This is a terminology and prompt adaptation. Routes, tables, permissions, migrations, workflow states and technical deployment resource names remain compatible. For example, `case_type=EB1A` is displayed as Financial Audit, `lawyer_approved` means an auditor-confirmed fact, and the default database and bucket remain `immigration_db` and `immigration-docs`.

Before any documentation changes, the original local source was committed as `0aaa122a7f25f887e32acc47905e188bbdf57fca` and tagged `backup/pre-audit-20261023`. A Git bundle and source archive were also saved locally. See [the bilingual naming and backup guide](naming-and-backup.md) for the full mappings and safe recovery commands. The local archives are not part of the public documentation.
