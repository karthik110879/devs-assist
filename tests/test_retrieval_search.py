import asyncio

import pytest
from retrieval_world import World, fixture_files

from app.engine.embed.errors import EmbeddingModelError
from app.engine.retrieval.errors import RetrievalTimeout
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.search import (
    SIGNALS,
    SearchResult,
    find_symbol,
    hybrid_search,
    is_test_path,
)

JOBS = "app/controllers/jobs_controller.rb::JobsController"


@pytest.fixture
def world() -> World:
    return World()


def _search(world: World, repos: list[PinnedRepo], query: str, **options) -> SearchResult:
    return asyncio.run(
        hybrid_search(
            world.reader,
            world.driver,
            "neo4j",
            repos,
            query,
            **{**world.search_options, **options},
        )
    )


def _names(result: SearchResult) -> list[str]:
    return [hit.name for hit in result.hits]


def _rails(world: World, extra: dict[str, str] | None = None) -> PinnedRepo:
    return asyncio.run(world.add("rails", {**fixture_files("rails_app"), **(extra or {})}))


def test_exact_identifiers_come_first(world: World) -> None:
    repo = _rails(world)

    for query, expected in (
        ("JobsController.create", f"{JOBS}.create"),
        ("what does set_job do?", f"{JOBS}.set_job"),
        ("Where is Admin::ProfilesController#show routed?",
         "app/controllers/admin/profiles_controller.rb::Admin::ProfilesController.show"),
        ("Notifier", "app/services/notifier.rb::Notifier"),
        ("explain config/routes.rb", "config/routes.rb"),
    ):
        hit = _search(world, [repo], query).hits[0]
        assert (hit.name, hit.exact) == (expected, True), query


def test_hit_carries_lines_preview_and_signals(world: World) -> None:
    repo = _rails(world)

    hit = _search(world, [repo], "publish the job").hits[0]
    assert hit.name in {f"{JOBS}.publish", "app/models/job.rb::Job.publish!"}
    assert hit.start_line <= hit.preview_line <= hit.end_line
    assert "publish" in hit.preview[0]
    assert {"vector", "keyword", "symbol"} <= set(hit.signals)


def test_files_without_a_graph_node_are_found(world: World) -> None:
    repo = _rails(
        world,
        {
            "README.md": "# Board\n\nIntro.\n\nRun the seeds before the first deployment.\n",
            "config/database.yml": "default:\n  adapter: sqlite3\n",
            "app/views/jobs/index.json.jbuilder": "json.array! @jobs\n",
        },
    )

    readme = _search(world, [repo], "how do I run the first deployment").hits[0]
    assert (readme.name, readme.preview_line) == ("README.md", 5)
    assert _names(_search(world, [repo], "database adapter"))[0] == "config/database.yml"
    assert "app/views/jobs/index.json.jbuilder" in _names(_search(world, [repo], "jobs json"))


def test_test_files_rank_lower_unless_asked_for(world: World) -> None:
    body = "def invoice_total(rows):\n    return sum(rows)\n"
    repo = asyncio.run(world.add("py", {"tests/billing.py": body, "zz/billing.py": body}))

    plain = _names(_search(world, [repo], "invoice sum rows"))
    assert plain.index("zz/billing.py::invoice_total") < plain.index(
        "tests/billing.py::invoice_total"
    )
    scores = {
        hit.name: hit.score for hit in _search(world, [repo], "tests for invoice sum rows").hits
    }
    assert scores["tests/billing.py::invoice_total"] >= scores["zz/billing.py::invoice_total"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("spec/models/job_spec.rb", True),
        ("app/test_views.py", True),
        ("src/Card.test.tsx", True),
        ("src/__tests__/card.tsx", True),
        ("app/models/contest.rb", False),
        ("app/latest/page.tsx", False),
        ("app/inspector.rb", False),
    ],
)
def test_test_path_detection(path: str, expected: bool) -> None:
    assert is_test_path(path) is expected


def test_filters_apply_before_the_limit(world: World) -> None:
    files = {f"noise/n{number}.py": "def load_user(): pass\n" for number in range(80)}
    repo = asyncio.run(world.add("py", {**files, "core/user.py": "def fetch(): return user\n"}))

    in_core = _search(world, [repo], "load user", path="core", limit=5)
    assert {hit.path for hit in in_core.hits} == {"core/user.py"}
    functions = _search(world, [repo], "load user", kinds=["Function"], limit=5)
    assert [hit.kind for hit in functions.hits] == ["Function"] * 5
    files_only = _search(world, [repo], "user", path="core", kinds=["File"])
    assert _names(files_only) == ["core/user.py"]
    assert _search(world, [repo], "load user", path="missing").hits == ()
    with pytest.raises(ValueError, match="Symbol kinds"):
        _search(world, [repo], "user", kinds=["Repo"])


def test_search_stays_inside_the_given_repos(world: World) -> None:
    first = _rails(world)
    second = asyncio.run(world.add("copy", fixture_files("rails_app")))

    alone = _search(world, [first], "JobsController.create", limit=20)
    assert {hit.repo for hit in alone.hits} == {first}
    both = _search(world, [first, second], "JobsController.create", limit=20)
    assert {hit.repo for hit in both.hits} == {first, second}
    assert [hit.name for hit in both.hits[:2]] == [f"{JOBS}.create"] * 2
    assert len({(hit.repo, hit.name) for hit in both.hits}) == len(both.hits) == 20


def test_search_works_without_the_embedding_model(world: World) -> None:
    class _Broken:
        dimensions = 384

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingModelError("Embedding model failed")

    result = _search(world, [_rails(world)], "publish the job", embedder=_Broken())

    assert not result.vectors_used
    assert result.hits
    assert all("vector" not in hit.signals for hit in result.hits)


@pytest.mark.parametrize("signal", SIGNALS)
def test_each_signal_can_run_alone(world: World, signal: str) -> None:
    repo = _rails(world, {"README.md": "# Jobs\n\nHow set_job works.\n"})

    result = _search(world, [repo], "set_job in jobs_controller.rb", signals=[signal])
    assert result.hits
    assert {name for hit in result.hits for name in hit.signals} == {signal}
    assert result.vectors_used is (signal == "vector")


def test_question_is_not_embedded_without_the_vector_signal(world: World) -> None:
    class _Unused:
        dimensions = 384

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise AssertionError("The question was embedded")

    repo = _rails(world)
    others = [signal for signal in SIGNALS if signal != "vector"]
    assert _search(world, [repo], "publish the job", signals=others, embedder=_Unused()).hits


@pytest.mark.parametrize("signals", [[], ["vectors"]])
def test_unknown_signals_are_rejected(world: World, signals: list[str]) -> None:
    with pytest.raises(ValueError, match="Signals"):
        _search(world, [_rails(world)], "job", signals=signals)


@pytest.mark.parametrize("query", ["", "   ", "?! *:*"])
def test_query_without_words_finds_nothing(world: World, query: str) -> None:
    assert _search(world, [_rails(world)], query).hits == ()


def test_find_symbol_accepts_every_name_form(world: World) -> None:
    repo = _rails(world)
    profiles = "app/controllers/admin/profiles_controller.rb::Admin::ProfilesController"

    def exact(name: str, **options) -> list[str]:
        found = asyncio.run(find_symbol(world.driver, "neo4j", repo, name, **options))
        flags = [match.exact for match in found]
        assert flags == sorted(flags, reverse=True)
        return [match.name for match in found if match.exact]

    assert exact(f"{JOBS}.create") == [f"{JOBS}.create"]
    assert exact("JobsController#create") == [f"{JOBS}.create"]
    assert exact("Admin::ProfilesController") == [profiles]
    assert exact("ProfilesController") == [profiles]
    assert exact("publish!") == ["app/models/job.rb::Job.publish!"]
    assert exact("routes.rb") == exact("config/routes.rb") == ["config/routes.rb"]
    assert set(exact("show")) == {f"{JOBS}.show", f"{profiles}.show"}
    assert exact("show", kinds=["Class"]) == []
    assert exact("sController") == exact(" ") == []


def test_neo4j_timeout_becomes_a_retrieval_error(world: World) -> None:
    from neo4j.exceptions import ClientError, Neo4jError

    error = Neo4jError._hydrate_neo4j(
        code="Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration", message="slow"
    )
    assert isinstance(error, ClientError)
    repo = _rails(world)

    class _SlowDriver:
        def session(self, database: str):
            raise error

    with pytest.raises(RetrievalTimeout):
        asyncio.run(find_symbol(_SlowDriver(), "neo4j", repo, "Job"))
