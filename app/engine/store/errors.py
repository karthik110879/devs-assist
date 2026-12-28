class PostgresUnavailable(Exception):
    """Raised when ingest storage is used without a Postgres pool."""
