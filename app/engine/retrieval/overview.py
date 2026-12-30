"""Describe a repo from stored data, without a model."""

import asyncio
import json
import re
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Any

from asyncpg import Pool
from neo4j import AsyncDriver
from pathspec import GitIgnoreSpec

from app.engine.retrieval.index import read_rows
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.search import is_test_path
from app.engine.retrieval.source import SourceReader, SourceText, select_paths
from app.engine.store.postgres import list_repo_files

TREE_DEPTH = 2
MAX_TREE_ENTRIES = 80
MAX_MANIFESTS = 20
MAX_ENTRY_POINTS = 30
MAX_KEY_SYMBOLS = 15

FRAMEWORKS = {
    "rails": "Rails",
    "sinatra": "Sinatra",
    "react": "React",
    "next": "Next.js",
    "@angular/core": "Angular",
    "vue": "Vue",
    "svelte": "Svelte",
    "express": "Express",
    "@nestjs/core": "NestJS",
    "fastapi": "FastAPI",
    "django": "Django",
    "flask": "Flask",
}
MANIFESTS = ("Gemfile", "package.json", "requirements*.txt", "pyproject.toml")
ENTRY_POINTS = GitIgnoreSpec.from_lines(
    [
        "**/config/routes.rb",
        "**/config/application.rb",
        "config.ru",
        "manage.py",
        "main.py",
        "app.py",
        "asgi.py",
        "wsgi.py",
        "__main__.py",
        "**/src/main.*",
        "**/src/index.*",
        "**/src/App.*",
        "**/app/layout.*",
        "**/app/page.*",
        "**/pages/_app.*",
        "/index.js",
        "server.js",
        "server.ts",
        "Dockerfile",
    ]
)
KEY_SYMBOLS = """
MATCH (n:Class|Function|Method {repo_id: $repo_id})
WITH n, COUNT { (n)<-[:CALLS|REFERENCES|INHERITS]-() } AS links
WHERE links > 0 AND n.file_path IN $paths
RETURN n.qualified_name AS name, labels(n)[0] AS kind, links
ORDER BY links DESC, name
LIMIT $limit
"""

_GEM = re.compile(r"""^\s*gem\s*\(?\s*['"]([^'"]+)['"](?:\s*,\s*['"]([^'"]+)['"])?""", re.MULTILINE)
_REQUIREMENT = re.compile(r"([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*([<>=!~][^;#]*)?")


@dataclass(frozen=True)
class Manifest:
    """`dependencies` maps a package to its version requirement, which may be empty."""

    path: str
    dependencies: dict[str, str]
    frameworks: tuple[str, ...]


@dataclass(frozen=True)
class LanguageCount:
    language: str
    files: int
    lines: int


@dataclass(frozen=True)
class KeySymbol:
    name: str
    kind: str
    links: int


@dataclass(frozen=True)
class RepoOverview:
    """`directories` counts stored files. `skipped` counts files whose text is not stored."""

    repo: PinnedRepo
    directory: str | None
    file_count: int
    languages: tuple[LanguageCount, ...]
    directories: tuple[tuple[str, int], ...]
    directories_truncated: bool
    manifests: tuple[Manifest, ...]
    manifests_truncated: bool
    entry_points: tuple[str, ...]
    key_symbols: tuple[KeySymbol, ...]
    skipped: dict[str, int]


async def repo_overview(
    reader: SourceReader,
    pool: Pool | None,
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    directory: str | None = None,
) -> RepoOverview:
    catalog = await reader.catalog(repo)
    paths = select_paths(catalog, directory)
    manifest_paths = sorted(
        (path for path in paths if _is_manifest(path) and not is_test_path(path)),
        key=lambda path: (path.count("/"), path),
    )
    code_paths = [path for path in paths if not is_test_path(path)]
    texts, symbols, files = await asyncio.gather(
        reader.load(repo, manifest_paths[:MAX_MANIFESTS]),
        read_rows(
            driver,
            database,
            KEY_SYMBOLS,
            {"repo_id": repo.graph_id, "paths": code_paths, "limit": MAX_KEY_SYMBOLS},
        ),
        list_repo_files(pool, repo.repo_id),
    )
    lines: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    for path in paths:
        counts[catalog[path].language] += 1
        lines[catalog[path].language] += catalog[path].line_count
    root = (directory or "").removeprefix("./").strip("/.")
    tree = _directory_counts(paths, root)
    return RepoOverview(
        repo=repo,
        directory=directory,
        file_count=len(paths),
        languages=tuple(
            LanguageCount(language, count, lines[language])
            for language, count in counts.most_common()
        ),
        directories=tuple(tree[:MAX_TREE_ENTRIES]),
        directories_truncated=len(tree) > MAX_TREE_ENTRIES,
        manifests=tuple(
            _manifest(texts[path]) for path in manifest_paths[:MAX_MANIFESTS] if path in texts
        ),
        manifests_truncated=len(manifest_paths) > MAX_MANIFESTS,
        entry_points=tuple(
            path for path in code_paths if ENTRY_POINTS.match_file(path)
        )[:MAX_ENTRY_POINTS],
        key_symbols=tuple(KeySymbol(row["name"], row["kind"], row["links"]) for row in symbols),
        skipped=_skipped_types(files, catalog, root),
    )


def _directory_counts(paths: Iterable[str], root: str) -> list[tuple[str, int]]:
    """Count files under each directory, down to TREE_DEPTH levels below the root."""
    counts: Counter[str] = Counter()
    base = len(PurePosixPath(root).parts) if root else 0
    for path in paths:
        folders = PurePosixPath(path).parts[:-1]
        for depth in range(base + 1, min(len(folders), base + TREE_DEPTH) + 1):
            counts["/".join(folders[:depth])] += 1
    return sorted(counts.items())


def _skipped_types(
    files: Iterable[Mapping[str, Any]], catalog: Mapping[str, object], root: str
) -> dict[str, int]:
    """Count files that search cannot see. Skipped directories count once, under their name."""
    counts: Counter[str] = Counter()
    for row in files:
        path = str(row["path"])
        if not row["skipped"] or path in catalog or (root and not path.startswith(f"{root}/")):
            continue
        name = PurePosixPath(path)
        folder = row["skip_reason"] == "ignored_dir"
        counts[f"{name.name}/" if folder else name.suffix.lower() or name.name] += 1
    return dict(counts.most_common())


def _is_manifest(path: str) -> bool:
    name = PurePosixPath(path).name
    return any(fnmatchcase(name, pattern) for pattern in MANIFESTS)


def _manifest(text: SourceText) -> Manifest:
    name = PurePosixPath(text.path).name
    try:
        if name == "Gemfile":
            found = dict(_GEM.findall(text.content))
        elif name == "package.json":
            found = _package_json(json.loads(text.content))
        elif name == "pyproject.toml":
            found = _pyproject(tomllib.loads(text.content))
        else:
            found = _requirements(text.lines)
    except (ValueError, AttributeError, TypeError):
        found = {}  # A malformed manifest still belongs in the list.
    frameworks = dict.fromkeys(
        FRAMEWORKS[package.lower()] for package in found if package.lower() in FRAMEWORKS
    )
    return Manifest(text.path, found, tuple(frameworks))


def _package_json(data: dict[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        for package, version in (data.get(section) or {}).items():
            found.setdefault(package, str(version))
    return found


def _pyproject(data: dict[str, Any]) -> dict[str, str]:
    project = data.get("project", {})
    groups = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values()]
    found = _requirements(line for group in groups for line in group)
    poetry = data.get("tool", {}).get("poetry", {})
    for package, version in poetry.get("dependencies", {}).items():
        if package != "python":
            found[package] = version if isinstance(version, str) else version.get("version", "")
    return found


def _requirements(lines: Iterable[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in lines:
        match = _REQUIREMENT.match(line.strip())
        if match is not None:
            found[match.group(1)] = (match.group(2) or "").strip()
    return found
