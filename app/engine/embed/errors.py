class EmbeddingError(Exception):
    """Raised when chunk embeddings cannot be produced or stored."""


class EmbeddingModelError(EmbeddingError):
    """Raised when the embedding model cannot be loaded or run."""


class EmbeddingDimensionError(EmbeddingError):
    """Raised when a vector length does not match EMBEDDING_DIMENSIONS."""
