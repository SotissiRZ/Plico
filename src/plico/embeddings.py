"""Interface commune des modèles d'embeddings (les adaptateurs sont dans plico/providers)."""
import math
from typing import Protocol


class Embedder(Protocol):
    name: str  # « fournisseur/modèle » : la base retient celui qui l'a indexée
    dimension: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...
    def embed_queries(self, texts: list[str]) -> list[list[float]]: ...


def normalize(vector: list[float]) -> list[float]:
    """Vecteur de longueur 1 : la similarité cosinus devient comparable d'un modèle à l'autre."""
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]
