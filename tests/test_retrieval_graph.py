import asyncio

import pytest
from retrieval_world import World, fixture_files

from app.engine.retrieval.errors import SymbolNotFound
from app.engine.retrieval.graph import explore, find_path
from app.engine.retrieval.references import CALLER_FAN_OUT, find_callers, find_references
from app.engine.retrieval.scope import PinnedRepo

ROUTES = "config/routes.rb"
JOBS = "app/controllers/jobs_controller.rb::JobsController"
JOB = "app/models/job.rb::Job"
CYCLE = "def a():\n    b()\ndef b():\n    c()\ndef c():\n    a()\n    c()\n"


@pytest.fixture
def world() -> World:
    return World()


def _add(world: World, files: dict[str, str] | str) -> PinnedRepo:
    files = fixture_files(files) if isinstance(files, str) else files
    return asyncio.run(world.add("repo", files))


def _explore(world: World, repo: PinnedRepo, *names: str, **options):
    return asyncio.run(explore(world.driver, "neo4j", repo, names, **options))


def _path(world: World, repo: PinnedRepo, start: str, end: str):
    return asyncio.run(find_path(world.driver, "neo4j", repo, start, end))


def _references(world: World, repo: PinnedRepo, name: str, **options):
    return asyncio.run(find_references(world.reader, world.driver, "neo4j", repo, name, **options))


def _callers(world: World, repo: PinnedRepo, *names: str, **options):
    return asyncio.run(find_callers(world.driver, "neo4j", repo, names, **options))


def test_walk_follows_a_rails_flow_level_by_level(world: World) -> None:
    repo = _add(world, "rails_app")

    walk = _explore(world, repo, ROUTES, hops=4)
    depths = {node.name: node.depth for node in walk.nodes}
    assert depths[ROUTES] == 0
    assert depths[f"{JOBS}.show"] == 1
    assert depths[f"{JOBS}.set_job"] == depths["app/views/jobs/show.html.erb"] == 2
    assert depths[f"{JOB}.normalize_title"] == 3
    assert not walk.cut_nodes
    assert not walk.node_limit_reached


def test_call_cycle_ends(world: World) -> None:
    repo = _add(world, {"a.py": CYCLE})

    for direction in ("out", "in", "both"):
        walk = _explore(world, repo, "a.py::a", hops=4, direction=direction)
        assert {node.name for node in walk.nodes} == {"a.py::a", "a.py::b", "a.py::c"}
        assert len(walk.edges) == len(set(walk.edges)) == 4


def test_class_also_starts_from_its_methods(world: World) -> None:
    repo = _add(world, "rails_app")

    walk = _explore(world, repo, JOB, direction="in")
    links = {(edge.from_name, edge.to_name, edge.kind) for edge in walk.edges}
    assert (f"{JOBS}.publish", f"{JOB}.publish!", "CALLS") in links
    assert (f"{JOBS}.index", JOB, "REFERENCES") in links
    assert (JOB, f"{JOB}.publish!", "DEFINES") in links


def test_fan_out_and_node_limits_are_reported(world: World) -> None:
    helpers = "".join(f"def h{number}(): pass\n" for number in range(30))
    calls = "def run():\n" + "".join(f"    h{number}()\n" for number in range(30))
    repo = _add(world, {"a.py": helpers + calls})

    cut = _explore(world, repo, "a.py::run", fan_out=10)
    assert (len(cut.nodes), cut.cut_nodes, cut.node_limit_reached) == (11, ("a.py::run",), False)
    stopped = _explore(world, repo, "a.py::run", fan_out=30, max_nodes=5)
    assert (len(stopped.nodes), stopped.cut_nodes, stopped.node_limit_reached) == (5, (), True)
    assert len(stopped.edges) == 4


def test_exact_links_survive_the_node_limit(world: World) -> None:
    repo = _add(
        world,
        {
            "a.py": "from b import sure\ndef run(x):\n    x.guess()\n    sure()\n",
            "b.py": "def sure(): pass\n",
            "c.py": "class C:\n    def guess(self): pass\n",
        },
    )

    walk = _explore(world, repo, "a.py::run", max_nodes=2)
    assert [node.name for node in walk.nodes] == ["a.py::run", "b.py::sure"]


def test_node_limit_keeps_the_links_of_earlier_symbols(world: World) -> None:
    source = "def x(): pass\ndef y(): pass\ndef one():\n    x()\ndef two():\n    y()\n"
    repo = _add(world, {"a.py": source})

    names = ["a.py::one", "a.py::two"]
    walk = _explore(world, repo, *names, max_nodes=3)
    assert [node.name for node in walk.nodes] == [*names, "a.py::x"]


def test_external_modules_are_never_expanded(world: World) -> None:
    repo = _add(world, {"a.py": "import requests\n", "b.py": "import requests\n"})

    walk = _explore(world, repo, "a.py", hops=4, direction="both", edge_kinds=["IMPORTS"])
    assert [(node.name, node.kind) for node in walk.nodes] == [
        ("a.py", "File"),
        ("requests", "ExternalModule"),
    ]


def test_nodes_list_unresolved_calls(world: World) -> None:
    repo = _add(
        world,
        {"a.py": "def go(): pass\n", "b.py": "def go(): pass\n", "c.py": "def run():\n    go()\n"},
    )
    assert _explore(world, repo, "c.py::run").nodes[0].unresolved_calls == ("go",)


def test_walk_rejects_bad_requests(world: World) -> None:
    repo = _add(world, {"a.py": CYCLE})

    with pytest.raises(SymbolNotFound, match="a.py::nope"):
        _explore(world, repo, "a.py::a", "a.py::nope")
    for options in (
        {"hops": 0},
        {"hops": 5},
        {"edge_kinds": ["CONTAINS"]},
        {"edge_kinds": []},
        {"direction": "up"},
    ):
        with pytest.raises(ValueError):
            _explore(world, repo, "a.py::a", **options)
    with pytest.raises(ValueError):
        _explore(world, repo)


def test_walks_and_paths_stay_in_one_repo(world: World) -> None:
    first = _add(world, "rails_app")
    _add(world, {"only.py": CYCLE})

    walk = _explore(world, first, ROUTES, hops=4, direction="both")
    assert all((node.path or "").startswith(("app/", "config/")) for node in walk.nodes)
    with pytest.raises(SymbolNotFound):
        _path(world, first, ROUTES, "only.py::a")


def test_path_prefers_exact_links_and_tries_both_directions(world: World) -> None:
    repo = _add(world, "rails_app")

    path = _path(world, repo, ROUTES, JOB)
    assert path is not None
    assert [node.name for node in path.nodes] == [ROUTES, f"{JOBS}.index", JOB]
    assert [(edge.via, edge.resolution) for edge in path.edges] == [
        ("route", "exact"),
        ("constant", "exact"),
    ]
    assert not path.backward

    back = _path(world, repo, JOB, ROUTES)
    assert back is not None
    assert (back.backward, back.nodes) == (True, path.nodes)
    assert _path(world, repo, "app/services/notifier.rb::Notifier", "config/routes.rb") is not None
    assert _path(world, repo, "app/views/shared/_footer.html.erb", f"{JOB}.sync") is None
    with pytest.raises(ValueError):
        _path(world, repo, JOB, JOB)


def test_references_merge_graph_and_text(world: World) -> None:
    repo = _add(
        world,
        {
            "lib.py": "def total(rows):\n    return total(rows[1:])\n",
            "use.py": "from lib import total\n\ndef show():\n    return total([])\n",
            "guess.py": "def run(subtotal):\n    # total comes later\n    return subtotal\n",
        },
    )

    found = _references(world, repo, "lib.py::total")
    assert [(item.origin, item.path, item.line, item.symbol) for item in found.references] == [
        ("graph_exact", "lib.py", 2, "lib.py::total"),
        ("graph_exact", "use.py", 4, "use.py::show"),
        ("text", "guess.py", 2, "guess.py::run"),
        ("text", "use.py", 1, None),
    ]
    assert found.references[1].text == "return total([])"
    assert not found.truncated
    limited = _references(world, repo, "lib.py::total", limit=2)
    assert (len(limited.references), limited.truncated) == (2, True)


def test_class_references_include_its_methods(world: World) -> None:
    repo = _add(world, "rails_app")

    found = _references(world, repo, JOB)
    targets = {(item.line, item.target, item.origin) for item in found.references}
    assert (24, f"{JOB}.publish!", "graph_heuristic") in targets
    assert (7, JOB, "graph_exact") in targets
    # The class line is its definition, and `JobsController` is another word.
    assert not any(item.path.endswith("job.rb") and item.line == 1 for item in found.references)
    assert not any("class JobsController" in item.text for item in found.references)


def test_references_handle_ruby_name_endings(world: World) -> None:
    found = _references(world, _add(world, "rails_app"), f"{JOB}.publish!")
    assert [(item.line, item.origin) for item in found.references] == [(24, "graph_heuristic")]


def test_callers_say_whether_the_link_is_certain(world: World) -> None:
    repo = _add(world, "rails_app")
    path = JOBS.partition("::")[0]

    (caller,), is_cut = _callers(world, repo, "app/services/notifier.rb::Notifier.call")
    assert (caller.path, caller.symbol, caller.is_exact) == (path, f"{JOBS}.create", True)
    assert caller.line == 16 and not is_cut
    (guess,), _ = _callers(world, repo, f"{JOB}.publish!")
    assert (guess.symbol, guess.is_exact) == (f"{JOBS}.publish", False)
    # A route is a use by the file itself.
    (route,), _ = _callers(world, repo, f"{JOBS}.publish")
    assert (route.path, route.symbol) == (ROUTES, None)
    mixed, _ = _callers(world, repo, JOB)
    assert [item.is_exact for item in mixed] == sorted((x.is_exact for x in mixed), reverse=True)
    (view,), _ = _callers(world, repo, "app/views/shared/_footer.html.erb")
    assert view.path == "app/views/jobs/show.html.erb"
    assert _callers(world, repo, "app/views/jobs/index.html.erb", f"{JOBS}.job_params")[1] is False


def test_callers_of_a_file_include_imports(world: World) -> None:
    repo = _add(world, {"lib.py": "x = 1\n", "use.py": "import lib\n"})
    assert _callers(world, repo, "lib.py") == ((), False)
    (caller,), _ = _callers(world, repo, "lib.py", include_imports=True)
    assert (caller.path, caller.target) == ("use.py", "lib.py")


def test_too_many_callers_are_reported(world: World) -> None:
    calls = "".join(f"def f{number}():\n    go()\n" for number in range(CALLER_FAN_OUT + 1))
    callers, is_cut = _callers(world, _add(world, {"a.py": "def go(): pass\n" + calls}), "a.py::go")
    assert len(callers) == CALLER_FAN_OUT and is_cut
