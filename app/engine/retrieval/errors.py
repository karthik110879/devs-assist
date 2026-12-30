class StaleIndex(Exception):
    """Raised when a repo must be re-ingested before it can be queried."""


class RepoNotFound(Exception):
    """Raised when a repo id is not in the catalog."""


class RepoNotReady(Exception):
    """Raised when a repo has not finished ingest."""


class SnapshotChanged(Exception):
    """Raised when a repo was re-ingested or deleted while a query was using it."""


class PathNotFound(Exception):
    """Raised when a path has no stored source. The message suggests similar paths."""


class SymbolNotFound(Exception):
    """Raised when a symbol has no graph node."""


class InvalidPattern(Exception):
    """Raised when a search pattern is malformed or too expensive to run."""


class RetrievalTimeout(Exception):
    """Raised when a lookup takes longer than its time limit."""
