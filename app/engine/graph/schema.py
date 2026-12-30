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
SYMBOL_LABELS = ("File", "Class", "Function", "Method")

# Bump when ingest writes something retrieval depends on. Older repos then need re-ingest.
INDEX_VERSION = 2
VECTOR_INDEX_NAME = "code_chunk_embedding"
VECTOR_SIMILARITY = "cosine"
CHUNK_TEXT_INDEX_NAME = "code_chunk_text"
SYMBOL_NAME_INDEX_NAME = "symbol_name_text"
FULLTEXT_ANALYZER = "standard-no-stop-words"

VECTOR_INDEX_LOOKUP = """
SHOW INDEXES YIELD name, properties
WHERE name = $name
RETURN properties
"""
DROP_VECTOR_INDEX = f"DROP INDEX {VECTOR_INDEX_NAME} IF EXISTS"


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
    for label in SYMBOL_LABELS:
        statements.append(
            f"CREATE INDEX {label.lower()}_repo_name IF NOT EXISTS "
            f"FOR (n:{label}) ON (n.repo_id, n.name)"
        )
    # Full-text indexes cover repo_id too, so a search can require one repo inside the index.
    statements.append(
        _fulltext_statement(CHUNK_TEXT_INDEX_NAME, "CodeChunk", "search_text")
    )
    statements.append(
        _fulltext_statement(SYMBOL_NAME_INDEX_NAME, "|".join(SYMBOL_LABELS), "search_name")
    )
    # Filter properties on a vector index need Cypher 25.
    statements.append(
        f"""
        CYPHER 25
        CREATE VECTOR INDEX {VECTOR_INDEX_NAME} IF NOT EXISTS
        FOR (c:CodeChunk) ON (c.embedding) WITH [c.repo_id]
        OPTIONS {{indexConfig: {{
          `vector.dimensions`: {int(dimensions)},
          `vector.similarity_function`: '{VECTOR_SIMILARITY}'
        }}}}
        """
    )
    return tuple(statements)


def _fulltext_statement(name: str, labels: str, text_property: str) -> str:
    return f"""
        CREATE FULLTEXT INDEX {name} IF NOT EXISTS
        FOR (n:{labels}) ON EACH [n.{text_property}, n.repo_id]
        OPTIONS {{indexConfig: {{`fulltext.analyzer`: '{FULLTEXT_ANALYZER}'}}}}
        """


async def ensure_schema(
    driver: AsyncDriver | None,
    database: str,
    dimensions: int,
) -> None:
    driver = require_driver(driver)
    statements = schema_statements(dimensions)
    async with driver.session(database=database) as session:
        result = await session.run(VECTOR_INDEX_LOOKUP, name=VECTOR_INDEX_NAME)
        existing = await result.single()
        if existing is not None and "repo_id" not in existing["properties"]:
            # Embeddings live on the nodes, so Neo4j refills the new index from them.
            logger.info("Recreating the vector index with a repo_id filter")
            statements = (DROP_VECTOR_INDEX, *statements)
        for statement in statements:
            result = await session.run(statement)
            await result.consume()
    logger.info("Neo4j schema ready")
