# devs-assist

A service that indexes git repositories into Neo4j, answers questions about the code, and plans changes to it. Every claim about the code comes with the file and lines behind it.

Ingest is implemented. Ticket I0 froze the ingest contract below, and the language list now includes Rails, Angular, and React source. Postgres catalog tables and the Neo4j graph schema are created on startup when those databases are connected. The ingest HTTP routes create job and catalog rows, then clone, filter, parse, resolve, chunk, write the graph, and embed chunks in the background. A successful repo is `ready` only after vectors are stored. The pipeline then sets the job to `ready`, `partial`, or `failed`. Neo4j must be configured for graph write and embedding. Re-ingest of the same `(git_url, branch)` reuses `repo_id` and replaces the graph. Overlapping ingest and delete of a running repo return `409`. `DELETE` removes Neo4j nodes, Postgres rows, and leftover workspaces.

## Architecture

- `app/core/` — settings, logging, and error responses
- `app/connectors/` — one module per external service, started and health-checked by the registry. The language model providers share one connector in `app/connectors/llm/`
- `app/modules/` — one folder per HTTP feature (`router`, `service`, `schemas`)
- `app/api/router.py` — mounts module routers under `/api/v1`

Shared git, indexing, retrieval, and agent code lives in `app/engine/`. Catalog and job helpers are in `app/engine/store/`. Graph schema, scoped `repo_id` helpers, and the graph writer are in `app/engine/graph/`. Clone helpers are in `app/engine/git/`. The file walk and noise filter are in `app/engine/filter/`. Tree-sitter parse lives in `app/engine/parse/`. Relationship resolution lives in `app/engine/resolve/`. Chunking lives in `app/engine/chunk/`. Embeddings live in `app/engine/embed/`. The source snapshot is collected and masked in `app/engine/source/`. Repo-scoped search lives in `app/engine/retrieval/`. The tools that expose it to a language model live in `app/engine/agent/`.

- Dependencies go one way: `modules` → `engine` → `connectors` → `core`
- Ingest HTTP lives in `app/modules/ingest/`, and questions in `app/modules/query/`. Both call `app/engine/`
- Modules never import each other
- `engine` must not import FastAPI and receives connectors as arguments so background workers can reuse it
- Routes get connectors through FastAPI dependencies, never global instances

Adding a service means one new file in `app/connectors/` plus one `register` line in `build_registry()`. Adding a feature means one new folder in `app/modules/` plus one `include_router` call in `app/api/router.py`.

The display name comes from `APP_NAME` in settings (`app_name`, default `devs-assist`) and is used for the API title, logs, and health responses.

## Ingest contract (frozen)

This slice accepts public HTTPS Git URLs only. Users, Git accounts, and private-repo tokens come later. Query depends on ingest reaching `ready`.

### Endpoints

- `POST /api/v1/ingest` — body `{ "repos": [ { "git_url", "branch?", "name?" } ] }`, 1–2 repos, returns `202` `{ "job_id", "status": "queued" }`
- `GET /api/v1/ingest/{job_id}` — job status, per-repo stage, counts, error
- `GET /api/v1/repos` — catalog
- `GET /api/v1/repos/{repo_id}` — one repo
- `DELETE /api/v1/repos/{repo_id}` — Neo4j nodes, Postgres catalog and file rows, and leftover workspace files for that `repo_id`. Returns `409` while the repo is `queued` or running. If Neo4j is configured and graph delete fails, returns `503` and keeps the Postgres row.

These routes need Postgres. If Postgres is not configured they return `503` with the existing error shape. `POST` writes job rows and returns immediately. A background task then clones each repo into `data/workspaces/{job_id}/{repo_id}/`, stores the commit SHA, walks the clone to drop noise, parses the kept files, resolves in-repo relationships, splits the code into chunks, writes the graph, and embeds each chunk. A successful repo is `ready`. After the pipeline, job status is `ready` if every repo succeeded, `partial` if some failed, and `failed` if all failed. If Neo4j is not configured, `POST /ingest` still returns `202`, and that repo fails at graph write or embedding with `Neo4j is not configured`.

Rules:

- HTTPS only; reject `file://`, localhost, private IPs, and credentials in the URL
- `branch` optional (default branch); `name` optional (from the repo path)
- Same `(git_url, branch)` re-ingest reuses `repo_id`, replaces that repo’s graph, and updates SHA and timestamps. A second ingest is rejected with `409` while that repo is `queued` or running
- On startup, any repo left `queued` or running is marked `failed` and its job is closed, so the repo can be ingested again. This assumes one server process per Postgres database
- One repo failing does not cancel the other
- Languages: Python, Ruby/Rails, JS/TS/TSX, and Angular/React templates and styles; other extensions are skipped and counted
- No cross-repo edges
- Errors keep the existing `{"error": {"code", "message", "request_id"}}` shape

### Pipeline

`POST /api/v1/ingest` creates a Postgres job and returns immediately. A background clone, filter, parse, resolve, chunk, graph write, and embed then run per repo. Re-POST of a `ready` or `failed` repo reuses that `repo_id` and replaces its graph.

1. Clone into `data/workspaces/{job_id}/{repo_id}/`
2. Drop noise and record kept files
3. Tree-sitter parse into an in-memory File, Class, Function, and Method model, with raw imports and call sites
4. Resolve in-repo relationships
5. Chunk
6. Write the Neo4j graph
7. Embed `CodeChunk` nodes into Neo4j

Ingest also stores a source snapshot in Postgres, using the same text the parser read.

Per-repo stages: `queued` → `cloning` → `filtering` → `parsing` → `resolving` → `chunking` → `writing_graph` → `embedding` → `ready` | `failed`

Job status: `ready` if all repos succeed, `partial` if some fail, `failed` if all fail. A repo is `ready` only after embeddings are stored.

### Storage split

- **Postgres**: `repositories`, `ingest_jobs`, `ingest_job_repos`, `repo_files`, `repo_sources`. Unique `(git_url, branch)`. Tables are created on startup when Postgres is connected. `repo_sources` holds the text of each parsed file plus supplementary docs and config, such as `README*`, `package.json`, and YAML under `config/`. Secret files are never stored, and values that look like secrets are masked in stored config. Counts are `sources_stored`, `supplementary_stored`, and `supplementary_skipped`.
- **Neo4j**: `Repo`, `File`, `Class`, `Function`, `Method`, `ExternalModule`, `CodeChunk`. Every node has `repo_id`. Node ids are `repo_id` plus path or qualified name, never name-only. Relationships: `CONTAINS`, `DEFINES`, `CALLS`, `IMPORTS`, `INHERITS`, `REFERENCES`, and chunk links. `REFERENCES` holds framework links, and its `via` says which kind: `route`, `callback`, `association`, `mixin`, `constant`, `view`, `render`, `jsx`, `prop`, `argument`, `template`, `style`, `event`, or `component`. TypeScript interfaces, types, and enums are `Class` nodes with a `declaration` property. Vectors live on `CodeChunk.embedding` with a Neo4j vector index. Schema is applied on startup when Neo4j is connected. The default embedding model is `sentence-transformers/all-MiniLM-L6-v2` with 384 dimensions. Drop the `code_chunk_embedding` vector index before changing `EMBEDDING_DIMENSIONS`. No separate vector database.
- **Disk**: clone workspace under `data/workspaces/{job_id}/{repo_id}/`. `data/` is gitignored. Clone uses the system `git` CLI. The filter keeps first-party Rails, Angular, React, and Python source, honors `.gitignore`, and skips dependency, build, log, generated, minified, lock, binary, and oversized files. Walk counts (`seen`, `kept`, `skipped`) are stored on the job-repo row. Parse adds `parsed`, `parse_skipped`, `symbols`, `imports`, and `calls`. HTML and ERB keep a File symbol and also extract embedded script or Ruby. CSS and SCSS keep a File symbol only. Resolve adds `defines`, `imports_resolved`, `imports_external`, `inherits`, `calls_resolved`, `calls_unresolved`, `references`, and `references_unresolved`. A `CALLS` edge is `exact` when the name, import, or class identifies the target, and `heuristic` when only a unique name matches. A `REFERENCES` edge is `exact` when the code names the target, and `heuristic` when it follows a framework convention. A caller keeps up to 20 unresolved callee names that exist in the repo as `unresolved_calls`. Builtin calls are dropped, and unresolved calls are counted without a target. Parse also records JavaScript and TypeScript arrow functions, function expressions, class fields, `memo`/`forwardRef` components, and abstract classes. Chunking adds `chunks`, `function_chunks`, `class_chunks`, and `module_chunks`. Each function or method is a chunk, a class keeps a chunk when its body has more than methods, and the remaining file text becomes module chunks. Decorators and the comments directly above a symbol stay with that chunk. `INGEST_CHUNK_MAX_CHARS` (default 800) splits a longer chunk, and later pieces of a function or class repeat its first line. A chunk id is the repo id, the owner name, the line range, and an ordinal. Graph write deletes that repo’s existing nodes in batches, then merges Repo, File, Class, Function, Method, ExternalModule, and CodeChunk nodes on those ids. In Neo4j, source text is stored only on `CodeChunk`. Graph write adds `nodes_written` and `relationships_written`. Embedding writes a vector on each `CodeChunk`, adds `embeddings_written`, and marks the repo `ready`. The first embed may download `EMBEDDING_MODEL`.

### Questions, conversations, and plans

| Endpoint | What it does |
| --- | --- |
| `POST /api/v1/query` | Starts a question or change request. Returns `202` with `query_id` and `conversation_id` |
| `GET /api/v1/query/{query_id}` | Status, steps so far, and the `result`, or an `error` that says why it failed |
| `POST /api/v1/query/{query_id}/cancel` | Stops the query and returns it. A finished query stays as it is |
| `GET /api/v1/conversations/{conversation_id}` | Every turn, and the latest plan |
| `POST /api/v1/search` | Search only, with no language model |

They need Postgres, Neo4j, and repos that are `ready`. Starting a query also needs a language model (step 7 of the setup). The service has no login, so keep it on a trusted network.

Ask a question. The `repo_id` comes from `GET /api/v1/repos`:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/query \
  -H "Content-Type: application/json" \
  -d '{"question": "How does creating a job work?", "repo_ids": ["<repo_id>"]}'
```

Repeat this until `status` is `completed`, `failed`, or `cancelled`:

```bash
curl http://127.0.0.1:8000/api/v1/query/<query_id>
```

Ask a follow-up, ask for a change, or have the plan revised, all in the same conversation:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/query \
  -H "Content-Type: application/json" \
  -d '{"question": "Plan an urgent flag for it", "conversation_id": "<conversation_id>"}'
```

Search without a language model:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/search \
  -H "Content-Type: application/json" \
  -d '{"query": "publish job", "repo_ids": ["<repo_id>"], "path": "app/models", "limit": 5}'
```

These examples are for bash. In PowerShell, use the forms at http://127.0.0.1:8000/docs instead.

- `mode` is `auto` (default), `answer`, or `plan`. `focus_paths` names files or directories to start from. With `allow_clarification: false` the agent never asks back and states its assumptions.
- If `result.kind` is `clarification`, send your reply as the next `question` in the same conversation. The agent asks at most twice about one request.
- A failed or cancelled query leaves no trace in the conversation's memory. The next question builds on the last completed one.
- If a repo is ingested again, code found earlier is not reused, and the next result says so. If that happens while a query runs, the query fails and can be asked again.
- One query runs at a time in each conversation (`409`), and `QUERY_MAX_CONCURRENT` limits all of them together (`429`). A used-up daily LLM quota also gives `429`.
- Deleting a repo deletes every conversation that used it.
- Queries run inside the server process. On a restart, unfinished ones are marked `failed`. As with ingest, use one server process per Postgres database.

### Search

`app/engine/retrieval/` has the search functions behind the query API.

A caller first pins its repos with `open_scope`, which checks that each one is `ready` and up to date. It calls `verify_scope` before returning an answer, because re-ingest replaces the graph in place.

- `hybrid_search`: ranked symbols and files for a question, in one or more repos. It combines vector, keyword, name, path, and file text matches, and can filter by path and kind
- `find_symbol`: symbols by name, exact matches first
- `explore`: walk the relationships around a symbol, up to 4 hops
- `find_path`: a shortest path between two symbols
- `find_references`: incoming graph links plus whole-word text matches, each labelled with its origin
- `grep`, `read_lines`, `list_files`: work on the stored source text, not on a clone
- `repo_overview`: languages, folders, dependencies, entry points, and most linked symbols

Every graph query has a time limit. Walks, references, grep, and listings say when a limit cut them short.

These lower-level index lookups each search one repo:

- `search_chunks_by_vector`: chunks closest to an embedding
- `search_chunks_by_text`: keyword search over chunk path, owner name, and code
- `search_symbols`: keyword search over file, class, function, and method names
- `find_symbols`: exact, case-sensitive name lookup

Keyword search splits `camelCase` and `snake_case`, so `user profile` finds `loadUserProfile`.

The vector index needs Cypher 25 and in-index filtering, which current AuraDB instances support. On startup, an older `code_chunk_embedding` index without the `repo_id` filter is dropped and rebuilt from the stored embeddings.

Each repo records the index version and embedding model it was ingested with. Repos ingested before the latest index version must be ingested again before they can be queried.

### Agent tools

`Toolbox` in `app/engine/agent/` offers those functions to a language model as nine tools: `repo_overview`, `list_files`, `search_code`, `grep_code`, `find_symbol`, `read_code`, `explore_graph`, `find_references`, and `update_notes`. The investigation loop below calls it.

- It is created for the pinned repos of one query, so no call can reach another repo. The tools only read.
- Each piece of code it shows gets an id such as `E7`, which stands for a repo, commit, path, and line range. The model cites these ids, and the server turns them into citations.
- Results are capped, and a cut result says how to get the rest.
- A bad argument, an unknown path, or a failed lookup comes back as an error message for the model, not as an exception.

### Investigation loop

`Investigation` in `app/engine/agent/loop.py` answers one question or plans one change. It gives the model a starting context (repo overview, best matches, their links and source), runs the tools the model asks for, and repeats until the model answers or a limit is reached.

- It returns a checked `Answer`, which can hold a plan, or a `Clarification` with questions for the user.
- `Budget` limits requests, tool calls, time, and tokens. One request is always kept for the answer.
- When a limit ends the research, the model answers from what it has and lists what is missing.
- If the provider fails or the quota runs out, it raises `InvestigationFailed`. The steps, notes, and evidence so far stay available.

`remember` gives the `Memory` for the next turn: earlier questions and results, the places of code that was seen, and the latest plan. It is our own text and never holds source lines, so a conversation can continue after the provider changes. Code is loaded again from Postgres when it is needed.

### Grounded answers

Every answer is checked before it is returned, however the run ends.

- Each `[1]` in the text stands for lines the model was shown, with the repo, commit, path, and line range. Repos on GitHub, GitLab, and Bitbucket also get a link to those lines at that commit.
- An invented or out-of-range citation goes back to the model. If it is still wrong, it is removed, confidence is lowered, and a limitation says so.
- Steps that rest on guessed links, or on a connection between two repos, are marked and named in the limitations.
- `not_found` is accepted after two different search tools have run. If the budget does not allow a second one, it comes with low confidence and a limitation.
- `Budget(review_rounds=1)` adds a second model call that compares riskier answers with the lines they cite, and sends unsupported claims back. It is off by default for answers, because free quotas are small.

### Implementation plans

If the user asks for a change, the result is an `Answer` with `kind="plan"`. Its `plan` holds the steps, files, suggested code, impact, risks, and tests, and its `text` is the same plan as Markdown.

- `mode="auto"` lets the model decide between an answer and a plan. `answer` and `plan` fix the choice.
- Plans use the larger `PLAN_BUDGET`: 8 requests, 30 tool calls, 5 minutes, and one review.
- Files to change must exist, and new files must fit the existing directories. The model must read a file before it suggests code for it.
- The plan must deal with every confirmed caller of the code it changes. Callers it leaves out are listed as not examined, and guessed ones as risks. Dynamic calls can still be missed.
- In a conversation, a revised plan is always a complete new one. Code that stays the same does not have to be read again, and changed code does.
- Suggested code is never run. Nothing in the repo is changed.

`pytest -m live_llm tests/live/test_investigation.py` runs two real questions and one plan on the Rails test fixture. A question uses up to 5 requests and the plan up to 8, plus any retries.

See `ticket_file.md` for the ingest tickets and `retrieval_ticket_file.md` for the retrieval tickets. Retrieval work lands on `feature/code-retrieval`.

## Setup and run

Python 3.12 or newer is required. `git` must be on `PATH` for ingest clones. Do not commit `.env`. It is gitignored. Share credentials with teammates separately.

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

Use `requirements.txt` if you only need to run the app. `requirements-dev.txt` also installs pytest and ruff. Tree-sitter grammars load on the first parse and are cached locally after that. `sentence-transformers` is included so ingest can embed chunks. The first embedding run downloads the model named by `EMBEDDING_MODEL`.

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

You can leave the Neo4j and Postgres fields blank to start the app without those databases.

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

When Neo4j is connected, startup creates uniqueness constraints on node `id`, `repo_id` and name indexes, full-text indexes on chunk text and symbol names, and a cosine vector index on `CodeChunk.embedding` filtered by `repo_id`. Graph helpers need a live driver and raise a clear error if Neo4j is not configured.

### 6. Optional: connect Postgres

Postgres stores the ingest catalog and jobs: `repositories`, `ingest_jobs`, `ingest_job_repos`, `repo_files`, and `repo_sources`. It also holds `conversations` and `queries`, and `llm_usage`, the daily count of language model requests. When Postgres is connected, the app creates those tables on startup. Ingest helpers need a live pool and raise a clear error if Postgres is not configured.

1. Install and start Postgres locally, or use a hosted Postgres instance.
2. Create a database and user for this project.
3. Put the connection values in `.env`:

```env
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=devs_assist
POSTGRES_USER=devs_assist
POSTGRES_PASSWORD=your-password
```

Leave `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` blank if you are not using Postgres yet. The app treats Postgres as not configured in that case.

Clone settings, with defaults:

```env
GIT_CLONE_TIMEOUT_SECONDS=60
GIT_CLONE_MAX_BYTES=104857600
INGEST_WORKSPACE_DIR=data/workspaces
INGEST_KEEP_WORKSPACE=false
INGEST_FILE_MAX_BYTES=1048576
INGEST_CHUNK_MAX_CHARS=800
INGEST_SUPPLEMENTARY_FILE_MAX_BYTES=262144
INGEST_SUPPLEMENTARY_TOTAL_MAX_BYTES=10485760
```

A failed clone deletes that repo workspace unless `INGEST_KEEP_WORKSPACE=true`. A successful clone is kept for later pipeline stages. Files larger than `INGEST_FILE_MAX_BYTES` are skipped during the walk. Chunks longer than `INGEST_CHUNK_MAX_CHARS` are split. The two `INGEST_SUPPLEMENTARY_*` settings cap stored docs and config, per file and per repo.

### 7. Optional: set up a language model

The query API uses a language model to answer questions. It is sent the code that a question needs. Google may use what is sent on the Gemini free tier, so ask only about public repos there. Put a key in `.env`:

```env
LLM_PROVIDER=gemini
LLM_MODEL=
GEMINI_API_KEY=your-key
LLM_REASONING_EFFORT=
LLM_MAX_OUTPUT_TOKENS=
LLM_REQUESTS_PER_MINUTE=5
LLM_REQUESTS_PER_DAY=20
```

- `LLM_PROVIDER` is `gemini`, `openai`, or `anthropic`. Any other value stops the app at startup. Only the chosen provider's key is used: `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`.
- A blank `LLM_MODEL` means `gemini-4-hydrogen` for Gemini. OpenAI and Anthropic need a model name. For OpenAI, choose a reasoning model.
- `LLM_REASONING_EFFORT` is `low`, `medium`, `high`, or `xhigh`. Blank uses the model's default.
- The two request limits default to the Gemini free tier, and `0` turns one off. The minute limit is per app process. The daily count is kept in Postgres and resets at midnight Pacific time. If a daily limit is set and Postgres is unavailable, requests are refused.
- Rate limits, server errors, and connection failures are tried up to 3 times, and every attempt counts. Timeouts, bad keys, and used-up quotas are not retried.

Limits for one query, with defaults for the Gemini free tier:

```env
QUERY_ANSWER_MAX_REQUESTS=5
QUERY_ANSWER_MAX_TOOL_CALLS=20
QUERY_ANSWER_MAX_SECONDS=180
QUERY_ANSWER_REVIEW_ROUNDS=0
QUERY_PLAN_MAX_REQUESTS=8
QUERY_PLAN_MAX_TOOL_CALLS=30
QUERY_PLAN_MAX_SECONDS=300
QUERY_PLAN_REVIEW_ROUNDS=1
QUERY_MAX_TOKENS=400000
QUERY_MAX_CONTEXT_TOKENS=100000
QUERY_MAX_CONCURRENT=1
```

With 20 requests a day, that is about four answers or two plans. `.env.example` has suggested values for a paid tier. A query that hangs is stopped 60 seconds after its time limit.

The readiness check looks up the model's details without generating text. It remembers a success for 5 minutes and a failure for 30 seconds. `ok` means the key and model name work, not that quota is left.

The OpenAI and Anthropic adapters pass the same tests as Gemini against sample responses, but have not been tried with a real key.

### 8. Start the server

From the project folder, with `.venv` activated:

```bash
uvicorn app.main:app --reload
```

Wait until you see:

```text
Uvicorn running on http://127.0.0.1:8000
Application startup complete.
```

If Neo4j is configured, the log should also include `Neo4j driver created` and `Neo4j schema ready`. If Postgres is configured, the log should include `Postgres pool created` and `Postgres schema ready`. Leave this terminal open while you use the API.

If port 8000 is already in use, stop the other uvicorn process with `Ctrl+C`, then start again.

### 9. Check that it is running

Open these in a browser, Postman, or curl:

- Docs: http://127.0.0.1:8000/docs
- Liveness: http://127.0.0.1:8000/api/v1/health/live
- Readiness: http://127.0.0.1:8000/api/v1/health/ready

**Live** should return `200`:

```json
{"status": "ok", "service": "devs-assist"}
```

**Ready without any credentials** should return `200` with every connector `not_configured`:

```json
{
  "status": "ok",
  "service": "devs-assist",
  "checks": {
    "neo4j": {"status": "not_configured", "detail": "not_configured"},
    "postgres": {"status": "not_configured", "detail": "not_configured"},
    "llm": {"status": "not_configured", "detail": "not_configured"}
  }
}
```

**Ready with working credentials** should return `200` and `"status": "ok"` for each configured connector.

**Ready with bad credentials or an unreachable configured service** returns `503`. The app stays up.

On `/docs`, expand an endpoint, click **Try it out**, then **Execute**.

### 10. Troubleshooting

- `Neo4j is not configured` at startup: `.env` was not loaded, or URI, username, or password is blank. Save `.env`, start uvicorn from the project folder, and restart after any `.env` change.
- Ready returns `not_configured` after you filled `.env`: you are probably hitting an older server process. Stop every uvicorn window, start one server, and call `/ready` again.
- Ready returns `503` and the log shows `CERTIFICATE_VERIFY_FAILED`: TLS verification failed. Keep `neo4j+s://`, confirm the instance is **Running**, and restart. If a proxy or antivirus still intercepts TLS, set `NEO4J_TLS_CA_FILE` to that interceptor's PEM root certificate.
- Postgres ready check is `not_configured`: `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER`, or `POSTGRES_PASSWORD` is blank.
- Postgres ready check is `failed`: Postgres is not running, or the host, port, database, user, or password is wrong.
- LLM ready check is `not_configured`: the chosen provider's key is blank, or `LLM_MODEL` is blank for OpenAI or Anthropic.
- LLM ready check is `failed`: the log shows the status and error code. The key or model name is usually wrong. After a fix, restart the app.
- `venv` create fails with permission denied: activate the existing `.venv` instead of recreating it, or stop uvicorn first.

The app starts even when Neo4j, Postgres, or the language model is unset or unreachable. Unconfigured connectors are reported as `not_configured` and do not fail readiness. A configured connector that fails or times out makes readiness return `503`.

## Tests and lint

```bash
pytest
ruff check
```

Health tests use a fake connector. They do not need a real database. Default `pytest` uses fake Postgres, Neo4j, and embedder fixtures. Live ingest is optional and needs configured Neo4j and Postgres; it is not part of the default test run.

Run the live tests after changing the graph schema, an edge write, or a search query:

```bash
pytest -m live
```

They use the Neo4j and Postgres in `.env`, apply the current schemas, write temporary data under random repo ids, and delete it afterwards.

After changing a language model adapter, run one tool round trip on the model in `.env`:

```bash
pytest -m live_llm tests/live/test_llm.py
```

This spends at least 2 requests of your quota, so `pytest -m live` leaves it out. It is skipped when no key is set.

### Retrieval evaluation

`evals/repos/` holds 30 questions about three public repos pinned to a tag and commit. Each has the files or symbols an answer needs, and facts with the lines that prove them. Run it after changing ranking, chunking, or the index:

```bash
python -m evals.run --retrieval
python -m evals.run --retrieval --output path/to/report.md
```

It needs the configured Neo4j and Postgres, and the three repos ingested. If one is missing, it prints the ingest request to send. It only reads from the databases, and it stops if a commit or an expected answer does not match. `evals/reports/retrieval_baseline.md` is the baseline to compare with. Its last section is written by hand, so save new runs to another file.

Do not change a question to improve a score. If an answer is wrong, fix it and note the reason in the report.

### Answer evaluation

This asks the configured model the same 30 questions and checks what it answers. It spends quota:

```bash
python -m evals.run --answers --name first --questions fastapi-locate-1 --modes agent one-shot
python -m evals.run --answers --name first --limit 5
python -m evals.run --answers --name first --judge
python -m evals.run --answers --name first --report-only --output path/to/report.md
```

| Mode | What it does |
| --- | --- |
| `agent` | The investigation loop, as the API runs it |
| `one-shot` | The baseline: the top 10 search hits and one request |
| `no-vectors` | The loop without vector search |

- Each result is saved at once to `data/evals/<name>/`. Run the same command again to go on. Finished questions are not asked again, and failed ones are.
- Before each question it checks that enough requests are left today. It stops at the first provider failure.
- `--report-only` builds the report from the saved results and asks nothing. It also works after the model, limits, or prompts have changed.
- `--limit` is the most questions to ask this time, counting each mode. A run with another model, other limits, or changed prompts needs a new `--name`.
- Code checks the citations, the expected files, and paths that do not exist. Whether an answer covers the facts is a grade in `data/evals/<name>/grades.toml`, written by hand or with `--judge`, which takes one request per answer. A grade no longer counts once its answer changes. The judge then grades the new answer, but it never replaces a grade by hand. The report shows that one as outdated.
- The full set in all three modes can take several hundred requests, so the free tier only allows a sample. The report then shows the values so far, but marks the targets as not measured.
- Reports hold ids and numbers only. The saved results hold answers, which can quote code, so they stay in `data/`.

The ingest fixture at `tests/fixtures/ingest_repo/` proves one real cross-file `CALLS` edge and that `node_modules` is skipped.

## Add a connector

1. Create `app/connectors/<service>.py` with a class that implements `connect()`, `close()`, and `ping()` from `app/connectors/base.py`.
2. Add any new settings fields to `Settings` in `app/core/config.py`. That class is the only place that reads the environment. Use `SecretStr` for secrets.
3. Register the connector in `build_registry()` in `app/connectors/registry.py`:

```python
registry.register(MyConnector(settings))
```

The registry starts the connector at app startup, closes it at shutdown, and includes it in `/api/v1/health/ready`. Routes can take the Postgres pool through `get_postgres` the Neo4j driver through `get_neo4j`, or the language model through `get_llm` in `app/api/deps.py`.

## Add a module

1. Create `app/modules/<feature>/` with `router.py`, `service.py`, and `schemas.py`.
2. Include the router in `app/api/router.py`:

```python
from app.modules.<feature>.router import router as feature_router

api_router.include_router(feature_router)
```

Keep shared non-HTTP logic out of modules. Modules call engine functions and pass connectors obtained from FastAPI dependencies.
