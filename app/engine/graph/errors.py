class Neo4jUnavailable(Exception):
    """Raised when graph helpers are used without a Neo4j driver."""


class GraphDeleteError(Exception):
    """Raised when Neo4j nodes for a repo cannot be deleted."""
