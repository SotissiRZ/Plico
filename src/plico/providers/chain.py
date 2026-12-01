"""Modèle principal + modèle de secours, quel que soit le fournisseur."""
import logging
import time
from typing import Protocol

from pydantic import BaseModel

from plico.errors import ServiceUnavailable
from plico.providers.base import TemporaryError
from plico.retry import with_retry

log = logging.getLogger(__name__)

# Après une panne du modèle principal, on passe directement au secours pendant ce temps.
SKIP_PRIMARY_SECONDS = 600


class GenerationUnavailable(ServiceUnavailable):
    """Aucun modèle de génération n'a répondu."""


class Model(Protocol):
    """Un modèle précis chez un fournisseur (ce que fournit chaque adaptateur)."""

    name: str
    provider: str

    @property
    def context_tokens(self) -> int: ...

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str: ...


class ModelChain:
    """Essaie le modèle principal, puis le secours en cas d'erreur temporaire.

    Une seule tentative par modèle quand un secours suit (on bascule vite), deux pour le
    dernier modèle de la liste : c'est la dernière chance avant de renoncer.
    """

    def __init__(self, models: list[Model]):
        self.models = models
        self.skip_primary_until = 0.0

    @property
    def context_tokens(self) -> int:
        # La fiche doit pouvoir être lue par le modèle de secours aussi.
        return min(model.context_tokens for model in self.models)

    @property
    def description(self) -> str:
        return " puis ".join(f"{m.provider}/{m.name}" for m in self.models)

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str:
        models = self.models
        if len(models) > 1 and time.monotonic() < self.skip_primary_until:
            models = models[1:]
        last_error: Exception | None = None
        for position, model in enumerate(models):
            last = position == len(models) - 1
            try:
                return with_retry(
                    lambda: model.generate(system, prompt, schema), max_attempts=2 if last else 1
                )
            except TemporaryError as error:
                last_error = error
                if model is self.models[0] and len(self.models) > 1:
                    self.skip_primary_until = time.monotonic() + SKIP_PRIMARY_SECONDS
                    log.warning("%s indisponible (%s), repli sur %s", model.name, error, self.models[1].name)
        raise GenerationUnavailable(
            "Le modèle d'IA ne répond pas en ce moment (service surchargé ou quota atteint). "
            "Réessaie dans quelques minutes, ou utilise le mode « Passages seuls »."
        ) from last_error
