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

## Setup and run

Python 3.12 or newer is required. Do not commit `.env`. It is gitignored. Share credentials with teammates separately.

### 1. Get the code

```bash
git clone <repo-url>
cd dev-assist
```

If the project is already on your machine, open a terminal in the project folder instead.

### 2. Create and activate a virtual environment

**Windows (PowerShell)**

```powershell
py -3.12 --version
py -3.12 -m venv .venv
.venv\Scripts\activate
```

If `.venv` already exists, skip the create command and only run the activate command. Recreating it fails when another process is using `.venv\Scripts\python.exe`.

**Linux / macOS**

```bash
python3.12 --version
python3.12 -m venv .venv
source .venv/bin/activate
```

After activation, the prompt should start with `(.venv)`.

### 3. Install dependencies

```bash
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
```

Use `requirements.txt` if you only need to run the app. `requirements-dev.txt` also installs pytest and ruff.

### 4. Create `.env`

**Windows**

```powershell
copy .env.example .env
```

**Linux / macOS**

```bash
cp .env.example .env
```

Open `.env` and set values as needed. `APP_NAME` is the one place that changes the name in docs, logs, and health responses.

You can leave the Neo4j fields blank to start the app without AuraDB.

### 5. Optional: connect Neo4j AuraDB

This project uses Neo4j AuraDB. Do not use Docker for the database.

1. Sign in to the [Neo4j Aura console](https://console.neo4j.io).
2. Create an **AuraDB Free** instance, or open the existing one.
3. Download the credentials file when Aura shows the password. The password is shown once.
4. Wait until the instance status is **Running**.
5. Copy the credentials into `.env`:

```env
NEO4J_URI=neo4j+s://xxxxxxxx.databases.neo4j.io
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your-password
NEO4J_DATABASE=neo4j
```

Use the values from your Aura credentials file. Username and database may be `neo4j` or the instance id. Keep `neo4j+s://` in the URI.

All Neo4j fields except `NEO4J_DATABASE` can stay blank if you are not using AuraDB yet. If URI, username, or password is blank, the app treats Neo4j as not configured.

### 6. Start the server

From the project folder, with `.venv` activated:

```bash
uvicorn app.main:app --reload
```

Wait until you see:

```text
Uvicorn running on http://127.0.0.1:8000
Application startup complete.
```

If Neo4j is configured, the log should also include `Neo4j driver created`. Leave this terminal open while you use the API.

If port 8000 is already in use, stop the other uvicorn process with `Ctrl+C`, then start again.

### 7. Check that it is running

Open these in a browser, Postman, or curl:

- Docs: http://127.0.0.1:8000/docs
- Liveness: http://127.0.0.1:8000/api/v1/health/live
- Readiness: http://127.0.0.1:8000/api/v1/health/ready

**Live** should return `200`:

```json
{"status": "ok", "service": "devs-assist"}
```

**Ready without Neo4j credentials** should return `200` with `"neo4j": {"status": "not_configured"}`.

**Ready with a working AuraDB instance** should return `200`:

```json
{
  "status": "ok",
  "service": "devs-assist",
  "checks": {
    "neo4j": {"status": "ok", "detail": "ok"}
  }
}
```

**Ready with bad Aura credentials or an unreachable instance** returns `503`. The app stays up.

On `/docs`, expand an endpoint, click **Try it out**, then **Execute**.

### 8. Troubleshooting

- `Neo4j is not configured` at startup: `.env` was not loaded, or URI, username, or password is blank. Save `.env`, start uvicorn from the project folder, and restart after any `.env` change.
- Ready returns `not_configured` after you filled `.env`: you are probably hitting an older server process. Stop every uvicorn window, start one server, and call `/ready` again.
- Ready returns `503` and the log shows `CERTIFICATE_VERIFY_FAILED`: TLS verification failed. Keep `neo4j+s://`, confirm the instance is **Running**, and restart. If a proxy or antivirus still intercepts TLS, set `NEO4J_TLS_CA_FILE` to that interceptor's PEM root certificate.
- `venv` create fails with permission denied: activate the existing `.venv` instead of recreating it, or stop uvicorn first.

If readiness returns `503` and the log shows `CERTIFICATE_VERIFY_FAILED` / `self-signed certificate in certificate chain`, TLS verification failed. Keep `neo4j+s://` and restart after confirming the Aura instance is Running. On Windows the driver loads the system CA stores plus the certifi bundle. If a proxy or antivirus still intercepts TLS, set `NEO4J_TLS_CA_FILE` to that interceptor's PEM root certificate. Do not switch the URI to `neo4j+ssc://` except as a one-off local diagnosis.
The app starts even when Neo4j is unset, paused, or unreachable. Unconfigured connectors are reported as `not_configured` and do not fail readiness. A configured connector that fails or times out makes readiness return `503`.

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
