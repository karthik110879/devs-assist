import logging

from neo4j import AsyncDriver

from app.engine.graph.errors import Neo4jUnavailable

logger = logging.getLogger(__name__)

GRAPH_LABELS = (
    "Repo",
    "File",
    "Class",
    "Function",
    "Method",
    "ExternalModule",
    "CodeChunk",
)

# Bump when ingest writes something retrieval depends on. Older repos then need re-ingest.
INDEX_VERSION = 1
VECTOR_INDEX_NAME = "code_chunk_embedding"
VECTOR_SIMILARITY = "cosine"


def require_driver(driver: AsyncDriver | None) -> AsyncDriver:
    if driver is None:
        raise Neo4jUnavailable("Neo4j is not configured")
    return driver


def repo_node_id(repo_id: str) -> str:
    return repo_id


def file_node_id(repo_id: str, path: str) -> str:
    return f"{repo_id}:{path}"


def symbol_node_id(repo_id: str, qualified_name: str) -> str:
    return f"{repo_id}:{qualified_name}"


def chunk_node_id(
    repo_id: str,
    owner_name: str,
    start_line: int,
    end_line: int,
    ordinal: int,
) -> str:
    return f"{repo_id}:{owner_name}:{start_line}:{end_line}:{ordinal}"


def external_module_node_id(repo_id: str, module_name: str) -> str:
    return f"{repo_id}:{module_name}"


def schema_statements(dimensions: int) -> tuple[str, ...]:
    if dimensions < 1:
        raise ValueError("Embedding dimensions must be a positive integer")

    statements: list[str] = []
    for label in GRAPH_LABELS:
        statements.append(
            f"CREATE CONSTRAINT {label.lower()}_id IF NOT EXISTS "
            f"FOR (n:{label}) REQUIRE n.id IS UNIQUE"
        )
        statements.append(
            f"CREATE INDEX {label.lower()}_repo_id IF NOT EXISTS "
            f"FOR (n:{label}) ON (n.repo_id)"
        )
    statements.append(
        f"""
        CREATE VECTOR INDEX {VECTOR_INDEX_NAME} IF NOT EXISTS
        FOR (c:CodeChunk) ON (c.embedding)
        OPTIONS {{indexConfig: {{
          `vector.dimensions`: {int(dimensions)},
          `vector.similarity_function`: '{VECTOR_SIMILARITY}'
        }}}}
        """
    )
    return tuple(statements)


async def ensure_schema(
    driver: AsyncDriver | None,
    database: str,
    dimensions: int,
) -> None:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        for statement in schema_statements(dimensions):
            result = await session.run(statement)
            await result.consume()
    logger.info("Neo4j schema ready")
