"""Hybrid search: several ranked lists per repo, fused by rank."""

import asyncio
import logging
import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from neo4j import AsyncDriver

from app.engine.embed.errors import EmbeddingError
from app.engine.embed.model import Embedder
from app.engine.embed.runtime import load_embedder
from app.engine.graph.schema import SYMBOL_LABELS
from app.engine.graph.terms import expand_text, lucene_terms
from app.engine.retrieval.index import (
    find_symbols,
    search_chunks_by_text,
    search_chunks_by_vector,
    search_symbols,
)
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.source import SourceEntry, SourceReader, SourceText, select_paths
from app.engine.source.collect import classify_supplementary

logger = logging.getLogger(__name__)

# Ranking settings, kept together so the evaluation set can tune them.
# Keyword, symbol, and path often repeat one word match, so vector weighs as much as all three.
# Docs and config have no vectors, so their `text` list weighs the same as vector.
SIGNAL_WEIGHTS = {"vector": 2.0, "keyword": 1.0, "text": 2.0, "symbol": 0.5, "path": 0.5}
SIGNALS = ("exact", *SIGNAL_WEIGHTS)
RANK_CONSTANT = 10
SIGNAL_LIMIT = 50
# Name matches scoring below this share of the best one are mostly common words.
MIN_SCORE_SHARE = 0.5
TEST_FILE_FACTOR = 0.5

SAME_NAME_LIMIT = 500
SIMILAR_NAME_LIMIT = 50
PREVIEW_LINES = 5
PREVIEW_LINE_CHARS = 200
CODE_KINDS = tuple(label for label in SYMBOL_LABELS if label != "File")

_IDENTIFIER = re.compile(r"[A-Za-z_]\w*(?:(?:\.|::|#)[A-Za-z_]\w*)*[?!]?")
_FILE_NAME = re.compile(r"[\w@.\[\]()/-]*\w\.\w+")
_INNER_CAPITAL = re.compile(r"[a-z\d][A-Z]")
_SEPARATOR = re.compile(r"\.|::|#")
_TEST_PATH = re.compile(
    r"(^|/)(tests?|specs?|__tests__|e2e|cypress)/|(^|/)test_[^/]*$|[._-](test|spec)\.[^/]+$",
    re.IGNORECASE,
)
_TEST_WORD = re.compile(r"\b(tests?|specs?|tested|testing)\b", re.IGNORECASE)


@dataclass(frozen=True)
class SymbolMatch:
    """`exact` is false for names that only share words with the request."""

    name: str
    kind: str
    path: str
    start_line: int | None
    end_line: int | None
    exact: bool


@dataclass(frozen=True)
class SearchHit:
    """`name` is `path::Symbol`, or the path for a whole file."""

    repo: PinnedRepo
    name: str
    kind: str
    path: str
    start_line: int
    end_line: int
    preview_line: int
    preview: tuple[str, ...]
    signals: tuple[str, ...]
    exact: bool
    score: float


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[SearchHit, ...]
    vectors_used: bool


@dataclass(frozen=True)
class _Candidate:
    """`region` is the part of the symbol that matched, used for the preview."""

    name: str
    kind: str
    path: str
    start_line: int
    end_line: int
    region: tuple[int, int]


async def hybrid_search(
    reader: SourceReader,
    driver: AsyncDriver | None,
    database: str,
    repos: Sequence[PinnedRepo],
    query: str,
    *,
    model_name: str,
    dimensions: int,
    embedder: Embedder | None = None,
    path: str | None = None,
    kinds: Sequence[str] | None = None,
    limit: int = 10,
    signals: Collection[str] = SIGNALS,
) -> SearchResult:
    """Search symbols and files. `path` is a directory or glob, and `kinds` are symbol labels.

    `signals` picks the ranked lists to use. Lists left out are not queried.
    """
    if kinds is not None and (not kinds or not set(kinds) <= set(SYMBOL_LABELS)):
        raise ValueError(f"Symbol kinds must be one or more of {', '.join(SYMBOL_LABELS)}")
    if not signals or not set(signals) <= set(SIGNALS):
        raise ValueError(f"Signals must be one or more of {', '.join(SIGNALS)}")
    if not lucene_terms(query):
        return SearchResult((), vectors_used=False)
    embedding = None
    if "vector" in signals:
        embedding = await _embed_query(query, model_name, dimensions, embedder)
    per_repo = await asyncio.gather(
        *(
            _search_repo(
                reader, driver, database, repo, query, embedding, path, kinds, limit, signals
            )
            for repo in repos
        )
    )
    hits = [hit for found in per_repo for hit in found]
    hits.sort(key=lambda hit: (not hit.exact, -hit.score, hit.name))
    return SearchResult(tuple(hits[:limit]), vectors_used=embedding is not None)


async def find_symbol(
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    name: str,
    *,
    kinds: Sequence[str] = SYMBOL_LABELS,
    limit: int = 20,
) -> list[SymbolMatch]:
    """Find `path::Symbol`, `Class.method`, or a bare name. Exact matches come first."""
    wanted = name.strip()
    if not wanted:
        return []
    local = wanted.rpartition("/")[2]
    # Ruby stores `class Admin::User` under its full name, so look for both forms.
    names = dict.fromkeys([local, local.partition("::")[2], _SEPARATOR.split(local)[-1]])
    graph_id = repo.graph_id
    *same_name, similar = await asyncio.gather(
        *(
            find_symbols(driver, database, graph_id, item, kinds=kinds, limit=SAME_NAME_LIMIT)
            for item in names
            if item
        ),
        search_symbols(
            driver, database, graph_id, wanted, kinds=list(kinds), limit=SIMILAR_NAME_LIMIT
        ),
    )
    matches: dict[str, SymbolMatch] = {}
    for row in (row for rows in (*same_name, similar) for row in rows):
        matches.setdefault(
            row["id"],
            SymbolMatch(
                name=row["qualified_name"],
                kind=row["kind"],
                path=row["file_path"],
                start_line=row["start_line"],
                end_line=row["end_line"],
                exact=_names_symbol(wanted, row),
            ),
        )
    return sorted(
        matches.values(), key=lambda match: (not match.exact, is_test_path(match.path))
    )[:limit]


def is_test_path(path: str) -> bool:
    return _TEST_PATH.search(path) is not None


async def _search_repo(
    reader: SourceReader,
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    query: str,
    embedding: list[float] | None,
    path: str | None,
    kinds: Sequence[str] | None,
    limit: int,
    signals: Collection[str],
) -> list[SearchHit]:
    catalog = await reader.catalog(repo)
    paths = select_paths(catalog, path)
    if not paths:
        return []
    # None means unfiltered, which lets Neo4j answer from the index alone.
    only_paths = paths if len(paths) < len(catalog) else None
    only_kinds = None if kinds is None else list(kinds)
    chunk_filter = {"limit": SIGNAL_LIMIT, "paths": only_paths, "kinds": only_kinds}
    code_kinds = [kind for kind in CODE_KINDS if kinds is None or kind in kinds]
    want_files = kinds is None or "File" in kinds
    terms = lucene_terms(query)
    graph_id = repo.graph_id

    async def _vector() -> list[dict[str, Any]]:
        if embedding is None:
            return []
        return await search_chunks_by_vector(
            driver, database, graph_id, embedding, **chunk_filter
        )

    async def _keyword() -> list[dict[str, Any]]:
        if "keyword" not in signals:
            return []
        return await search_chunks_by_text(driver, database, graph_id, query, **chunk_filter)

    async def _symbols() -> list[dict[str, Any]]:
        if "symbol" not in signals or not code_kinds:
            return []
        return await search_symbols(
            driver,
            database,
            graph_id,
            query,
            limit=SIGNAL_LIMIT,
            paths=only_paths,
            kinds=code_kinds,
        )

    vector, keyword, symbols, text, exact = await asyncio.gather(
        _vector(),
        _keyword(),
        _symbols(),
        _search_supplementary(
            reader, repo, paths if want_files and "text" in signals else [], terms
        ),
        _exact_symbols(
            driver, database, repo, query, code_kinds if "exact" in signals else [], set(paths)
        ),
    )
    best = symbols[0]["score"] if symbols else 0.0
    path_words = {item: _words(item) for item in paths if want_files and "path" in signals}
    ranked = {
        "vector": _chunk_candidates(vector, catalog),
        "keyword": _chunk_candidates(keyword, catalog),
        "text": text,
        "symbol": [
            _symbol_candidate(row) for row in symbols if row["score"] >= best * MIN_SCORE_SHARE
        ],
        "path": [_file_candidate(catalog[item]) for item in _rank_by_words(terms, path_words)],
    }
    if want_files and "exact" in signals:
        exact = [*(_file_candidate(catalog[item]) for item in _named_files(query, paths)), *exact]
    return await _to_hits(reader, repo, query, terms, ranked, exact, limit)


async def _to_hits(
    reader: SourceReader,
    repo: PinnedRepo,
    query: str,
    terms: list[str],
    ranked: Mapping[str, list[_Candidate]],
    exact: list[_Candidate],
    limit: int,
) -> list[SearchHit]:
    candidates: dict[str, _Candidate] = {}
    scores: dict[str, float] = {}
    signals: dict[str, list[str]] = {}
    for signal, found in ranked.items():
        for rank, candidate in enumerate(found, start=1):
            name = candidate.name
            candidates.setdefault(name, candidate)
            weight = SIGNAL_WEIGHTS[signal]
            scores[name] = scores.get(name, 0.0) + weight / (RANK_CONSTANT + rank)
            signals.setdefault(name, []).append(signal)
    exact_names = {candidate.name for candidate in exact}
    for candidate in exact:
        candidates.setdefault(candidate.name, candidate)
        scores.setdefault(candidate.name, 0.0)
        signals.setdefault(candidate.name, []).insert(0, "exact")
    if _TEST_WORD.search(query) is None:
        for name, candidate in candidates.items():
            if is_test_path(candidate.path):
                scores[name] *= TEST_FILE_FACTOR

    ordered = sorted(scores, key=lambda name: (name not in exact_names, -scores[name], name))
    top = [candidates[name] for name in ordered[:limit]]
    texts = await reader.load(repo, [candidate.path for candidate in top])
    hits: list[SearchHit] = []
    for candidate in top:
        line, preview = _preview(texts.get(candidate.path), candidate.region, terms)
        hits.append(
            SearchHit(
                repo=repo,
                name=candidate.name,
                kind=candidate.kind,
                path=candidate.path,
                start_line=candidate.start_line,
                end_line=candidate.end_line,
                preview_line=line,
                preview=preview,
                signals=tuple(signals[candidate.name]),
                exact=candidate.name in exact_names,
                score=scores[candidate.name],
            )
        )
    return hits


async def _embed_query(
    query: str, model_name: str, dimensions: int, embedder: Embedder | None
) -> list[float] | None:
    def _embed() -> list[float]:
        active = embedder if embedder is not None else load_embedder(model_name, dimensions)
        return active.embed_texts([query])[0]

    try:
        return await asyncio.to_thread(_embed)
    except EmbeddingError:
        logger.warning("Query embedding failed; searching without vectors")
        return None


async def _exact_symbols(
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    query: str,
    kinds: Sequence[str],
    paths: set[str],
) -> list[_Candidate]:
    if not kinds:
        return []
    found = await asyncio.gather(
        *(
            find_symbol(driver, database, repo, name, kinds=kinds, limit=SIGNAL_LIMIT)
            for name in _identifiers(query)
        )
    )
    return [
        _Candidate(
            match.name,
            match.kind,
            match.path,
            match.start_line or 1,
            match.end_line or 1,
            (match.start_line or 1, match.end_line or 1),
        )
        for matches in found
        for match in matches
        if match.exact and match.path in paths
    ]


def _identifiers(query: str) -> list[str]:
    """Pick the words that look like code. A one-word query always counts."""
    words = _IDENTIFIER.findall(query)
    alone = _IDENTIFIER.fullmatch(query.strip()) is not None
    names: dict[str, None] = {}
    for word in words:
        if not (
            alone
            or "_" in word.strip("_")
            or _INNER_CAPITAL.search(word)
            or _SEPARATOR.search(word)
        ):
            continue
        # `?` may end the Ruby method name or the question.
        names[word] = None
        names[word.rstrip("?!")] = None
    return list(names)[:8]


def _names_symbol(wanted: str, row: dict[str, Any]) -> bool:
    qualified = row["qualified_name"]
    if qualified == wanted:
        return True
    if row["kind"] == "File":
        return qualified.endswith(f"/{wanted}")
    local = qualified.partition("::")[2]
    return f".{_dotted(local)}".endswith(f".{_dotted(wanted)}")


def _dotted(name: str) -> str:
    return _SEPARATOR.sub(".", name.removeprefix("::"))


def _named_files(query: str, paths: Iterable[str]) -> list[str]:
    names = [name.removeprefix("./").lstrip("/(") for name in _FILE_NAME.findall(query)]
    return [
        path
        for path in paths
        if any(path == name or path.endswith(f"/{name}") for name in names if name)
    ]


async def _search_supplementary(
    reader: SourceReader, repo: PinnedRepo, paths: Iterable[str], terms: list[str]
) -> list[_Candidate]:
    """Search files that have no graph node, such as docs, manifests, and Jbuilder views."""
    wanted = [path for path in paths if classify_supplementary(path) is not None]
    texts = await reader.load(repo, wanted)
    # Splitting a large docs folder into words takes long enough to hold up other requests.
    return await asyncio.to_thread(_rank_texts, list(texts.values()), terms)


def _rank_texts(texts: Sequence[SourceText], terms: list[str]) -> list[_Candidate]:
    by_path = {text.path: text for text in texts}
    words = {text.path: text.words | _words(text.path) for text in texts}
    found: list[_Candidate] = []
    for path in _rank_by_words(terms, words):
        text = by_path[path]
        line = _best_line(text.lines, terms)
        last = max(text.line_count, 1)
        found.append(_Candidate(path, "File", path, 1, last, (line, last)))
    return found


def _best_line(lines: Sequence[str], terms: list[str]) -> int:
    def _count(line: str) -> int:
        lowered = line.lower()
        return sum(term in lowered for term in terms)

    counts = [_count(line) for line in lines]
    return counts.index(max(counts)) + 1 if counts else 1


def _rank_by_words(terms: list[str], documents: Mapping[str, frozenset[str]]) -> list[str]:
    """Rank documents by the terms they contain, counting rare terms more."""
    weights: dict[str, float] = {}
    for term in terms:
        holding = sum(term in words for words in documents.values())
        if holding:
            weights[term] = math.log(1 + len(documents) / (0.5 + holding))
    scores = {
        name: sum(weight for term, weight in weights.items() if term in words)
        for name, words in documents.items()
    }
    best = max(scores.values(), default=0.0)
    kept = [name for name, score in scores.items() if score > 0 and score >= best * MIN_SCORE_SHARE]
    return sorted(kept, key=lambda name: (-scores[name], name))[:SIGNAL_LIMIT]


def _words(text: str) -> frozenset[str]:
    return frozenset(expand_text(text).lower().split())


def _chunk_candidates(
    rows: Iterable[dict[str, Any]], catalog: Mapping[str, SourceEntry]
) -> list[_Candidate]:
    """Keep the best chunk of each owner, in rank order."""
    found: dict[str, _Candidate] = {}
    for row in rows:
        path, name = row["file_path"], row["owner_name"]
        region = (row["start_line"], row["end_line"])
        if name is None or name == path:
            entry = catalog.get(path)
            last = region[1] if entry is None else max(entry.line_count, 1)
            candidate = _Candidate(path, "File", path, 1, last, region)
        else:
            candidate = _Candidate(
                name,
                row["owner_kind"],
                path,
                row["owner_start_line"],
                row["owner_end_line"],
                region,
            )
        found.setdefault(candidate.name, candidate)
    return list(found.values())


def _symbol_candidate(row: dict[str, Any]) -> _Candidate:
    span = (row["start_line"], row["end_line"])
    return _Candidate(row["qualified_name"], row["kind"], row["file_path"], *span, span)


def _file_candidate(entry: SourceEntry) -> _Candidate:
    last = max(entry.line_count, 1)
    return _Candidate(entry.path, "File", entry.path, 1, last, (1, last))


def _preview(
    text: SourceText | None, region: tuple[int, int], terms: list[str]
) -> tuple[int, tuple[str, ...]]:
    """Return a few lines of the region, starting at its first line with a search term."""
    start, end = region
    if text is None:
        return start, ()
    lines = text.lines[start - 1 : end]
    offset = next(
        (
            number
            for number, line in enumerate(lines)
            if any(term in line.lower() for term in terms)
        ),
        0,
    )
    shown = lines[offset : offset + PREVIEW_LINES]
    return start + offset, tuple(line[:PREVIEW_LINE_CHARS] for line in shown)
