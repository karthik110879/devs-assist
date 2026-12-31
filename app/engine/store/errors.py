class PostgresUnavailable(Exception):
    """Raised when ingest storage is used without a Postgres pool."""


class RepoBusy(Exception):
    """Raised when a repository is queued or currently ingesting."""


class RepoGone(Exception):
    """Raised when a repository was deleted before its query could start."""


class ConversationNotFound(Exception):
    """Raised when a conversation id is unknown."""


class ConversationBusy(Exception):
    """Raised when a conversation already has an unfinished query."""


class TooManyQueries(Exception):
    """Raised when the limit on unfinished queries is reached."""
