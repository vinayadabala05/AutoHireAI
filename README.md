# AutoHireAI

**Automated job search and application.** AutoHireAI collects jobs from
LinkedIn, Naukri, Foundit, Unstop, Indeed and Glassdoor (via JSearch), Adzuna
and company career sites (Greenhouse, Lever, Ashby, Workable, Workday,
SmartRecruiters). It scores each posting against your profile, writes a
resume tailored to that job and checks it against an ATS score target, then
fills in and submits the application in a real browser. It never processes the
same job twice and never sends more than you allow.

## Quick start: the dashboard

```bash
poetry install
poetry run playwright install chromium
cp .env.example .env                           # ANTHROPIC_API_KEY, optional JSEARCH_API_KEY / ADZUNA_*
poetry run python -m app.autopilot init        # creates config/autohire.yaml + config/profile.yaml
poetry run uvicorn app.main:app                # open http://127.0.0.1:8000
```

Fill in **Profile**, add searches and companies in **Search setup**, connect
job boards in **Connections**, then press **Find new jobs** and **Apply**.
Guide: [docs/dashboard.md](docs/dashboard.md).

## Quick start: the autopilot

```bash
poetry install
poetry run playwright install chromium
cp .env.example .env                          # add ANTHROPIC_API_KEY
poetry run python -m app.autopilot init       # then edit config/profile.yaml and config/autohire.yaml
poetry run python -m app.autopilot preview    # see matching jobs and scores
poetry run python -m app.autopilot run --once # dry_run by default: documents only, nothing sent
```

Switch `mode:` in `config/autohire.yaml` to `review` (it pre-fills the form
and you click Submit) and then to `submit` (fully automatic) once you trust
the output. Full guide: [docs/autopilot.md](docs/autopilot.md).

## What's implemented

| Stage | Module | Docs |
|---|---|---|
| Job discovery (LinkedIn, Naukri, Foundit, Unstop, JSearch, Adzuna, Greenhouse, Lever, Ashby, Workable, Workday, SmartRecruiters) | `app/job_discovery/` | [job_discovery.md](docs/job_discovery.md) |
| Continuous monitoring, filters, dedupe | `app/job_monitoring/` | [job_monitoring.md](docs/job_monitoring.md) |
| Match scoring and apply/skip decisions | `app/application_planning/` | [application_planning.md](docs/application_planning.md) |
| Resume intelligence (per-job blueprint) | `app/intelligence/` | [resume_intelligence.md](docs/resume_intelligence.md) |
| Resume and cover letter generation (LLM-assisted) | `app/resume/`, `app/cover_letter/`, `app/llm/` | [resume_generation.md](docs/resume_generation.md), [cover_letter_generation.md](docs/cover_letter_generation.md) |
| Browser auto-apply (Playwright) | `app/browser_automation/` | [browser_automation.md](docs/browser_automation.md) |
| Orchestration (DAG engine), state and recovery | `app/graph/`, `app/application_state/` | [graph_engine.md](docs/graph_engine.md), [application_state.md](docs/application_state.md) |
| ATS scoring and honest resume tailoring | `app/ats/` | [ats.md](docs/ats.md) |
| **End-to-end autopilot (CLI + API)** | `app/autopilot/` | [autopilot.md](docs/autopilot.md) |
| **Web dashboard** | `web/`, `app/api/dashboard.py`, `app/api/settings_api.py` | [dashboard.md](docs/dashboard.md) |
| Relational schema (19 models), repositories | `app/models/`, `app/repositories/` | [schema.md](docs/schema.md) |

## Tech stack

| Concern            | Choice                              |
|---------------------|--------------------------------------|
| Language            | Python 3.12                          |
| Web framework       | FastAPI                              |
| Validation/config   | Pydantic v2 + pydantic-settings      |
| ORM                 | SQLAlchemy 2 (async, asyncpg)        |
| Migrations          | Alembic                              |
| Database            | PostgreSQL                           |
| Cache/broker        | Redis                                |
| Logging             | Loguru (daily rotating file logs)    |
| Containerization    | Docker / Docker Compose              |
| Testing             | Pytest + pytest-asyncio + httpx      |
| Linting/formatting  | Ruff, Black, isort                   |
| Type checking       | mypy (strict)                        |
| Dependency mgmt     | Poetry                               |

## Architecture

Clean Architecture with strict inward-pointing dependencies. See
[docs/architecture.md](docs/architecture.md) for the full rationale behind
every layer boundary.

```
app/main.py → app/api/ → app/services/ → app/repositories/ → app/database/
                                 ↓
                  app/agents/, app/browser/, app/prompts/  (future)
```

## Folder structure

```
app/
├── main.py            # FastAPI app factory + entrypoint
├── api/                # Routers and HTTP endpoint handlers
│   ├── health.py        # GET /health
│   └── router.py        # Aggregates all sub-routers
├── core/               # Cross-cutting concerns
├── database/           # Engine, session factory, declarative base
├── models/             # SQLAlchemy ORM models (19 models)
├── schemas/            # Pydantic Create/Update/Response DTOs
├── repositories/       # Data-access layer
├── services/           # Business logic (future)
├── agents/             # Multi-agent orchestration (future)
├── browser/            # Browser automation (future)
└── prompts/            # LLM prompt templates (future)

tests/                 # Pytest suite
alembic/               # Migrations
docs/                  # Architecture documentation
```

## Setup

### Prerequisites
- Python 3.12
- [Poetry](https://python-poetry.org/docs/#installation)
- Docker + Docker Compose

### Local (without Docker)
```bash
poetry install
cp .env.example .env
docker compose up -d postgres redis
```

### Fully containerized
```bash
docker compose up --build
```

API: `http://localhost:8000`  
Health check: `curl http://localhost:8000/health`

## Security
Your job-board passwords are never seen or stored. You log in yourself in a normal browser window. The saved logins are encrypted (Windows DPAPI), and only this computer can use the dashboard. See [docs/security.md](docs/security.md).

## Testing
```bash
poetry run pytest
```

## Roadmap
- [x] Domain models, migrations, repositories, schemas
- [x] Job discovery, monitoring, scoring and apply/skip decisions
- [x] Tailored resume and cover letter generation
- [x] Browser automation and end-to-end autopilot (CLI + API)
- [x] Job boards: LinkedIn, Naukri, Foundit, Unstop, Indeed and Glassdoor (via JSearch), Adzuna, Workday, SmartRecruiters
- [x] ATS scoring and tailoring (target 90+, no invented facts)
- [x] Screening questions: profile and remembered answers first, AI only for low-risk free text
- [x] Web dashboard (jobs, ATS check, live activity, questions, connections, profile import, source check)
- [ ] Board flows checked against the live sites (tests use recorded pages only)
- [ ] Hardened, per-company portal selectors (current ones are best-effort)
- [ ] Authentication/authorization for multi-user API use
