# AutoHireAI

**Status: In Progress — Backend Foundation + Career Intelligence Data Layer**

This repository is the **engineering foundation** for an AI-assisted career platform.  
It currently includes a Clean Architecture FastAPI skeleton, full relational schema (19 models), repositories, Pydantic schemas, Docker setup, and tests.

> **What is implemented today**  
> Architecture, configuration, logging, database wiring, Docker, testing, tooling, and the complete data layer (models + migrations + repositories + schemas).

> **What is NOT implemented yet**  
> Job-application logic, browser automation, AI agents, resume intelligence, and end-to-end job discovery workflows. These are planned next.

See [docs/schema.md](docs/schema.md) for the data layer in depth.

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

## Testing
```bash
poetry run pytest
```

## Roadmap
- [x] Domain models (19 tables) + Alembic migrations + repositories + Pydantic schemas
- [ ] Job discovery (scraping/API integrations)
- [ ] Resume intelligence (parsing, scoring)
- [ ] Cover letter generation
- [ ] Browser automation
- [ ] Multi-agent orchestration
- [ ] Analytics & Dashboard
- [ ] Authentication/authorization

---

**Honest note for reviewers:** This is a solid engineering foundation, not a finished product. The next milestone is one complete, demonstrable workflow (job input → skill match → report).
