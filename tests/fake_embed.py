import hashlib
import math


class FakeEmbedder:
    def __init__(self, dimensions: int = 384, *, fail: bool = False) -> None:
        self.dimensions = dimensions
        self.fail = fail

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if self.fail:
            raise RuntimeError("embedding model failed")
        return [_vector(text, self.dimensions) for text in texts]


def _vector(text: str, dimensions: int) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values = [((digest[index % len(digest)] / 255.0) * 2) - 1 for index in range(dimensions)]
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [value / norm for value in values]
