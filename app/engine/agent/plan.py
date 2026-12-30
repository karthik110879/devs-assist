"""An implementation plan: how the model submits it, what it becomes, and its Markdown form."""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BeforeValidator, Field, StringConstraints
from pydantic.json_schema import SkipJsonSchema

from app.connectors.llm.base import Tool
from app.engine.agent.arguments import (
    Arguments,
    Confidence,
    Name,
    Names,
    as_list,
    portable_schema,
)
from app.engine.agent.render import safe_name

MAX_STEPS = 20
MAX_STEP_FILES = 15
MAX_ITEMS = 20
MAX_FILE_CODE_CHARS = 6_000
MAX_CODE_CHARS = 24_000

Action = Literal["modify", "create", "delete"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6_000)]
Item = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000)]
Items = Annotated[list[Item], BeforeValidator(as_list), Field(max_length=MAX_ITEMS)]

_REPO = "Which repo the file is in"


class PlanFileArguments(Arguments):
    path: Name = Field(description="Path from the repo root, such as app/models/job.rb")
    action: Action = Field(description="What happens to the file")
    symbols: Names = Field(
        default=[],
        description="Existing functions, methods, or classes whose code or behavior changes, such "
        "as Job.publish!. Name the method, not its class, if only the method changes. Leave out "
        "if the step only adds something new.",
    )
    code: str = Field(
        default="",
        description="Suggested code for modify and create: the changed or new parts, not the whole "
        f"file. At most {MAX_FILE_CODE_CHARS} characters. No Markdown fence and no evidence ids.",
    )
    code_from_step: int | SkipJsonSchema[None] = Field(
        default=None,
        description="Number of the step in the earlier plan whose code for this file stays exactly "
        "as it is. Leave code empty then.",
    )
    repo: Name | SkipJsonSchema[None] = Field(default=None, description=_REPO)


class PlanStepArguments(Arguments):
    description: Item = Field(description="What to do in this step and why")
    files: list[PlanFileArguments] = Field(
        max_length=MAX_STEP_FILES, description="Files this step changes. Empty for a manual step."
    )
    depends_on: list[int] = Field(
        default=[],
        description="Numbers of earlier steps that must be done first. Steps count from 1.",
    )


class ImpactArguments(Arguments):
    path: Name = Field(description="An affected file that no step changes")
    effect: Item = Field(description="What happens to it, or that no change is needed and why not")
    repo: Name | SkipJsonSchema[None] = Field(default=None, description=_REPO)


class SubmitPlanArguments(Arguments):
    title: Name = Field(description="The change in a few words")
    goal: Text = Field(description="What will be true when the work is done")
    current_behavior: Text = Field(
        description="How the code works today, in Markdown, with an evidence id such as [E7] after "
        "each claim"
    )
    approach: Text = Field(
        description="The design and why it fits this repo. Name the existing code it follows."
    )
    steps: list[PlanStepArguments] = Field(
        max_length=MAX_STEPS,
        description="The work in order. Empty only if the change already exists.",
    )
    tests: Items = Field(description="Tests to add or change, with their files. May be empty.")
    acceptance_criteria: Items = Field(description="How to see that it works. May be empty.")
    confidence: Confidence = Field(
        description="high: you read all the code involved. medium: a small part is inferred. "
        "low: important parts are unconfirmed."
    )
    alternatives: Items = Field(
        default=[], description="Other designs you considered, each with why it was not chosen"
    )
    api_and_data_changes: Items = Field(
        default=[], description="Changes to routes, public functions, schemas, and stored data"
    )
    impact: list[ImpactArguments] = Field(
        default=[],
        description="Every file that uses something the plan changes and is not in a step",
    )
    risks: Items = Field(default=[], description="What could go wrong, and how to limit it")
    edge_cases: Items = Field(default=[], description="Unusual inputs and states to handle")
    assumptions: Items = Field(
        default=[], description="What you decided without asking, because the code does not say"
    )
    open_questions: Items = Field(default=[], description="What someone should still decide")
    limitations: Items = Field(
        default=[], description="What you could not confirm or did not check"
    )


class StartPlanArguments(Arguments):
    change: Name = Field(description="The change to plan, in one sentence")


START_PLAN = Tool(
    "start_plan",
    "Say that the user wants a change planned, not a question answered. It gives you more requests "
    "and time, and instructions for planning. Call it as early as you can, in the same turn as "
    "your research calls.",
    portable_schema(StartPlanArguments),
)
SUBMIT_PLAN = "submit_plan"


def submit_plan_tool(aliases: Iterable[str], *, revises: bool = False) -> Tool:
    """The model only sees the fields that apply: a repo if there are two, and `code_from_step` if
    there is an earlier plan."""
    schema = portable_schema(SubmitPlanArguments)
    names = list(aliases)
    fields = schema["properties"]
    step_files = fields["steps"]["items"]["properties"]["files"]
    for item in (step_files["items"], fields["impact"]["items"]):
        if len(names) > 1:
            item["properties"]["repo"]["enum"] = names
            item["required"].append("repo")
        else:
            del item["properties"]["repo"]
    if not revises:
        del step_files["items"]["properties"]["code_from_step"]
    return Tool(
        SUBMIT_PLAN,
        "Give the finished implementation plan and end the investigation. Read the code you want "
        "to change, and find what uses it, before you call this. Leave out sections that a small "
        "change does not need. Call it alone, because other calls beside it are not run.",
        schema,
    )


@dataclass(frozen=True)
class PlanFile:
    repo_id: UUID
    path: str
    action: Action
    symbols: tuple[str, ...] = ()
    code: str = ""


@dataclass(frozen=True)
class PlanStep:
    order: int
    description: str
    files: tuple[PlanFile, ...] = ()
    depends_on: tuple[int, ...] = ()


@dataclass(frozen=True)
class Impact:
    """`examined` is false for a file the server found and the model did not look at."""

    repo_id: UUID
    path: str
    effect: str
    examined: bool = True


@dataclass(frozen=True)
class Plan:
    title: str
    goal: str
    current_behavior: str
    approach: str
    alternatives: tuple[str, ...] = ()
    steps: tuple[PlanStep, ...] = ()
    api_and_data_changes: tuple[str, ...] = ()
    impact: tuple[Impact, ...] = ()
    risks: tuple[str, ...] = ()
    edge_cases: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()


def rewrite_texts(
    plan: Plan, rewrite: Callable[[str], str], rewrite_code: Callable[[str], str] = str
) -> Plan:
    """Apply a change to every text of a plan. Items that end up empty are left out."""

    def items(texts: Iterable[str]) -> tuple[str, ...]:
        return tuple(text for item in texts if (text := rewrite(item)))

    def required(text: str) -> str:
        return rewrite(text) or "Not stated."

    # Arguments are evaluated in this order. Citations are numbered by it, so it has to match
    # `render_plan`.
    return Plan(
        title=required(plan.title),
        goal=required(plan.goal),
        current_behavior=required(plan.current_behavior),
        approach=required(plan.approach),
        alternatives=items(plan.alternatives),
        steps=tuple(
            replace(
                step,
                description=required(step.description),
                files=tuple(replace(file, code=rewrite_code(file.code)) for file in step.files),
            )
            for step in plan.steps
        ),
        api_and_data_changes=items(plan.api_and_data_changes),
        impact=tuple(replace(item, effect=required(item.effect)) for item in plan.impact),
        risks=items(plan.risks),
        edge_cases=items(plan.edge_cases),
        tests=items(plan.tests),
        acceptance_criteria=items(plan.acceptance_criteria),
        assumptions=items(plan.assumptions),
        open_questions=items(plan.open_questions),
    )


def render_plan(plan: Plan, repo_names: Mapping[UUID, str]) -> str:
    """Write the plan as Markdown. Repos are named only if there are several."""

    def place(repo_id: UUID, path: str) -> str:
        repo = f"[{repo_names[repo_id]}] " if len(repo_names) > 1 else ""
        return f"{repo}{_code_span(path)}"

    parts = [
        f"# {plan.title}",
        plan.goal,
        f"## Current behavior\n\n{plan.current_behavior}",
        f"## Approach\n\n{plan.approach}",
        *_section("Alternatives", plan.alternatives),
        "## Steps",
    ]
    if not plan.steps:
        parts.append("No changes are needed.")
    if any(file.code for step in plan.steps for file in step.files):
        parts.append("The code below is a suggestion. It has not been run.")
    for step in plan.steps:
        parts.append(f"### Step {step.order}\n\n{step.description}")
        if step.depends_on:
            word = "step" if len(step.depends_on) == 1 else "steps"
            parts.append(f"Depends on {word} {', '.join(map(str, step.depends_on))}.")
        for file in step.files:
            symbols = ", ".join(_code_span(name) for name in file.symbols)
            about = f": {symbols}" if symbols else ""
            parts.append(f"**{file.action.title()}** {place(file.repo_id, file.path)}{about}")
            if file.code:
                parts.append(_code_block(file))
    parts += [
        *_section("API and data changes", plan.api_and_data_changes),
        *_section("Impact", [f"{place(x.repo_id, x.path)}: {x.effect}" for x in plan.impact]),
        *_section("Risks", plan.risks),
        *_section("Edge cases", plan.edge_cases),
        *_section("Tests", plan.tests),
        *_section("Acceptance criteria", plan.acceptance_criteria),
        *_section("Assumptions", plan.assumptions),
        *_section("Open questions", plan.open_questions),
    ]
    return "\n\n".join(parts)


def _section(title: str, items: Sequence[str]) -> list[str]:
    if not items:
        return []
    # Later lines of an item are indented, so that they stay part of it.
    lines = [f"- {item}".replace("\n", "\n  ") for item in items]
    return ["\n".join([f"## {title}\n", *lines])]


def _code_span(text: str) -> str:
    text = safe_name(text)
    fence = "`" * (_longest_backticks(text) + 1)
    return f"{fence} {text} {fence}" if "`" in text else f"`{text}`"


def _code_block(file: PlanFile) -> str:
    fence = "`" * max(3, _longest_backticks(file.code) + 1)
    language = re.sub(r"\W", "", PurePosixPath(file.path).suffix)
    return f"{fence}{language}\n{file.code}\n{fence}"


def _longest_backticks(text: str) -> int:
    return max(map(len, re.findall(r"`+", text)), default=0)
