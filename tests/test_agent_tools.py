"""The agent tools on the fakes: what they show, what they cite, and how they fail."""

import asyncio
import logging
import re
from typing import Any

import pytest
from llm_samples import PROVIDERS, FakeNetwork, ProviderSample
from retrieval_world import World, fixture_files

from app.connectors.llm.base import ToolCall, UserMessage
from app.engine.agent import Toolbox, ToolOutcome, prompts, tools
from app.engine.agent.arguments import SCHEMA_KEYWORDS
from app.engine.agent.evidence import EvidenceRegistry
from app.engine.embed.errors import EmbeddingModelError
from app.engine.retrieval.errors import RetrievalTimeout

ROUTES = "config/routes.rb"
JOB = "app/models/job.rb::Job"
JOBS = "app/controllers/jobs_controller.rb::JobsController"
RAILS = {
    **fixture_files("rails_app"),
    "Gemfile": 'source "https://rubygems.org"\ngem "rails", "~> 7.1"\ngem "puma"\n',
    "README.md": "# Board\n\nHow to deploy.\n",
}
REPOS = {
    "rails": RAILS,
    "react": fixture_files("react_app"),
    "angular": fixture_files("angular_app"),
}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
BLOCK = re.compile(r"(E\d+) (?:\[[^\]]+\] )?(\S+?):(\d+)(?:-(\d+))?(?: |$)")
NUMBERED = re.compile(r"\s*(\d+)\| (.*)")
INLINE = re.compile(r"(E\d+) (\d+)\| (.*)")
SHORTENED = "... [line shortened]"


def _toolbox(files: dict[str, str]) -> Toolbox:
    world = World()
    return world.toolbox(asyncio.run(world.add("shop", files)))


def _two_repos(first: str = "api", second: str = "web") -> Toolbox:
    world = World()
    repos = [asyncio.run(world.add(name, RAILS)) for name in (first, second)]
    return world.toolbox(*repos)


def _run(toolbox: Toolbox, tool: str, **arguments: Any) -> ToolOutcome:
    return asyncio.run(toolbox.run(ToolCall("c1", tool, arguments)))


def _text(toolbox: Toolbox, tool: str, **arguments: Any) -> str:
    outcome = _run(toolbox, tool, **arguments)
    assert not outcome.result.is_error, outcome.result.content
    return outcome.result.content


def _error(toolbox: Toolbox, tool: str, **arguments: Any) -> str:
    outcome = _run(toolbox, tool, **arguments)
    assert outcome.result.is_error, outcome.result.content
    assert outcome.new_evidence == 0
    return outcome.result.content


def _check_evidence(toolbox: Toolbox, text: str, files: dict[str, str]) -> set[str]:
    """Every cited line must be the stored line. Return the ids found in the text."""
    seen: set[str] = set()
    rows = text.split("\n")
    for position, row in enumerate(rows):
        block = BLOCK.match(row)
        if block:
            found = toolbox.evidence.get(block[1])
            assert found is not None
            end = int(block[4] or block[3])
            assert (found.path, found.start_line, found.end_line) == (block[2], int(block[3]), end)
            stored = files[found.path].splitlines()
            for offset, number in enumerate(range(found.start_line, end + 1), start=1):
                shown = NUMBERED.fullmatch(rows[position + offset])
                assert shown is not None and int(shown[1]) == number
                _same_line(shown[2], stored[number - 1])
            seen.add(block[1])
        elif inline := INLINE.search(row):
            found = toolbox.evidence.get(inline[1])
            assert found is not None
            assert found.start_line == found.end_line == int(inline[2])
            _same_line(inline[3].strip(), files[found.path].splitlines()[found.start_line - 1])
            seen.add(inline[1])
        elif " Dependencies in " in row:
            seen.add(row.split()[0])
    return seen


def _same_line(shown: str, stored: str) -> None:
    if shown.endswith(SHORTENED) or shown.endswith("..."):
        assert shown.removesuffix(SHORTENED).removesuffix("...") in stored
    else:
        assert shown.strip() == stored.strip()


CALLS = [
    ("rails", "repo_overview", {}, "Dependencies in Gemfile: rails ~> 7.1, puma"),
    ("rails", "list_files", {"pattern": "app/views"}, "- app/views/jobs/_form.html.erb (ruby"),
    ("rails", "search_code", {"query": "publish job"}, "def publish!"),
    ("rails", "grep_code", {"pattern": "job_params"}, "in JobsController.create"),
    ("rails", "find_symbol", {"name": "Job.publish!"}, f"- {JOB}.publish! (Method, lines 8-10)"),
    ("rails", "read_code", {"symbols": ["Job.publish!"]}, "\n 8|   def publish!\n 9|     track\n"),
    ("rails", "read_code", {"path": ROUTES, "start_line": 10}, "(file has 12 lines)\n10|"),
    ("rails", "explore_graph", {"symbols": [ROUTES]}, f"REFERENCES (route) exact {JOBS}.publish"),
    ("rails", "explore_graph", {"symbols": [ROUTES], "target": "Job"}, f"exact {JOB}  E"),
    ("rails", "find_references", {"symbol": "Job"}, f"from {JOBS}.set_job  E"),
    ("react", "repo_overview", {}, "src/pages/Page.tsx::Page"),
    ("react", "search_code", {"query": "save card"}, "Card.tsx"),
    ("react", "explore_graph", {"symbols": ["Page"]}, "src/components/Card.tsx::Card"),
    ("react", "find_references", {"symbol": "track"}, "src/pages/Page.tsx::Page"),
    ("angular", "repo_overview", {}, "EditorComponent"),
    ("angular", "grep_code", {"pattern": "app-tag"}, "src/app/editor.component.html"),
    ("angular", "explore_graph", {"symbols": ["EditorComponent"]}, "ArticleService"),
    (
        "angular",
        "find_references",
        {"symbol": "ArticleService.save"},
        "src/app/editor.component.html",
    ),
]


@pytest.mark.parametrize(("repo", "tool", "arguments", "expected"), CALLS)
def test_tool_output_and_its_evidence(
    repo: str, tool: str, arguments: dict[str, Any], expected: str
) -> None:
    toolbox = _toolbox(REPOS[repo])
    outcome = _run(toolbox, tool, **arguments)

    text = outcome.result.content
    assert not outcome.result.is_error, text
    assert expected in text
    assert UUID.search(text) is None
    cited = _check_evidence(toolbox, text, REPOS[repo])
    assert cited == {item.id for item in toolbox.evidence.all()}
    assert outcome.new_evidence == len(cited)
    assert outcome.summary and "\n" not in outcome.summary


def test_the_same_lines_keep_their_id() -> None:
    toolbox = _toolbox(RAILS)
    first = _text(toolbox, "read_code", symbols=["Job.publish!"])
    again = _run(toolbox, "read_code", path="app/models/job.rb", start_line=8, end_line=10)

    assert first.startswith("E1 ") and again.result.content.startswith("E1 ")
    assert again.new_evidence == 0 and not again.repeated
    assert len(toolbox.evidence) == 1
    assert toolbox.evidence.get("E2") is None


def test_evidence_keeps_the_repo_and_commit() -> None:
    toolbox = _toolbox(RAILS)
    _text(toolbox, "read_code", symbols=["Job.publish!"])
    (found,) = toolbox.evidence.all()
    assert (found.repo.name, found.repo.commit_sha, found.symbol) == (
        "shop",
        "abc123",
        f"{JOB}.publish!",
    )


def test_read_code_keeps_the_order_and_reads_files() -> None:
    text = _text(_toolbox(RAILS), "read_code", symbols=["Job.publish!", "README.md"])
    assert text.index("app/models/job.rb:8-10") < text.index("README.md:1-3")


def test_a_path_can_run_backward() -> None:
    text = _text(_toolbox(RAILS), "explore_graph", symbols=["Job"], target=ROUTES)
    assert "but there is one the other way" in text


def test_missing_path_says_links_may_be_missing() -> None:
    files = {"a.py": "def one(): pass\n", "b.py": "def two(): pass\n"}
    text = _text(_toolbox(files), "explore_graph", symbols=["one"], target="two")
    assert text.startswith("No path of up to 6 links") and "Dynamic calls" in text


# --- Two repos ---


def test_two_repos_never_mix() -> None:
    toolbox = _two_repos()
    for alias in ("api", "web"):
        for tool, arguments in [
            ("repo_overview", {}),
            ("grep_code", {"pattern": "Job"}),
            ("find_symbol", {"name": "Job"}),
            ("read_code", {"symbols": ["Job"]}),
            ("explore_graph", {"symbols": ["Job"], "direction": "both"}),
            ("find_references", {"symbol": "Job"}),
            ("search_code", {"query": "publish job"}),
        ]:
            known = {item.id for item in toolbox.evidence.all()}
            text = _text(toolbox, tool, repo=alias, **arguments)
            assert text.startswith(f"Repo: {alias}\n")
            assert UUID.search(text) is None
            added = [item for item in toolbox.evidence.all() if item.id not in known]
            assert {item.repo.name for item in added} <= {alias}


def test_search_covers_both_repos_unless_one_is_named() -> None:
    text = _text(_two_repos(), "search_code", query="publish job")
    assert "[api] app/models/job.rb" in text and "[web] app/models/job.rb" in text


def test_repo_argument_exists_only_for_two_repos() -> None:
    one = {tool.name: tool.parameters for tool in _toolbox(RAILS).definitions}
    two = {tool.name: tool.parameters for tool in _two_repos().definitions}

    assert all("repo" not in schema["properties"] for schema in one.values())
    assert two["grep_code"]["properties"]["repo"]["enum"] == ["api", "web"]
    assert "repo" in two["grep_code"]["required"]
    assert "repo" not in two["search_code"]["required"]
    assert "repo" not in two["update_notes"]["properties"]


def test_repo_aliases_are_safe_and_distinct() -> None:
    def aliases(first: str, second: str) -> list[str]:
        definitions = {tool.name: tool for tool in _two_repos(first, second).definitions}
        return definitions["grep_code"].parameters["properties"]["repo"]["enum"]

    assert aliases("my app\n", "wéb") == ["my-app", "w-b"]
    assert aliases("shop", "Shop") == ["shop-1", "Shop-2"]


def test_a_repo_outside_the_query_is_refused() -> None:
    toolbox = _two_repos()
    assert "'api' or 'web'" in _error(toolbox, "read_code", repo="other", path="README.md")
    assert "repo: Field required" in _error(toolbox, "read_code", path="README.md")
    assert "repo is not an argument" in _error(
        _toolbox(RAILS), "read_code", repo="other", path="README.md"
    )


# --- Bad input ---


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("run_shell", {}, "There is no such tool. Use one of: repo_overview"),
        ("read_code", {}, "Pass either symbols or path"),
        ("read_code", {"symbols": ["Job"], "path": "a.rb"}, "Pass either symbols or path"),
        ("read_code", {"symbols": ["Job"], "end_line": 3}, "only work with path"),
        ("read_code", {"symbols": ["Job"] * 11}, "at most 10 items"),
        ("read_code", {"path": "../../.env"}, "No stored file at"),
        ("read_code", {"path": "app/job.rb"}, "Similar paths: app/models/job.rb"),
        ("read_code", {"path": ROUTES, "start_line": 0}, "start_line: "),
        ("read_code", {"path": ROUTES, "start_line": 99}, "has only 12 lines"),
        ("read_code", {"path": ROUTES, "start_line": 5, "end_line": 2}, "end cannot come before"),
        ("grep_code", {"pattern": "(", "is_regex": True}, "Invalid regex"),
        ("grep_code", {"pattern": "x" * 5_000}, "pattern: "),
        ("grep_code", {"pattern": "x", "path": "nowhere"}, "No stored file matches nowhere"),
        ("list_files", {"pattern": "nowhere"}, "No stored file matches nowhere"),
        ("list_files", {"offset": 500}, "offset: only"),
        ("search_code", {"query": "???"}, "no searchable word"),
        ("search_code", {"query": "job", "kinds": ["Table"]}, "kinds.0: "),
        ("find_symbol", {"name": "  "}, "name: "),
        ("find_references", {"symbol": "Jbo"}, "No symbol is named Jbo"),
        ("find_references", {"symbol": "show"}, f"{JOBS}.show"),
        ("explore_graph", {"symbols": []}, "symbols: "),
        ("explore_graph", {"symbols": ["Job"], "hops": 9}, "hops: "),
        ("explore_graph", {"symbols": ["Job"], "speed": 1}, "speed is not an argument here"),
        ("explore_graph", {"symbols": ["Job", "User"], "target": ROUTES}, "exactly one start"),
        ("explore_graph", {"symbols": ["Job"], "target": "Job"}, "this is the start symbol"),
        ("explore_graph", {"symbols": ["README.md"]}, "no links in the graph"),
        ("repo_overview", {"directory": "nowhere"}, "No stored file matches nowhere"),
        ("update_notes", {"todo": []}, "findings: Field required"),
        ("update_notes", {"todo": ["x"] * 21, "findings": []}, "at most 20 items"),
    ],
)
def test_bad_calls_return_an_error_the_model_can_act_on(
    tool: str, arguments: dict[str, Any], expected: str
) -> None:
    toolbox = _toolbox(RAILS)
    assert expected in _error(toolbox, tool, **arguments)
    assert len(toolbox.evidence) == 0


def test_unreadable_arguments_are_reported() -> None:
    call = ToolCall("c9", "grep_code", {}, error="The arguments were not a JSON object")
    outcome = asyncio.run(_toolbox(RAILS).run(call))
    assert outcome.result.is_error and outcome.result.call_id == "c9"
    assert outcome.result.content == "The arguments were not a JSON object"


def test_common_model_mistakes_are_accepted() -> None:
    text = _text(_toolbox(RAILS), "read_code", symbols="Job.publish!", path=None, start_line=None)
    assert "def publish!" in text


def test_no_match_says_how_it_searched() -> None:
    text = _text(_toolbox(RAILS), "grep_code", pattern="zzz", path="app/models")
    assert text.startswith("0 matching lines in 4 files searched")
    assert "literal text, with case respected" in text


# --- Limits ---


def test_long_read_says_how_to_continue() -> None:
    files = {"big.py": "".join(f"value_{n} = {n}\n" for n in range(1, 1001))}
    toolbox = _toolbox(files)
    text = _text(toolbox, "read_code", path="big.py")

    assert "big.py:1-400 " in text
    assert "start_line=401, end_line=1000" in text
    _check_evidence(toolbox, text, files)


def test_wide_lines_stop_the_read_at_the_character_limit() -> None:
    files = {"wide.py": "".join(f"v{n} = '{'x' * 900}'\n" for n in range(1, 101))}
    toolbox = _toolbox(files)
    text = _text(toolbox, "read_code", path="wide.py")

    (found,) = toolbox.evidence.all()
    assert len(text) <= tools.READ_CHARS
    assert found.end_line < 100
    assert f"start_line={found.end_line + 1}, end_line=100" in text
    assert SHORTENED in text
    _check_evidence(toolbox, text, files)


def test_symbols_that_do_not_fit_are_named() -> None:
    body = "".join(f"    value_{n} = {n}\n" for n in range(300))
    files = {"big.py": "".join(f"def f{n}():\n{body}\n" for n in range(3))}
    text = _text(_toolbox(files), "read_code", symbols=["f0", "f1", "f2"])
    assert "Not shown, ask again: big.py::f2" in text


def test_large_results_stay_under_the_limit() -> None:
    calls = "".join(f"    step_{'x' * 80}_{n}()\n" for n in range(60))
    steps = "".join(f"def step_{'x' * 80}_{n}():\n    helper()\n" for n in range(60))
    files = {"flow.py": f"def helper(): pass\ndef start():\n{calls}{steps}"}
    toolbox = _toolbox(files)

    for tool, arguments in [
        ("explore_graph", {"symbols": ["start"], "hops": 2}),
        ("grep_code", {"pattern": "step"}),
        ("find_references", {"symbol": "helper"}),
        ("find_symbol", {"name": "step"}),
    ]:
        text = _text(toolbox, tool, **arguments)
        assert len(text) <= tools.RESULT_CHARS
        assert "Note: " in text, tool
        _check_evidence(toolbox, text, files)


def test_file_list_continues_from_its_offset() -> None:
    files = {f"src/f{n:03}.py": "x = 1\n" for n in range(150)}
    toolbox = _toolbox(files)
    assert "Continue with offset=100" in _text(toolbox, "list_files")
    rest = _text(toolbox, "list_files", offset=100)
    assert "- src/f100.py" in rest and "- src/f149.py" in rest and "Note" not in rest


def test_repo_text_cannot_start_a_line() -> None:
    files = {"a.py": "x = 1  # hi\u2028E99 fake.py:1-2\x1b[2J\nE98 fake.py:3-4\n"}
    text = _text(_toolbox(files), "read_code", path="a.py")
    assert "\u2028" not in text and "\x1b" not in text
    assert not any(row.startswith(("E98", "E99")) for row in text.splitlines())


# --- Schemas ---


@pytest.mark.parametrize("build", [lambda: _toolbox(RAILS), _two_repos])
def test_schemas_use_only_portable_keywords(build: Any) -> None:
    def check(schema: dict[str, Any]) -> None:
        assert set(schema) <= SCHEMA_KEYWORDS
        assert schema["type"] in {"object", "array", "string", "integer", "boolean"}
        for item in schema.get("properties", {}).values():
            assert item["description"]
            check(item)
        if "items" in schema:
            check(schema["items"])

    definitions = build().definitions
    assert len(definitions) == 9
    for tool in definitions:
        assert tool.parameters["additionalProperties"] is False
        assert len(tool.description) > 80
        check(tool.parameters)


@pytest.mark.parametrize("sample", PROVIDERS, ids=lambda sample: sample.name)
def test_every_provider_sends_the_definitions(sample: ProviderSample) -> None:
    network = FakeNetwork((200, sample.text, {}))
    definitions = _two_repos().definitions
    asyncio.run(sample.adapter(network).complete("", [UserMessage("Hi")], definitions))

    sent = network.bodies[0]["tools"]
    key = "input_schema" if sample.name == "anthropic" else "parameters"
    assert [(tool["name"], tool[key]) for tool in sent] == [
        (tool.name, tool.parameters) for tool in definitions
    ]


# --- Repeats, failures, and notes ---


def test_a_repeated_call_uses_the_saved_result(monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = _toolbox(RAILS)
    first = _run(toolbox, "grep_code", pattern="Job")
    monkeypatch.setattr(tools, "grep", None)  # A second search would now fail.
    call = ToolCall("c2", "grep_code", {"ignore_case": False, "pattern": "Job", "path": None})
    again = asyncio.run(toolbox.run(call))

    assert not first.repeated and again.repeated
    assert again.result.call_id == "c2"
    assert again.result.content.startswith("Note: you already made this exact call")
    assert again.result.content.endswith(first.result.content)
    assert first.new_evidence > 0 and again.new_evidence == 0


def test_identical_calls_in_one_turn_run_once(monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox, runs, real = _toolbox(RAILS), [], tools.grep

    async def counted(*args: Any, **options: Any) -> Any:
        runs.append(1)
        await asyncio.sleep(0)
        return await real(*args, **options)

    monkeypatch.setattr(tools, "grep", counted)

    async def both() -> list[ToolOutcome]:
        calls = [ToolCall(f"c{n}", "grep_code", {"pattern": "Job"}) for n in range(2)]
        return await asyncio.gather(*(toolbox.run(call) for call in calls))

    outcomes = asyncio.run(both())
    assert len(runs) == 1
    assert [outcome.repeated for outcome in outcomes] == [False, True]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RetrievalTimeout("The search took too long"), "The search took too long"),
        (TimeoutError(), "took too long"),
        (RuntimeError("password=hunter2 def secret_source"), "temporarily unavailable"),
    ],
)
def test_failures_are_hidden_and_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    expected: str,
) -> None:
    toolbox, real = _toolbox(RAILS), tools.grep

    async def broken(*_args: Any, **_options: Any) -> None:
        raise error

    with monkeypatch.context() as patch, caplog.at_level(logging.DEBUG):
        patch.setattr(tools, "grep", broken)
        message = _error(toolbox, "grep_code", pattern="Job")
    assert expected in message
    assert "hunter2" not in message + caplog.text
    assert "secret_source" not in message + caplog.text

    assert tools.grep is real
    assert not _run(toolbox, "grep_code", pattern="Job").repeated


def test_slow_calls_are_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(*_args: Any, **_options: Any) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(tools, "grep", slow)
    monkeypatch.setattr(tools, "CALL_TIMEOUT_SECONDS", 0.05)
    assert "took too long" in _error(_toolbox(RAILS), "grep_code", pattern="Job")


def test_cancelling_a_call_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(*_args: Any, **_options: Any) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(tools, "grep", slow)
    toolbox = _toolbox(RAILS)

    async def cancel() -> None:
        task = asyncio.create_task(toolbox.run(ToolCall("c1", "grep_code", {"pattern": "Job"})))
        await asyncio.sleep(0.01)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancel())


def test_a_call_that_fails_midway_leaves_no_evidence() -> None:
    toolbox = _toolbox(RAILS)
    _error(toolbox, "read_code", symbols=["Job", "Missing"])
    assert len(toolbox.evidence) == 0


def test_tools_do_not_log_source_or_questions(caplog: pytest.LogCaptureFixture) -> None:
    toolbox = _toolbox(RAILS)
    with caplog.at_level(logging.DEBUG, logger="app"):
        _text(toolbox, "search_code", query="publish job")
        _text(toolbox, "read_code", symbols=["Job"])
    assert "publish" not in caplog.text and "belongs_to" not in caplog.text


def test_the_guide_does_not_claim_there_are_no_callers() -> None:
    assert "no callers recorded" in " ".join(prompts.PLANNING_GUIDE.split())


def test_search_says_when_meaning_was_not_used() -> None:
    class _Broken:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingModelError("Embedding model failed")

    world = World()
    repo = asyncio.run(world.add("shop", RAILS))
    world.embedder = _Broken()  # type: ignore[assignment]
    assert "only words were matched" in _text(world.toolbox(repo), "search_code", query="job")


def test_notes_are_replaced_and_a_repeat_is_noticed() -> None:
    toolbox = _toolbox(RAILS)
    first = _run(toolbox, "update_notes", todo=["read Job"], findings=[])
    same = _run(toolbox, "update_notes", todo=["read Job"], findings=[])
    changed = _run(toolbox, "update_notes", todo=[], findings=["Job publishes (E1)"])

    assert [item.repeated for item in (first, same, changed)] == [False, True, False]
    assert (toolbox.notes.todo, toolbox.notes.findings) == ((), ("Job publishes (E1)",))


def test_registry_numbers_ranges_in_order() -> None:
    world = World()
    repo = asyncio.run(world.add("shop", {"a.py": "x = 1\ny = 2\n"}))
    registry = EvidenceRegistry()
    ids = [registry.add(repo, "a.py", *lines).id for lines in ((1, 1), (1, 2), (1, 1))]
    assert ids == ["E1", "E2", "E1"]
