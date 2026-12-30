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

## Query contract (freeze in Q0)

### Limits

- Read-only. The agent never edits code, runs repo code, opens a shell, or browses the web.
- 1–2 repos per query, each `ready`.
- No auth in this slice. Keep the service on a trusted network, because every query spends LLM credit.
- Retrieved code is sent to the configured LLM provider.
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
  }
}
```

- `status`: `queued` → `running` → `completed` | `failed` | `cancelled`.
- `kind`: `answer` | `plan` | `clarification` | `not_found`.
- `flow`: filled for flow questions. `basis` is `code` | `graph_exact` | `graph_heuristic` | `inferred`.
- `confidence`: `high` | `medium` | `low`.
- `stop_reason`: `answered` | `needs_input` | `budget_exhausted`.

### Errors

Existing shape `{"error": {"code", "message", "request_id"}}`.

- `404` unknown repo, query, or conversation
- `409` repo not `ready`, repo needs re-ingest, or another query is running in the same conversation
- `422` invalid body
- `429` too many running queries
- `503` Postgres, Neo4j, or LLM not configured

### Storage additions

- **Postgres**: `repo_sources` (full text per file and commit), `conversations`, `queries`. Full text sits in Postgres so Aura's storage stays available for the graph and vectors.
- **Neo4j**: new properties, a `REFERENCES` edge, and search indexes. No cross-repo edges.
- Deleting a repo also deletes its sources and every conversation that used it.

### Architecture

- HTTP in `app/modules/query/`. It does not import `app/modules/ingest/`.
- Retrieval in `app/engine/retrieval/`, the loop and prompts in `app/engine/agent/`.
- LLM client in `app/connectors/llm.py`, passed into the engine as an argument.
- The agent calls fixed, parameterized tools. It never writes Cypher or SQL.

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
  → review (plans always; answers when complex)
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

These are settings. Tune them with Q12.

| Budget | Answer | Plan |
| --- | --- | --- |
| Model turns | 12 | 20 |
| Tool calls | 30 | 50 |
| Wall time | 120 s | 240 s |
| Review rounds | 1 | 2 |

---

## Ticket Q0 – Query contract

**Status**: draft

**Description**: Freeze the contract above and open the new slice.

**Decisions to confirm**:

- LLM provider and model. The model must support reliable tool calling. Default proposal: one connector for an OpenAI-compatible Chat Completions API, set by `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL`. If the chosen provider limits tool calling or reasoning on that API, implement its native API behind the same interface.
- Additive ingest changes in Q1–Q3, including the supplementary file list.
- Async API, budgets, and the Q12 acceptance targets.

**Tasks**:

- Record the decisions here and mark Q0 frozen
- Update `.cursor/rules/project.mdc` for the new slice and add `.cursor/rules/retrieval.mdc`
- Point the "Later slices" section of `ticket_file.md` to this file

**Acceptance**: Contract, provider, and targets are written down and the project rules allow this work.

---

## Ticket Q1 – Source snapshot for retrieval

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

**Description**: Add repo-scoped vector, keyword, and symbol lookup.

**Tasks**:

- Recreate `code_chunk_embedding` with `repo_id` as a filter property (`WITH [c.repo_id]`) and query it with the Cypher 25 `SEARCH` clause. Prefix these statements with `CYPHER 25`. Confirm support on the target Aura instance first; if it is missing, use exact `vector.similarity.cosine` over that repo's chunks
- Store `search_text` on `CodeChunk`: path words, owner name, and body, with `camelCase` and `snake_case` split into words and the original identifiers kept
- Add a full-text index on `CodeChunk.search_text` and another on symbol names
- Add range indexes for exact symbol name lookup
- Build Lucene queries from extracted terms only, so user text cannot inject query syntax
- Full-text indexes cannot filter in-index. Over-fetch, then fall back to a repo-scoped scan when too few hits remain
- Move vector search into `app/engine/retrieval/` and keep the I11 check working

**Touch points**: `app/engine/graph/schema.py`, `app/engine/graph/writer.py`, `app/engine/embed/query.py`, `app/engine/retrieval/`

**Acceptance**: With one large and one small repo indexed, a search in the small repo returns the requested number of hits, all from that repo. `user profile` finds `loadUserProfile`.

---

## Ticket Q3 – Framework-aware relationships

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

**Touch points**: `app/engine/parse/`, `app/engine/resolve/`, `app/engine/graph/writer.py`, `tests/fixtures/`

**Acceptance**: On fixtures, a path exists from a Rails route through controller, callback, model, and view; from a React parent to its child component; and from an Angular template event to an injected service method. Existing I7 tests still pass.

---

## Ticket Q4 – Retrieval engine

**Description**: Plain engine functions behind every tool. No LLM in this ticket.

**Tasks**:

- `scope.py`: check repos are `ready` and pin `(repo_id, commit_sha, last_ingested_at)`. Re-check before returning a result, because re-ingest deletes the graph in place
- `source.py`: read line ranges and grep. Use a regex engine with a timeout, cap matches, and load source through a bounded cache keyed by the pinned snapshot
- `search.py`: run symbol, path, keyword, and vector search concurrently. Group chunk hits by owner, fuse with reciprocal rank fusion, and put exact identifier matches first. Down-rank test files unless the query mentions tests. With two repos, search each and merge
- `graph.py`: breadth-first traversal one level per query, with a visited set, per-node fan-out cap, total node cap, and `exact` edges first. Support a shortest path between two symbols. Never expand through `Repo` or `ExternalModule`
- `references.py`: merge incoming graph edges with whole-word text matches
- `overview.py`: deterministic repo summary built from stored data
- Every Cypher query names its labels so indexes apply, filters by `repo_id`, and has a timeout
- Embed queries off the event loop

**Touch points**: `app/engine/retrieval/`

**Acceptance**: Each function returns the expected fixture results and nothing from another repo. A call cycle terminates. A pathological regex times out cleanly.

---

## Ticket Q5 – Evaluation set and retrieval baseline

**Description**: Measure retrieval before adding an LLM.

**Tasks**:

- Write about 30 questions over pinned public repos: one Rails, one React or Angular, one Python. Include every kind in the goal table, at least 3 unanswerable and 4 planning requests
- For each: expected files or symbols and the facts a correct answer must contain
- Add an opt-in runner, `python -m evals.run --retrieval`, reporting recall@10 and MRR for vector-only, keyword-only, and hybrid
- Keep the runner outside default `pytest`

**Touch points**: `evals/`

**Acceptance**: A baseline report exists and hybrid recall@10 is at least as good as either single method.

---

## Ticket Q6 – LLM connector

**Description**: One async client for chat with tools.

**Tasks**:

- `app/connectors/llm.py` implementing `Connector`, registered in `build_registry()`, exposed through `app/api/deps.py`
- `LLM_API_KEY` as `SecretStr`. Unset settings mean `not_configured` and the app still starts
- `ping()` uses a cheap, cached check that spends no tokens
- A small `ChatModel` protocol in the engine: messages and tools in; text, tool calls, and usage out
- Preserve provider fields on assistant messages that must be sent back on the next turn
- Timeouts and bounded retries with backoff for `429` and `5xx`
- Do not depend on forced tool choice or strict schemas; validate in Python
- Never log prompts, completions, or keys
- `tests/fake_llm.py` with scripted replies

**Acceptance**: A scripted tool round trip works. Missing config leaves readiness healthy. A live smoke call completes one tool round trip with the chosen model.

---

## Ticket Q7 – Agent tools and evidence

**Description**: Expose Q4 to the model.

**Tasks**:

- Tool schemas and descriptions that say when to use each tool
- Validate arguments and apply the tool rules above
- Evidence registry: each returned location gets an id such as `E7` mapped to repo, commit, path, and lines
- Format code with line numbers and graphs as indented trees
- Return the cached result, with a note, when an identical call repeats

**Touch points**: `app/engine/agent/tools.py`, `app/engine/agent/evidence.py`

**Acceptance**: Every tool works on fixtures. Out-of-scope repos, unknown paths, and oversized requests are handled without raising into the loop.

---

## Ticket Q8 – Investigation loop

**Description**: The loop that turns a question into researched evidence.

**Tasks**:

- Seed context with the overview and the top hits plus a compact one-hop neighborhood
- System prompt with a short playbook per question kind. For flows: find the entry point, follow it forward, read each hop, and check callbacks, hooks, jobs, and templates
- Run independent tool calls from one turn concurrently and return results in call order
- Enforce turn, tool, token, and time budgets. Reserve enough for a final answer
- Near the context limit, replace the oldest tool output with its evidence ids and a one-line summary. Keep notes
- Detect repeated calls with no new evidence and tell the model to change approach or finish
- Support cancellation between steps and report each step
- On budget exhaustion, answer from the evidence gathered and list what is missing

**Touch points**: `app/engine/agent/loop.py`, `app/engine/agent/prompts.py`, `app/engine/agent/context.py`

**Acceptance**: Scripted runs cover a normal finish, parallel calls, tool errors, each budget limit, context trimming, and cancellation.

---

## Ticket Q9 – Grounded answers and citations

**Description**: Make sure what the answer claims is backed by code the agent saw.

**Tasks**:

- `submit_answer` takes Markdown with evidence markers, optional flow steps, confidence, and limitations
- Deterministic checks: every marker exists; cited ranges lie inside evidence; an `answer` has at least one citation; flow steps are ordered and cited
- Build citations on the server from the registry. Add a commit-pinned URL for known hosts such as GitHub
- Review pass for flow, multi-file, and low-confidence answers: a separate model call compares claims with the cited code and returns unsupported claims and gaps. Send those back to the loop once
- If checks still fail, drop invalid citations, lower confidence, and state the limitation
- `not_found` is accepted only after the agent has tried more than one search approach
- Mark heuristic and inferred links in the prose. Describe behavior as read from source, since nothing is executed
- For two repos, keep findings attributed to each repo. A link between repos, such as a frontend URL matching a backend route, is allowed only as `inferred` with citations on both sides

**Touch points**: `app/engine/agent/answer.py`, `app/engine/agent/review.py`

**Acceptance**: Invented citations are rejected. An unsupported claim triggers one more investigation round. An unanswerable fixture question returns `not_found`.

---

## Ticket Q10 – Planning loop

**Description**: Produce a plan another engineer could implement.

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

**Touch points**: `app/engine/agent/plan.py`, `app/engine/agent/prompts.py`

**Acceptance**: A fixture feature request yields a plan naming the expected files and an affected caller. A plan citing a nonexistent file is sent back. An ambiguous request yields `clarification`, or a plan with assumptions when clarification is off.

---

## Ticket Q11 – Conversations and query API

**Description**: Expose the system over HTTP and support follow-ups.

**Tasks**:

- `conversations`: id, repo ids, pinned snapshots, timestamps
- `queries`: id, conversation id, request, status, steps, result, evidence, usage, error, timestamps
- Follow-ups receive recent turns, their citations, and the latest plan. Carry earlier evidence forward so it can be cited again. Condense old turns past a limit
- A reply to a clarification resumes the same investigation. A plan revision produces a complete new plan
- If a repo was re-ingested since the last turn, discard carried evidence and say so
- Allow one running query per conversation, enforced in the database
- Cap concurrent queries. On startup, mark leftover `queued` and `running` queries `failed`
- Deleting a repo deletes related conversations; put this in shared engine code
- Log query id, tool names, durations, token usage, and stop reason only

**Touch points**: `app/modules/query/`, `app/api/router.py`, `app/engine/store/`, `app/main.py`

**Acceptance**: API tests cover every status code. A three-turn conversation (question, follow-up, revised plan) works with the fake model.

---

## Ticket Q12 – End-to-end evaluation and tuning

**Description**: Prove answer quality on real repos and tune against it.

**Tasks**:

- `python -m evals.run --answers` runs the Q5 set and reports fact coverage, citation recall, citation validity, abstention on unanswerable questions, latency, and tokens
- Score with deterministic checks first and an LLM judge with a fixed rubric second. Review a sample by hand
- Compare against one-shot RAG (top hits, single model call) and against the loop without vector search
- Inspect failing traces and fix the largest causes in tools, prompts, or indexing
- Document setup and example `curl` calls in `README.md`

**Initial targets** (confirm in Q0):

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

Q0 → Q1 → Q2 → Q3 → Q4 → Q5 → Q6 → Q7 → Q8 → Q9 → Q11 → Q10 → Q12

Q11 lands before Q10 so questions can be asked through the API early. Until Q10 is in, `plan` mode is rejected and `auto` behaves as `answer`. The revised-plan part of Q11's acceptance is checked in Q10. Q6 can be built any time before Q8.

## Later slices

- UI and token streaming
- Implementing an approved plan, opening a PR, generating QA test cases
- Auth, private repos, per-user access
- Git history and incremental indexing
- Reranker or code-specific embedding model, if Q12 shows retrieval is the bottleneck
