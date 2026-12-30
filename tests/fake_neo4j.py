from __future__ import annotations

import re
from typing import Any

_NODE_MERGE = re.compile(r"MERGE \(n:(\w+) \{id: row\.id\}\)")
_EDGE_MERGE = re.compile(r"MERGE \(a\)-\[r:(\w+)")
_FULLTEXT = re.compile(r"db\.index\.fulltext\.queryNodes\('(\w+)'")
_SYMBOL_MATCH = re.compile(r"MATCH \(n:([\w|]+) \{repo_id: \$repo_id, name: \$name\}\)")
_NEIGHBORS = re.compile(r"MATCH \(a\)(<-|-)\[r:([\w|]+)\](->|-)\(n:")
_LUCENE = re.compile(r'\+repo_id:"([^"]+)" \+(\w+):\(([\w ]+)\)')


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
        query: Any,
        parameters: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> FakeNeo4jResult:
        params = dict(parameters or {})
        params.update(kwargs)
        query = getattr(query, "text", query)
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

        if normalized.startswith("SHOW INDEXES"):
            properties = self._driver.vector_index_properties
            return FakeNeo4jResult([{"properties": properties}] if properties else [])

        if normalized.startswith("DROP INDEX"):
            self._driver.vector_index_properties = None
            return FakeNeo4jResult([])

        if "CREATE VECTOR INDEX" in normalized:
            if self._driver.vector_index_properties is None:
                self._driver.vector_index_properties = ["embedding", "repo_id"]
            return FakeNeo4jResult([])

        if "SEARCH c IN" in normalized:
            limit = min(int(params["limit"]), self._driver.vector_search_cap)
            return FakeNeo4jResult(self._vector_hits({**params, "limit": limit}))

        if "vector.similarity.cosine" in normalized:
            return FakeNeo4jResult(self._vector_hits(params))

        fulltext = _FULLTEXT.search(normalized)
        if fulltext is not None:
            return FakeNeo4jResult(self._text_hits(fulltext.group(1), params))

        symbols = _SYMBOL_MATCH.search(normalized)
        if symbols is not None:
            return FakeNeo4jResult(self._named_symbols(symbols.group(1).split("|"), params))

        if "allShortestPaths" in normalized:
            return FakeNeo4jResult(self._shortest_path(params))

        neighbors = _NEIGHBORS.search(normalized)
        if neighbors is not None:
            left, kinds, right = neighbors.groups()
            forward, backward = left == "-", right == "-"
            return FakeNeo4jResult(
                self._neighbors(set(kinds.split("|")), forward, backward, params)
            )

        if "MATCH (c:Class {id: id})-[r:DEFINES]->(n:Method)" in normalized:
            return FakeNeo4jResult(self._class_methods(params))

        if "MATCH (n:File|Class|Function|Method {id: id})" in normalized:
            return FakeNeo4jResult(
                [
                    _graph_row(node)
                    for node in self._driver.nodes
                    if node["id"] in params["ids"] and node["repo_id"] == params["repo_id"]
                ]
            )

        if "COUNT { (n)<-[:CALLS|REFERENCES|INHERITS]-() }" in normalized:
            return FakeNeo4jResult(self._most_linked(params))

        if "WHERE n.file_path IN $paths" in normalized:
            rows = [
                _symbol_row(node)
                for node in self._driver.nodes
                if node["labels"][0] in {"Class", "Function", "Method"}
                and node["repo_id"] == params["repo_id"]
                and node["file_path"] in params["paths"]
            ]
            rows.sort(key=lambda row: (row["file_path"], row["start_line"], row["id"]))
            return FakeNeo4jResult(rows)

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
            key = (kind, row["from_id"], row["to_id"], row.get("line"), row.get("via"))
            existing = next(
                (
                    rel
                    for rel in self._driver.relationships
                    if (
                        rel["kind"],
                        rel["from_id"],
                        rel["to_id"],
                        rel.get("line"),
                        rel.get("via"),
                    )
                    == key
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
        limit = int(params["limit"])
        scored: list[dict[str, Any]] = []
        for node in self._driver.nodes:
            if "CodeChunk" not in node.get("labels", []):
                continue
            vector = node.get("embedding")
            if not isinstance(vector, list) or len(vector) != len(query):
                continue
            score = _cosine(query, [float(value) for value in vector])
            scored.append({**self._chunk_row(node), "score": score})
        scored.sort(key=lambda row: (-row["score"], row["id"]))
        return [
            row
            for row in scored
            if row["repo_id"] == repo_id and _passes(row, "owner_kind", params)
        ][:limit]

    def _text_hits(self, index_name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Count matching words. Anything that is not a plain word query fails to parse."""
        parsed = _LUCENE.fullmatch(params["lucene"])
        assert parsed is not None, params["lucene"]
        repo_id, field, words = parsed.groups()
        chunks = index_name == "code_chunk_text"
        shape = self._chunk_row if chunks else _symbol_row
        kind_key = "owner_kind" if chunks else "kind"
        hits: list[dict[str, Any]] = []
        for node in self._driver.nodes:
            indexed = set(str(node.get(field, "")).lower().split())
            score = len(indexed & set(words.split()))
            if score and node["repo_id"] == repo_id:
                hits.append({**shape(node), "score": float(score)})
        hits.sort(key=lambda row: (-row["score"], row["id"]))
        # Neo4j applies the index limit first, and only then the filters.
        hits = hits[: int(params["index_limit"])]
        return [row for row in hits if _passes(row, kind_key, params)][: int(params["limit"])]

    def _named_symbols(self, labels: list[str], params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [
            _symbol_row(node)
            for node in self._driver.nodes
            if node["labels"][0] in labels
            and node["repo_id"] == params["repo_id"]
            and node.get("name") == params["name"]
        ]
        rows.sort(key=lambda row: (row["file_path"], row["start_line"] or 0, row["id"]))
        return rows[: int(params["limit"])]


    def _chunk_row(self, node: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "repo_id", "file_path", "kind", "start_line", "end_line", "part")
        owner_id = next(
            (
                rel["to_id"]
                for rel in self._driver.relationships
                if rel["kind"] == "CHUNK_OF" and rel["from_id"] == node["id"]
            ),
            None,
        )
        owner = {} if owner_id is None else _symbol_row(self._node(owner_id))
        return {
            **{key: node.get(key) for key in keys},
            "owner_kind": owner.get("kind"),
            "owner_name": owner.get("qualified_name"),
            "owner_start_line": owner.get("start_line"),
            "owner_end_line": owner.get("end_line"),
        }

    def _node(self, node_id: str) -> dict[str, Any]:
        return next(node for node in self._driver.nodes if node["id"] == node_id)

    def _links(self, kinds: set[str], repo_id: str) -> list[dict[str, Any]]:
        return [
            rel
            for rel in self._driver.relationships
            if rel["kind"] in kinds and rel["repo_id"] == repo_id
        ]

    def _neighbors(
        self, kinds: set[str], forward: bool, backward: bool, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        # Reversed, because the server does not promise to keep the order of the ids.
        for source_id in reversed(params["ids"]):
            found: list[tuple[dict[str, Any], str]] = []
            for rel in self._links(kinds, params["repo_id"]):
                if forward and rel["from_id"] == source_id:
                    found.append((rel, rel["to_id"]))
                elif backward and rel["to_id"] == source_id:
                    found.append((rel, rel["from_id"]))
            found.sort(
                key=lambda item: (item[0]["resolution"] != "exact", item[0]["line"], item[1])
            )
            for rel, other_id in found[: int(params["fan_out"])]:
                rows.append(
                    {
                        "source_id": source_id,
                        "from_id": rel["from_id"],
                        "to_id": rel["to_id"],
                        **_link_row(rel),
                        **_graph_row(self._node(other_id)),
                    }
                )
        return rows

    def _class_methods(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [
            {
                "class_id": rel["from_id"],
                "line": rel["line"],
                "resolution": rel["resolution"],
                **_graph_row(self._node(rel["to_id"])),
            }
            for rel in self._links({"DEFINES"}, params["repo_id"])
            if rel["from_id"] in params["ids"]
        ]
        rows = [row for row in rows if row["kind"] == "Method"]
        rows.sort(key=lambda row: (row["start_line"], row["id"]))
        return rows[: int(params["limit"])]

    def _shortest_path(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        links = self._links({"CALLS", "REFERENCES", "INHERITS"}, params["repo_id"])
        paths: list[tuple[str, list[dict[str, Any]]]] = [
            (start, []) for start in params["from_ids"]
        ]
        for _ in range(6):
            paths = [
                (start, [*path, rel])
                for start, path in paths
                for rel in links
                if rel["from_id"] == (path[-1]["to_id"] if path else start)
                and rel["to_id"] not in {start, *(step["to_id"] for step in path)}
            ]
            done = [(start, path) for start, path in paths if path[-1]["to_id"] in params["to_ids"]]
            if done:
                start, best = min(
                    done,
                    key=lambda item: (
                        sum(rel["resolution"] != "exact" for rel in item[1]),
                        [item[0], *(rel["to_id"] for rel in item[1])],
                    ),
                )
                empty = dict.fromkeys(("edge_kind", "via", "line", "resolution"))
                return [
                    {**_graph_row(self._node(start)), **empty},
                    *({**_graph_row(self._node(rel["to_id"])), **_link_row(rel)} for rel in best),
                ]
        return []

    def _most_linked(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        links = self._links({"CALLS", "REFERENCES", "INHERITS"}, params["repo_id"])
        rows = [
            {
                "name": node["qualified_name"],
                "kind": node["labels"][0],
                "links": sum(rel["to_id"] == node["id"] for rel in links),
            }
            for node in self._driver.nodes
            if node["labels"][0] in {"Class", "Function", "Method"}
            and node["repo_id"] == params["repo_id"]
            and node["file_path"] in params["paths"]
        ]
        rows = [row for row in rows if row["links"]]
        rows.sort(key=lambda row: (-row["links"], row["name"]))
        return rows[: int(params["limit"])]


def _passes(row: dict[str, Any], kind_key: str, params: dict[str, Any]) -> bool:
    paths, kinds = params.get("paths"), params.get("kinds")
    return (paths is None or row["file_path"] in paths) and (
        kinds is None or row[kind_key] in kinds
    )


def _graph_row(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "kind": node["labels"][0],
        "name": node.get("qualified_name") or node.get("path") or node.get("name"),
        "path": node.get("file_path") or node.get("path"),
        "start_line": node.get("start_line"),
        "end_line": node.get("end_line"),
        "unresolved_calls": node.get("unresolved_calls"),
    }


def _link_row(rel: dict[str, Any]) -> dict[str, Any]:
    return {
        "edge_kind": rel["kind"],
        "via": rel.get("via"),
        "line": rel["line"],
        "resolution": rel["resolution"],
    }


def _symbol_row(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "repo_id": node["repo_id"],
        "kind": node["labels"][0],
        "name": node.get("name"),
        "qualified_name": node.get("qualified_name") or node.get("path"),
        "file_path": node.get("file_path") or node.get("path"),
        "start_line": node.get("start_line"),
        "end_line": node.get("end_line"),
    }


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
        self.vector_index_properties: list[str] | None = None
        # Lower this to mimic filtered vector search returning too few hits.
        self.vector_search_cap = 1_000_000

    def session(self, database: str | None = None) -> FakeNeo4jSession:
        return FakeNeo4jSession(self)

    def add_node(self, *, repo_id: str, node_id: str, labels: list[str]) -> None:
        self.nodes.append({"repo_id": repo_id, "id": node_id, "labels": labels})
