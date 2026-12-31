"""Index small repos for retrieval tests, on the fakes or on a real Neo4j."""

import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fake_neo4j import FakeNeo4jDriver
from fake_postgres import FakePostgresPool

from app.engine.agent import Toolbox
from app.engine.chunk.chunker import chunk_repo
from app.engine.embed.writer import write_chunk_embeddings, write_embedding_model
from app.engine.filter.walk import detect_language
from app.engine.graph.terms import expand_text
from app.engine.graph.writer import write_repo_graph
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.resolver import resolve_repo
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.source import SourceReader
from app.engine.source.collect import classify_supplementary, count_lines
from app.engine.store.sources import SourceFile, replace_repo_sources

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "retrieval"
MODEL = "test-model"
DIMENSIONS = 384


class WordEmbedder:
    """Texts that share words get similar vectors."""

    dimensions = DIMENSIONS

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.001] * DIMENSIONS
        for word in set(expand_text(text).lower().split()):
            vector[zlib.crc32(word.encode()) % DIMENSIONS] += 1.0
        return vector


def fixture_files(name: str) -> dict[str, str]:
    root = FIXTURES / name
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class World:
    def __init__(self, driver: Any = None, database: str = "neo4j") -> None:
        self.driver = driver or FakeNeo4jDriver()
        self.database = database
        self.pool = FakePostgresPool()
        self.reader = SourceReader(self.pool)
        self.embedder = WordEmbedder()

    @property
    def search_options(self) -> dict[str, Any]:
        return {"model_name": MODEL, "dimensions": DIMENSIONS, "embedder": self.embedder}

    def toolbox(self, *repos: PinnedRepo) -> Toolbox:
        return Toolbox(
            repos,
            reader=self.reader,
            pool=self.pool,
            driver=self.driver,
            database=self.database,
            **self.search_options,
        )

    async def add(self, name: str, files: dict[str, str], git_url: str = "") -> PinnedRepo:
        repo_id = uuid4()
        now = datetime.now(UTC)
        row = {
            "repo_id": repo_id,
            "name": name,
            "git_url": git_url or f"https://example.com/{name}.git",
            "branch": "",
            "commit_sha": "abc123",
            "status": "ready",
            "last_ingested_at": now,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }
        self.pool.repositories[repo_id] = row
        await self._write_sources(repo_id, files)
        await self._write_graph(row, files)
        return PinnedRepo(repo_id, name, row["commit_sha"], now, row["git_url"])

    async def _write_sources(self, repo_id: UUID, files: dict[str, str]) -> None:
        sources = []
        for path, text in files.items():
            kind, language = classify_supplementary(path) or ("code", detect_language(path))
            sources.append(SourceFile(path, kind, language or "text", count_lines(text), text))
        await replace_repo_sources(self.pool, repo_id, sources)

    async def _write_graph(self, row: dict[str, Any], files: dict[str, str]) -> None:
        repo_id = str(row["repo_id"])
        code = {path: language for path in files if (language := detect_language(path))}
        parsed = ParseResult(
            files=[parse_file(repo_id, path, files[path], code[path]) for path in code]
        )
        chunked = chunk_repo(parsed, 800)
        await write_repo_graph(self.driver, self.database, row, resolve_repo(parsed), chunked, code)
        vectors = self.embedder.embed_texts([chunk.text for chunk in chunked.chunks])
        rows = [
            {"id": chunk.id, "embedding": vector}
            for chunk, vector in zip(chunked.chunks, vectors, strict=True)
        ]
        await write_chunk_embeddings(self.driver, self.database, rows)
        await write_embedding_model(self.driver, self.database, repo_id, MODEL)
