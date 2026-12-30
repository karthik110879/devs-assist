"""Check a submitted plan against the repos, and repair what the model does not correct."""

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from app.engine.agent.answer import Answer, StopReason, one_lower
from app.engine.agent.citations import Grounding, Place
from app.engine.agent.evidence import Evidence
from app.engine.agent.plan import (
    MAX_CODE_CHARS,
    MAX_FILE_CODE_CHARS,
    Impact,
    Plan,
    PlanFile,
    PlanFileArguments,
    PlanStep,
    SubmitPlanArguments,
    render_plan,
    rewrite_texts,
)
from app.engine.agent.render import clip, name_list, safe_name
from app.engine.agent.tools import Toolbox
from app.engine.filter.walk import detect_language
from app.engine.parse.parser import parse_file
from app.engine.retrieval.index import symbols_in_files
from app.engine.retrieval.references import Caller, find_callers
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.search import is_test_path
from app.engine.retrieval.source import SourceEntry, SourceText, similar_paths
from app.engine.store.postgres import list_repo_files

logger = logging.getLogger(__name__)

MAX_PROBLEMS = 12
MAX_NAMED_CALLERS = 10
# Fewer lines than this are a search preview, not a look at the code.
MIN_LINES_READ = 5

_FENCED = re.compile(r"\s*(`{3,}|~{3,})[^\n]*\n(.*?)\n?[ \t]*\1\s*", re.DOTALL)


@dataclass(frozen=True)
class CheckedPlan:
    """`answer` is always safe to show. `problems` tell the model what had to be repaired."""

    answer: Answer
    problems: tuple[str, ...]
    draft: Plan
    """The repaired plan with the model's own evidence ids, for the reviewer."""
    places: dict[str, Place]
    """The lines it cites, then the current lines of each symbol it changes."""
    callers: tuple[str, ...]


async def check_plan(
    given: SubmitPlanArguments,
    toolbox: Toolbox,
    stop_reason: StopReason,
    *,
    can_read: bool,
    earlier: Plan | None = None,
) -> CheckedPlan:
    """Raises if Postgres fails. Without Neo4j, the plan says that callers were not checked.

    `earlier` is the plan that this one may keep code from.
    """
    return await _PlanCheck(given, toolbox, can_read, earlier).run(stop_reason)


@dataclass
class _RepoState:
    """The files of one repo as they are after the steps checked so far."""

    repo: PinnedRepo
    alias: str
    catalog: dict[str, SourceEntry]
    unstored: set[str]
    directories: set[str]
    has_tests: bool
    symbols: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    texts: dict[str, SourceText] = field(default_factory=dict)
    created: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)
    changed: dict[str, None] = field(default_factory=dict)
    """Full names of existing symbols that steps modify."""
    removed: dict[str, None] = field(default_factory=dict)
    """Stored files that steps delete, even if a later step makes them again."""

    def has(self, path: str) -> bool:
        if path in self.created:
            return True
        return path not in self.deleted and (path in self.catalog or path in self.unstored)

    def is_original(self, path: str) -> bool:
        """Whether a step sees the stored file, not one that an earlier step made."""
        return path in self.catalog and path not in self.created


class _PlanCheck:
    def __init__(
        self, given: SubmitPlanArguments, toolbox: Toolbox, can_read: bool, earlier: Plan | None
    ) -> None:
        self._given = given
        self._toolbox = toolbox
        self._can_read = can_read
        self._earlier = earlier
        self._repos: list[_RepoState] = []
        self._problems: dict[str, None] = {}
        self._limitations: dict[str, None] = {}
        self._changed: dict[str, Place] = {}
        self._code_chars = 0
        self._lost_files = False
        self._graph_failed = False

    async def run(self, stop_reason: StopReason) -> CheckedPlan:
        given, toolbox = self._given, self._toolbox
        await self._load()
        steps = tuple(self._step(order, step) for order, step in enumerate(given.steps, 1))
        impact = self._impact()
        missed, guessed, callers = await self._callers(steps, impact)
        draft = Plan(
            title=given.title,
            goal=given.goal,
            current_behavior=given.current_behavior,
            approach=given.approach,
            alternatives=tuple(given.alternatives),
            steps=steps,
            api_and_data_changes=tuple(given.api_and_data_changes),
            impact=(*impact, *missed),
            risks=(*given.risks, *guessed),
            edge_cases=tuple(given.edge_cases),
            tests=tuple(given.tests),
            acceptance_criteria=tuple(given.acceptance_criteria),
            assumptions=tuple(given.assumptions),
            open_questions=tuple(given.open_questions),
        )

        grounding = Grounding(toolbox.evidence, toolbox.aliases)
        plan = rewrite_texts(draft, grounding.rewrite, grounding.clean_code)
        limitations = [grounding.rewrite(item) for item in given.limitations]
        current = Grounding(toolbox.evidence, toolbox.aliases)
        current.rewrite(given.current_behavior)
        is_backed = bool(current.citations)
        if not is_backed:
            self._problem(
                "current_behavior cites no evidence. Put an id such as [E7] after each claim."
            )
            self._limit("No source lines back the description of the current behavior.")
        if grounding.problems:
            self._limit("Some citations were missing or did not match the code that was read.")
        problems = (*self._problems, *grounding.problems)
        confidence = one_lower(given.confidence) if problems else given.confidence
        answer = Answer(
            "plan",
            render_plan(plan, {state.repo.repo_id: state.alias for state in self._repos}),
            "low" if self._lost_files or not is_backed else confidence,
            tuple(item for item in (*limitations, *self._limitations) if item),
            stop_reason,
            citations=grounding.citations,
            plan=plan,
        )
        places = {**grounding.places, **self._changed}
        return CheckedPlan(answer, problems[:MAX_PROBLEMS], draft, places, callers)

    def _problem(self, text: str) -> None:
        self._problems[text] = None

    def _limit(self, text: str) -> None:
        self._limitations[text] = None

    # --- What the repos hold ---

    async def _load(self) -> None:
        toolbox = self._toolbox
        files = [file for step in self._given.steps for file in step.files]
        wanted = {path for file in files if (path := _clean_path(file.path))}
        for repo, alias in toolbox.aliases.items():
            catalog = await toolbox.reader.catalog(repo)
            unstored, directories = set(), {"."}
            for row in await list_repo_files(toolbox.pool, repo.repo_id):
                if row["skip_reason"] == "ignored_dir":
                    directories |= {row["path"], *_parents(row["path"])}
                elif row["path"] not in catalog:
                    unstored.add(row["path"])
            for path in (*catalog, *unstored):
                directories |= _parents(path)
            has_tests = any(map(is_test_path, catalog))
            state = _RepoState(repo, alias, catalog, unstored, directories, has_tests)
            self._repos.append(state)
            stored = sorted(wanted & catalog.keys())
            state.texts = await toolbox.reader.load(repo, stored)
            try:
                rows = await symbols_in_files(
                    toolbox.driver, toolbox.database, repo.graph_id, stored
                )
            except Exception as error:
                self._graph_is_down(error)
                continue
            for row in rows:
                state.symbols.setdefault(row["file_path"], []).append(row)

    def _graph_is_down(self, error: Exception) -> None:
        # The error could quote names from the repo, so only its type is logged.
        logger.warning("The plan was checked without the graph: %s", type(error).__name__)
        self._graph_failed = True
        self._limit("What uses the changed code could not be checked.")

    def _find_repo(self, alias: str | None, path: str, where: str) -> _RepoState | None:
        if len(self._repos) == 1:
            return self._repos[0]
        named = [state for state in self._repos if state.alias == alias]
        found = named or [state for state in self._repos if state.has(path)]
        if len(found) == 1:
            return found[0]
        choice = " or ".join(state.alias for state in self._repos)
        self._problem(f"{where}: say which repo {_show(path)} is in: {choice}.")
        return None

    # --- Steps ---

    def _step(self, order: int, step: Any) -> PlanStep:
        files = [self._file(f"Step {order}", file) for file in step.files]
        valid = sorted({number for number in step.depends_on if 1 <= number < order})
        if set(step.depends_on) - set(valid):
            self._problem(f"Step {order} may depend only on earlier steps. Fix the order.")
            self._limit(f"Step {order} named a step that does not come before it.")
        kept = tuple(file for file in files if file is not None)
        return PlanStep(order, step.description, kept, tuple(valid))

    def _file(self, where: str, given: PlanFileArguments) -> PlanFile | None:
        path = _clean_path(given.path)
        if path is None:
            self._problem(f"{where}: {_show(given.path)} is not a path inside the repo.")
            return self._drop(where, given.path)
        state = self._find_repo(given.repo, path, where)
        if state is None:
            return self._drop(where, path)

        action = given.action
        if action == "create" and state.has(path):
            self._problem(f"{where}: {_show(path)} already exists. Use action modify.")
            self._limit(f"{where} planned {_show(path)} as a new file, but it already exists.")
            action = "modify"
        elif action == "create":
            self._check_directory(where, state, path)
        elif not state.has(path):
            self._problem(self._unknown_file(where, state, path))
            return self._drop(where, path)

        symbols: tuple[str, ...] = tuple(given.symbols)
        kept = self._kept_code(where, state, path, given)
        code = self._code(where, path, kept or given.code) if action != "delete" else ""
        is_kept = code in self._earlier_code(state, path).values()
        if action != "create" and state.is_original(path):
            symbols = self._symbols(where, state, path, given.symbols)
            if action == "modify":
                self._note_changes(where, state, path, symbols, code)
            if code:
                self._check_was_read(where, state, path, symbols, ever=is_kept)
        elif action != "create" and path in state.unstored and path not in state.created:
            self._limit(f"The content of {_show(path)} is not stored, so it was not read.")
        is_missing = not (code or given.code or given.code_from_step)
        if action != "delete" and is_missing and path not in state.unstored:
            self._problem(f"{where}: add suggested code for {_show(path)}.")
            self._limit(f"{where} has no suggested code for {_show(path)}.")

        if action == "create":
            state.created.add(path)
            state.deleted.discard(path)
            state.directories |= _parents(path)
        elif action == "delete":
            if state.is_original(path):
                state.removed[path] = None
            state.created.discard(path)
            state.deleted.add(path)
        return PlanFile(state.repo.repo_id, path, action, symbols, code)

    def _earlier_code(self, state: _RepoState, path: str) -> dict[int, str]:
        """Code that the earlier plan suggests for a file, by step."""
        return {
            step.order: file.code
            for step in (self._earlier.steps if self._earlier else ())
            for file in step.files
            if (file.repo_id, file.path) == (state.repo.repo_id, path) and file.code
        }

    def _kept_code(self, where: str, state: _RepoState, path: str, given: PlanFileArguments) -> str:
        number = given.code_from_step
        if number is None or given.code:
            return ""
        code = self._earlier_code(state, path).get(number, "")
        if not code:
            self._problem(
                f"{where}: step {number} of the earlier plan has no code for {_show(path)}. Write "
                "the code instead."
            )
            self._limit(f"{where} has no suggested code for {_show(path)}.")
        return code

    def _drop(self, where: str, path: str) -> None:
        self._lost_files = True
        self._limit(f"{where} named {_show(path)}, which could not be found, so it was removed.")

    def _unknown_file(self, where: str, state: _RepoState, path: str) -> str:
        if path in state.deleted:
            return f"{where}: an earlier step already deletes {_show(path)}."
        similar = similar_paths(path, (*state.catalog, *state.unstored))
        hint = f" Similar paths: {name_list(similar)}." if similar else ""
        return f"{where}: there is no file {_show(path)}. Use action create if it is new.{hint}"

    def _check_directory(self, where: str, state: _RepoState, path: str) -> None:
        parent = PurePosixPath(path).parent
        if not state.directories.isdisjoint({str(parent), str(parent.parent)}):
            return
        if is_test_path(path) and not state.has_tests:
            return
        self._problem(
            f"{where}: {_show(path)} is not near any existing directory. Put it where the repo "
            "keeps similar files."
        )
        self._limit(f"The directory of {_show(path)} does not exist yet.")

    def _code(self, where: str, path: str, code: str) -> str:
        fenced = _FENCED.fullmatch(code)
        code = (fenced[2] if fenced else code).strip("\r\n").rstrip()
        reason = ""
        if len(code) > MAX_FILE_CODE_CHARS:
            reason = f"longer than {MAX_FILE_CODE_CHARS} characters"
        elif self._code_chars + len(code) > MAX_CODE_CHARS:
            reason = f"past the limit of {MAX_CODE_CHARS} characters for the whole plan"
        if reason:
            self._problem(f"{where}: the code for {_show(path)} is {reason}. Show less of it.")
            self._limit(f"The suggested code for {_show(path)} was too long and was left out.")
            return ""
        self._code_chars += len(code)
        return code

    def _symbols(
        self, where: str, state: _RepoState, path: str, names: Iterable[str]
    ) -> tuple[str, ...]:
        """Keep the names that the file holds, in the form the graph uses."""
        rows, text = state.symbols.get(path, []), state.texts.get(path)
        found: dict[str, None] = {}
        for name in names:
            name = name.removeprefix(f"{path}::")
            match = _match(name, path, rows)
            if match is not None:
                found[match["qualified_name"].removeprefix(f"{path}::")] = None
            elif text and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text.content):
                # Constants, associations, and routes have no node of their own.
                found[name] = None
            else:
                known = name_list(row["qualified_name"].removeprefix(f"{path}::") for row in rows)
                hint = f" It has: {known}." if known else ""
                self._problem(f"{where}: {_show(name)} is not in {_show(path)}.{hint}")
                self._limit(f"{where} named {_show(name)}, which is not in {_show(path)}.")
        return tuple(found)

    def _note_changes(
        self, where: str, state: _RepoState, path: str, symbols: Sequence[str], code: str
    ) -> None:
        """Remember what changes, with functions that the code redefines but no one named."""
        rows = state.symbols.get(path, [])
        names = [*symbols, *_defined_in(path, code)]
        for row in (_match(name, path, rows) for name in dict.fromkeys(names)):
            if row is None or row["qualified_name"] in state.changed:
                continue
            state.changed[row["qualified_name"]] = None
            name = row["qualified_name"].removeprefix(f"{path}::")
            evidence = Evidence("", state.repo, path, row["start_line"], row["end_line"], name)
            title = f"{where} changes {safe_name(name)},"
            self._changed[title] = Place(evidence, row["start_line"], row["end_line"])

    def _check_was_read(
        self, where: str, state: _RepoState, path: str, symbols: Sequence[str], *, ever: bool
    ) -> None:
        """New code needs a look at the file in this turn. Kept code may rely on an earlier one."""
        read = self._toolbox.evidence.lines_read(state.repo, path, ever=ever)
        rows = [_match(name, path, state.symbols.get(path, [])) for name in symbols]
        unread = [
            row["qualified_name"].removeprefix(f"{path}::")
            for row in rows
            if row and read.isdisjoint(range(row["start_line"], row["end_line"] + 1))
        ]
        if len(read) >= min(MIN_LINES_READ, state.catalog[path].line_count) and not unread:
            return
        what = f"{name_list(unread)} in {_show(path)}" if unread else _show(path)
        if self._can_read:
            self._problem(f"{where}: read {what} before you suggest code for it.")
        self._limit(f"The code for {what} was suggested without reading the current code.")

    # --- Impact and callers ---

    def _impact(self) -> list[Impact]:
        found = []
        for item in self._given.impact:
            path = _clean_path(item.path)
            state = self._find_repo(item.repo, path, "impact") if path else None
            if path and state and (state.has(path) or path in state.deleted):
                found.append(Impact(state.repo.repo_id, path, item.effect))
                continue
            if state is not None and path:
                self._problem(self._unknown_file("impact", state, path))
            elif path is None:
                self._problem(f"impact: {_show(item.path)} is not a path inside the repo.")
            self._limit(f"The impact named {_show(item.path)}, which could not be found.")
        return found

    async def _callers(
        self, steps: Sequence[PlanStep], impact: Sequence[Impact]
    ) -> tuple[list[Impact], list[str], tuple[str, ...]]:
        """Impact for confirmed callers the plan misses, risks for guessed ones, and all of them."""
        covered = {(file.repo_id, file.path) for step in steps for file in step.files}
        covered |= {(item.repo_id, item.path) for item in impact}
        missed: list[Impact] = []
        guessed: list[str] = []
        listed: list[str] = []
        named: list[str] = []
        for state in self._repos:
            repo_id = state.repo.repo_id
            by_path: dict[str, list[Caller]] = {}
            for caller in await self._find_callers(state):
                by_path.setdefault(caller.path, []).append(caller)
            for path, callers in by_path.items():
                place = f"[{state.alias}] " if len(self._repos) > 1 else ""
                place += _show(path)
                exact = [caller for caller in callers if caller.is_exact]
                if exact:
                    listed.append(f"{place} uses {_uses(exact)}")
                else:
                    listed.append(f"{place} may use {_uses(callers)}, guessed from names")
                if (repo_id, path) in covered:
                    continue
                if exact:
                    named.append(f"{place} uses {_uses(exact)}")
                    effect = f"Uses {_uses(exact)}. It was not examined."
                    missed.append(Impact(repo_id, path, effect, examined=False))
                elif not any(path in risk for risk in self._given.risks):
                    guessed.append(
                        f"{place} may use {_uses(callers)}. This link was guessed from names."
                    )
        if named:
            more = len(named) - MAX_NAMED_CALLERS
            rest = f"; and {more} more files" if more > 0 else ""
            self._problem(
                "The plan leaves out files that use what it changes. Add each to a step, or to "
                "impact with what happens to it or why no change is needed: "
                f"{'; '.join(named[:MAX_NAMED_CALLERS])}{rest}."
            )
            self._limit("Some files that use the changed code were not examined. See Impact.")
        if len(guessed) > MAX_NAMED_CALLERS:
            more = len(guessed) - MAX_NAMED_CALLERS
            guessed = [
                *guessed[:MAX_NAMED_CALLERS],
                f"{more} more files may use the changed code. These links were guessed too.",
            ]
        return missed, guessed, tuple(listed)

    async def _find_callers(self, state: _RepoState) -> list[Caller]:
        """Uses in other files, confirmed ones first."""
        if self._graph_failed:
            return []
        # Only code has a place in the graph. A view or partial is used as a whole file.
        files = [path for path in state.removed if state.catalog[path].kind == "code"]
        rows = [row for path in files for row in state.symbols.get(path, [])]
        removed = [*files, *(row["qualified_name"] for row in rows)]
        found: list[Caller] = []
        for names, is_removed in ((list(state.changed), False), (removed, True)):
            if not names:
                continue
            try:
                callers, is_cut = await find_callers(
                    self._toolbox.driver,
                    self._toolbox.database,
                    state.repo,
                    names,
                    include_imports=is_removed,
                )
            except Exception as error:
                self._graph_is_down(error)
                return found
            if is_cut:
                self._limit("The changed code has more users than could be listed.")
            found += [item for item in callers if not item.target.startswith(f"{item.path}::")]
        return found


def _clean_path(path: str) -> str | None:
    """The path in the form the repo stores, or None if it points outside the repo."""
    path = path.replace("\\", "/")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if path.startswith("/") or not parts or ".." in parts or ":" in parts[0]:
        return None
    return "/".join(parts)


def _parents(path: str) -> set[str]:
    return {str(parent) for parent in PurePosixPath(path).parents}


def _match(name: str, path: str, rows: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Find a symbol by its full name, or by its last part if only one symbol ends like that."""
    exact = [row for row in rows if row["qualified_name"] == f"{path}::{name}"]
    if exact:
        return exact[0]
    # Ruby writes `Job#publish!`, and `self.call` for what the graph names `Notifier.call`.
    name = name.replace("#", ".").removeprefix("self.").rstrip("()")
    ends = [row for row in rows if row["qualified_name"].endswith((f"::{name}", f".{name}"))]
    return ends[0] if len({row["qualified_name"] for row in ends}) == 1 else None


def _defined_in(path: str, code: str) -> list[str]:
    """Names of the functions and methods that suggested code defines."""
    language = detect_language(path)
    if not code or language is None:
        return []
    names: list[str] = []
    # A method cut out of its class only parses in some languages.
    for source in (code, f"class Snippet {{\n{code}\n}}"):
        for symbol in parse_file("", path, source, language).symbols:
            if symbol.kind in ("Function", "Method"):
                names.append(symbol.qualified_name.removeprefix(f"{path}::"))
        if names:
            break
    return [name.removeprefix("Snippet.") for name in names]


def _uses(callers: Sequence[Caller]) -> str:
    """Such as `Notifier.call (line 17)`."""
    lines: dict[str, set[int]] = {}
    for caller in callers:
        lines.setdefault(caller.target.rpartition("::")[2], set()).update(
            [caller.line] if caller.line else []
        )
    return name_list(
        f"{target} (line{'s' if len(found) > 1 else ''} {', '.join(map(str, sorted(found)[:5]))})"
        if found
        else target
        for target, found in lines.items()
    )


def _show(name: str) -> str:
    return clip(safe_name(name), 200)
