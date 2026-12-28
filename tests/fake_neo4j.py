from __future__ import annotations

from typing import Any


class FakeNeo4jResult:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = records
        self._index = 0

    async def consume(self) -> None:
        return None

    async def single(self) -> dict[str, Any] | None:
        if not self._records:
            return None
        return self._records[0]

    def __aiter__(self) -> FakeNeo4jResult:
        self._index = 0
        return self

    async def __anext__(self) -> dict[str, Any]:
        if self._index >= len(self._records):
            raise StopAsyncIteration
        record = self._records[self._index]
        self._index += 1
        return record


class FakeNeo4jSession:
    def __init__(self, driver: FakeNeo4jDriver) -> None:
        self._driver = driver

    async def __aenter__(self) -> FakeNeo4jSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def run(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> FakeNeo4jResult:
        params = dict(parameters or {})
        params.update(kwargs)
        self._driver.statements.append(query)
        normalized = " ".join(query.split())

        if "DETACH DELETE" in normalized:
            repo_id = str(params["repo_id"])
            self._driver.nodes = [
                node for node in self._driver.nodes if node["repo_id"] != repo_id
            ]
            return FakeNeo4jResult([])

        if "count(n)" in normalized:
            repo_id = str(params["repo_id"])
            count = sum(1 for node in self._driver.nodes if node["repo_id"] == repo_id)
            return FakeNeo4jResult([{"count": count}])

        if "RETURN n.id AS id" in normalized:
            repo_id = str(params["repo_id"])
            records = [
                {
                    "id": node["id"],
                    "labels": node["labels"],
                    "repo_id": node["repo_id"],
                }
                for node in self._driver.nodes
                if node["repo_id"] == repo_id
            ]
            records.sort(key=lambda row: (tuple(row["labels"]), row["id"]))
            return FakeNeo4jResult(records)

        return FakeNeo4jResult([])


class FakeNeo4jDriver:
    """In-memory stand-in for the Neo4j driver methods used by graph helpers."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.nodes: list[dict[str, Any]] = []

    def session(self, database: str | None = None) -> FakeNeo4jSession:
        return FakeNeo4jSession(self)

    def add_node(self, *, repo_id: str, node_id: str, labels: list[str]) -> None:
        self.nodes.append({"repo_id": repo_id, "id": node_id, "labels": labels})
