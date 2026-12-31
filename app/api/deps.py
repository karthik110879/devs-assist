from typing import cast

from fastapi import Request

from app.connectors.llm.connector import LLMConnector
from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.connectors.registry import ConnectorRegistry
from app.engine.query import QueryRunner
from app.engine.retrieval.source import SourceReader


def get_registry(request: Request) -> ConnectorRegistry:
    return request.app.state.registry


def get_postgres(request: Request) -> PostgresConnector:
    return cast(PostgresConnector, get_registry(request).get("postgres"))


def get_neo4j(request: Request) -> Neo4jConnector:
    return cast(Neo4jConnector, get_registry(request).get("neo4j"))


def get_llm(request: Request) -> LLMConnector:
    return cast(LLMConnector, get_registry(request).get("llm"))


def get_query_runner(request: Request) -> QueryRunner:
    return request.app.state.query_runner


def get_source_reader(request: Request) -> SourceReader:
    """One reader for all queries, because it caches the files it has read."""
    return request.app.state.source_reader
