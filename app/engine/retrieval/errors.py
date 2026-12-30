class StaleIndex(Exception):
    """Raised when a repo must be re-ingested before it can be queried."""
