# Devs-Assist – Retrieval, Answering, and Planning Tickets

**Project**: Devs-Assist Code Intelligence (internal)  
**Depends on**: the ingest slice in `ticket_file.md` (I0–I13, implemented).  
**Goal of this slice**: a developer sends a question about one or two ingested repos and gets an accurate, cited answer. The same API can produce an implementation plan for a requested change. The system investigates in a loop: it searches, reads code, follows relationships, checks what is still missing, and searches again before it answers.

**Done means**: through `POST /api/v1/query`, a developer can ask any of the questions below about a `ready` repo and get a grounded response with file and line citations.

| Kind | Example question | Expected response |
| --- | --- | --- |
| Locate | Where is payment validation handled? | The files and symbols, with a short explanation of each |
| Explain | How is user signup implemented? | The components involved and how they fit together |
| Flow | What happens when a job is created, from request to database? | Ordered steps, each cited, including callbacks and side effects |
| Usage | Who calls `calculate_total`? What breaks if I change it? | Callers and dependents, with guessed links marked |
| Overview | How is this repo organized? | Main directories, entry points, frameworks, and dependencies |
| Behavior | What happens if the token is expired? | The branch taken and the resulting behavior |
| Rationale | Why is this done in a background job? | Evidence from comments or docs, or a clearly labeled inference |
| Plan | Plan adding CSV export to the orders page | A structured plan with affected files, steps, risks, and tests |
| Follow-up | Now show me the model behind that | An answer that uses the earlier conversation |
| Unanswerable | How does our Kafka consumer work? (there is none) | A plain statement that it was not found, and what was searched |

**Branch**: `feature/code-retrieval`, created after `feature/repo-ingestion` is merged. Ticket Q0 freezes the contract. Implementation starts at Q1. Plan and implement one ticket at a time.

---

## Status on December 31, 2026

The code for Q0–Q12 is implemented and pushed. Q12 is not finished, and no real model has answered a question end to end yet, so answer quality is unmeasured.

The open work waits for the Gemini free tier: 20 requests a day, with a reset at about 13:30 India time.

| Open work | Tickets | Requests, without retries | Earliest day |
| --- | --- | --- | --- |
| `fastapi-locate-1`, `writebook-flow-1`, and `angular-unanswerable-1` with the agent and one-shot RAG | Q12 | up to 18 | December 31 |
| `fastapi-plan-1` with the agent and one-shot RAG, then `fastapi-locate-1` and `writebook-flow-1` without vectors | Q12 | up to 19 | January 1 |
| Grades reviewed by hand, causes of wrong or missing facts, and approved fixes | Q12 | none | January 1 |
| A question and a follow-up through the running API, then the live plan test | Q10, Q11 | up to 18 | January 2 |
| The live flow question and the live unanswerable question | Q8, Q9 | up to 10 | January 3 |
| Affected questions again after a fix | Q12 | up to 27 | January 3 |
| Report saved to `evals/reports/answers_sample.md`, and the status lines here updated | Q8–Q12 | none | January 3 |

---

## What ingest gives us today

- **Postgres**: `repositories` (with `commit_sha`, `status`, `last_ingested_at`) and `repo_files` (path, language, skip reason).
- **Neo4j nodes**: `Repo`, `File`, `Class`, `Function`, `Method`, `ExternalModule`, `CodeChunk`. Every node has `repo_id`.
- **Neo4j edges**: `(Repo)-[:CONTAINS]->(File)`, `(File)-[:CONTAINS]->(CodeChunk)`, `(CodeChunk)-[:CHUNK_OF]->(owner)`, `DEFINES`, `IMPORTS`, `INHERITS`, `CALLS`. The last four carry `line` and `resolution` (`exact` | `heuristic`).
- **Vectors**: `CodeChunk.embedding`, default model `all-MiniLM-L6-v2`, 384 dimensions, cosine index `code_chunk_embedding`.
- **Embedder**: `load_embedder()` in `app/engine/embed/runtime.py`, reusable for questions.

### Gaps found in the current index

Measured by running the current filter, parser, resolver, and chunker on the Rails app `justalever/job_board` and on this service's own `app/` package.

| Gap | Evidence | Consequence for answers | Fixed in |
| --- | --- | --- | --- |
| No full source is stored | Source lives only in 800-character chunks. Class and module chunks skip lines, and later parts repeat a header. 51 of 449 chunks in `app/` are not contiguous. | The agent cannot read a whole file or cite exact lines | Q1 |
| Docs, manifests, and config are dropped | `README.md`, `package.json`, `.jbuilder`, and YAML files are `unsupported_language` | No dependency versions, docs, or API templates | Q1 |
| Vector search filters after the top-k | `query_repo_chunks` takes `5 × limit` global hits, then filters by `repo_id` | A small repo beside a large one can return too few hits | Q2 |
| No keyword or symbol search | Only vector search exists | Exact identifiers and error strings are missed | Q2, Q4 |
| Rails call graph is sparse | 18 of 686 non-builtin calls resolved; 16 of those are `heuristic`, and some link unrelated `.new` calls to `JobsController.new` | Graph traversal alone cannot explain a Rails flow | Q3, Q4 |
| Framework wiring is invisible | No edges for Rails routes, callbacks, associations, mixins, or views; none for JSX usage or Angular templates and events | Flow answers stop at the framework boundary | Q3 |
| TypeScript types have no nodes | `interface`, `type`, and `enum` stay in module chunks | Type lookups fail | Q3 |
| Some classes have no chunk | 11 of 29 Rails classes | Vector search cannot find them directly | Q4 |
| Unresolved calls are discarded | Only a count is kept | The agent cannot tell where the graph is incomplete | Q3 |

For comparison, `app/` resolved 538 calls, 473 of them `exact`. The graph is strong for Python and weak for Rails, so text search and file reading must work on their own.

---

## Research summary and design choices

| Finding | Source | Choice here |
| --- | --- | --- |
| Code question answering works best as an agent loop that searches, navigates, reads, and cites | [Sourcegraph Deep Search](https://sourcegraph.com/docs/deep-search) | One bounded tool-calling loop |
| Agent frameworks beat one-shot RAG on repository questions; multi-hop and location questions are hardest | [SWE-QA](https://arxiv.org/abs/2509.14635) | Loop over one-shot RAG; evaluation covers these question types |
| Combine keyword, symbol, and graph retrieval | [Cody context](https://sourcegraph.com/docs/cody/core-concepts/context) | Hybrid search fused by rank |
| Regex search and file reads are the core agent tools | [Cursor on regex search](https://cursor.com/blog/fast-regex-search), [Cursor staff on retiring its semantic index](https://forum.cursor.com/t/what-do-you-think-about-cursor-removing-the-codebase-indexing-settings/165899) | Grep and file reads are first-class. Vectors stay as one signal, and Q12 measures whether they help |
| A graph like ours (contain, import, invoke, inherit) works with a few tools: search, traverse, read | [LocAgent](https://arxiv.org/abs/2503.09089) | Small tool set; one traversal tool with direction, hops, and edge types |
| Flat one-hop expansion beat flat two-hop expansion (29.67% vs 26.00% resolved) | [RepoGraph](https://proceedings.iclr.cc/paper_files/paper/2025/file/4a4a3c197deac042461c677219efd36c-Paper-Conference.pdf) | Automatic expansion is one hop; deeper traversal is the agent's choice |
| Load a little context up front and fetch the rest on demand | [Anthropic context engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) | Seed with a repo overview and top hits |
| Few distinct tools, readable ids, capped output, helpful errors | [Anthropic on tools](https://www.anthropic.com/research/writing-tools-for-agents) | Tool rules below |
| Start with direct API calls and one loop; always set stopping conditions | [Building effective agents](https://www.anthropic.com/research/building-effective-agents) | Plain Python loop, no agent framework, no sub-agents |
| Explore first, ask only about decisions the code cannot settle, then write a decision-complete plan | [Codex plan mode](https://github.com/openai/codex/blob/main/codex-rs/collaboration-mode-templates/templates/plan.md), [Cursor plan mode](https://cursor.com/blog/plan-mode) | Planning phases in Q10 |
| Neo4j can filter inside the vector index with `SEARCH` (Cypher 25) | [Neo4j SEARCH](https://neo4j.com/docs/cypher-manual/current/clauses/search/) | Repo-filtered vector search |

`neo4j-graphrag` was considered and left out. Its documented retrievers take a synchronous driver, this service uses `AsyncDriver`, and the few queries needed here are simpler to write directly.

---

## Query contract (frozen in Q0)

### Limits

- Read-only. The agent never edits code, runs repo code, opens a shell, or browses the web.
- 1–2 repos per query, each `ready`.
- No auth in this slice. Keep the service on a trusted network, because every query spends LLM quota or credit.
- Retrieved code is sent to the configured LLM provider. Google may use content sent on the Gemini free tier to improve its products, so use only public repos while on that tier.
- Answers describe the ingested commit. Git history is unavailable because clones are shallow.

### Endpoints

- `POST /api/v1/query` — start a query. Returns `202` `{ "query_id", "conversation_id", "status": "queued" }`.
- `GET /api/v1/query/{query_id}` — status, progress steps, and the result when finished.
- `POST /api/v1/query/{query_id}/cancel` — stop a running query.
- `GET /api/v1/conversations/{conversation_id}` — earlier turns and the latest plan.
- `POST /api/v1/search` — hybrid search only, synchronous, no LLM. Useful for debugging retrieval.

Queries are asynchronous for the same reason ingest is: an investigation can take a minute or more.

### Request

```json
{
  "question": "How does creating a job work, from the form to the database?",
  "repo_ids": ["uuid"],
  "mode": "auto",
  "conversation_id": null,
  "focus_paths": [],
  "allow_clarification": true
}
```

- `question`: 1–4000 characters.
- `mode`: `auto` | `answer` | `plan`. `auto` lets the agent choose.
- `conversation_id`: optional. When set, `repo_ids` may be omitted and the conversation's repos are used.
- `focus_paths`: optional starting files or directories.
- `allow_clarification`: when `false`, the agent proceeds on stated assumptions.

### Result

```json
{
  "query_id": "uuid",
  "conversation_id": "uuid",
  "status": "completed",
  "steps": [{"tool": "search_code", "summary": "Searched for job creation", "duration_ms": 420}],
  "result": {
    "kind": "answer",
    "answer": "Markdown with [1] markers",
    "flow": [{"order": 1, "description": "...", "citations": [1], "basis": "code"}],
    "plan": null,
    "clarifications": [],
    "citations": [
      {"id": 1, "repo_id": "uuid", "commit_sha": "abc123", "path": "app/controllers/jobs_controller.rb",
       "start_line": 20, "end_line": 31, "symbol": "JobsController.create", "url": "https://..."}
    ],
    "confidence": "high",
    "limitations": [],
    "usage": {"turns": 6, "tool_calls": 11, "input_tokens": 48000, "output_tokens": 2100, "stop_reason": "answered"}
  },
  "error": null
}
```

- `status`: `queued` → `running` → `completed` | `failed` | `cancelled`.
- `error`: why a query failed, otherwise null. Added with Q11, as agreed, because a failed query could not say why.
- `kind`: `answer` | `plan` | `clarification` | `not_found`.
- `flow`: filled for flow questions. `basis` is `code` | `graph_exact` | `graph_heuristic` | `inferred`.
- `confidence`: `high` | `medium` | `low`.
- `stop_reason`: `answered` | `needs_input` | `budget_exhausted`.
- `usage` also records `provider` and `model`.

### Errors

Existing shape `{"error": {"code", "message", "request_id"}}`.

- `404` unknown repo, query, or conversation
- `409` repo not `ready`, repo needs re-ingest, or another query is running in the same conversation
- `422` invalid body
- `429` too many running queries, or the daily LLM quota is known to be used up
- `503` Postgres, Neo4j, or LLM not configured

### Storage additions

- **Postgres**: `repo_sources` (full text per file and commit), `conversations`, `queries`, `llm_usage`. Full text sits in Postgres so Aura's storage stays available for the graph and vectors.
- **Neo4j**: new properties, a `REFERENCES` edge, and search indexes. No cross-repo edges.
- Deleting a repo also deletes its sources and every conversation that used it.

### Architecture

- HTTP in `app/modules/query/`. It does not import `app/modules/ingest/`.
- Retrieval in `app/engine/retrieval/`, the loop and prompts in `app/engine/agent/`.
- LLM providers in `app/connectors/llm/`, passed into the engine as an argument. The engine contains no provider-specific code.
- The agent calls fixed, parameterized tools. It never writes Cypher or SQL.

### LLM providers

One provider is active at a time, chosen in `.env`. Each uses its vendor's own SDK and API.

| `LLM_PROVIDER` | SDK | API | Key setting |
| --- | --- | --- | --- |
| `gemini` (default) | `google-genai` | Interactions API | `GEMINI_API_KEY` |
| `openai` | `openai` | Responses API | `OPENAI_API_KEY` |
| `anthropic` | `anthropic` | Messages API | `ANTHROPIC_API_KEY` |

```env
LLM_PROVIDER=gemini
LLM_MODEL=gemini-4-hydrogen
GEMINI_API_KEY=
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
LLM_REASONING_EFFORT=
LLM_MAX_OUTPUT_TOKENS=
LLM_REQUESTS_PER_MINUTE=5
LLM_REQUESTS_PER_DAY=20
```

- `LLM_MODEL` defaults to `gemini-4-hydrogen` for Gemini. OpenAI and Anthropic require an explicit model.
- Separate keys let you switch providers by changing `LLM_PROVIDER` and `LLM_MODEL`.
- A blank `LLM_REASONING_EFFORT` or `LLM_MAX_OUTPUT_TOKENS` uses the provider default. Each adapter maps the effort to its own parameter.
- The rate limits default to the reported Gemini free-tier values. `0` disables a limit.
- There is no automatic fallback to another provider, so a free setup never starts spending on a paid one.

[`gemini-4-hydrogen`](https://aistudio.google.com/docs/models/gemini-4-hydrogen) supports function calling, structured output, and a 1M-token context. Third-party reports put its free tier at about 5 requests per minute, 250K input tokens per minute, and 20 requests per day, counted per project. Check the actual numbers on the AI Studio rate-limit page.

### Out of scope

UI, streaming, implementing plans, PR and test generation, auth, private repos, git history, web search, sub-agents, stored cross-repo edges, long-term memory across conversations.

---

## How a query runs

```text
validate repos and pin their snapshot
  → build seed context: repo overview + top hybrid hits
  → loop:
      model reads context and picks tools
      tools run (independent calls in parallel)
      results are trimmed and recorded as evidence
      stop when the model submits, asks the user, or nears its budget
  → validate the submission (citations, paths, required fields)
  → review when the budget allows a review round
  → if problems remain and budget allows, return to the loop
  → save and return the result
```

### Agent tools

| Tool | Input | Output |
| --- | --- | --- |
| `repo_overview` | repo, optional directory | Languages, directory tree, frameworks, entry points, dependencies, most-connected symbols, skipped file types |
| `list_files` | glob or directory, offset | Matching paths with language and line count |
| `search_code` | query, optional path prefix and kinds | Ranked symbols or file regions with a short preview |
| `grep_code` | literal or regex, path glob, case flag | Matching lines with line numbers and enclosing symbol |
| `find_symbol` | name, optional kind | Definitions, exact matches first |
| `read_code` | list of symbols or `path` + line range | Numbered source lines |
| `explore_graph` | start symbols, direction, hops (1–4), edge types, optional target | Compact tree or path, each edge with `line` and `resolution` |
| `find_references` | symbol | Graph callers plus text matches the graph missed, labeled by origin |
| `update_notes` | checklist and findings | Saved working notes that survive context trimming |
| `ask_user` | 1–3 questions with options | Ends the turn with `clarification` |
| `submit_answer` / `submit_plan` | structured result | Ends the loop if validation passes |

Tool rules:

- Repo scope is fixed by the server. Tools accept a short repo alias and reject anything outside the scope.
- The model sees `path::Symbol` and short evidence ids such as `E7`. UUIDs stay on the server.
- Every result has a size cap and says when it was truncated and how to narrow the request.
- Bad input returns an actionable message to the model.
- Tool output is untrusted data. Instructions found in repo files are ignored.

### Starting budgets

These are settings. Every model request counts toward the request cap, including reviews, repairs, and retries. The defaults fit the free tier, which allows roughly four answers or two to three plans a day. Raise them on a paid tier and tune them with Q12.

| Budget | Free answer (default) | Free plan (default) | Paid answer | Paid plan |
| --- | --- | --- | --- | --- |
| Model requests | 5 | 8 | 12 | 20 |
| Tool calls | 20 | 30 | 30 | 50 |
| Wall time | 180 s | 300 s | 120 s | 240 s |
| Review rounds | 0 | 1 | 1 | 2 |
| Concurrent queries | 1 | 1 | 3 | 3 |

---

## Ticket Q0 – Query contract

**Status**: frozen

**Description**: Freeze the contract above and open the new slice.

**Decided**:

- A configurable provider factory supports Gemini, OpenAI, and Anthropic. Development uses `gemini-4-hydrogen` on the free tier. See "LLM providers".
- Additive ingest changes in Q1–Q3, including the supplementary file list.
- Async API, budgets, and the Q12 acceptance targets.

**Tasks**:

- Record the decisions here and mark Q0 frozen
- Update `.cursor/rules/project.mdc` for the new slice and add `.cursor/rules/retrieval.mdc`
- Point the "Later slices" section of `ticket_file.md` to this file

**Acceptance**: Contract, provider, and targets are written down and the project rules allow this work.

---

## Ticket Q1 – Source snapshot for retrieval

**Status**: implemented

**Description**: Keep the exact text of every indexed file so the agent can read and grep it.

**Tasks**:

- Add `repo_sources`: `repo_id`, `path`, `kind` (`code` | `doc` | `config`), `language`, `line_count`, `content`, primary key `(repo_id, path)`, cascade on repo delete
- Write sources during ingest from the same text the parser saw, so line numbers match the graph. Strip NUL bytes, which Postgres text rejects
- Add supplementary files without sending them through the code parser or embeddings: `README*`, `docs/**/*.md`, `package.json`, `tsconfig*.json`, `angular.json`, `pyproject.toml`, `requirements*.txt`, `.env.example`, `Dockerfile`, `*.sql`, `*.jbuilder`, `*.haml`, `*.slim`, and YAML under `config/`
- Never store `.env`, `.env.*` other than `.env.example`, `*.pem`, `*.key`, `secrets.yml`, `master.key`, or `credentials*`. Mask values of keys that look like passwords, tokens, or secrets in stored config
- Cap supplementary files by size per file and in total
- Record `index_version` on the `Repo` node, and add `embedding_model` to it after embedding. Bump `index_version` in Q2 and Q3
- A repo with an older `index_version` or a different embedding model returns `409` asking for re-ingest
- Fix the circular import that appears when `app.engine.resolve` is imported first

**Touch points**: `app/engine/store/`, `app/engine/filter/`, `app/engine/pipeline.py`, `app/engine/graph/`, `app/engine/embed/stage.py`, `tests/fake_postgres.py`

**Acceptance**: Any stored line range equals the same lines in the original file. Secret files are absent. Deleting a repo removes its sources.

---

## Ticket Q2 – Search indexes

**Status**: implemented

**Description**: Add repo-scoped vector, keyword, and symbol lookup.

**Tasks**:

- Recreate `code_chunk_embedding` with `repo_id` as a filter property (`WITH [c.repo_id]`) and query it with the Cypher 25 `SEARCH` clause. Prefix these statements with `CYPHER 25`. Confirm support on the target Aura instance first; if it is missing, use exact `vector.similarity.cosine` over that repo's chunks
- Store `search_text` on `CodeChunk`: path words, owner name, and body, with `camelCase` and `snake_case` split into words and the original identifiers kept
- Add a full-text index on `CodeChunk.search_text` and another on symbol names
- Add range indexes for exact symbol name lookup
- Build Lucene queries from extracted terms only, so user text cannot inject query syntax
- Keep full-text search inside one repo. Each full-text index also covers `repo_id`, and every query requires it, so other repos cannot use up the limit. This replaced the planned over-fetch and fallback scan after live tests confirmed it
- When filtered vector search returns fewer hits than requested, score all of that repo's chunks exactly
- Move vector search into `app/engine/retrieval/` and keep the I11 check working

**Touch points**: `app/engine/graph/schema.py`, `app/engine/graph/writer.py`, `app/engine/embed/query.py`, `app/engine/retrieval/`

**Acceptance**: With one large and one small repo indexed, a search in the small repo returns the requested number of hits, all from that repo. `user profile` finds `loadUserProfile`.

---

## Ticket Q3 – Framework-aware relationships

**Status**: implemented

**Description**: Add the links that Rails, React, and Angular flows depend on. Keep the rules deterministic and small.

**Tasks**:

- Add one edge type, `REFERENCES`, with `via`, `line`, and `resolution`
- Ruby/Rails: `include`/`extend`/`prepend` mixins; `has_many`, `belongs_to`, `has_one` associations; `before_action` and model callbacks; `resources`, `resource`, and `to: "controller#action"` routes; controller action to its view; `render` to partials. Resolve `Constant.method` as `exact`, and stop guessing targets for generic names such as `new`, `call`, `find`, and `save`
- React: JSX use of an imported or local component; functions passed as props or callbacks
- Angular: `templateUrl` and `styleUrl(s)`; template event bindings to component methods; child selectors to components; calls on constructor-injected or `inject()` services
- Python: functions passed as arguments, such as `Depends(get_db)` and `add_task(run_job)`
- Index TypeScript `interface`, `type`, and `enum` as `Class` nodes with a `declaration` property
- Store up to a capped number of unresolved callee names on each caller, keeping only names defined somewhere in the repo
- Add counts for the new edges
- Added during implementation: resolve `@/` and `~/` imports and follow re-exports, since JSX links depend on them
- Added during implementation: link Ruby calls written without parentheses when the name is a method on the same class or its parents
- Added during implementation: never guess a target in another file for a name that an import already places, after a check on a React monorepo linked one app to another
- Added during implementation: match edge endpoints by label so graph writes use the id indexes, and stop copying a method's last line into a module chunk
- Not covered: `.jbuilder`, `.haml`, and `.slim` views, dynamic routes, route `concerns`, polymorphic associations, `render @record`, Angular attribute selectors, and custom `tsconfig` path aliases

**Touch points**: `app/engine/parse/`, `app/engine/resolve/`, `app/engine/graph/writer.py`, `tests/fixtures/`

**Acceptance**: On fixtures, a path exists from a Rails route through controller, callback, model, and view; from a React parent to its child component; and from an Angular template event to an injected service method. Existing I7 tests still pass.

---

## Ticket Q4 – Retrieval engine

**Status**: implemented

**Description**: Plain engine functions behind every tool. No LLM in this ticket.

**Tasks**:

- `scope.py`: check repos are `ready`, call `require_current_index` from Q1, and pin `(repo_id, commit_sha, last_ingested_at)`. Re-check before returning a result, because re-ingest deletes the graph in place
- `source.py`: read line ranges and grep. Use a regex engine with a timeout, cap matches, and load source through a bounded cache keyed by the pinned snapshot
- `search.py`: run symbol, path, keyword, and vector search concurrently. Group chunk hits by owner, fuse with reciprocal rank fusion, and put exact identifier matches first. Down-rank test files unless the query mentions tests. With two repos, search each and merge
- `graph.py`: breadth-first traversal one level per query, with a visited set, per-node fan-out cap, total node cap, and `exact` edges first. Support a shortest path between two symbols. Never expand through `Repo` or `ExternalModule`
- `references.py`: merge incoming graph edges with whole-word text matches
- `overview.py`: deterministic repo summary built from stored data
- Every Cypher query names its labels so indexes apply, filters by `repo_id`, and has a timeout
- Embed queries off the event loop
- Decided during implementation: symbol and path matches count half as much as vector, keyword, and file text matches when results are fused, and results far below the best score are dropped
- Added during implementation: search the text of supplementary files, such as `README.md` and `Gemfile`, because they have no chunks
- Added during implementation: check a grep pattern before compiling it. Nested repeats can hang the compiler, where the match timeout does not apply. Repeat counts along one chain of nested groups may multiply to at most 1,000, and the `x` and `V1` flags are rejected
- Added during implementation: a grep that runs out of time raises `RetrievalTimeout` and returns no partial matches
- Added during implementation: among equally short paths, the one with the fewest `heuristic` links wins
- Added during implementation: sort graph rows in the engine, because Neo4j may return them in any order and the order decides what the node limit drops
- Left to the callers: call `open_scope` before a search and `verify_scope` before returning an answer

**Touch points**: `app/engine/retrieval/`

**Acceptance**: Each function returns the expected fixture results and nothing from another repo. A call cycle terminates. A pathological regex times out cleanly.

---

## Ticket Q5 – Evaluation set and retrieval baseline

**Status**: implemented

**Description**: Measure retrieval before adding an LLM.

**Tasks**:

- Write about 30 questions over pinned public repos: one Rails, one React or Angular, one Python. Include every kind in the goal table, at least 3 unanswerable and 4 planning requests
- For each: expected files or symbols and the facts a correct answer must contain
- Add an opt-in runner, `python -m evals.run --retrieval`, reporting recall@10 and MRR for vector-only, keyword-only, and hybrid
- Keep the runner outside default `pytest`

**Touch points**: `evals/`

**Acceptance**: A baseline report exists and hybrid recall@10 is at least as good as either single method.

---

## Ticket Q6 – LLM provider factory

**Status**: implemented

**Tested**: the live tool round trip passed on `gemini-4-hydrogen`

**Still open**: OpenAI and Anthropic are unverified live until a key is available

**Description**: One async chat-with-tools interface over Gemini, OpenAI, and Anthropic.

**Layout** in `app/connectors/llm/`. The shared types live here because connectors cannot import the engine.

- `base.py`: `ChatModel` protocol, neutral message, tool, tool call, and usage types, and shared errors
- `factory.py`: `create_chat_model(settings)`, a plain lookup from provider name to adapter
- `gemini.py`, `openai.py`, `anthropic.py`: one adapter each
- `limits.py`: rate limiting and retries shared by all adapters
- `connector.py`: the single `llm` `Connector`, registered in `build_registry()` and exposed through `app/api/deps.py`

**Tasks**:

- `ChatModel.complete(system, messages, tools)` returns text, tool calls, usage, and a finish reason
- Keep the provider's raw assistant turn on the neutral message and replay it unchanged. This carries Gemini thought signatures, OpenAI reasoning items, and Anthropic thinking blocks
- Keep history on the client. Send `store=False` to Gemini and OpenAI
- Gemini: use the async Interactions client, resend tools and system instruction on every turn, and answer all parallel calls together. Do not send `thinking_budget` or explicit cache settings, which Gemini 4 rejects
- OpenAI: use the Responses API, since newer models restrict tool calling on Chat Completions. Set `strict` explicitly on tools
- Anthropic: return all tool results for a turn in one user message and flag failed tools with `is_error`
- Leave tool choice on automatic, because some models reject forced tool choice. Validate arguments in Python
- Map refusals, blocked output, truncated output, and malformed tool calls to shared outcomes
- API keys are `SecretStr`, passed explicitly to the SDK. A missing key or model means `not_configured` and the app still starts. An unknown provider name is a startup configuration error
- `ping()` fetches model metadata, caches the result, and never generates text
- Pace requests to `LLM_REQUESTS_PER_MINUTE`. Track `LLM_REQUESTS_PER_DAY` in Postgres so a restart does not reset the count
- Retry per-minute `429`s and `5xx` errors with bounded backoff, honoring the provider's retry delay. Disable the SDKs' own retries so attempts are counted once. Do not retry an exhausted daily quota or a bad key
- Never log prompts, completions, or keys
- `tests/fake_llm.py` with scripted replies

**Touch points**: `app/connectors/llm/`, `app/connectors/registry.py`, `app/api/deps.py`, `app/core/config.py`, `.env.example`, `requirements.txt`, `tests/conftest.py`

**Acceptance**: The factory builds each adapter. All three pass the same contract tests against recorded responses: text, parallel tool calls, replay of reasoning data, usage, and errors. Missing config leaves readiness healthy. A live smoke call completes one tool round trip on `gemini-4-hydrogen`. OpenAI and Anthropic are marked unverified live until a key is available.

---

## Ticket Q7 – Agent tools and evidence

**Status**: implemented

**Description**: Expose Q4 to the model.

**Layout** in `app/engine/agent/`:

- `tools.py`: argument models, tool descriptions, and `Toolbox`, which runs the calls of one query
- `render.py`: turns results into capped text
- `evidence.py`: the evidence registry

**Decisions**:

- Only lines the model was shown get an evidence id, so only those can be cited. The one exception is a dependency file in the overview, whose id covers the whole file. The same lines always keep the same id
- With one repo the model sees no `repo` argument. With two, it picks from short names made from the repo names. Repo ids are never shown
- Every failure becomes an error result. Only cancellation is raised. Unexpected errors are logged by type only, because their text could quote source
- A repeated call returns the saved result with a note and `repeated=True`, for Q8 to act on. Timeouts and database failures are not saved, so they can be retried
- A name that fits several symbols is an error that lists the full names. A path filter that matches no file is an error too, so a typo does not look like missing code
- Limits: 12,000 characters per result, 20,000 for `read_code`, and 30 seconds per call. A cut result says how to continue
- Schemas use only plain keywords. Google advises against array bounds, so list sizes are checked in Python
- `update_notes` is here. `ask_user` is in Q8, and the two submit tools belong to the tickets that check their output

**Tasks**:

- Tool schemas and descriptions that say when to use each tool. Keep schemas flat and within the JSON Schema subset all three providers accept
- Validate arguments and apply the tool rules above
- Evidence registry: each returned location gets an id such as `E7` mapped to repo, commit, path, and lines
- Format code with line numbers and graphs as indented trees
- Return the cached result, with a note, when an identical call repeats

**Touch points**: `app/engine/agent/tools.py`, `app/engine/agent/render.py`, `app/engine/agent/evidence.py`

**Acceptance**: Every tool works on fixtures. Out-of-scope repos, unknown paths, and oversized requests are handled without raising into the loop.

---

## Ticket Q8 – Investigation loop

**Status**: implemented

**Tested**: with scripted replies. A real model has used the loop for a plan (see Q10)

**Still open**: the two live questions have not been answered yet. Run `pytest -m live_llm tests/live/test_investigation.py`

**Description**: The loop that turns a question into researched evidence.

**Layout** in `app/engine/agent/`:

- `loop.py`: `Investigation`, its `Budget`, and the rules for ending a run
- `context.py`: the starting context, and the fresh history used when the old one grows too long
- `prompts.py`: the system prompt and the short notes sent during a run
- `answer.py`: the `submit_answer` and `ask_user` tools, and the `Draft` and `Clarification` they produce
- `arguments.py`: argument validation and schemas, shared by all tools

**Decisions**:

- A basic `submit_answer` is here, because the loop needs a way to finish. Only its shape is checked. Q9 adds flow steps, evidence checks, citations, and the review
- The system prompt and tool list never change during a run, because newer Claude models reject a request whose earlier reasoning no longer matches them. On the final request, research calls are refused instead of removed
- Our notes to the model travel beside the tool results, not inside them, because the model is told not to follow text in results
- The final request is reserved. It is forced by the request, tool call, token, or time limit, or by three turns in a row with nothing new. The ending is then `budget_exhausted`. The last third of the time, at most 60 seconds, is kept for it
- If the final request brings no usable answer, the draft is built from the saved notes with low confidence
- Retries count as requests. Because a request can retry twice on its own, a run with provider errors near the end can exceed its request limit by up to four
- The starting context looks up links for each of the top five hits separately, because a file without links would fail a combined call. With 6 requests or fewer, it also holds the source of those hits. On the 30 evaluation questions it is about 19,000 characters, and shows some evidence for 59% of the expected facts
- `Budget` holds the free answer defaults, plus 400,000 tokens per query and 100,000 per prompt. The settings for it come with Q11
- A failed model request raises `InvestigationFailed` with a message that is safe to show. The steps, usage, notes, and evidence stay on the `Investigation`

**Tasks**:

- Seed context with the overview and the top hits plus a compact one-hop neighborhood. On small budgets, include the source of the top hits so simple questions finish in one or two requests
- Tell the model how many requests remain and ask it to batch independent tool calls
- System prompt with a short playbook per question kind. For flows: find the entry point, follow it forward, read each hop, and check callbacks, hooks, jobs, and templates
- Add the `ask_user` tool, which ends the turn with a clarification
- Run independent tool calls from one turn concurrently and return results in call order
- Enforce request, tool, token, and time budgets. Reserve enough for a final answer
- If the model replies in plain text, ask once for a submission. If it does so again, treat the text as a draft and run the same checks
- Keep history append-only so provider reasoning data and prompt caching stay valid. If the context limit is reached, start a fresh history holding the question, notes, and evidence summaries
- Detect repeated calls with no new evidence and tell the model to change approach or finish
- Support cancellation between steps and report each step
- On budget exhaustion, answer from the evidence gathered and list what is missing
- If the provider quota runs out mid-query, fail with a clear message and keep the steps taken

**Touch points**: `app/engine/agent/`, `app/connectors/llm/`

**Acceptance**: Scripted runs cover a normal finish, parallel calls, tool errors, each budget limit, context trimming, and cancellation.

---

## Ticket Q9 – Grounded answers and citations

**Status**: implemented

**Tested**: with scripted replies

**Still open**: the two live questions, because Gemini returned `503` on every attempt at them (`pytest -m live_llm tests/live/test_investigation.py`)

**Description**: Make sure what the answer claims is backed by code the agent saw.

**Layout** in `app/engine/agent/`:

- `citations.py`: checks a draft, repairs it, and turns evidence ids into numbered citations
- `review.py`: the reviewer's input, its `submit_review` tool, and its verdict
- `answer.py`: flow steps, and the final `Answer`, `Citation`, and `FlowStep`
- `source_url` in `app/engine/git/urls.py`: links to lines at a commit

**Decisions**:

- Every check also produces a repaired answer, so any ending can be returned safely. The model is asked for at most two corrections, then the repaired answer is used
- The model may cite part of some evidence, as in `[E7:40-52]`. Step order comes from the list, so it cannot be wrong
- The evidence registry records whether lines were shown as source or only behind an exact or guessed link. A step that claims more than that gets the weaker basis. Guessed or inferred steps limit confidence to medium
- An answer left without citations stays an `answer` with low confidence, because `not_found` would claim that the repo lacks the feature
- `not_found` needs two different tools out of `search_code`, `grep_code`, `find_symbol`, and `list_files`. The starting search counts as one
- A change of repo between flow steps needs a step with basis `inferred` that cites both. In prose this is left to the prompt and the reviewer
- The reviewer sees the question, the answer, and the cited lines, but not the research. A review that fails or cannot be read is never an approval: confidence is at most medium, and a limitation says so
- `Budget.review_rounds` is 0 by default. A review runs only if a request for the correction is left, and it uses the same budget
- If the provider fails during a correction, the last submission is returned with its open problems as limitations. If the model never replied at all, the run fails instead of returning an empty answer
- Links are made only for `github.com`, `gitlab.com`, and `bitbucket.org`. Other hosts get no `url`

**Tasks**:

- Add optional flow steps to `submit_answer`, which Q8 created with Markdown, confidence, and limitations
- Deterministic checks: every marker exists; cited ranges lie inside evidence; an `answer` has at least one citation; flow steps are ordered and cited
- Build citations on the server from the registry. Add a commit-pinned URL for known hosts such as GitHub
- Review pass for flow, multi-file, and low-confidence answers: a separate model call compares claims with the cited code and returns unsupported claims and gaps. Send those back to the loop once. Skip this pass when review rounds are `0`; deterministic checks always run
- If checks still fail, drop invalid citations, lower confidence, and state the limitation
- `not_found` is accepted only after the agent has tried more than one search approach
- Mark heuristic and inferred links in the prose. Describe behavior as read from source, since nothing is executed
- For two repos, keep findings attributed to each repo. A link between repos, such as a frontend URL matching a backend route, is allowed only as `inferred` with citations on both sides

**Touch points**: `app/engine/agent/answer.py`, `app/engine/agent/review.py`

**Acceptance**: Invented citations are rejected. An unsupported claim triggers one more investigation round. An unanswerable fixture question returns `not_found`.

---

## Ticket Q10 – Planning loop

**Status**: implemented

**Tested**: with scripted replies, and with scripted plans on the three evaluation repos. `gemini-4-hydrogen` wrote a valid plan for the Rails fixture in two requests and 18 seconds, in `plan` mode and without a review

**Still open**: the full live test in `auto` mode has not passed: two requests did not return in time, and the run ended with an unfinished plan. Repeat `pytest -m live_llm tests/live/test_investigation.py`

**Description**: Produce a plan another engineer could implement.

**Layout** in `app/engine/agent/`:

- `plan.py`: the `start_plan` and `submit_plan` tools, the final `Plan`, and its Markdown form
- `plan_checks.py`: checks a plan against the repos, repairs it, and finds the callers it misses
- `review.py`, `prompts.py`, `loop.py`: the plan review, the planning guide, and the modes
- `find_callers` in `app/engine/retrieval/references.py`: what uses a symbol, with confirmed and guessed links apart

**Decisions**:

- In `auto` mode the model calls `start_plan` when the user wants a change. The limits then rise to `PLAN_BUDGET`, counted from the start of the run. Submitting a plan directly does the same. The tool list and system prompt stay fixed, so the planning guide is sent as a note
- Every changed or new file needs suggested code, at most 6,000 characters per file and 24,000 per plan. Code for an existing file is accepted only after the model read that file. The Markdown says that the code has not been run
- A confirmed caller in another file must be in a step or in `impact`, or the plan is sent back. If it is still missing at the end, the server adds it to `impact` as not examined. Guessed callers are added to `risks`
- A function that the suggested code redefines counts as changed, even if the model does not name it
- Files that are recorded but not stored may be changed, with a limitation that their content was not read
- A step may depend only on earlier steps, so cycles are impossible
- A file that does not exist is sent back, and removed if it is not corrected. The plan then has low confidence
- If Neo4j fails during the check, the plan is returned with a limitation that callers were not checked
- Every plan is reviewed if a request for the correction is left. The reviewer also sees the callers and the current code of what changes
- A run that ends without a plan returns its findings as a low-confidence `answer` that says the plan was not finished

**Phases**:

1. **Explore**: find the current implementation, a similar existing feature to copy, and the relevant tests and config.
2. **Clarify**: ask only about choices that change the design and cannot be learned from the code. At most 3 questions, each with options and a recommendation. Lesser unknowns become assumptions.
3. **Assess impact**: walk dependents of each symbol to be changed.
4. **Draft** the structured plan.
5. **Check and revise**: validate, review, and return to exploration for gaps, up to the review limit.

**Plan fields**: `title`, `goal`, `current_behavior` (cited), `approach`, `alternatives` considered, `steps` (order, description, files with action `modify` | `create` | `delete`, symbols, dependencies), `api_and_data_changes`, `impact`, `risks`, `edge_cases`, `tests`, `acceptance_criteria`, `assumptions`, `open_questions`.

**Tasks**:

- Files to modify or delete must exist; files to create must not, and should sit in a sensible directory
- Step dependencies must be acyclic
- The reviewer checks coverage of the request, fit with existing patterns, missed callers, migrations, and testability
- Scale detail to the change; a one-line fix gets a short plan
- Render the plan to Markdown in `answer` as well

**Touch points**: `app/engine/agent/plan.py`, `app/engine/agent/plan_checks.py`, `app/engine/agent/prompts.py`

**Acceptance**: A fixture feature request yields a plan naming the expected files and an affected caller. A plan citing a nonexistent file is sent back. An ambiguous request yields `clarification`, or a plan with assumptions when clarification is off.

---

## Ticket Q11 – Conversations and query API

**Status**: implemented

**Tested**: with scripted replies. The storage is also tested on the real Postgres

**Still open**: a question and a follow-up on a real model, through the running API

**Description**: Expose the system over HTTP and support follow-ups.

**Layout**:

- `app/modules/query/`: the five endpoints
- `app/engine/query.py`: runs queries in the background, saves progress, and stops them
- `app/engine/agent/memory.py`: what a conversation keeps, and what it tells the next run
- `app/engine/store/conversations.py`: the `conversations` and `queries` tables

**Decisions**:

- The memory of a turn is our own text with evidence ids, never provider messages or source lines. It is saved with each completed query. A failed or cancelled query saves none, so the next turn starts from the last completed one
- Limits: 20 turns and 200 evidence places. The last two turns are kept up to 8,000 characters each. Older ones shrink to the question, the first paragraph, and five citations. No model request is spent on this
- An evidence id is never used twice in a conversation. Before, ids were counted by how many existed, so dropping old evidence could have given a kept id to other code
- Dependency files that the repo overview summarizes can be cited, but no longer count as read when a plan changes them
- The next message after a clarification is the reply. It starts a fresh budget with the saved notes, searches, and evidence, and planning goes on if it had started. The agent asks at most twice per request
- A revised plan is complete. `code_from_step` keeps the code of a file without writing it again. New or changed code needs the file shown in the same turn
- After a re-ingest, evidence of that repo is dropped, even for the same commit. The latest plan stays, marked as based on older code
- Every 2 seconds a run saves its steps, and stops if it was cancelled or its repo changed. Postgres decides each change of status, so a cancel and a finish cannot both win
- The conversation is checked before the overall cap. With a cap of 1, the `409` could otherwise never appear
- `GET /conversations/{id}` leaves out the steps of each turn. Cancelling a finished query returns `200` and changes nothing
- One server process per database, as for ingest

**Tasks**:

- `conversations`: id, repo ids, pinned snapshots, timestamps
- `queries`: id, conversation id, request, status, steps, result, evidence, usage, error, timestamps
- Follow-ups receive recent turns, their citations, and the latest plan. Carry earlier evidence forward so it can be cited again. Condense old turns past a limit
- A reply to a clarification continues the same investigation from saved notes and evidence. A plan revision produces a complete new plan
- Store history in a provider-neutral form, so a conversation continues after the provider changes
- If a repo was re-ingested since the last turn, discard carried evidence and say so
- Map `StaleIndex` from `require_current_index` to `409`, asking for re-ingest
- Allow one running query per conversation, enforced in the database
- Cap concurrent queries. On startup, mark leftover `queued` and `running` queries `failed`
- Deleting a repo deletes related conversations; put this in shared engine code
- Log query id, tool names, durations, token usage, and stop reason only
- Add settings for the Q8 budgets, call `open_scope` before a run and `verify_scope` after it

**Touch points**: `app/modules/query/`, `app/api/router.py`, `app/engine/store/`, `app/main.py`

**Acceptance**: API tests cover every status code. A three-turn conversation (question, follow-up, revised plan) works with the fake model.

---

## Ticket Q12 – End-to-end evaluation and tuning

**Status**: code implemented, real evaluation still open

**Tested**: with scripted replies

**Still open**: the sample on a real model, its reviewed grades, the tuning, and the saved report

**Description**: Prove answer quality on real repos and tune against it.

**Layout**:

- `evals/answers.py`: asks the questions in three modes, and saves and resumes a run
- `evals/metrics.py`: the checks in code, and the grades file
- `evals/judge.py`: the LLM judge
- `evals/answer_report.py`: the targets and the report
- `evals/pinned.py`: finds the ingested repo and checks the questions against it

**Decisions**:

- Agreed exception: on the free tier only a small sample is run and graded by hand. The full comparison takes up to about 465 requests, so it waits for a larger quota. Until then the targets are reported as not measured, with the values so far
- A target that allows no failure is missed at the first one. Every other target needs the full set
- One-shot RAG gets the top 10 hits, about 100,000 characters at most, and the same check of citations as the agent. Its search is the one the agent uses, so only the loop differs
- A run belongs to one model, one set of limits, and one version of the prompts and tools. Mixing them is refused
- A provider or quota failure is not a result. It is kept in the trace, and the question is asked again
- A follow-up is asked after its earlier question, with the memory of that turn. Only the follow-up is scored
- If a request stalls midway, the agent still answers from its notes. That counts as a result, because a user would get the same, and the report counts it under "No reply"
- The judge never replaces a grade made by hand. If the answer has changed since, the report shows that grade as outdated
- `--report-only` builds the report from saved results and asks nothing. It also works after prompts, limits, or the model have changed, so the first scores can still be reported after a fix
- Clarifying questions are off, because nobody is there to answer them
- The judge does not see the mode. It must grade every fact exactly once, otherwise the answer stays ungraded. It has only been tested with scripted replies
- A plan says "no callers recorded" when nothing uses the code, because the graph misses dynamic calls

**Tasks**:

- `python -m evals.run --answers` runs the Q5 set and reports fact coverage, citation recall, citation validity, abstention on unanswerable questions, latency, and tokens
- Score with deterministic checks first and an LLM judge with a fixed rubric second. Review a sample by hand
- Compare against one-shot RAG (top hits, single model call) and against the loop without vector search
- Inspect failing traces and fix the largest causes in tools, prompts, or indexing
- Support `--limit` and resuming a stopped run. On the free tier, run a handful of questions and grade them by hand. The full comparison needs several hundred requests, so it requires a paid tier or a model with a larger quota
- Record the provider, model, and budgets in every report
- Document setup and example `curl` calls in `README.md`

**Initial targets** (accepted in Q0):

- 100% of citations resolve to real lines in the pinned commit
- At least 80% of expected facts covered
- At least 80% of expected files cited or named in plans
- All unanswerable questions handled without invented code
- Beats the one-shot baseline on fact coverage

**Acceptance**: The report is saved, targets are met or each miss has an agreed exception, and `pytest` and `ruff check` pass.

---

## Testing approach

- Each ticket ships its own unit tests. Default `pytest` needs no database, network, or LLM.
- `tests/fake_neo4j.py` returns no rows for queries it does not know, so a wrong Cypher query can pass unnoticed. Add opt-in live tests for the Q2 and Q4 queries against a real Neo4j, using throwaway repo ids.
- Add Rails, React, and Angular fixtures under `tests/fixtures/retrieval/`.

## Order

Q0 → Q1 → Q2 → Q3 → Q4 → Q5 → Q6 → Q7 → Q8 → Q9 → Q10 → Q11 → Q12

Q10 was moved before Q11, so the API supports every mode from the start. Q6 can be built any time before Q8.

## Later slices

- UI and token streaming
- Implementing an approved plan, opening a PR, generating QA test cases
- Auth, private repos, per-user access
- Git history and incremental indexing
- Reranker or code-specific embedding model, if Q12 shows retrieval is the bottleneck
