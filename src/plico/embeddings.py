"""Embeddings Gemini, normalisés car la dimension réduite ne l'est pas par l'API."""
import math
from typing import Protocol

from google import genai
from google.genai import types

from plico.retry import with_retry

BATCH_SIZE = 50


class Embedder(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...
    def embed_queries(self, texts: list[str]) -> list[list[float]]: ...


def normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]


class GeminiEmbedder:
    def __init__(self, api_key: str, model: str, dimension: int):
        if not api_key:
            raise ValueError("GEMINI_API_KEY est vide : ajoute-la dans le fichier .env")
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.dimension = dimension

    def _embed(self, texts: list[str], task_type: str) -> list[list[float]]:
        config = types.EmbedContentConfig(
            task_type=task_type, output_dimensionality=self.dimension
        )
        response = with_retry(
            lambda: self.client.models.embed_content(
                model=self.model, contents=texts, config=config
            )
        )
        return [normalize(item.values) for item in response.embeddings]

    def _embed_batched(self, texts: list[str], task_type: str) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            vectors.extend(self._embed(texts[start : start + BATCH_SIZE], task_type))
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed_batched(texts, "RETRIEVAL_DOCUMENT")

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], "RETRIEVAL_QUERY")[0]

    def embed_queries(self, texts: list[str]) -> list[list[float]]:
        """Plusieurs questions en un seul appel (la fiche en pose une par champ)."""
        return self._embed_batched(texts, "RETRIEVAL_QUERY")
