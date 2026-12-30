import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from retrieval_world import World, fixture_files

from app.engine.retrieval.errors import InvalidPattern, PathNotFound, RetrievalTimeout
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.source import (
    MAX_LINE_CHARS,
    SourceReader,
    compile_pattern,
    grep,
    list_files,
    read_lines,
    select_paths,
)

JOBS = "app/controllers/jobs_controller.rb"


@pytest.fixture
def world() -> World:
    return World()


def _add(world: World, files: dict[str, str]) -> PinnedRepo:
    return asyncio.run(world.add("repo", files))


def _grep(world: World, repo: PinnedRepo, pattern: str, **options):
    return asyncio.run(grep(world.reader, world.driver, "neo4j", repo, pattern, **options))


def test_read_lines_matches_the_original_file(world: World) -> None:
    files = fixture_files("rails_app")
    repo = _add(world, files)
    original = files[JOBS].splitlines()

    middle = asyncio.run(read_lines(world.reader, repo, JOBS, 6, 9))
    assert middle.lines == tuple(original[5:9])
    assert (middle.start_line, middle.end_line, middle.truncated) == (6, 9, False)

    past_the_end = asyncio.run(read_lines(world.reader, repo, JOBS, 6, 9999))
    assert past_the_end.lines == tuple(original[5:])
    assert past_the_end.end_line == past_the_end.line_count == len(original)

    capped = asyncio.run(read_lines(world.reader, repo, JOBS, max_lines=3))
    assert capped.lines == tuple(original[:3])
    assert capped.truncated


def test_read_lines_handles_empty_and_very_long_files(world: World) -> None:
    repo = _add(world, {"empty.py": "", "wide.js": "x" * 100_000 + "\ny\n", "gap.py": "\n\n"})

    empty = asyncio.run(read_lines(world.reader, repo, "empty.py"))
    assert (empty.lines, empty.line_count, empty.truncated) == ((), 0, False)
    wide = asyncio.run(read_lines(world.reader, repo, "wide.js"))
    assert (wide.end_line, wide.truncated) == (1, True)
    assert asyncio.run(read_lines(world.reader, repo, "gap.py")).lines == ("", "")


@pytest.mark.parametrize(("start", "end"), [(0, 2), (3, 2), (50, None)])
def test_read_lines_rejects_bad_ranges(world: World, start: int, end: int | None) -> None:
    repo = _add(world, {"a.py": "x = 1\ny = 2\nz = 3\n"})
    with pytest.raises(ValueError):
        asyncio.run(read_lines(world.reader, repo, "a.py", start, end))


def test_unknown_path_suggests_similar_ones(world: World) -> None:
    repo = _add(world, fixture_files("rails_app"))

    with pytest.raises(PathNotFound, match="app/models/job.rb"):
        asyncio.run(read_lines(world.reader, repo, "app/job.rb"))
    with pytest.raises(PathNotFound, match="jobs_controller.rb"):
        asyncio.run(read_lines(world.reader, repo, "job_controller.rb"))


def test_select_paths_accepts_files_directories_and_globs() -> None:
    paths = ["app/[id]/page.tsx", "app/a.rb", "app/models/b.rb", "lib/c.rb", "!odd.rb", "README.md"]

    assert select_paths(paths, None) == sorted(paths)
    assert select_paths(paths, "./app/models/") == ["app/models/b.rb"]
    assert select_paths(paths, "app/[id]") == ["app/[id]/page.tsx"]
    assert select_paths(paths, "app/**/*.rb") == ["app/a.rb", "app/models/b.rb"]
    assert select_paths(paths, "*.md") == ["README.md"]
    assert select_paths(paths, "!odd*") == ["!odd.rb"]
    assert select_paths(paths, "nowhere") == []


def test_list_files_pages_through_matches(world: World) -> None:
    repo = _add(world, {f"src/f{number}.py": "x = 1\n" for number in range(5)})

    first = asyncio.run(list_files(world.reader, repo, "src", limit=3))
    assert [item.path for item in first.files] == ["src/f0.py", "src/f1.py", "src/f2.py"]
    assert (first.total, first.next_offset) == (5, 3)
    rest = asyncio.run(list_files(world.reader, repo, "src", offset=3, limit=3))
    assert (len(rest.files), rest.next_offset) == (2, None)
    beyond = asyncio.run(list_files(world.reader, repo, "src", offset=99))
    assert (beyond.files, beyond.next_offset) == ((), None)


def test_cache_reuses_text_until_reingest(world: World) -> None:
    repo = _add(world, {"a.py": "old = 1\n"})
    asyncio.run(read_lines(world.reader, repo, "a.py"))
    queries = len(world.pool.statements)
    asyncio.run(read_lines(world.reader, repo, "a.py"))
    assert len(world.pool.statements) == queries

    world.pool.repo_sources[(repo.repo_id, "a.py")]["content"] = "new = 1\n"
    again = replace(repo, last_ingested_at=datetime(2030, 1, 1, tzinfo=UTC))
    assert asyncio.run(read_lines(world.reader, again, "a.py")).lines == ("new = 1",)


def test_cache_stays_within_its_size(world: World) -> None:
    repo = _add(world, {f"f{number}.py": "x" * 100 for number in range(5)})
    reader = SourceReader(world.pool, max_chars=250)

    found = asyncio.run(reader.load(repo, [f"f{number}.py" for number in range(5)]))
    assert len(found) == 5
    assert [path for _, path in reader._texts] == ["f3.py", "f4.py"]
    assert reader._chars == 200


def test_grep_reports_lines_and_enclosing_symbols(world: World) -> None:
    repo = _add(world, fixture_files("rails_app"))

    result = _grep(world, repo, "job_params")
    assert [(m.path, m.line, m.symbol) for m in result.matches] == [
        (JOBS, 14, f"{JOBS}::JobsController.create"),
        (JOBS, 34, f"{JOBS}::JobsController.job_params"),
        *(
            (
                "app/controllers/pages_controller.rb",
                line,
                "app/controllers/pages_controller.rb::PagesController.about",
            )
            for line in (3, 4)
        ),
    ]
    assert not result.truncated


def test_grep_options(world: World) -> None:
    repo = _add(world, {"a.py": "Total = a.b\ntotal = axb\n\nend\n", "docs/n.md": "total\n"})

    def lines(pattern: str, **options) -> list[tuple[str, int]]:
        return [(m.path, m.line) for m in _grep(world, repo, pattern, **options).matches]

    assert lines("a.b") == [("a.py", 1)]
    assert lines("a.b", is_regex=True) == [("a.py", 1), ("a.py", 2)]
    assert lines("TOTAL", ignore_case=True, path="*.py") == [("a.py", 1), ("a.py", 2)]
    assert lines("^total", is_regex=True) == [("a.py", 2), ("docs/n.md", 1)]
    assert lines("^$", is_regex=True) == [("a.py", 3)]
    assert lines("axb\\n\\nend", is_regex=True) == [("a.py", 2)]
    limited = _grep(world, repo, "total", ignore_case=True, limit=2)
    assert (len(limited.matches), limited.truncated) == (2, True)


def test_grep_shortens_long_lines_around_the_match(world: World) -> None:
    repo = _add(world, {"a.js": "x" * 5000 + "needle" + "y" * 5000 + "\n"})

    text = _grep(world, repo, "needle").matches[0].text
    assert "needle" in text
    assert len(text) <= MAX_LINE_CHARS + 6


def test_slow_regex_times_out_without_blocking_the_loop(world: World) -> None:
    repo = _add(world, {"a.py": "a" * 60 + "!\n"})

    async def _run() -> float:
        longest = 0.0

        async def _tick() -> None:
            nonlocal longest
            while True:
                before = time.perf_counter()
                await asyncio.sleep(0.01)
                longest = max(longest, time.perf_counter() - before)

        ticker = asyncio.create_task(_tick())
        with pytest.raises(RetrievalTimeout, match="simpler pattern"):
            await grep(
                world.reader, world.driver, "neo4j", repo, "(a|aa)+$", is_regex=True, timeout=0.5
            )
        ticker.cancel()
        return longest

    start = time.perf_counter()
    longest = asyncio.run(_run())
    assert time.perf_counter() - start < 3
    assert longest < 0.3


@pytest.mark.parametrize(
    "pattern",
    [
        "((a{1000}){1000}){1000}",
        "((a{1000,}){1000,}){100,}",
        "(" * 40 + "a" + "+)" * 40,
        "(?x)((a{ 1000 }){ 1000 }){ 1000 }",
        "[(](" + "(" * 20 + "a" + "{2})" * 20 + ")",
        "a" * 501,
        "(",
        "\\",
        "",
    ],
)
def test_dangerous_and_invalid_patterns_are_rejected_quickly(pattern: str) -> None:
    start = time.perf_counter()
    with pytest.raises(InvalidPattern):
        compile_pattern(pattern, is_regex=True, ignore_case=False)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    "pattern",
    [
        r"(\w+\s*,\s*)+",
        r"\d{4}-\d{2}-\d{2}",
        r"(?:def|class)\s+(\w+)",
        r"[^)(+]{1,200}",
        r"\p{Lu}\w+",
        r".{0,2000}end",
        "a+" * 100,
    ],
)
def test_ordinary_patterns_are_accepted(pattern: str) -> None:
    compile_pattern(pattern, is_regex=True, ignore_case=True)
