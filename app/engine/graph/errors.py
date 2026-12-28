class Neo4jUnavailable(Exception):
    """Raised when graph helpers are used without a Neo4j driver."""
