"""The format of a plan, its Markdown form, and its checks against the fixture repos."""

import asyncio
from typing import Any

import pytest
from fake_llm import tool_reply
from retrieval_world import World, fixture_files

from app.engine.agent import Impact, Plan, PlanFile, PlanStep, Toolbox, plan_checks
from app.engine.agent.arguments import ToolInputError, read_call
from app.engine.agent.plan import (
    MAX_CODE_CHARS,
    MAX_FILE_CODE_CHARS,
    SubmitPlanArguments,
    render_plan,
    submit_plan_tool,
)
from app.engine.agent.plan_checks import CheckedPlan, check_plan

NOTIFIER = "app/services/notifier.rb"
JOBS = "app/controllers/jobs_controller.rb"
JOB = "app/models/job.rb"
RAILS = fixture_files("rails_app")
CODE = "  def self.call(job, urgent: false)\n  end"


def _toolbox(files: dict[str, str] | None = None, names: tuple[str, ...] = ("shop",)) -> Toolbox:
    """Every file counts as read. The notifier is E1 in each first repo."""
    world = World()
    repos = [asyncio.run(world.add(name, files or RAILS)) for name in names]
    toolbox = world.toolbox(*repos)
    for repo in repos:
        for path, text in sorted((files or RAILS).items(), key=lambda item: item[0] != NOTIFIER):
            toolbox.evidence.add(repo, path, 1, max(len(text.splitlines()), 1))
    return toolbox


def _file(path: str = NOTIFIER, action: str = "modify", **more: Any) -> dict[str, Any]:
    code = {} if action == "delete" else {"code": "# new"}
    return {"path": path, "action": action, **code, **more}


def _steps(*files: dict[str, Any]) -> list[dict[str, Any]]:
    """One step for each file."""
    return [{"description": "Do it", "files": [file]} for file in files]


def _given(steps: list[dict[str, Any]] | None = None, **more: Any) -> SubmitPlanArguments:
    arguments = {
        "title": "Send urgent mail",
        "goal": "Urgent jobs are mailed first",
        "current_behavior": "The notifier does nothing [E1].",
        "approach": "Add an option",
        "steps": _steps(_file()) if steps is None else steps,
        "tests": [],
        "acceptance_criteria": [],
        "confidence": "high",
        **more,
    }
    (call,) = tool_reply(("submit_plan", arguments)).message.tool_calls
    return read_call(call, SubmitPlanArguments)


def _check(
    steps: list[dict[str, Any]] | None = None,
    toolbox: Toolbox | None = None,
    can_read: bool = True,
    **more: Any,
) -> CheckedPlan:
    given = _given(steps, **more)
    return asyncio.run(check_plan(given, toolbox or _toolbox(), "answered", can_read=can_read))


def _plan(checked: CheckedPlan) -> Plan:
    assert checked.answer.kind == "plan" and checked.answer.plan is not None
    return checked.answer.plan


def _paths(checked: CheckedPlan) -> list[str]:
    return [file.path for step in _plan(checked).steps for file in step.files]


# --- Format ---


def test_the_repo_is_only_asked_for_when_there_are_two() -> None:
    def file_schema(*aliases: str) -> dict[str, Any]:
        steps = submit_plan_tool(aliases).parameters["properties"]["steps"]
        return steps["items"]["properties"]["files"]["items"]

    assert "repo" not in file_schema("shop")["properties"]
    two = file_schema("api", "web")
    assert two["properties"]["repo"]["enum"] == ["api", "web"] and "repo" in two["required"]


def test_nulls_inside_steps_count_as_left_out() -> None:
    given = _given(_steps(_file(symbols=None, repo=None)), risks=None)
    assert given.steps[0].files[0].symbols == [] and given.risks == []


def test_an_unknown_action_is_refused() -> None:
    with pytest.raises(ToolInputError, match="action"):
        _given(_steps(_file(action="rename")))


# --- Markdown ---


def _render(*files: PlanFile, names: dict[Any, str] | None = None, **more: Any) -> str:
    step = PlanStep(1, "Change it", files)
    plan = Plan("Title", "Goal", "Now [1].", "Approach", steps=(step,), **more)
    return render_plan(plan, names or {})


def test_a_plan_as_markdown() -> None:
    repo: Any = "repo"
    text = _render(
        PlanFile(repo, "a.rb", "modify", ("A.go",), "def go\nend"),
        impact=(Impact(repo, "b.rb", "No change needed"),),
        risks=("One\nstill one", "Two"),
    )
    assert text.startswith("# Title\n\nGoal\n\n## Current behavior\n\nNow [1].")
    assert "**Modify** `a.rb`: `A.go`\n\n```rb\ndef go\nend\n```" in text
    assert "It has not been run." in text
    assert "## Impact\n\n- `b.rb`: No change needed" in text
    assert "## Risks\n\n- One\n  still one\n- Two" in text
    # Empty sections are left out.
    assert "## Tests" not in text and "## Alternatives" not in text


def test_backticks_in_code_do_not_end_the_block() -> None:
    text = _render(PlanFile("repo", "a.md", "create", (), "```sh\nls\n```"))  # type: ignore[arg-type]
    assert "````md\n```sh\nls\n```\n````" in text


def test_repos_are_named_when_there_are_two() -> None:
    first, second = "1", "2"
    files = [PlanFile(repo, "a.rb", "delete") for repo in (first, second)]  # type: ignore[arg-type]
    text = _render(*files, names={first: "api", second: "web"})
    assert "**Delete** [api] `a.rb`" in text and "**Delete** [web] `a.rb`" in text
    assert "suggestion" not in text


# --- Files and order ---


def test_a_good_plan_passes() -> None:
    steps = [
        {"description": "Add it [E1]", "files": [_file(symbols=["Notifier.call"], code=CODE)]},
        {"description": "Use it", "files": [_file(JOBS)], "depends_on": [1]},
    ]
    checked = _check(steps, limitations=["Mail was not checked"])
    assert checked.problems == ()
    answer = checked.answer
    assert (answer.confidence, answer.limitations) == ("high", ("Mail was not checked",))
    assert [item.path for item in answer.citations] == [NOTIFIER]
    assert _plan(checked).steps[0].description == "Add it [1]"
    assert _plan(checked).steps[1].depends_on == (1,)
    assert "nothing [1]." in answer.text and CODE in answer.text and "[E1]" not in answer.text
    # The reviewer sees the ids of the run.
    assert checked.draft.current_behavior == "The notifier does nothing [E1]."
    assert set(checked.places) == {"E1", "Step 1 changes Notifier.call,"}


@pytest.mark.parametrize("action", ["modify", "delete"])
def test_a_file_that_does_not_exist_is_removed(action: str) -> None:
    checked = _check(_steps(_file("lib/notifier.rb", action), _file()))
    assert "there is no file lib/notifier.rb. Use action create if" in checked.problems[0]
    assert f"Similar paths: {NOTIFIER}." in checked.problems[0]
    assert _paths(checked) == [NOTIFIER] and checked.answer.confidence == "low"
    assert "lib/notifier.rb, which could not be found" in checked.answer.limitations[0]
    assert "lib/notifier.rb" not in checked.answer.text


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../other/a.rb", "C:\\a.rb", "app/../../a.rb", "."]
)
def test_paths_outside_the_repo_are_refused(path: str) -> None:
    checked = _check(_steps(_file(path, "create")))
    assert "not a path inside the repo" in checked.problems[0]
    assert _paths(checked) == []


def test_other_spellings_of_a_path_are_accepted() -> None:
    checked = _check(_steps(_file("./app\\services/notifier.rb")))
    assert checked.problems == () and _paths(checked) == [NOTIFIER]


@pytest.mark.parametrize(
    "path", ["app/services/mailer.rb", "app/jobs/mail_job.rb", "Makefile", "docs/mail.md"]
)
def test_new_files_near_existing_directories(path: str) -> None:
    assert _check(_steps(_file(path, "create"))).problems == ()


def test_a_new_file_far_from_everything_is_questioned() -> None:
    checked = _check(_steps(_file("src/main/java/Mail.java", "create")))
    assert "not near any existing directory" in checked.problems[0]
    assert _paths(checked) == ["src/main/java/Mail.java"]
    assert checked.answer.confidence == "medium"


def test_the_first_tests_of_a_repo_may_start_a_directory() -> None:
    new = _steps(_file("spec/services/mail/notifier_spec.rb", "create"))
    assert _check(new).problems == ()
    with_tests = _toolbox({**RAILS, "test/job_test.rb": "class JobTest\nend\n"})
    assert "not near" in _check(new, with_tests).problems[0]


def test_creating_an_existing_file_becomes_a_change() -> None:
    checked = _check(_steps(_file(action="create")))
    assert "already exists" in checked.problems[0]
    assert _plan(checked).steps[0].files[0].action == "modify"


def test_steps_see_what_earlier_steps_did() -> None:
    new = "app/services/mailer.rb"
    assert _check(_steps(_file(new, "create"), _file(new))).problems == ()
    assert "there is no file" in _check(_steps(_file(new), _file(new, "create"))).problems[0]
    gone = _check(_steps(_file(JOB, "delete"), _file(JOB)))
    assert any("earlier step already deletes" in item for item in gone.problems)


def test_a_step_depends_only_on_earlier_ones() -> None:
    steps = [{**step, "depends_on": [1, 2, 9]} for step in _steps(_file(), _file())]
    checked = _check(steps)
    assert checked.problems == (
        "Step 1 may depend only on earlier steps. Fix the order.",
        "Step 2 may depend only on earlier steps. Fix the order.",
    )
    assert [step.depends_on for step in _plan(checked).steps] == [(), (1,)]


def test_a_file_that_is_not_stored() -> None:
    toolbox = _toolbox()
    repo = next(iter(toolbox.aliases))
    for path, reason in (("Gemfile.lock", "lockfile"), ("node_modules", "ignored_dir")):
        row = {"repo_id": repo.repo_id, "path": path, "skipped": True, "skip_reason": reason}
        toolbox.pool.repo_files[(repo.repo_id, path)] = row  # type: ignore[union-attr]
    checked = _check(_steps(_file("Gemfile.lock", code="")), toolbox)
    assert checked.problems == () and _paths(checked) == ["Gemfile.lock"]
    assert checked.answer.limitations == (
        "The content of Gemfile.lock is not stored, so it was not read.",
    )
    assert "there is no file" in _check(_steps(_file("node_modules")), toolbox).problems[0]


# --- Code and symbols ---


def test_code_needs_a_look_at_the_file_first() -> None:
    world = World()
    toolbox = world.toolbox(asyncio.run(world.add("shop", RAILS)))
    repo = next(iter(toolbox.aliases))
    toolbox.evidence.add(repo, NOTIFIER, 1, 4)
    toolbox.evidence.add(repo, JOBS, 1, 6)

    checked = _check(_steps(_file(JOB)), toolbox)
    assert f"Step 1: read {JOB} before you suggest code for it." in checked.problems
    part = _check(_steps(_file(JOBS, symbols=["JobsController.publish"])), toolbox)
    assert f"read JobsController.publish in {JOBS}" in part.problems[0]
    # Without another research request, the plan only says so.
    late = _check(_steps(_file(JOBS)), toolbox)
    assert late.problems == ()
    late = _check(_steps(_file(JOB, symbols=[])), toolbox, can_read=False)
    assert late.problems == () and "without reading" in late.answer.limitations[0]


def test_missing_code_is_asked_for() -> None:
    checked = _check(_steps(_file(code="")))
    assert checked.problems == (f"Step 1: add suggested code for {NOTIFIER}.",)


def test_long_code_is_left_out() -> None:
    long = _check(_steps(_file(code="x" * (MAX_FILE_CODE_CHARS + 1))))
    assert "longer than" in long.problems[0] and _plan(long).steps[0].files[0].code == ""

    count = MAX_CODE_CHARS // MAX_FILE_CODE_CHARS + 1
    many = _check(_steps(*[_file(code="x" * MAX_FILE_CODE_CHARS)] * count))
    assert len(many.problems) == 1 and "for the whole plan" in many.problems[0]
    assert [bool(step.files[0].code) for step in _plan(many).steps] == [True] * (count - 1) + [
        False
    ]


def test_fences_and_ids_are_removed_from_code() -> None:
    checked = _check(_steps(_file(code="```ruby\nx = 1 # see [E1]\ny = list[1]\n```")))
    assert checked.problems == ()
    assert _plan(checked).steps[0].files[0].code == "x = 1 # see\ny = list[1]"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Job.publish!", "Job.publish!"),
        (f"{JOB}::Job.publish!", "Job.publish!"),
        ("publish!", "Job.publish!"),
        ("Job#publish!", "Job.publish!"),
        ("categories", "categories"),
    ],
)
def test_symbols_that_are_found(name: str, expected: str) -> None:
    checked = _check(_steps(_file(JOB, symbols=[name]), _file(JOBS)))
    assert checked.problems == ()
    assert _plan(checked).steps[0].files[0].symbols == (expected,)


def test_a_symbol_that_is_not_in_the_file() -> None:
    checked = _check(_steps(_file(symbols=["Notifier.send_mail"])))
    assert f"Notifier.send_mail is not in {NOTIFIER}. It has: Notifier" in checked.problems[0]
    assert _plan(checked).steps[0].files[0].symbols == ()


# --- Callers ---


def test_a_missed_caller_is_sent_back_and_then_listed() -> None:
    checked = _check(_steps(_file(symbols=["Notifier.call"])))
    (problem,) = checked.problems
    assert f"{JOBS} uses Notifier.call (line 16)" in problem
    (impact,) = _plan(checked).impact
    assert (impact.path, impact.examined) == (JOBS, False) and "not examined" in impact.effect
    assert checked.answer.confidence == "medium"
    assert checked.callers == (f"{JOBS} uses Notifier.call (line 16)",)


def test_a_caller_in_impact_or_in_a_step_is_covered() -> None:
    changes = _file(symbols=["Notifier.call"])
    covered = _check(_steps(changes), impact=[{"path": JOBS, "effect": "No change needed [E1]"}])
    assert covered.problems == ()
    assert _plan(covered).impact[0].effect == "No change needed [1]"
    assert _check(_steps(changes, _file(JOBS))).problems == ()


@pytest.mark.parametrize("code", [CODE, f"class Notifier\n{CODE}\nend"])
def test_code_that_redefines_a_method_counts_as_a_change(code: str) -> None:
    assert JOBS in _check(_steps(_file(code=code))).problems[0]


def test_a_guessed_caller_becomes_a_risk() -> None:
    checked = _check(_steps(_file(JOB, symbols=["Job.publish!"])))
    assert checked.problems == () and _plan(checked).impact == ()
    (risk,) = _plan(checked).risks
    assert risk == f"{JOBS} may use Job.publish! (line 24). This link was guessed from names."
    known = _check(_steps(_file(JOB, symbols=["Job.publish!"])), risks=[f"{JOBS} may break"])
    assert _plan(known).risks == (f"{JOBS} may break",)


def test_deleting_a_file_affects_what_uses_it() -> None:
    checked = _check(_steps(_file(action="delete")))
    assert JOBS in checked.problems[0]
    view = _check(_steps(_file("app/views/shared/_footer.html.erb", "delete")))
    assert "app/views/jobs/show.html.erb uses" in view.problems[0]
    assert (
        _check(_steps(_file("app/views/jobs/index.html.erb", "delete"), _file(JOBS))).problems == ()
    )


def test_many_callers_are_counted() -> None:
    files = {"lib.py": "def go():\n    pass\n"}
    files |= {f"use{n:02}.py": "from lib import go\n\ndef run():\n    go()\n" for n in range(14)}
    toolbox = _toolbox(files)
    checked = _check(_steps(_file("lib.py", symbols=["go"])), toolbox)
    assert "use09.py" in checked.problems[0] and "use10.py" not in checked.problems[0]
    assert "and 4 more files" in checked.problems[0]
    assert len(_plan(checked).impact) == 14


def test_the_plan_survives_without_the_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: Any, **_options: Any) -> None:
        raise ConnectionError("down")

    for name in ("symbols_in_files", "find_callers"):
        with monkeypatch.context() as patch:
            patch.setattr(plan_checks, name, broken)
            checked = _check(_steps(_file(symbols=["Notifier"])))
        assert checked.problems == () and checked.callers == ()
        assert checked.answer.limitations == ("What uses the changed code could not be checked.",)


def test_an_unknown_file_in_impact_is_removed() -> None:
    checked = _check(impact=[{"path": "nope.rb", "effect": "Breaks"}])
    assert "impact: there is no file nope.rb" in checked.problems[0]
    assert _plan(checked).impact == ()


# --- Citations ---


def test_all_sections_share_one_numbering() -> None:
    checked = _check(
        current_behavior="It runs [E2].", risks=["Breaks [E3]"], approach="Like [E1] and [E2]"
    )
    plan = _plan(checked)
    assert (plan.current_behavior, plan.approach, plan.risks) == (
        "It runs [1].",
        "Like [2] and [1]",
        ("Breaks [3]",),
    )
    assert [item.id for item in checked.answer.citations] == [1, 2, 3]


def test_the_current_behavior_has_to_be_cited() -> None:
    checked = _check(current_behavior="It runs.", approach="Like [E1]")
    assert "current_behavior cites no evidence" in checked.problems[0]
    assert checked.answer.confidence == "low"


def test_an_invented_citation_is_removed() -> None:
    checked = _check(risks=["Breaks [E999]", "[E999]"])
    assert "E999 does not exist" in checked.problems[0]
    assert _plan(checked).risks == ("Breaks",)
    assert "Some citations" in checked.answer.limitations[0]


def test_a_change_that_already_exists_has_no_steps() -> None:
    checked = _check([])
    assert checked.problems == () and "No changes are needed." in checked.answer.text


# --- Two repos ---


def test_two_repos() -> None:
    toolbox = _toolbox(names=("api", "web"))
    api, web = toolbox.aliases
    changes = _file(symbols=["Notifier.call"], repo="web")
    checked = _check(_steps(changes), toolbox)
    assert f"[web] {JOBS} uses" in checked.problems[0] and "[api]" not in checked.problems[0]
    assert _plan(checked).steps[0].files[0].repo_id == web.repo_id
    assert f"**Modify** [web] `{NOTIFIER}`" in checked.answer.text

    # The same path in the other repo does not cover the caller.
    other = [{"path": JOBS, "effect": "Fine", "repo": "api"}]
    assert _check(_steps(changes), toolbox, impact=other).problems
    unnamed = _check(_steps(_file()), toolbox)
    assert "say which repo" in unnamed.problems[0] and _paths(unnamed) == []
    assert api.repo_id != web.repo_id
