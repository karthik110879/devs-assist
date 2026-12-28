---
name: devs-assist scaffold
overview: "Scaffold a small FastAPI app named devs-assist: one Settings class, a Neo4j connector that never blocks startup, health endpoints, tests, and docs. No indexing, RAG, LLM, or auth."
todos:
  - id: scaffold-deps
    content: Add requirements, requirements-dev, pyproject.toml, .gitignore, .env.example
    status: completed
  - id: core
    content: Settings, stdout logging with request id, JSON error handlers
    status: completed
  - id: connectors
    content: Connector interface, registry, optional Neo4j async driver
    status: completed
  - id: api-health
    content: create_app lifespan, /api/v1 router, live and ready endpoints
    status: completed
  - id: tests-docs
    content: Fake-connector health tests, README, then ruff and pytest
    status: completed
isProject: false
---

# devs-assist foundation

Greenfield scaffold in [d:\Projects\Dev_Projects\ROR\dev-assist](d:\Projects\Dev_Projects\ROR\dev-assist). The display name lives only as `Settings.app_name` (env `APP_NAME`, default `devs-assist`). FastAPI title, OpenAPI, log records, and both health payloads read that field. Nothing else hardcodes the name.

## Layout

```
app/main.py                 # create_app() + lifespan
app/core/config.py          # only env reader
app/core/logging.py         # stdout + request id
app/core/errors.py          # one JSON error shape
app/connectors/base.py      # connect / close / ping
app/connectors/registry.py  # start, stop, health; build_registry()
app/connectors/neo4j.py
app/api/deps.py             # get_registry(request) from app.state
app/api/router.py           # include module routers under /api/v1
app/modules/health/         # router, service, schemas
tests/                      # fake connector, live + ready
```

No `app/engine/`, no Docker, no placeholders for later features. README will describe `app/engine/` as the future home of git, indexing, retrieval, and agent code, and the one-way rule: modules → engine → connectors → core. Modules do not import each other. `engine` must not import FastAPI and will receive connectors as arguments.

```mermaid
flowchart LR
  modules --> connectors
  connectors --> core
  apiRouter[api/router] --> healthModule[modules/health]
  healthModule --> registry
  registry --> neo4jConnector[connectors/neo4j]
```

## Config

[`app/core/config.py`](app/core/config.py): one `Settings(BaseSettings)` with `env_file=".env"`.

- `app_name`, `log_level`, `cors_origins` (comma-separated), `health_check_timeout_seconds` (default 2)
- `neo4j_uri`, `neo4j_username`, `neo4j_password: SecretStr | None`, `neo4j_database` (default `neo4j`)
- Blank strings count as unset, so [`.env.example`](.env.example) can list the keys and the app still starts
- Neo4j is configured only when URI, username, and password are all set
- `@lru_cache` `get_settings()`. Connectors are not cached globals; routes take them from `app.state` via `Depends(get_registry)`

## Neo4j and readiness

[`app/connectors/neo4j.py`](app/connectors/neo4j.py) holds one `AsyncGraphDatabase.driver`. `ping()` opens a session with `database=settings.neo4j_database` and runs `RETURN 1`. `connect()` only builds the driver. It does not verify connectivity, and any constructor error is logged and swallowed so a paused or bad Aura instance cannot stop startup. `close()` closes the driver if it exists.

Registry `check(timeout)` wraps each `ping()` in `asyncio.wait_for`. Client-facing check detail is only `ok`, `not_configured`, `timed out`, or `unavailable`. The real exception is logged, never returned, and secrets are never logged.

**Readiness choice:** a connector that is not configured reports `not_configured` and does not fail the endpoint, so `/api/v1/health/ready` is 200 with no Aura credentials. A configured connector that fails or times out makes the endpoint **503**. A wrong password is that case. A running Aura instance is **200**.

```json
{"status": "unavailable", "service": "devs-assist", "checks": {"neo4j": {"status": "failed", "detail": "unavailable"}}}
```

## HTTP

- `GET /api/v1/health/live` → 200 `{"status": "ok", "service": "<app_name>"}`
- `GET /api/v1/health/ready` → registry check, 200 or 503
- Request-id middleware: UUID, `X-Request-ID`, context var on every log line
- CORS from `CORS_ORIGINS`; empty means no browser origins
- Errors: `{"error": {"code", "message", "request_id"}}`. 500 and connector failures stay generic. Validation errors omit submitted input values.

Adding a service later is one new file in `connectors/` plus one `registry.register(...)` line in `build_registry()`. Adding a feature is one folder in `modules/` plus one `include_router` in [`app/api/router.py`](app/api/router.py).

## Dependencies and tooling

Direct pins (current stable on PyPI):

- [`requirements.txt`](requirements.txt): `fastapi==0.169.1`, `uvicorn[standard]==0.58.0`, `pydantic-settings==2.16.4`, `neo4j==6.4.1`
- [`requirements-dev.txt`](requirements-dev.txt): `-r requirements.txt`, `pytest==9.2.0`, `httpx==0.29.0`, `ruff==0.17.8`

[`pyproject.toml`](pyproject.toml) holds Ruff (`py312`, line length 100, `E`/`F`/`I`/`UP`/`B`) and pytest `testpaths`. [`.gitignore`](.gitignore) ignores `.venv`, `.env`, `data/`, `__pycache__`, `.pytest_cache`, `.ruff_cache`.

Tests use FastAPI `TestClient` (httpx underneath) and a fake connector in `tests/` for ready success and failure. No pytest-asyncio and no real database. Lifespan still builds the real Neo4j connector from empty test settings, which no-ops when unconfigured. The route override supplies the fake.

## README

Setup and `uvicorn app.main:app --reload` for Windows (`py -3.12 -m venv .venv`, `.venv\Scripts\activate`) and Linux/macOS. AuraDB: create an instance, set `NEO4J_URI` (`neo4j+s://...`), username, password, database; no Docker. How to add a connector and a module. Where `app/engine/` will go and why it must stay free of FastAPI.

## Check after implementation

`pip install -r requirements-dev.txt`, then `ruff check` and `pytest`. Start uvicorn and open `/docs`. With your Aura credentials, `/api/v1/health/ready` should be 200; with a wrong password, 503 and the process still up. That live check needs a local `.env` (not committed). If those credentials are not on the machine, pytest covers the fake success and failure paths and the running app is checked for startup, `/docs`, and unconfigured ready = 200.
