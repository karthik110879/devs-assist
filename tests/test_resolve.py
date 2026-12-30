from pathlib import Path

from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.model import ResolveResult
from app.engine.resolve.resolver import resolve_repo

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "resolve"
REPO_ID = "repo-1"
LANGUAGES = {".py": "python", ".rb": "ruby", ".ts": "typescript", ".tsx": "tsx"}


def _parse(files: dict[str, str], repo_id: str = REPO_ID) -> ParseResult:
    return ParseResult(
        files=[
            parse_file(repo_id, path, source, LANGUAGES[Path(path).suffix])
            for path, source in files.items()
        ]
    )


def _resolve(files: dict[str, str]) -> ResolveResult:
    return resolve_repo(_parse(files))


def _fixture() -> ResolveResult:
    return _resolve(
        {name: (FIXTURE / name).read_text(encoding="utf-8") for name in ("app.py", "util.py")}
    )


def _edges(result: ResolveResult, kind: str) -> list[tuple[str, str, str]]:
    prefix = f"{REPO_ID}:"
    return [
        (
            edge.from_id.removeprefix(prefix),
            (edge.to_id or "").removeprefix(prefix),
            edge.resolution,
        )
        for edge in result.edges
        if edge.kind == kind
    ]


def test_cross_file_call_creates_one_edge_to_the_real_function() -> None:
    result = _fixture()

    calls = [edge for edge in result.edges if edge.kind == "CALLS"]
    to_helper = [edge for edge in calls if edge.to_id == f"{REPO_ID}:util.py::helper"]
    assert len(to_helper) == 1
    assert to_helper[0].from_id == f"{REPO_ID}:app.py::run"
    assert to_helper[0].line == 8
    assert to_helper[0].resolution == "exact"


def test_builtins_are_dropped_and_unknown_calls_are_counted() -> None:
    result = _fixture()

    # `missing()` and `os.getcwd()`. `print`, `len`, and `super` are dropped.
    assert [edge.line for edge in result.unresolved_calls] == [9, 10]
    assert all(edge.to_id is None for edge in result.unresolved_calls)
    assert result.counts["calls_unresolved"] == 2
    assert not any(edge.line == 7 for edge in result.edges if edge.kind == "CALLS")


def test_every_edge_target_is_a_known_node() -> None:
    result = _fixture()

    known = {symbol.id for symbol in result.symbols}
    known |= {module.id for module in result.external_modules}
    assert all(edge.from_id in known and edge.to_id in known for edge in result.edges)


def test_defines_follow_file_class_method_and_nested_function() -> None:
    defines = _edges(_fixture(), "DEFINES")

    assert ("app.py", "app.py::run", "exact") in defines
    assert ("app.py", "app.py::User", "exact") in defines
    assert ("app.py::User", "app.py::User.save", "exact") in defines
    assert ("app.py::User.touch", "app.py::touch.stamp", "exact") in defines
    assert ("app.py", "app.py::User.save", "exact") not in defines


def test_imports_split_repo_files_from_external_modules() -> None:
    result = _fixture()

    assert _edges(result, "IMPORTS") == [
        ("app.py", "os", "exact"),
        ("app.py", "util.py", "exact"),
    ]
    assert [module.name for module in result.external_modules] == ["os"]
    assert result.counts["imports_resolved"] == 1
    assert result.counts["imports_external"] == 1


def test_inheritance_and_self_calls_use_the_class() -> None:
    result = _fixture()

    assert _edges(result, "INHERITS") == [("app.py::User", "util.py::Base", "exact")]
    calls = _edges(result, "CALLS")
    assert ("app.py::User.save", "util.py::Base.save", "exact") in calls
    assert ("app.py::User.save", "app.py::User.touch", "exact") in calls


def test_same_name_in_two_repos_never_links_across() -> None:
    first = _parse({"app.py": "def run():\n    helper()\n"}, "repo-a")
    second = _parse({"util.py": "def helper():\n    pass\n"}, "repo-b")

    alone = resolve_repo(first)
    mixed = resolve_repo(ParseResult(files=first.files + second.files))

    for result in (alone, mixed):
        assert result.counts["calls_resolved"] == 0
        assert result.counts["calls_unresolved"] == 1
        assert {symbol.repo_id for symbol in result.symbols} == {"repo-a"}


def test_unimported_unique_name_is_heuristic_and_ambiguous_name_is_unresolved() -> None:
    caller = {"app.py": "def run():\n    helper()\n"}
    unique = _resolve({**caller, "a.py": "def helper(): pass\n"})
    ambiguous = _resolve(
        {**caller, "a.py": "def helper(): pass\n", "b.py": "def helper(): pass\n"}
    )

    assert _edges(unique, "CALLS") == [("app.py::run", "a.py::helper", "heuristic")]
    assert _edges(ambiguous, "CALLS") == []
    assert ambiguous.counts["calls_unresolved"] == 1


def test_names_do_not_match_across_languages() -> None:
    result = _resolve({"app.py": "helper()\n", "util.rb": "def helper\nend\n"})

    assert _edges(result, "CALLS") == []


def test_external_import_is_not_matched_to_a_repo_symbol() -> None:
    result = _resolve(
        {
            "app.py": "import shutil\nfrom lib import Base\nclass A(Base): pass\nshutil.move()\n",
            "other.py": "class Base: pass\ndef move(): pass\n",
        }
    )

    assert _edges(result, "CALLS") == []
    assert _edges(result, "INHERITS") == []


def test_python_import_forms() -> None:
    result = _resolve(
        {
            "src/pkg/__init__.py": "",
            "src/pkg/logging.py": "import logging\n",
            "src/pkg/tool.py": "def run(): pass\n",
            "src/pkg/sub/__init__.py": "",
            "src/pkg/sub/main.py": (
                "from .. import tool\n"
                "from ..tool import (\n    run as go,  # note\n)\n"
                "import pkg.tool\n"
                "tool.run()\n"
                "go()\n"
                "pkg.tool.run()\n"
            ),
        }
    )

    main = "src/pkg/sub/main.py"
    assert [edge for edge in _edges(result, "IMPORTS") if edge[0] == main] == [
        (main, "src/pkg/tool.py", "exact")
    ] * 3
    assert _edges(result, "CALLS") == [(main, "src/pkg/tool.py::run", "exact")] * 3
    # A package file named like the standard library is not what `import logging` means.
    assert ("src/pkg/logging.py", "logging", "exact") in _edges(result, "IMPORTS")


def test_typescript_import_forms_and_class_generics() -> None:
    result = _resolve(
        {
            "src/util.ts": "export function helper() {}\nexport class Base<T> { load() {} }\n",
            "src/ui/index.tsx": "export function draw() {}\n",
            "src/app.ts": (
                'import React from "react";\n'
                'import { helper as h, type Base } from "./util.js";\n'
                'import * as ui from "./ui";\n'
                "export class User<T extends object> extends Base<T> implements Saves {\n"
                "  save() { h(); ui.draw(); this.load(); console.log([1].map(h)); }\n"
                "}\n"
            ),
        }
    )

    assert _edges(result, "IMPORTS") == [
        ("src/app.ts", "react", "exact"),
        ("src/app.ts", "src/util.ts", "exact"),
        ("src/app.ts", "src/ui/index.tsx", "exact"),
    ]
    assert _edges(result, "INHERITS") == [("src/app.ts::User", "src/util.ts::Base", "exact")]
    save = "src/app.ts::User.save"
    assert set(_edges(result, "CALLS")) == {
        (save, "src/util.ts::helper", "exact"),
        (save, "src/ui/index.tsx::draw", "exact"),
        (save, "src/util.ts::Base.load", "exact"),
    }
    assert result.unresolved_calls == []


def test_ruby_requires_receivers_and_namespaced_bases() -> None:
    result = _resolve(
        {
            "lib/util.rb": "module Admin\n  class Base\n  end\nend\ndef helper\nend\n",
            "lib/user.rb": (
                'require "json"\n'
                'require_relative "util"\n'
                "class User < Admin::Base\n"
                "  def save\n    helper()\n    touch()\n    puts('x')\n  end\n"
                "  def touch\n  end\n"
                "end\n"
                "class Post < ActiveRecord::Base\nend\n"
            ),
        }
    )

    assert _edges(result, "IMPORTS") == [
        ("lib/user.rb", "json", "exact"),
        ("lib/user.rb", "lib/util.rb", "exact"),
    ]
    assert _edges(result, "INHERITS") == [
        ("lib/user.rb::User", "lib/util.rb::Admin.Base", "exact")
    ]
    assert _edges(result, "CALLS") == [
        ("lib/user.rb::User.save", "lib/util.rb::helper", "exact"),
        ("lib/user.rb::User.save", "lib/user.rb::User.touch", "exact"),
    ]
    assert result.unresolved_calls == []


def test_method_on_unknown_receiver_is_a_guess_and_never_the_caller() -> None:
    result = _resolve(
        {
            "service.ts": (
                "class Articles {\n"
                "  get() { return this.http.get(); }\n"
                "  load(other) { other.refresh(); }\n"
                "}\n"
                "class Page {\n  refresh() {}\n}\n"
            )
        }
    )

    assert _edges(result, "CALLS") == [
        ("service.ts::Articles.load", "service.ts::Page.refresh", "heuristic")
    ]
    assert result.counts["calls_unresolved"] == 1


def test_redefined_method_is_still_recognized_as_the_caller() -> None:
    method = "  def close(io)\n    io.close()\n  end\n"
    result = _resolve({"stream.rb": f"class Stream\n{method}{method}end\n"})

    assert _edges(result, "CALLS") == []
    assert result.counts["calls_unresolved"] == 2


def test_empty_and_skipped_input_resolves_to_nothing() -> None:
    skipped = _parse({"app.py": "def run(): pass\n"})
    skipped.files[0].skipped = True

    for result in (resolve_repo(ParseResult()), resolve_repo(skipped)):
        assert result.edges == []
        assert set(result.counts.values()) == {0}
