"""Read, list, and grep the stored text of pinned repos."""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from functools import cached_property
from itertools import batched
from pathlib import PurePosixPath
from typing import Any

import regex
from asyncpg import Pool
from neo4j import AsyncDriver
from pathspec import GitIgnoreSpec

from app.engine.graph.terms import expand_text
from app.engine.retrieval.errors import InvalidPattern, PathNotFound, RetrievalTimeout
from app.engine.retrieval.index import symbols_in_files
from app.engine.retrieval.scope import PinnedRepo
from app.engine.store.sources import get_repo_sources, list_repo_sources

CACHE_MAX_CHARS = 64_000_000
CACHE_MAX_CATALOGS = 16
LOAD_BATCH = 100
MAX_READ_LINES = 400
MAX_READ_CHARS = 40_000
MAX_LINE_CHARS = 300
MAX_PATTERN_CHARS = 500
MAX_NESTED_REPEATS = 1_000
GREP_TIMEOUT_SECONDS = 5.0

_REPEAT = regex.compile(r"\{(\d*)(,?)\d*\}")
_UNSUPPORTED_FLAGS = regex.compile(r"\(\?[A-Za-z0-9]*(?:x|V1)")


@dataclass(frozen=True)
class SourceEntry:
    path: str
    kind: str
    language: str
    line_count: int


@dataclass(frozen=True)
class SourceText:
    path: str
    kind: str
    language: str
    line_count: int
    content: str

    @cached_property
    def lines(self) -> list[str]:
        return self.content.removesuffix("\n").split("\n") if self.content else []

    @cached_property
    def words(self) -> frozenset[str]:
        return frozenset(expand_text(self.content).lower().split())


@dataclass(frozen=True)
class SourceLines:
    path: str
    language: str
    start_line: int
    end_line: int
    line_count: int
    lines: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class FileListing:
    files: tuple[SourceEntry, ...]
    total: int
    next_offset: int | None


@dataclass(frozen=True)
class GrepMatch:
    path: str
    line: int
    text: str
    symbol: str | None


@dataclass(frozen=True)
class GrepResult:
    matches: tuple[GrepMatch, ...]
    truncated: bool


class SourceReader:
    """Loads stored files and keeps recent ones in memory.

    Entries are keyed by the pinned ingest, so text from before a re-ingest is never served after.
    """

    def __init__(self, pool: Pool | None, max_chars: int = CACHE_MAX_CHARS) -> None:
        self._pool = pool
        self._max_chars = max_chars
        self._chars = 0
        self._texts: OrderedDict[tuple[PinnedRepo, str], SourceText] = OrderedDict()
        self._catalogs: OrderedDict[PinnedRepo, dict[str, SourceEntry]] = OrderedDict()

    async def catalog(self, repo: PinnedRepo) -> dict[str, SourceEntry]:
        """Return every stored file by path, without its text."""
        cached = self._catalogs.get(repo)
        if cached is not None:
            self._catalogs.move_to_end(repo)
            return cached
        rows = await list_repo_sources(self._pool, repo.repo_id)
        catalog = {
            row["path"]: SourceEntry(row["path"], row["kind"], row["language"], row["line_count"])
            for row in rows
        }
        self._catalogs[repo] = catalog
        while len(self._catalogs) > CACHE_MAX_CATALOGS:
            self._catalogs.popitem(last=False)
        return catalog

    async def load(self, repo: PinnedRepo, paths: Iterable[str]) -> dict[str, SourceText]:
        """Return the stored files among `paths`."""
        found: dict[str, SourceText] = {}
        missing: list[str] = []
        for path in dict.fromkeys(paths):
            cached = self._texts.get((repo, path))
            if cached is None:
                missing.append(path)
            else:
                self._texts.move_to_end((repo, path))
                found[path] = cached
        for batch in batched(missing, LOAD_BATCH):
            for row in await get_repo_sources(self._pool, repo.repo_id, batch):
                text = SourceText(
                    row["path"], row["kind"], row["language"], row["line_count"], row["content"]
                )
                found[text.path] = text
                self._store(repo, text)
        return found

    async def get(self, repo: PinnedRepo, path: str) -> SourceText:
        found = await self.load(repo, [path])
        if path in found:
            return found[path]
        similar = _similar_paths(path, await self.catalog(repo))
        hint = f" Similar paths: {', '.join(similar)}" if similar else ""
        raise PathNotFound(f"No stored file at {path}.{hint}")

    def _store(self, repo: PinnedRepo, text: SourceText) -> None:
        key = (repo, text.path)
        previous = self._texts.pop(key, None)
        if previous is not None:
            self._chars -= len(previous.content)
        self._texts[key] = text
        self._chars += len(text.content)
        while self._chars > self._max_chars:
            _, evicted = self._texts.popitem(last=False)
            self._chars -= len(evicted.content)


async def read_lines(
    reader: SourceReader,
    repo: PinnedRepo,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    *,
    max_lines: int = MAX_READ_LINES,
) -> SourceLines:
    """Read an inclusive line range. A range past the end of the file stops at the last line."""
    text = await reader.get(repo, path)
    total = len(text.lines)
    last = total if end_line is None else min(end_line, total)
    if start_line < 1 or (end_line is not None and end_line < start_line):
        raise ValueError("Lines start at 1, and the end cannot come before the start")
    if start_line > max(total, 1):
        raise ValueError(f"{path} has only {total} lines")

    lines: list[str] = []
    chars = 0
    for line in text.lines[start_line - 1 : last]:
        chars += len(line)
        if lines and (len(lines) == max_lines or chars > MAX_READ_CHARS):
            break
        lines.append(line[:MAX_READ_CHARS])
    end = start_line + len(lines) - 1
    return SourceLines(
        path=path,
        language=text.language,
        start_line=start_line,
        end_line=end,
        line_count=total,
        lines=tuple(lines),
        truncated=end < last or chars > MAX_READ_CHARS,
    )


async def list_files(
    reader: SourceReader,
    repo: PinnedRepo,
    pattern: str | None = None,
    *,
    offset: int = 0,
    limit: int = 100,
) -> FileListing:
    catalog = await reader.catalog(repo)
    paths = select_paths(catalog, pattern)
    page = paths[offset : offset + limit]
    following = offset + len(page)
    return FileListing(
        files=tuple(catalog[path] for path in page),
        total=len(paths),
        next_offset=following if page and following < len(paths) else None,
    )


def select_paths(paths: Iterable[str], pattern: str | None) -> list[str]:
    """Keep paths equal to the pattern, inside that directory, or matching it as a glob.

    Globs follow gitignore rules: `*.rb` matches at any depth, and `app/**/*.rb` below `app`.
    """
    ordered = sorted(paths)
    cleaned = (pattern or "").strip().removeprefix("./").strip("/")
    if cleaned in {"", ".", "**"}:
        return ordered
    # Checked first because Next.js uses glob characters in names, such as `app/[id]/page.tsx`.
    literal = [path for path in ordered if path == cleaned or path.startswith(f"{cleaned}/")]
    if literal:
        return literal
    escaped = f"\\{cleaned}" if cleaned[0] in "!#" else cleaned
    try:
        spec = GitIgnoreSpec.from_lines([escaped])
    except ValueError as exc:
        raise InvalidPattern(f"Invalid path pattern: {pattern}") from exc
    return [path for path in ordered if spec.match_file(path)]


async def grep(
    reader: SourceReader,
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    pattern: str,
    *,
    is_regex: bool = False,
    ignore_case: bool = False,
    path: str | None = None,
    limit: int = 100,
    timeout: float = GREP_TIMEOUT_SECONDS,
) -> GrepResult:
    """Find matching lines. A match that spans lines is reported on its first line."""
    deadline = time.monotonic() + timeout
    compiled = compile_pattern(pattern, is_regex=is_regex, ignore_case=ignore_case)
    found: list[tuple[str, int, str]] = []
    for batch in batched(select_paths(await reader.catalog(repo), path), LOAD_BATCH):
        texts = await reader.load(repo, batch)
        ordered = [texts[item] for item in batch if item in texts]
        wanted = limit + 1 - len(found)
        found += await asyncio.to_thread(_scan, compiled, ordered, wanted, deadline)
        if len(found) > limit:
            break
    kept = found[:limit]
    symbols = await _enclosing_symbols(driver, database, repo, kept)
    return GrepResult(
        matches=tuple(
            GrepMatch(file_path, line, text, symbol)
            for (file_path, line, text), symbol in zip(kept, symbols, strict=True)
        ),
        truncated=len(found) > limit,
    )


def compile_pattern(pattern: str, *, is_regex: bool, ignore_case: bool) -> Any:
    if not pattern:
        raise InvalidPattern("The search pattern is empty")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise InvalidPattern(f"The search pattern is longer than {MAX_PATTERN_CHARS} characters")
    flags = regex.MULTILINE | (regex.IGNORECASE if ignore_case else 0)
    if not is_regex:
        return regex.compile(regex.escape(pattern), flags)
    if _UNSUPPORTED_FLAGS.search(pattern):
        raise InvalidPattern("The regex flags x and V1 are not supported")
    # Compiling has no timeout, and nested repeats can make it run for hours.
    if _nested_repeats(pattern) > MAX_NESTED_REPEATS:
        raise InvalidPattern("The regex nests too many repeats; simplify it")
    try:
        return regex.compile(pattern, flags)
    except (regex.error, RecursionError, OverflowError, ValueError) as exc:
        raise InvalidPattern(f"Invalid regex: {exc}") from exc


def _nested_repeats(pattern: str) -> int:
    """Return the largest product of repeat counts along one chain of nested groups.

    `+` counts as 2 because the compiler copies what it repeats.
    """
    levels = [1]
    atom = 1
    position = 0
    while position < len(pattern):
        character = pattern[position]
        repeat = _REPEAT.match(pattern, position) if character == "{" else None
        if character == "\\":
            position += 2
            atom = 1
            continue
        if character == "[":
            position = _class_end(pattern, position)
            atom = 1
            continue
        if character == "(":
            levels.append(1)
            atom = 1
        elif character == ")" and len(levels) > 1:
            atom = levels.pop()
        elif character == "+":
            atom *= 2
        elif repeat is not None:
            least = int(repeat.group(1) or 0)
            atom *= max(least, 2 if repeat.group(2) and least else 1)
            position = repeat.end() - 1
        elif character not in "*?":
            atom = 1
        levels[-1] = max(levels[-1], atom)
        position += 1
    return max(levels)


def _class_end(pattern: str, start: int) -> int:
    """Return the position after a character class. A leading `]` is part of the class."""
    position = start + 1
    if pattern[position : position + 1] == "^":
        position += 1
    if pattern[position : position + 1] == "]":
        position += 1
    while position < len(pattern) and pattern[position] != "]":
        position += 2 if pattern[position] == "\\" else 1
    return position + 1


def _scan(
    compiled: Any, texts: Sequence[SourceText], wanted: int, deadline: float
) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for text in texts:
        content = text.content
        position, line, counted = 0, 1, 0
        while position < len(content):
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    raise TimeoutError
                # `concurrent` releases the GIL, so a slow match does not freeze the server.
                match = compiled.search(content, position, timeout=remaining, concurrent=True)
            except TimeoutError as exc:
                raise RetrievalTimeout(
                    "The search took too long; use a simpler pattern or a narrower path"
                ) from exc
            if match is None or match.start() >= len(content):
                break
            line += content.count("\n", counted, match.start())
            counted = match.start()
            begin = content.rfind("\n", 0, counted) + 1
            end = content.find("\n", counted)
            end = len(content) if end < 0 else end
            found.append((text.path, line, _excerpt(content[begin:end], counted - begin)))
            if len(found) >= wanted:
                return found
            position = end + 1
    return found


def _excerpt(line: str, column: int) -> str:
    """Shorten a long line around the match."""
    if len(line) <= MAX_LINE_CHARS:
        return line
    start = min(max(column - MAX_LINE_CHARS // 3, 0), len(line) - MAX_LINE_CHARS)
    end = start + MAX_LINE_CHARS
    return f"{'...' if start else ''}{line[start:end]}{'...' if end < len(line) else ''}"


async def _enclosing_symbols(
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    found: Sequence[tuple[str, int, str]],
) -> list[str | None]:
    paths = list(dict.fromkeys(path for path, _, _ in found))
    by_path: dict[str, list[dict[str, Any]]] = {}
    for row in await symbols_in_files(driver, database, repo.graph_id, paths):
        by_path.setdefault(row["file_path"], []).append(row)
    names: list[str | None] = []
    for path, line, _ in found:
        around = [
            row for row in by_path.get(path, []) if row["start_line"] <= line <= row["end_line"]
        ]
        inner = min(around, key=lambda row: row["end_line"] - row["start_line"], default=None)
        names.append(None if inner is None else inner["qualified_name"])
    return names


def _similar_paths(path: str, catalog: Iterable[str]) -> list[str]:
    name = PurePosixPath(path).name.lower()
    by_name: dict[str, list[str]] = {}
    for item in catalog:
        by_name.setdefault(PurePosixPath(item).name.lower(), []).append(item)
    names = [name] if name in by_name else get_close_matches(name, by_name, n=5)
    return [item for similar in names for item in by_name[similar]][:5]
