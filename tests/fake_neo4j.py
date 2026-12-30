from __future__ import annotations

import re
from typing import Any

_NODE_MERGE = re.compile(r"MERGE \(n:(\w+) \{id: row\.id\}\)")
_EDGE_MERGE = re.compile(r"MERGE \(a\)-\[r:(\w+)")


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
            self._driver.relationships = [
                rel for rel in self._driver.relationships if rel["repo_id"] != repo_id
            ]
            return FakeNeo4jResult([])

        node_merge = _NODE_MERGE.search(normalized)
        if node_merge is not None:
            self._merge_nodes(node_merge.group(1), params.get("rows") or [])
            return FakeNeo4jResult([])

        edge_merge = _EDGE_MERGE.search(normalized)
        if edge_merge is not None:
            self._merge_edges(edge_merge.group(1), params.get("rows") or [])
            return FakeNeo4jResult([])

        if "count(n)" in normalized:
            repo_id = str(params["repo_id"])
            count = sum(1 for node in self._driver.nodes if node["repo_id"] == repo_id)
            return FakeNeo4jResult([{"count": count}])

        if "queryNodes" in normalized:
            return FakeNeo4jResult(self._vector_hits(params))

        if "MATCH (r:Repo {id: $id})" in normalized:
            return FakeNeo4jResult(
                [
                    {
                        key: node.get(key)
                        for key in ("commit_sha", "index_version", "embedding_model")
                    }
                    for node in self._driver.nodes
                    if "Repo" in node["labels"] and node["id"] == params["id"]
                ]
            )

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

    def _merge_nodes(self, label: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            existing = next(
                (
                    node
                    for node in self._driver.nodes
                    if node["id"] == row["id"] and label in node["labels"]
                ),
                None,
            )
            if existing is None:
                stored = dict(row)
                stored["labels"] = [label]
                self._driver.nodes.append(stored)
            else:
                existing.update(row)

    def _merge_edges(self, kind: str, rows: list[dict[str, Any]]) -> None:
        node_ids = {node["id"] for node in self._driver.nodes}
        for row in rows:
            if row["from_id"] not in node_ids or row["to_id"] not in node_ids:
                continue
            key = (kind, row["from_id"], row["to_id"], row.get("line"))
            existing = next(
                (
                    rel
                    for rel in self._driver.relationships
                    if (rel["kind"], rel["from_id"], rel["to_id"], rel.get("line")) == key
                ),
                None,
            )
            stored = dict(row)
            stored["kind"] = kind
            if existing is None:
                self._driver.relationships.append(stored)
            else:
                existing.update(stored)

    def _vector_hits(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        query = [float(value) for value in params.get("embedding") or []]
        repo_id = str(params["repo_id"])
        limit = int(params.get("k") or 10)
        scored: list[dict[str, Any]] = []
        for node in self._driver.nodes:
            if "CodeChunk" not in node.get("labels", []):
                continue
            vector = node.get("embedding")
            if not isinstance(vector, list) or len(vector) != len(query):
                continue
            scored.append(
                {
                    "id": node["id"],
                    "repo_id": node["repo_id"],
                    "score": _cosine(query, [float(value) for value in vector]),
                }
            )
        scored.sort(key=lambda row: row["score"], reverse=True)
        return [row for row in scored if row["repo_id"] == repo_id][:limit]


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = sum(a * a for a in left) ** 0.5
    right_norm = sum(b * b for b in right) ** 0.5
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


class FakeNeo4jDriver:
    """In-memory stand-in for the Neo4j driver methods used by graph helpers."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.nodes: list[dict[str, Any]] = []
        self.relationships: list[dict[str, Any]] = []

    def session(self, database: str | None = None) -> FakeNeo4jSession:
        return FakeNeo4jSession(self)

    def add_node(self, *, repo_id: str, node_id: str, labels: list[str]) -> None:
        self.nodes.append({"repo_id": repo_id, "id": node_id, "labels": labels})
