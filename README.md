# devs-assist

Foundation for a service that will later index git repositories into Neo4j and answer questions about code. This repository currently contains only the application skeleton: configuration, logging, a Neo4j connector, and health checks.

## Architecture

- `app/core/` — settings, logging, and error responses
- `app/connectors/` — one module per external service, started and health-checked by the registry
- `app/modules/` — one folder per HTTP feature (`router`, `service`, `schemas`)
- `app/api/router.py` — mounts module routers under `/api/v1`

Shared git, indexing, retrieval, and agent code will live in `app/engine/`. That folder is not created yet. When it is added:

- Dependencies go one way: `modules` → `engine` → `connectors` → `core`
- Modules never import each other
- `engine` must not import FastAPI and receives connectors as arguments so background workers can reuse it
- Routes get connectors through FastAPI dependencies, never global instances

Adding a service means one new file in `app/connectors/` plus one `register` line in `build_registry()`. Adding a feature means one new folder in `app/modules/` plus one `include_router` call in `app/api/router.py`.

The display name comes from `APP_NAME` in settings (`app_name`, default `devs-assist`) and is used for the API title, logs, and health responses.

## Setup

Python 3.12 or newer is required.

### Windows

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
copy .env.example .env
```

### Linux / macOS

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
cp .env.example .env
```

Edit `.env` as needed. `.env` is ignored by git.

## Run

```bash
uvicorn app.main:app --reload
```

- Docs: http://127.0.0.1:8000/docs
- Liveness: http://127.0.0.1:8000/api/v1/health/live
- Readiness: http://127.0.0.1:8000/api/v1/health/ready

The app starts even when Neo4j is unset, paused, or unreachable. Readiness returns `200` when every configured connector pings successfully. A configured connector that fails or times out makes readiness return `503`. Unconfigured connectors are reported as `not_configured` and do not fail readiness.

## AuraDB

This project talks to Neo4j AuraDB. Do not use Docker for the database.

1. Create an AuraDB instance in the Neo4j Aura console and download the generated password.
2. Copy the connection URI (`neo4j+s://...`), username, password, and database name into `.env`:

```env
NEO4J_URI=neo4j+s://xxxxxxxx.databases.neo4j.io
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your-password
NEO4J_DATABASE=neo4j
```

3. Restart the app. `GET /api/v1/health/ready` should return `200` when the instance is running and `503` if the password is wrong.

All four Neo4j settings are optional. Leave them blank to run the app and tests without AuraDB.

If readiness returns `503` and the log shows `CERTIFICATE_VERIFY_FAILED` / `self-signed certificate in certificate chain`, TLS verification failed. Keep `neo4j+s://` and restart after confirming the Aura instance is Running. On Windows the driver loads the system CA stores plus the certifi bundle. If a proxy or antivirus still intercepts TLS, set `NEO4J_TLS_CA_FILE` to that interceptor's PEM root certificate. Do not switch the URI to `neo4j+ssc://` except as a one-off local diagnosis.

## Tests and lint

```bash
pytest
ruff check
```

Health tests use a fake connector. They do not need a real database.

## Add a connector

1. Create `app/connectors/<service>.py` with a class that implements `connect()`, `close()`, and `ping()` from `app/connectors/base.py`.
2. Add any new settings fields to `Settings` in `app/core/config.py`. That class is the only place that reads the environment. Use `SecretStr` for secrets.
3. Register the connector in `build_registry()` in `app/connectors/registry.py`:

```python
registry.register(MyConnector(settings))
```

The registry starts the connector at app startup, closes it at shutdown, and includes it in `/api/v1/health/ready`.

## Add a module

1. Create `app/modules/<feature>/` with `router.py`, `service.py`, and `schemas.py`.
2. Include the router in `app/api/router.py`:

```python
from app.modules.<feature>.router import router as feature_router

api_router.include_router(feature_router)
```

Keep shared non-HTTP logic out of modules. Once `app/engine/` exists, modules call engine functions and pass connectors obtained from FastAPI dependencies.
