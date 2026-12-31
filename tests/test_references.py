from functools import lru_cache
from pathlib import Path

from app.engine.filter.walk import detect_language
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.model import ResolveResult
from app.engine.resolve.resolver import MAX_UNRESOLVED_NAMES, resolve_repo

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "retrieval"
REPO_ID = "repo-1"

ROUTES = "config/routes.rb"
JOBS = "app/controllers/jobs_controller.rb::JobsController"
JOB = "app/models/job.rb::Job"
EDITOR = "src/app/editor.component"
PAGE = "src/pages/Page.tsx::Page"


def _resolve(files: dict[str, str]) -> ResolveResult:
    return resolve_repo(
        ParseResult(
            files=[
                parse_file(REPO_ID, path, source, detect_language(path))
                for path, source in files.items()
            ]
        )
    )


@lru_cache
def _app(name: str) -> ResolveResult:
    root = FIXTURES / name
    return _resolve(
        {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(root.rglob("*"))
            if path.is_file()
        }
    )


def _short(node_id: str | None) -> str:
    return (node_id or "").removeprefix(f"{REPO_ID}:")


def _links(result: ResolveResult, via: str) -> set[tuple[str, str, str]]:
    return {
        (_short(edge.from_id), _short(edge.to_id), edge.resolution)
        for edge in result.edges
        if edge.via == via
    }


def _calls(result: ResolveResult) -> set[tuple[str, str, str]]:
    return {
        (_short(edge.from_id), _short(edge.to_id), edge.resolution)
        for edge in result.edges
        if edge.kind == "CALLS"
    }


def _reached(result: ResolveResult, start: str) -> set[str]:
    """Follow CALLS and REFERENCES in their stored direction."""
    found, pending = {start}, [start]
    while pending:
        current = pending.pop()
        for edge in result.edges:
            target = _short(edge.to_id)
            if edge.kind not in {"CALLS", "REFERENCES"} or _short(edge.from_id) != current:
                continue
            if target not in found:
                found.add(target)
                pending.append(target)
    return found


def test_rails_path_runs_from_route_to_callback_model_and_view() -> None:
    result = _app("rails_app")

    assert (ROUTES, f"{JOBS}.show", "heuristic") in _links(result, "route")
    assert (f"{JOBS}.show", f"{JOBS}.set_job", "exact") in _links(result, "callback")
    assert (f"{JOBS}.set_job", JOB, "exact") in _links(result, "constant")
    assert (JOB, f"{JOB}.normalize_title", "exact") in _links(result, "callback")
    assert (f"{JOBS}.show", "app/views/jobs/show.html.erb", "heuristic") in _links(result, "view")
    assert {
        f"{JOBS}.set_job",
        JOB,
        f"{JOB}.normalize_title",
        "app/models/user.rb::User",
        "app/views/jobs/show.html.erb",
        "app/views/jobs/_form.html.erb",
    } <= _reached(result, ROUTES)


def test_react_path_runs_from_parent_to_child_component() -> None:
    result = _app("react_app")

    # The import goes through `@/`, an `index.ts`, a renamed default export, and `memo`.
    card = "src/components/Card.tsx::Card"
    assert (PAGE, card, "exact") in _links(result, "jsx")
    assert (f"{PAGE}.renderRow", "src/components/Row.tsx::Row", "exact") in _links(result, "jsx")
    assert card in _reached(result, PAGE)


def test_angular_path_runs_from_template_event_to_injected_service() -> None:
    result = _app("angular_app")

    service = "src/app/article.service.ts::ArticleService.save"
    submit = f"{EDITOR}.ts::EditorComponent.submit"
    assert (f"{EDITOR}.html", submit, "exact") in _links(result, "event")
    assert (submit, service, "exact") in _calls(result)
    assert service in _reached(result, f"{EDITOR}.html")


def test_rails_routes_cover_nested_namespaced_and_explicit_forms() -> None:
    links = _links(_app("rails_app"), "route")

    assert links == {
        (ROUTES, f"{JOBS}.index", "heuristic"),
        (ROUTES, f"{JOBS}.index", "exact"),
        (ROUTES, f"{JOBS}.create", "heuristic"),
        (ROUTES, f"{JOBS}.show", "heuristic"),
        (ROUTES, f"{JOBS}.publish", "exact"),
        (
            ROUTES,
            "app/controllers/admin/profiles_controller.rb::Admin::ProfilesController.show",
            "heuristic",
        ),
        (ROUTES, "app/controllers/pages_controller.rb::PagesController.about", "exact"),
    }


def test_rails_callbacks_honor_filters_skips_and_visibility() -> None:
    links = _links(_app("rails_app"), "callback")
    locale = "app/controllers/application_controller.rb::ApplicationController.set_locale"
    pages = "app/controllers/pages_controller.rb::PagesController"

    assert {source for source, target, _ in links if target == f"{JOBS}.set_job"} == {
        f"{JOBS}.show",
        f"{JOBS}.publish",
    }
    with_locale = {source for source, target, _ in links if target == locale}
    assert {f"{JOBS}.index", f"{JOBS}.show", f"{pages}.about"} <= with_locale
    assert f"{JOBS}.publish" not in with_locale
    assert f"{JOBS}.job_params" not in with_locale
    assert f"{pages}.hidden" not in with_locale


def test_rails_callback_with_unknown_filter_is_heuristic() -> None:
    result = _resolve(
        {
            "app/controllers/a_controller.rb": (
                "class AController\n"
                "  before_action :check, only: ACTIONS\n"
                "  def index\n  end\n"
                "  private def check\n  end\n"
                "end\n"
            )
        }
    )

    a = "app/controllers/a_controller.rb::AController"
    assert _links(result, "callback") == {(f"{a}.index", f"{a}.check", "heuristic")}


def test_rails_associations_and_mixins() -> None:
    result = _app("rails_app")

    assert _links(result, "association") == {
        (JOB, "app/models/user.rb::User", "exact"),
        (JOB, "app/models/category.rb::Category", "heuristic"),
        ("app/models/user.rb::User", JOB, "heuristic"),
    }
    trackable = "app/models/concerns/trackable.rb::Trackable"
    assert _links(result, "mixin") == {(JOB, trackable, "exact")}
    assert (f"{JOB}.publish!", f"{trackable}.track", "exact") in _calls(result)


def test_ruby_constants_never_fall_back_to_a_matching_name() -> None:
    result = _app("rails_app")

    calls = _calls(result)
    create = f"{JOBS}.create"
    assert (create, "app/services/notifier.rb::Notifier.call", "exact") in calls
    # `Stripe::Charge.sync` is outside the repo, and `Job.sync` is unrelated.
    assert not any(target == f"{JOB}.sync" for _, target, _ in calls)
    assert (create, JOB, "exact") in _links(result, "constant")


def test_ruby_constants_use_the_nearest_namespace() -> None:
    job = "class {}\n  def self.sync\n  end\nend\n"
    result = _resolve(
        {
            "a.rb": job.format("Job"),
            "b.rb": f"module Admin\n{job.format('Job')}end\n",
            "c.rb": (
                "module Admin\n  class Page\n    def go\n      Job.sync\n      ::Job.sync\n"
                "      Missing::Job.sync\n    end\n  end\nend\n"
            ),
        }
    )

    assert _calls(result) == {
        ("c.rb::Admin.Page.go", "b.rb::Admin.Job.sync", "exact"),
        ("c.rb::Admin.Page.go", "a.rb::Job.sync", "exact"),
    }
    assert result.counts["calls_unresolved"] == 1


def test_ruby_new_links_to_initialize_and_generic_names_are_not_guessed() -> None:
    result = _resolve(
        {
            "job.rb": "class Job\n  def initialize\n  end\n  def save\n  end\nend\n",
            "seed.rb": "def seed(record)\n  Job.new\n  record.save\n  Other.new\nend\n",
        }
    )

    assert _calls(result) == {("seed.rb::seed", "job.rb::Job.initialize", "exact")}
    assert result.unresolved_names == {f"{REPO_ID}:seed.rb::seed": ["save"]}


def test_ruby_call_without_parentheses_ignores_local_variables() -> None:
    calls = _calls(_app("rails_app"))

    assert (f"{JOBS}.create", f"{JOBS}.job_params", "exact") in calls
    result = _resolve(
        {
            "a.rb": (
                "class A\n  def run(item)\n    total = 1\n    total\n    item\n    size\n  end\n"
                "  def total\n  end\n  def item\n  end\n  def size\n  end\nend\n"
            )
        }
    )
    assert _calls(result) == {("a.rb::A.run", "a.rb::A.size", "exact")}


def test_react_props_and_arguments_skip_parameters() -> None:
    result = _app("react_app")

    # `onClose` is a prop of Page, not the function of that name in `track.ts`.
    assert _links(result, "prop") == {
        (PAGE, f"{PAGE}.handleSave", "exact"),
        (PAGE, "src/track.ts::track", "exact"),
    }
    assert (PAGE, f"{PAGE}.renderRow", "exact") in _links(result, "argument")
    # `Button` comes from a library.
    assert result.counts["references_unresolved"] == 1


def test_imported_names_are_not_guessed_in_another_app() -> None:
    result = _resolve(
        {
            "web/src/api.ts": "export const api = create();\nexport const { useUser } = setup();\n",
            "web/src/page.ts": (
                'import { api, useUser } from "@/api";\nimport * as all from "@/api";\n'
                "export function load() {\n  api.post();\n  useUser();\n  all.post();\n"
                "  api.refresh();\n}\n"
            ),
            "admin/src/api.ts": (
                "export function post() {}\nexport function useUser() {}\n"
                "class Client {\n  refresh() {}\n}\n"
            ),
        }
    )

    # `api` may be an instance of `Client`, so its method is still a fair guess.
    assert _calls(result) == {
        ("web/src/page.ts::load", "admin/src/api.ts::Client.refresh", "heuristic")
    }


def test_import_cycles_and_missing_reexports_end() -> None:
    result = _resolve(
        {
            "a.ts": 'export * from "./b";\n',
            "b.ts": 'export * from "./a";\nexport { gone } from "./a";\n',
            "c.ts": 'import { gone } from "./a";\nimport { x } from "@/nowhere";\ngone();\nx();\n',
        }
    )

    assert _calls(result) == set()


def test_angular_components_templates_and_styles() -> None:
    result = _app("angular_app")
    editor = f"{EDITOR}.ts::EditorComponent"
    tag = "src/app/tag.component.ts::TagComponent"

    assert _links(result, "template") == {(editor, f"{EDITOR}.html", "exact")}
    assert _links(result, "style") == {(editor, f"{EDITOR}.css", "exact")}
    assert _links(result, "component") == {(f"{EDITOR}.html", tag, "exact")}
    # An inline template belongs to the class, on its line in the TypeScript file.
    assert (tag, f"{tag}.remove", "exact") in _links(result, "event")
    assert [edge.line for edge in result.edges if _short(edge.from_id) == tag and edge.via] == [6]


def test_angular_ambiguous_selector_is_unresolved() -> None:
    component = '@Component({{ selector: "app-x", templateUrl: "{0}.html" }})\nclass {0} {{}}\n'
    result = _resolve(
        {
            "A.ts": component.format("A"),
            "B.ts": component.format("B"),
            "A.html": "<app-x></app-x>\n",
        }
    )

    assert _links(result, "component") == set()


def test_injected_external_service_is_not_guessed() -> None:
    calls = _calls(_app("angular_app"))

    # `this.http.get()` uses HttpClient, not the repo's `Cache.get`.
    save = "src/app/article.service.ts::ArticleService.save"
    assert not any(source == save for source, _, _ in calls)
    assert (
        f"{EDITOR}.ts::EditorComponent.submit",
        "src/app/article.service.ts::Cache.get",
        "exact",
    ) in calls


def test_typescript_types_are_nodes_but_never_targets() -> None:
    result = _resolve(
        {
            "types.ts": (
                "export interface Shape { area(): number }\n"
                "export type Size = number;\n"
                "export enum Color { Red }\n"
                "interface Box { width: number }\n"
                "class Box { open() {} }\n"
            ),
            "use.ts": (
                'import { Shape } from "./types";\nclass Square extends Shape {}\nShape();\n'
            ),
        }
    )

    kinds = {
        symbol.name: (symbol.kind, symbol.declaration)
        for symbol in result.symbols
        if symbol.kind == "Class"
    }
    assert kinds == {
        "Shape": ("Class", "interface"),
        "Size": ("Class", "type"),
        "Color": ("Class", "enum"),
        "Box": ("Class", "class"),
        "Square": ("Class", "class"),
    }
    assert result.counts["inherits"] == 0
    assert _calls(result) == set()


def test_python_functions_passed_as_arguments() -> None:
    result = _resolve(
        {
            "deps.py": "def get_db(): pass\ndef run_job(): pass\ndef name(): pass\n",
            "app.py": (
                "from deps import get_db, run_job, name\n"
                "def show(tasks, db=Depends(get_db)):\n"
                "    name = 'x'\n"
                "    tasks.add_task(run_job, name)\n"
                "    tasks.each(key=run_job)\n"
                "class Page:\n"
                "    def load(self):\n        listen(self.done)\n"
                "    def done(self): pass\n"
            ),
        }
    )

    assert _links(result, "argument") == {
        ("app.py::show", "deps.py::get_db", "exact"),
        ("app.py::show", "deps.py::run_job", "exact"),
        ("app.py::Page.load", "app.py::Page.done", "exact"),
    }
    assert result.counts["references_unresolved"] == 0


def test_unresolved_names_are_distinct_capped_and_known_to_the_repo() -> None:
    names = [f"step{number}" for number in range(MAX_UNRESOLVED_NAMES + 5)]
    defined = "".join(f"def {name}(): pass\n" for name in names)
    calls = "".join(f"    {name}()\n    {name}()\n" for name in names)
    result = _resolve(
        {"a.py": defined, "b.py": defined, "c.py": f"def run():\n    unknown()\n{calls}"}
    )

    assert result.unresolved_names == {
        f"{REPO_ID}:c.py::run": names[:MAX_UNRESOLVED_NAMES],
    }


def test_every_reference_target_is_a_known_node() -> None:
    for app in ("rails_app", "react_app", "angular_app"):
        result = _app(app)
        known = {symbol.id for symbol in result.symbols}
        references = [edge for edge in result.edges if edge.kind == "REFERENCES"]
        assert references
        assert all(edge.via and {edge.from_id, edge.to_id} <= known for edge in references)
        assert result.counts["references"] == len(references)
