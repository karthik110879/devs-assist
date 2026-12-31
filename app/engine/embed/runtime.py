import logging
import threading
from typing import Any

from app.engine.embed.errors import EmbeddingDimensionError, EmbeddingModelError

logger = logging.getLogger(__name__)

ENCODE_BATCH = 32
_MODELS: dict[str, Any] = {}
_LOAD_LOCK = threading.Lock()


class SentenceTransformerEmbedder:
    def __init__(self, model: Any, dimensions: int) -> None:
        self._model = model
        self.dimensions = dimensions

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            encoded = self._model.encode(
                texts,
                batch_size=ENCODE_BATCH,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        except Exception as exc:
            raise EmbeddingModelError("Embedding model failed") from exc
        vectors = [[float(value) for value in row] for row in encoded]
        if any(len(vector) != self.dimensions for vector in vectors):
            raise EmbeddingDimensionError("Embedding dimensions do not match")
        return vectors


def load_embedder(model_name: str, dimensions: int) -> SentenceTransformerEmbedder:
    try:
        # Loading takes seconds, so a second caller waits instead of loading its own copy.
        with _LOAD_LOCK:
            model = _MODELS.get(model_name)
            if model is None:
                from sentence_transformers import SentenceTransformer

                logger.info("Loading embedding model")
                model = SentenceTransformer(model_name)
                _MODELS[model_name] = model
        model_dimensions = int(model.get_embedding_dimension())
    except EmbeddingDimensionError:
        raise
    except Exception as exc:
        raise EmbeddingModelError("Embedding model failed") from exc
    if model_dimensions != dimensions:
        raise EmbeddingDimensionError("Embedding dimensions do not match")
    return SentenceTransformerEmbedder(model, dimensions)
