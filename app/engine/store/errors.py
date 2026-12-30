class PostgresUnavailable(Exception):
    """Raised when ingest storage is used without a Postgres pool."""


class RepoBusy(Exception):
    """Raised when a repository is queued or currently ingesting."""
