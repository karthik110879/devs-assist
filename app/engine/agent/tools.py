"""The read-only tools a model can call, and the toolbox that runs them."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Annotated, Any, Literal

from asyncpg import Pool
from neo4j import AsyncDriver
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from app.connectors.llm.base import Tool, ToolCall, ToolResult
from app.engine.agent.evidence import EvidenceRegistry
from app.engine.agent.render import (
    Page,
    clip,
    name_list,
    render_files,
    render_grep,
    render_hits,
    render_lines,
    render_overview,
    render_path,
    render_references,
    render_symbols,
    render_walk,
    safe_name,
)
from app.engine.embed.model import Embedder
from app.engine.graph.schema import SYMBOL_LABELS
from app.engine.graph.terms import lucene_terms
from app.engine.graph.writer import EDGE_KINDS
from app.engine.retrieval.errors import (
    InvalidPattern,
    PathNotFound,
    RetrievalTimeout,
    SymbolNotFound,
)
from app.engine.retrieval.graph import (
    DEFAULT_EDGES,
    MAX_HOPS,
    MAX_PATH_HOPS,
    Direction,
    GraphNode,
    explore,
    find_path,
)
from app.engine.retrieval.overview import repo_overview
from app.engine.retrieval.references import find_references
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.search import SymbolMatch, find_symbol, hybrid_search
from app.engine.retrieval.source import (
    MAX_PATTERN_CHARS,
    MAX_READ_LINES,
    SourceLines,
    SourceReader,
    SourceText,
    grep,
    list_files,
    read_lines,
    select_paths,
)

logger = logging.getLogger(__name__)

# Limits, kept together so the evaluation can tune them.
RESULT_CHARS = 12_000
READ_CHARS = 20_000
ERROR_CHARS = 2_000
SUMMARY_CHARS = 200
# The first search also loads the embedding model, which took 15 s when measured.
CALL_TIMEOUT_SECONDS = 30.0
MAX_READ_SYMBOLS = 10
MAX_START_SYMBOLS = 5
MAX_NOTES = 20
MAX_NOTE_CHARS = 500
FILES_PER_PAGE = 100
GREP_MATCHES = 100
SEARCH_HITS = 10
SYMBOL_MATCHES = 20
REFERENCES = 50

_ALIAS_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
# What the JSON Schemas may contain. Every provider accepts these, and the rest is checked here.
_SCHEMA_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "description",
        "enum",
        "items",
        "maximum",
        "minimum",
        "properties",
        "required",
        "type",
    }
)


class ToolInputError(Exception):
    """The call cannot work as written. The message tells the model what to change."""


def _as_list(value: object) -> object:
    return [value] if isinstance(value, str) else value


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Names = Annotated[list[Name], BeforeValidator(_as_list)]
NoteLines = Annotated[
    list[Annotated[str, StringConstraints(max_length=MAX_NOTE_CHARS)]], BeforeValidator(_as_list)
]
Kinds = Annotated[list[Literal[SYMBOL_LABELS]], BeforeValidator(_as_list)]
Edges = Annotated[list[Literal[EDGE_KINDS]], BeforeValidator(_as_list)]
OptionalName = Name | SkipJsonSchema[None]
Line = Annotated[int, Field(ge=1)]
OptionalLine = Line | SkipJsonSchema[None]

_PATH = "Directory or glob, such as app/models or **/*.rb. Leave out for the whole repo."
_KINDS = (
    "Only these kinds. Class also covers modules, interfaces, types, and enums. "
    "Leave out for all kinds."
)
_SYMBOL = "path/to/file.rb::Class.method, Class.method, or a bare name if only one symbol has it"


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepoOverviewArguments(_Arguments):
    directory: OptionalName = Field(
        default=None, description="Describe only this directory. Leave out for the whole repo."
    )


class ListFilesArguments(_Arguments):
    pattern: OptionalName = Field(default=None, description=_PATH)
    offset: int = Field(
        default=0, ge=0, description="Skip this many files. Use the value a cut result gives you."
    )


class SearchCodeArguments(_Arguments):
    query: Name = Field(description="What to find, in plain words, code names, or both")
    path: OptionalName = Field(default=None, description=_PATH)
    kinds: Kinds = Field(default=[], description=_KINDS)


class GrepCodeArguments(_Arguments):
    pattern: Annotated[str, StringConstraints(min_length=1, max_length=MAX_PATTERN_CHARS)] = Field(
        description="Text to find. It is matched literally unless is_regex is true."
    )
    is_regex: bool = Field(default=False, description="Treat the pattern as a regular expression")
    ignore_case: bool = Field(default=False, description="Match upper and lower case alike")
    path: OptionalName = Field(default=None, description=_PATH)


class FindSymbolArguments(_Arguments):
    name: Name = Field(description="Class.method, path/to/file.rb::Class.method, or a bare name")
    kinds: Kinds = Field(default=[], description=_KINDS)


class ReadCodeArguments(_Arguments):
    symbols: Names = Field(
        default=[],
        max_length=MAX_READ_SYMBOLS,
        description=f"Up to {MAX_READ_SYMBOLS} symbols to read in full. Each is {_SYMBOL}. "
        "Do not combine with path.",
    )
    path: OptionalName = Field(
        default=None, description="One file to read. Do not combine with symbols."
    )
    start_line: OptionalLine = Field(
        default=None, description="First line, with path only. Leave out to start at line 1."
    )
    end_line: OptionalLine = Field(
        default=None, description="Last line, with path only. Leave out to read to the end."
    )

    @model_validator(mode="after")
    def _one_target(self) -> "ReadCodeArguments":
        if bool(self.symbols) == (self.path is not None):
            raise ValueError("Pass either symbols or path")
        if self.symbols and (self.start_line or self.end_line):
            raise ValueError("start_line and end_line only work with path")
        return self


class ExploreGraphArguments(_Arguments):
    symbols: Names = Field(
        min_length=1,
        max_length=MAX_START_SYMBOLS,
        description=f"1 to {MAX_START_SYMBOLS} symbols or file paths to start from. "
        f"Each symbol is {_SYMBOL}.",
    )
    direction: Direction = Field(
        default="out",
        description="out: what the symbol uses (default). in: what uses it. both: both ways.",
    )
    hops: int = Field(
        default=1, ge=1, le=MAX_HOPS, description="How many links to follow. The default is 1."
    )
    edge_types: Edges = Field(
        default=[],
        description=f"Only these links. The default is {', '.join(DEFAULT_EDGES)}. REFERENCES "
        "covers framework wiring such as routes, callbacks, views, and components.",
    )
    target: OptionalName = Field(
        default=None,
        description="Find the shortest path from the one start symbol to this symbol instead. "
        "direction, hops, and edge_types are then ignored.",
    )

    @model_validator(mode="after")
    def _one_start(self) -> "ExploreGraphArguments":
        if self.target is not None and len(self.symbols) != 1:
            raise ValueError("A path to a target needs exactly one start symbol")
        return self


class FindReferencesArguments(_Arguments):
    symbol: Name = Field(description=_SYMBOL)


class UpdateNotesArguments(_Arguments):
    todo: NoteLines = Field(
        max_length=MAX_NOTES,
        description=f"What is still open, up to {MAX_NOTES} short items. May be empty.",
    )
    findings: NoteLines = Field(
        max_length=MAX_NOTES,
        description=f"What you have established, up to {MAX_NOTES} short items, each with its "
        "evidence ids. May be empty.",
    )


@dataclass(frozen=True)
class Notes:
    """The model's own working notes. They outlive the history they came from."""

    todo: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolOutcome:
    """`repeated` means the model already had this result. `summary` is one line for people."""

    result: ToolResult
    summary: str
    repeated: bool = False
    new_evidence: int = 0


Handler = Callable[[Page, tuple[PinnedRepo, ...], Any], Awaitable[str]]


@dataclass(frozen=True)
class _ToolSpec:
    definition: Tool
    arguments: type[BaseModel]
    handler: Handler | None  # None for update_notes, which looks nothing up.
    limit: int


class Toolbox:
    """Runs tool calls for one query. The repos are fixed here, so no call can reach others."""

    def __init__(
        self,
        repos: Sequence[PinnedRepo],
        *,
        reader: SourceReader,
        pool: Pool | None,
        driver: AsyncDriver | None,
        database: str,
        model_name: str,
        dimensions: int,
        embedder: Embedder | None = None,
    ) -> None:
        self.evidence = EvidenceRegistry()
        self.notes = Notes()
        self._repos = {alias: repo for alias, repo in zip(_aliases(repos), repos, strict=True)}
        self._reader = reader
        self._pool = pool
        self._driver = driver
        self._database = database
        self._model_name = model_name
        self._dimensions = dimensions
        self._embedder = embedder
        self._specs = {spec.definition.name: spec for spec in self._build_specs()}
        self._saved: dict[tuple[str, str], ToolOutcome] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    @property
    def definitions(self) -> list[Tool]:
        return [spec.definition for spec in self._specs.values()]

    async def run(self, call: ToolCall) -> ToolOutcome:
        """Answer one call. Only cancellation is raised; every failure becomes a result."""
        try:
            spec, arguments = self._read_call(call)
        except ToolInputError as error:
            return _failed(call, str(error))
        if isinstance(arguments, UpdateNotesArguments):
            return self._update_notes(call, arguments)
        key = (call.name, arguments.model_dump_json())
        # An identical call in the same turn waits here, and then finds the saved result.
        async with self._locks.setdefault(key, asyncio.Lock()):
            saved = self._saved.get(key)
            if saved is not None:
                return _repeat(call, saved)
            outcome, keep = await self._execute(call, spec, arguments)
            if keep:
                self._saved[key] = outcome
            return outcome

    async def _execute(
        self, call: ToolCall, spec: _ToolSpec, arguments: BaseModel
    ) -> tuple[ToolOutcome, bool]:
        """Run the tool. The second value says whether the same call would end the same way."""
        aliases = {repo: alias for alias, repo in self._repos.items()}
        assert spec.handler is not None
        page = Page(self.evidence, spec.limit, aliases)
        alias = getattr(arguments, "repo", None)
        repos = tuple(self._repos.values()) if alias is None else (self._repos[alias],)
        if alias is not None:
            page.add(f"Repo: {alias}")
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                summary = await spec.handler(page, repos, arguments)
        except ToolInputError as error:
            return _failed(call, str(error)), True
        except (InvalidPattern, PathNotFound, SymbolNotFound) as error:
            return _failed(call, safe_name(error)), True
        except RetrievalTimeout as error:
            return _failed(call, safe_name(error)), False
        except TimeoutError:
            return _failed(call, "This took too long. Narrow the request or try again."), False
        except Exception as error:
            # The error or its traceback could quote source text, so only its type is logged.
            logger.warning("Tool %s failed: %s", call.name, type(error).__name__)
            return _failed(call, "This tool is temporarily unavailable. Try another one."), False
        result = ToolResult(call.id, call.name, page.text)
        summary = clip(safe_name(summary), SUMMARY_CHARS)
        return ToolOutcome(result, summary, new_evidence=page.new_evidence), True

    def _read_call(self, call: ToolCall) -> tuple[_ToolSpec, BaseModel]:
        spec = self._specs.get(call.name)
        if spec is None:
            raise ToolInputError(f"There is no such tool. Use one of: {', '.join(self._specs)}")
        if call.error is not None:
            raise ToolInputError(call.error)
        # Models often send null for an argument they mean to leave out.
        given = {key: value for key, value in call.arguments.items() if value is not None}
        try:
            return spec, spec.arguments.model_validate(given)
        except ValidationError as error:
            raise ToolInputError(_explain(error, spec.arguments)) from None

    def _build_specs(self) -> list[_ToolSpec]:
        return [
            self._spec(
                "repo_overview",
                "Describe a repo: languages, frameworks, entry points, directories, dependencies, "
                "and the most linked symbols. Use it first when you do not know the repo, or to "
                "see one directory. It also lists file types that are not stored, which no tool "
                "can see. It shows no code.",
                RepoOverviewArguments,
                self._repo_overview,
            ),
            self._spec(
                "list_files",
                "List stored files with their language and length. Use it to see what a directory "
                "holds or to check that a file exists. To find files by content, use search_code "
                "or grep_code.",
                ListFilesArguments,
                self._list_files,
            ),
            self._spec(
                "search_code",
                "Search by meaning and by words, and get the best symbols and files with a short "
                "preview. Use it when you can describe the code but do not know its name. For an "
                "exact string use grep_code, and for a known name use find_symbol. It returns the "
                f"top {SEARCH_HITS} only, so a missing result does not prove that code is absent.",
                SearchCodeArguments,
                self._search_code,
                repo="optional",
            ),
            self._spec(
                "grep_code",
                "Find every line that contains a text or matches a regex. Use it for exact "
                "strings, error messages, config keys, and to confirm that something is absent. "
                "It also covers docs and config. Results name the symbol around each line.",
                GrepCodeArguments,
                self._grep_code,
            ),
            self._spec(
                "find_symbol",
                "Find where a class, function, method, or file is defined, exact names first. Use "
                "it when you know the name and need its full path::Symbol form. It shows only the "
                "first line of each definition; use read_code for the body.",
                FindSymbolArguments,
                self._find_symbol,
            ),
            self._spec(
                "read_code",
                "Read numbered source lines, either whole symbols or a line range of one file. "
                "Read code before you make claims about it, because search results show only a "
                f"few lines. One call returns at most {MAX_READ_LINES} lines, so ask for several "
                "related symbols together and prefer symbols over whole files.",
                ReadCodeArguments,
                self._read_code,
                limit=READ_CHARS,
            ),
            self._spec(
                "explore_graph",
                "Follow links between symbols: calls, inheritance, imports, and framework wiring "
                "such as routes, callbacks, views, and components. Use it to trace a flow or, with "
                "target, to see how two symbols connect. Links marked heuristic are guesses, so "
                "confirm them by reading. Dynamic calls are missing, so no link does not prove "
                "that there is no use.",
                ExploreGraphArguments,
                self._explore_graph,
            ),
            self._spec(
                "find_references",
                "List everything that uses one symbol: links from the graph, then lines with the "
                "same word that the graph missed. Use it for questions such as who calls this or "
                "what breaks if it changes. Prefer it to explore_graph for direct uses, because "
                "it also catches uses the graph cannot see.",
                FindReferencesArguments,
                self._find_references,
            ),
            self._spec(
                "update_notes",
                "Save what you found and what is still open. Use it in long investigations, "
                "because older tool results may be dropped while notes are kept. Each call "
                "replaces the earlier notes, so repeat what you still need.",
                UpdateNotesArguments,
                None,
                repo="none",
            ),
        ]

    def _spec(
        self,
        name: str,
        description: str,
        arguments: type[BaseModel],
        handler: Handler | None,
        *,
        repo: Literal["required", "optional", "none"] = "required",
        limit: int = RESULT_CHARS,
    ) -> _ToolSpec:
        # With one repo there is nothing to choose, so the model never sees the argument.
        if len(self._repos) > 1 and repo != "none":
            choice = Literal[tuple(self._repos)]
            described = "Which repo to use"
            if repo == "optional":
                choice = choice | SkipJsonSchema[None]
                described = "Which repo to search. Leave out to search all of them."
            default = ... if repo == "required" else None
            field = (choice, Field(default, description=described))
            arguments = create_model(arguments.__name__, __base__=arguments, repo=field)
        definition = Tool(name, description, _schema(arguments.model_json_schema()))
        return _ToolSpec(definition, arguments, handler, limit)

    async def _repo_overview(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: RepoOverviewArguments
    ) -> str:
        (repo,) = repos
        await self._count_files(repos, arguments.directory)
        overview = await repo_overview(
            self._reader, self._pool, self._driver, self._database, repo, arguments.directory
        )
        catalog = await self._reader.catalog(repo)
        render_overview(page, overview, {path: item.line_count for path, item in catalog.items()})
        return f"Looked at the structure of {arguments.directory or repo.name}"

    async def _list_files(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: ListFilesArguments
    ) -> str:
        (repo,) = repos
        total = await self._count_files(repos, arguments.pattern)
        if arguments.offset >= total:
            raise ToolInputError(f"offset: only {total} files match")
        listing = await list_files(
            self._reader, repo, arguments.pattern, offset=arguments.offset, limit=FILES_PER_PAGE
        )
        shown = render_files(page, listing, arguments.offset)
        return f"Listed {shown} of {total} files in {arguments.pattern or repo.name}"

    async def _search_code(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: SearchCodeArguments
    ) -> str:
        if not lucene_terms(arguments.query):
            raise ToolInputError("query: there is no searchable word in it")
        total = await self._count_files(repos, arguments.path)
        found = await hybrid_search(
            self._reader,
            self._driver,
            self._database,
            repos,
            arguments.query,
            model_name=self._model_name,
            dimensions=self._dimensions,
            embedder=self._embedder,
            path=arguments.path,
            kinds=arguments.kinds or None,
            limit=SEARCH_HITS,
        )
        page.add(f"{len(found.hits)} results from {total} files")
        render_hits(page, found.hits)
        if not found.hits:
            page.note("Nothing matched. Try other words, or grep_code for an exact string.")
        if not found.vectors_used:
            page.note("Search by meaning is unavailable now, so only words were matched.")
        return f'Searched for "{arguments.query}": {len(found.hits)} results'

    async def _grep_code(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: GrepCodeArguments
    ) -> str:
        (repo,) = repos
        total = await self._count_files(repos, arguments.path)
        found = await grep(
            self._reader,
            self._driver,
            self._database,
            repo,
            arguments.pattern,
            is_regex=arguments.is_regex,
            ignore_case=arguments.ignore_case,
            path=arguments.path,
            limit=GREP_MATCHES,
        )
        count = f"{len(found.matches)}{' or more' if found.truncated else ''}"
        page.add(f"{count} matching lines in {total} files searched")
        render_grep(page, repo, found)
        if found.truncated:
            page.note(f"Stopped after {GREP_MATCHES} matches. Narrow the pattern or path.")
        if not found.matches:
            how = "a regex" if arguments.is_regex else "literal text"
            case = "ignored" if arguments.ignore_case else "respected"
            page.note(f"The pattern was used as {how}, with case {case}.")
        return f'Searched the text for "{arguments.pattern}": {count} matches'

    async def _find_symbol(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: FindSymbolArguments
    ) -> str:
        (repo,) = repos
        matches = await find_symbol(
            self._driver,
            self._database,
            repo,
            arguments.name,
            kinds=arguments.kinds or SYMBOL_LABELS,
            limit=SYMBOL_MATCHES + 1,
        )
        shown = matches[:SYMBOL_MATCHES]
        texts = await self._reader.load(repo, [match.path for match in shown])
        if not shown:
            page.add(f"No symbol has this name or a similar one in {repo.name}")
            page.note("Try grep_code. Docs, config, and generated methods have no symbols.")
        render_symbols(page, repo, shown, texts)
        if len(matches) > SYMBOL_MATCHES:
            page.note(f"Only the first {SYMBOL_MATCHES} are listed. Use a longer name.")
        exact = sum(match.exact for match in shown)
        return f"Looked up {arguments.name}: {exact} exact matches"

    async def _read_code(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: ReadCodeArguments
    ) -> str:
        (repo,) = repos
        if arguments.path is not None:
            path = arguments.path.removeprefix("./").lstrip("/")
            targets = [(path, None, arguments.start_line or 1, arguments.end_line)]
        else:
            targets = await self._ranges(repo, arguments.symbols)
        # Read everything before showing any of it, so a failed call leaves no evidence behind.
        found: list[SourceLines] = []
        lines_left = MAX_READ_LINES
        for path, _, start, end in targets:
            if lines_left < 1:
                break
            try:
                part = await read_lines(self._reader, repo, path, start, end, max_lines=lines_left)
            except ValueError as error:
                raise ToolInputError(safe_name(error)) from None
            found.append(part)
            lines_left -= len(part.lines)

        read: list[str] = []
        for (path, symbol, _, end), part in zip(targets, found, strict=False):
            if page.room < 200:
                break
            read.append(symbol or path)
            if not part.lines:
                page.add(f"- {safe_name(path)} is empty")
                continue
            last = render_lines(page, repo, part, symbol)
            wanted = part.line_count if end is None else min(end, part.line_count)
            if last < wanted:
                page.note(
                    f"{safe_name(path)} continues. Read it with path, start_line={last + 1}, "
                    f"end_line={wanted}."
                )
        rest = [symbol or path for path, symbol, _, _ in targets[len(read) :]]
        if rest:
            page.note(f"Not shown, ask again: {name_list(rest, MAX_READ_SYMBOLS)}")
        return f"Read {name_list(read, 3)}"

    async def _explore_graph(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: ExploreGraphArguments
    ) -> str:
        (repo,) = repos
        starts = [match.name for match in await self._resolve_all(repo, arguments.symbols)]
        if arguments.target is not None:
            return await self._connect(page, repo, starts[0], arguments.target)
        walk = await explore(
            self._driver,
            self._database,
            repo,
            starts,
            direction=arguments.direction,
            hops=arguments.hops,
            edge_kinds=arguments.edge_types or DEFAULT_EDGES,
        )
        render_walk(
            page,
            repo,
            walk,
            starts,
            arguments.hops,
            await self._texts(repo, walk.nodes),
            show_unresolved=arguments.direction != "in",
        )
        return f"Followed links from {name_list(starts, 3)}: {len(walk.nodes)} symbols"

    async def _connect(self, page: Page, repo: PinnedRepo, start: str, target: str) -> str:
        (found,) = await self._resolve_all(repo, [target])
        end = found.name
        if start == end:
            raise ToolInputError("target: this is the start symbol; name a different one")
        path = await find_path(self._driver, self._database, repo, start, end)
        ends = f"{safe_name(start)} to {safe_name(end)}"
        summary = f"Looked for a path from {start} to {end}"
        if path is None:
            page.add(f"No path of up to {MAX_PATH_HOPS} links from {ends}, or back")
            page.note("Dynamic calls are not in the graph. Try find_references or grep_code.")
            return f"{summary}: none"
        if path.backward:
            page.add(f"No path from {ends}, but there is one the other way:")
        render_path(page, repo, path, await self._texts(repo, path.nodes))
        return f"{summary}: found, length {len(path.edges)}"

    async def _find_references(
        self, page: Page, repos: tuple[PinnedRepo, ...], arguments: FindReferencesArguments
    ) -> str:
        (repo,) = repos
        (match,) = await self._resolve_all(repo, [arguments.symbol])
        found = await find_references(
            self._reader, self._driver, self._database, repo, match.name, limit=REFERENCES
        )
        count = f"{len(found.references)}{' or more' if found.truncated else ''}"
        page.add(f"{count} uses of {safe_name(match.name)}")
        render_references(page, repo, match.name, found)
        if found.truncated:
            page.note("There are more uses. Use grep_code with a path to see the rest.")
        if not found.references:
            page.note("Code can still reach it through a name built at run time.")
        return f"Looked for uses of {match.name}: {count}"

    def _update_notes(self, call: ToolCall, arguments: UpdateNotesArguments) -> ToolOutcome:
        notes = Notes(tuple(arguments.todo), tuple(arguments.findings))
        repeated, self.notes = notes == self.notes, notes
        text = f"Notes saved. Open: {len(notes.todo)}. Findings: {len(notes.findings)}."
        return ToolOutcome(ToolResult(call.id, call.name, text), "Updated notes", repeated)

    async def _count_files(self, repos: Sequence[PinnedRepo], path: str | None) -> int:
        """Count the files a path filter leaves. None is an error, so a typo is not an absence."""
        catalogs = [await self._reader.catalog(repo) for repo in repos]
        total = sum(len(select_paths(catalog, path)) for catalog in catalogs)
        if path is not None and not total:
            raise ToolInputError(
                f"No stored file matches {safe_name(path)}. Check the path with list_files, or "
                "see repo_overview for file types that are not stored."
            )
        return total

    async def _resolve_all(self, repo: PinnedRepo, names: Sequence[str]) -> list[SymbolMatch]:
        found = await asyncio.gather(*(self._resolve(repo, name) for name in names))
        return list({match.name: match for match in found}.values())

    async def _resolve(self, repo: PinnedRepo, name: str) -> SymbolMatch:
        """Find the one symbol a name stands for."""
        matches = await find_symbol(self._driver, self._database, repo, name, limit=50)
        exact = [match for match in matches if match.exact]
        same = [match for match in exact if match.name == name]
        if same or len(exact) == 1:
            return (same or exact)[0]
        shown = safe_name(name)
        if exact:
            raise ToolInputError(
                f"{shown} is the name of {len(exact)} symbols. Use one of these full names: "
                f"{name_list((match.name for match in exact), 10)}"
            )
        if name in await self._reader.catalog(repo):
            raise ToolInputError(f"{shown} has no links in the graph. Use read_code or grep_code.")
        similar = name_list(match.name for match in matches)
        hint = f"Similar names: {similar}" if matches else "Try search_code or grep_code."
        raise ToolInputError(f"No symbol is named {shown}. {hint}")

    async def _ranges(
        self, repo: PinnedRepo, names: Sequence[str]
    ) -> list[tuple[str, str | None, int, int | None]]:
        """Turn symbols into (path, symbol, first line, last line)."""
        catalog = await self._reader.catalog(repo)
        ranges: dict[str, tuple[str, str | None, int, int | None]] = {}
        for name in names:
            if name in catalog:
                ranges[name] = (name, None, 1, None)
                continue
            match = await self._resolve(repo, name)
            if match.kind == "File":
                ranges[match.path] = (match.path, None, 1, None)
            else:
                ranges[match.name] = (match.path, match.name, match.start_line or 1, match.end_line)
        return list(ranges.values())

    async def _texts(self, repo: PinnedRepo, nodes: Sequence[GraphNode]) -> dict[str, SourceText]:
        return await self._reader.load(repo, [node.path for node in nodes if node.path])


def _aliases(repos: Sequence[PinnedRepo]) -> list[str]:
    """Short names for the repos. The model never sees their ids."""
    names = [_ALIAS_UNSAFE.sub("-", repo.name).strip("-.")[:40] or "repo" for repo in repos]
    if len({name.lower() for name in names}) == len(names):
        return names
    return [f"{name}-{number}" for number, name in enumerate(names, start=1)]


def _schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in schema.items() if key in _SCHEMA_KEYWORDS}
    if "properties" in kept:
        kept["properties"] = {name: _schema(item) for name, item in kept["properties"].items()}
    if "items" in kept:
        kept["items"] = _schema(kept["items"])
    return kept


def _explain(error: ValidationError, arguments: type[BaseModel]) -> str:
    fields = arguments.model_fields
    problems: dict[str, None] = {}
    for item in error.errors(include_url=False, include_input=False, include_context=False):
        # Optional arguments also report that the value is not None, which helps nobody.
        if item["type"] == "none_required":
            continue
        place = ".".join(str(part) for part in item["loc"] if part in fields or part in range(1000))
        if item["type"] == "extra_forbidden":
            name = clip(safe_name(item["loc"][0]), 50)
            problems[f"{name} is not an argument here; use {', '.join(fields)}"] = None
        else:
            message = item["msg"].removeprefix("Value error, ")
            problems[f"{place}: {message}" if place else message] = None
    return "; ".join(list(problems)[:5])


def _failed(call: ToolCall, message: str) -> ToolOutcome:
    text = clip(message, ERROR_CHARS)
    result = ToolResult(call.id, call.name, text, is_error=True)
    return ToolOutcome(result, clip(safe_name(f"{call.name} failed: {text}"), SUMMARY_CHARS))


def _repeat(call: ToolCall, saved: ToolOutcome) -> ToolOutcome:
    note = "Note: you already made this exact call, and this is its saved result.\n"
    result = replace(saved.result, call_id=call.id, content=note + saved.result.content)
    return replace(saved, result=result, repeated=True, new_evidence=0)
