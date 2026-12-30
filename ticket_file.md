# Devs-Assist – Ingest Pipeline Tickets

**Project**: Devs-Assist Code Intelligence (internal)  
**Long-term goal**: Ingest repos, answer questions about the code, plan a change, implement it, open a PR, and attach QA test cases.  
**This file’s current slice**: the ingest API and pipeline only. One request accepts 1–2 Git URLs, clones each repo, drops noise, parses with Tree-sitter, splits code into chunks, builds in-repo relationships, writes the graph and embeddings to Neo4j, and writes catalog/job metadata to Postgres.

Later slices (query, chat, planning, implementation, PR, tests) stay listed at the bottom so they are not planned with ingest.

**Branch**: ingest work lands on `feature/repo-ingestion`, piece by piece. Ticket I0 freezes the contract. Implementation starts at I1.

---

## Current repo state

Already in place:

- FastAPI app, settings, logging, JSON errors, request id
- Health: `GET /api/v1/health/live`, `GET /api/v1/health/ready`
- Neo4j Aura connector and Postgres connector
- Architecture: `modules` → `engine` → `connectors` → `core`
- Ticket I0 contract is frozen in this file and in `README.md`
- Ticket I1 Postgres catalog/job schema and store helpers in `app/engine/store/`
- Ticket I2 Neo4j schema, stable node ids, and scoped `repo_id` lookup/delete in `app/engine/graph/`
- Ticket I3 ingest HTTP routes in `app/modules/ingest/`
- Ticket I4 background clone into `data/workspaces/` with commit SHA stored on the repo row
- Ticket I5 file walk and noise filter, with kept Rails, Angular, React, and Python source written to `repo_files`
- Ticket I6 Tree-sitter parse into an in-memory symbol, import, and call model
- Ticket I7 in-memory `DEFINES`, `IMPORTS`, `INHERITS`, and `CALLS` edges in `app/engine/resolve/`
- Ticket I8 in-memory function, class, and module chunks in `app/engine/chunk/`
- Ticket I9 Neo4j graph writer in `app/engine/graph/`
- Ticket I10 pipeline orchestrator and job status rollup in `app/engine/pipeline.py`
- Ticket I11 chunk embeddings and repo `ready` in `app/engine/embed/`
- Ticket I12 re-ingest reuse, overlapping ingest reject, and full repo delete
- Ticket I13 ingest tests and combined fixture proof

Not in place:

- Later query, LLM, UI, and auth slices

Stack for this slice:

- Python 3.12+, FastAPI
- Neo4j AuraDB (existing connector; no Docker Neo4j). Graph and vectors live in Neo4j. No Chroma.
- Postgres (existing connector)
- GitPython or git CLI
- Tree-sitter + language pack
- `sentence-transformers` for ingest embeddings

Architecture rules:

- HTTP lives in `app/modules/ingest/` (`router`, `service`, `schemas`)
- Clone, filter, parse, resolve, chunk, graph write, embed live in `app/engine/`
- Engine must not import FastAPI; it receives connectors as arguments
- Modules do not import each other
- Routes take connectors from FastAPI dependencies

Storage split:

- **Postgres**: repo catalog, ingest jobs, per-repo job status, optional file inventory
- **Neo4j**: `Repo` and code graph nodes/edges, `CodeChunk`, and `CodeChunk.embedding`
- Every Neo4j node carries `repo_id`
- Cross-repo edges are out of scope for this slice
- Clone workspace lives under `data/workspaces/` (`data/` is gitignored)

---

## Ingest contract (frozen in I0)

These decisions are frozen. Later tickets implement them. They do not reopen them.

**POC limits**:

- Public HTTPS Git URLs only
- No users, Git accounts, OAuth, or private-repo tokens
- Max 2 repos per request
- Async job: `POST` returns `202` + `job_id`; clone/parse must not block the HTTP request
- Embeddings run during ingest; a repo is `ready` only after vectors are stored on `CodeChunk`
- Query API is a later slice and depends on ingest `ready`

**Request**: `POST /api/v1/ingest`

```json
{
  "repos": [
    {"git_url": "https://github.com/org/backend.git", "branch": "main", "name": "backend"},
    {"git_url": "https://github.com/org/frontend.git", "branch": "main", "name": "frontend"}
  ]
}
```

**Accepted response** (`202`):

```json
{
  "job_id": "uuid",
  "status": "queued"
}
```

Rules:

- 1 or 2 repos per request
- HTTPS Git URLs only; reject `file://`, localhost, private IPs, and credentials in the URL
- `branch` and `name` optional; default branch if omitted; name from repo path if omitted
- Same `(git_url, branch)` re-ingest replaces the previous graph for that repo
- One repo failing does not cancel the other; job ends `ready`, `partial`, or `failed`
- Errors keep the existing shape: `{"error": {"code", "message", "request_id"}}`

**Read/delete**:

- `GET /api/v1/ingest/{job_id}` — overall status + per-repo stage, counts, error
- `GET /api/v1/repos` — catalog
- `GET /api/v1/repos/{repo_id}` — one repo
- `DELETE /api/v1/repos/{repo_id}` — Postgres rows + Neo4j nodes for that `repo_id`

**Job stages** (per repo): `queued` → `cloning` → `filtering` → `parsing` → `resolving` → `chunking` → `writing_graph` → `embedding` → `ready` | `failed`

**Job status**: `ready` if all repos succeed, `partial` if some fail, `failed` if all fail.

**Languages for first two repos**: Python, Ruby/Rails, JS/TS/TSX, and Angular/React templates and styles (`.html`, `.css`, `.scss`). Other extensions are skipped and counted.

**Out of scope for this slice**: query/LLM, UI, auth, webhooks, private-repo tokens, compiler-grade call graphs, cross-repo linking, PR generation, test generation.

---

## Ticket I0 – Ingest scope and storage split

**Status**: frozen

**Description**: Freeze the ingest contract so later tickets share one API, one storage split, and one stage machine.

**Frozen decisions**:

- 1–2 public HTTPS Git URLs per request; async job; HTTPS allowlist; status values above
- Postgres owns catalog and jobs; Neo4j owns graph, chunks, and embeddings
- Languages: Python, Ruby/Rails, JS/TS/TSX, and Angular/React templates and styles; no cross-repo edges
- Embeddings run during ingest; `embedding` is a required stage
- README architecture notes match `modules/ingest` → `engine` → connectors

**Tasks**:

- Confirm 1–2 repo batch, async job, HTTPS allowlist, and status values
- Confirm Postgres vs Neo4j ownership
- Confirm languages, no cross-repo edges, embeddings during ingest
- Align README architecture notes with `app/engine/`

**Touch points**: `ticket_file.md`, `README.md`, future `app/engine/`

**Acceptance**: Endpoints, job states, storage split, and out-of-scope items are written down and match this file.

---

## Ticket I1 – Postgres catalog and job schema

**Status**: implemented

**Description**: Persist repo metadata and ingest progress in Postgres.

**Tasks**:

- Create tables (startup DDL or a small migration helper):
  - `repositories`: `repo_id`, name, git_url, branch, commit_sha, status, last_ingested_at, error, timestamps
  - `ingest_jobs`: `job_id`, status, requested payload, timestamps
  - `ingest_job_repos`: `job_id`, `repo_id`, stage, counts, error
  - optional `repo_files`: `repo_id`, path, language, content_hash, skipped, skip_reason
- Unique key on `(git_url, branch)`
- Read/write helpers used by the ingest module and pipeline

**Touch points**: `app/connectors/postgres.py`, `app/core/config.py`, `app/engine/` store helpers, `.env.example`

**Acceptance**: A job and two repo rows can be inserted, advanced by stage, and read back. Postgres remains optional for app startup; ingest returns a clear error if Postgres is not configured.

---

## Ticket I2 – Neo4j schema for multi-repo ingest

**Status**: implemented

**Description**: Create an idempotent AuraDB schema for isolated per-repo graphs.

**Tasks**:

- Unique constraints on stable ids for `Repo`, `File`, `Class`, `Function`, `Method`, `CodeChunk`
- `repo_id` indexes for scoped query and delete
- Node id rule: `repo_id` + path or qualified name, never name-only
- Vector index on `CodeChunk.embedding`; dimensions must match the embedding model
- Apply schema on startup when Neo4j is configured

**Touch points**: `app/connectors/neo4j.py`, `app/core/config.py`, `app/engine/graph/schema.py`

**Acceptance**: Schema apply is repeatable. A `repo_id` lookup and scoped delete work. Ingest returns a clear error if Neo4j is not configured.

---

## Ticket I3 – Batch ingest API

**Status**: implemented

**Description**: Expose the ingest contract over FastAPI. This ticket creates job records; the pipeline can still be a stub.

**Tasks**:

- Add `app/modules/ingest/` with router, service, schemas
- Mount under `/api/v1`
- Validate repo count, URL scheme/host, optional branch/name
- `POST /ingest` writes Postgres job rows and returns `202` + `job_id`
- Implement `GET /ingest/{job_id}`, `GET /repos`, `GET /repos/{repo_id}`, `DELETE /repos/{repo_id}` (delete can remove catalog rows first; graph delete lands in I12)
- Reuse existing error shape and request id

**Touch points**: `app/api/router.py`, `app/modules/ingest/`, `app/api/deps.py`, `app/core/errors.py`

**Acceptance**: OpenAPI shows the batch body. Invalid count or URL returns 4xx. A valid call creates job and repo rows. Health routes still work.

---

## Ticket I4 – Clone and workspace

**Status**: implemented

**Description**: Fetch each requested repo onto disk and record the commit that will be indexed.

**Tasks**:

- Shallow clone into `data/workspaces/{job_id}/{repo_id}/`
- Resolve default branch when omitted; checkout requested branch
- Record commit SHA on the repo row
- Clone timeout and repo size cap from settings
- Reject unsafe URLs again at clone time
- Clean up workspace after success or failure, or keep it only if a setting says so
- Mark that repo `failed` on clone error; keep the process up

**Touch points**: `app/engine/git/`, `app/core/config.py`, `.env.example`, `.gitignore` (`data/`), Postgres job updates

**Acceptance**: A public repo clones and stores SHA. A bad URL marks that repo `failed`. Workspace files are not committed.

---

## Ticket I5 – File walk and noise filter

**Status**: implemented

**Description**: Keep first-party source files and drop noise before parse.

**Tasks**:

- Walk the clone
- Default ignore dirs: `.git`, `node_modules`, `.venv`, `venv`, `dist`, `build`, `coverage`, `__pycache__`, `.next`, `target`, `vendor`
- Stack ignore dirs: Rails `tmp`, `log`, `storage`, `.bundle`; Angular/React `.angular`, `.cache`, `storybook-static`, `.turbo`, `out`
- Generated asset dirs: `public/assets`, `public/packs`, `public/packs-test`, `app/assets/builds`
- Honor repo `.gitignore`
- Skip binaries, minified files (`*.min.js`, `*.min.css`), generated files (`*_pb2.py`, `*.pyc`), lockfiles, and files over a size cap
- Detect language by extension or known filename; keep Python, Ruby/Rails, JS/TS/TSX, `.html`, `.css`, and `.scss`; skip unsupported extensions
- Record skip reasons and content hashes when `repo_files` exists
- Write walk counts onto the job-repo row: seen, kept, skipped

**Touch points**: `app/engine/filter/`, parser input, Postgres counts

**Acceptance**: `node_modules`, `.git`, `dist`, Rails `tmp`/`log`, `public/packs`, and a `.min.js` file are skipped. A normal `.rb`, `.erb`, `.ts`, `.html`, or `.tsx` file is kept. Skip counts are stored.

---

## Ticket I6 – Tree-sitter parse to intermediate model

**Status**: implemented

**Description**: Parse kept files into a normalized in-memory model.

**Tasks**:

- Support Python, Ruby/Rails, JS/TS/TSX, and Angular/React templates and styles
- Extract File, Class, Function, Method with: `id`, `repo_id`, `kind`, `name`, `qualified_name`, `file_path`, `start_line`, `end_line`, `signature`, `docstring`, `source`
- Nested functions and class methods get distinct qualified names
- Emit raw imports and raw call sites; do not resolve them yet
- Tree-sitter parse errors: keep the file if a tree exists; otherwise skip with a reason
- Unreadable files are skipped, not fatal to the repo unless zero files parse

**Touch points**: `app/engine/parse/`, `requirements.txt` (tree-sitter + language pack), `tests/fixtures/`

**Acceptance**: A small Python fixture, a small Ruby fixture, and a small TS fixture produce stable qualified names, line ranges, imports, and call sites.

---

## Ticket I7 – Relationship resolution

**Status**: implemented

**Description**: Turn raw parse output into accurate in-repo edges.

**Tasks**:

- Build a symbol index for the repo
- Resolve `IMPORTS` to in-repo files/modules or `ExternalModule`
- Resolve `DEFINES`, class→method, `INHERITS` where the base is in-repo
- Resolve `CALLS`: same file, then imported symbol, then same-repo name match
- Drop stdlib/builtin calls (`print`, `len`, `map`, and equivalent JS builtins)
- Unresolved calls stay unresolved; do not invent target nodes
- Edge properties: `line`, `resolution` (`exact` | `heuristic` | `unresolved`)
- No edges across `repo_id`

**Touch points**: `app/engine/resolve/`, parse model, graph writer input

**Acceptance**: A fixture call from one file to a function in another file creates one `CALLS` edge to the real function. `print()` does not create a `CALLS` edge. Unresolved calls are counted.

---

## Ticket I8 – Chunking

**Status**: implemented

**Description**: Split kept code into retrieval units. The parse step also records arrow functions, function expressions, class fields, `memo`/`forwardRef` components, and abstract classes, so those functions receive chunks.

**Tasks**:

- One chunk per function/method
- Optional class chunk when the class body is useful without methods
- Leftover module-level chunk for top-level code
- Split oversized function bodies on a max-size setting; keep file path and line range
- Chunk text: signature + docstring + body
- Each chunk links to owning symbol and file

**Touch points**: `app/engine/chunk/`, parse model, Neo4j `CodeChunk` write, settings for max chunk size

**Acceptance**: Every kept function has a chunk with matching `repo_id`, file path, and line range.

---

## Ticket I9 – Graph writer

**Status**: implemented

**Description**: Write one repo’s resolved graph into Neo4j without duplicates.

**Tasks**:

- Delete existing nodes for that `repo_id`, or MERGE on stable ids
- Batched `UNWIND` writes sized for Aura
- Write `Repo`, File, Class, Function, Method, ExternalModule, CodeChunk
- Write relationships from I7 plus `CONTAINS` / chunk links
- Put `repo_id` on every node
- On write failure, leave the repo `failed`; do not mark it `ready`

**Touch points**: `app/engine/graph/writer.py`, Neo4j connector, schema from I2

**Acceptance**: Cypher for one `repo_id` returns only that repo’s nodes. Re-running the writer for the same repo does not duplicate nodes.

---

## Ticket I10 – Pipeline orchestrator

**Status**: implemented

**Description**: Run the full ingest for each repo in a job and keep Postgres status current. I10 stops at `writing_graph`. I11 still owns embeddings and repo `ready`. Job `ready` means every repo reached the current success stage.

**Tasks**:

- After `POST /ingest`, start an in-process background task (enough for 1–2 repos)
- Run clone → filter → parse → resolve → chunk → write graph → embed
- Offload git/parse/embed so the event loop stays free
- Update per-repo stage and counts after each step
- Isolate failures per repo
- Final job status: `ready` if all repos succeed, `partial` if some fail, `failed` if all fail
- Log `job_id` and `repo_id` on every stage; never log tokens or file contents

**Touch points**: `app/modules/ingest/service.py`, `app/engine/pipeline.py`, Postgres job tables, clone/filter/parse/resolve/chunk/writer

**Acceptance**: `POST /ingest` with two public repos returns `202`. `GET /ingest/{job_id}` later shows each repo `ready` or `failed` with counts.

---

## Ticket I11 – Embeddings on ingest

**Status**: implemented

**Description**: Embed chunks during ingest so the graph is ready for later retrieval. This stage is required. A repo is `ready` only after vectors are stored.

**Tasks**:

- Local `sentence-transformers` model from settings (`EMBEDDING_MODEL`, default a small MiniLM or code model)
- Embed chunk text in batches
- Write `embedding` on `CodeChunk`
- Vector index dimensions must match the model
- Embedding failure marks that repo `failed`

**Touch points**: `app/engine/embed/`, `requirements.txt`, `app/core/config.py`, `.env.example`, Neo4j schema from I2

**Acceptance**: After ingest, a vector query filtered by `repo_id` returns chunks from that repo.

---

## Ticket I12 – Re-ingest, delete, and safety

**Status**: Implemented.

**Description**: Make the catalog operable and keep clone/ingest from being abused.

**Tasks**:

- Re-POST of the same `(git_url, branch)` reuses `repo_id`, replaces the Neo4j graph, updates SHA and timestamps
- Reject a second ingest of a repo that is already `queued` or running
- `DELETE /repos/{repo_id}` removes Neo4j nodes for that `repo_id`, Postgres catalog/file rows, and leftover workspace files
- HTTPS allowlist; no credentials in stored URLs
- Do not log secrets, clone tokens, or source file bodies

**Touch points**: ingest routes, `app/engine/graph/` delete, Postgres updates, workspace cleanup, URL validator from I3/I4

**Acceptance**: Second ingest of the same repo leaves one graph. Delete leaves no Neo4j nodes for that `repo_id`. Overlapping ingest of the same repo is rejected.

---

## Ticket I13 – Ingest tests and fixture proof

**Status**: Implemented.

**Description**: Prove the pipeline with fixtures, not only HTTP validation.

**Tasks**:

- Unit tests: URL validation, noise filter, parse, resolve, chunk
- API tests with fake pipeline/store: 202, 4xx, job status shape
- Fixture repo with a known cross-file call, a builtin call, and ignored folders
- Optional live ingest when Neo4j and Postgres are configured
- Keep health tests passing

**Touch points**: `tests/`, `tests/fixtures/`, pytest, ruff

**Acceptance**: `pytest` covers validation, skip rules, parse, resolve, and job status. A fixture assertion proves one real `CALLS` edge and skipped `node_modules`. Live ingest is documented as optional.

---

## Suggested implementation order

Work stays on `feature/repo-ingestion`. Plan and implement one ticket at a time.

1. I0 contract (frozen)
2. I1 Postgres schema (implemented)
3. I2 Neo4j schema (implemented)
4. I3 API (implemented)
5. I4 clone (implemented)
6. I5 filter → I6 parse → I7 resolve → I8 chunk → I9 graph write → I10 orchestrator → I11 embeddings → I12 re-ingest, delete, safety → I13 tests and fixture proof (implemented)
7. I10 orchestrator (implemented)
8. I12 re-ingest, delete, safety (implemented)
9. I11 embeddings (implemented)
10. I13 tests throughout, with a final fixture proof (implemented)

Each plan should name files under `app/modules/ingest/`, `app/engine/`, connectors, settings, and tests.

---

## Later slices (do not plan with ingest)

Retrieval, answering, and planning are now ticketed in `retrieval_ticket_file.md` (Q0–Q12), on branch `feature/code-retrieval`.

These remain after ingest is `ready`:

- Hybrid vector + graph retrieval and `POST /api/v1/query`
- Multi-repo query scoping and comparison
- Prompting, citations, LLM answers
- Demo UI and evaluation questions
- Plan / implement / PR / QA test-case generation
- Auth, webhooks, incremental indexing, compiler-grade call graphs, cross-repo linking
