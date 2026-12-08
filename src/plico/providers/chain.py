"""Modèle principal + modèle de secours, quel que soit le fournisseur."""
import logging
import threading
import time
from collections.abc import Callable
from typing import Protocol, TypeVar

from pydantic import BaseModel

from plico.errors import ServiceUnavailable
from plico.providers.base import AssistantTurn, Message, TemporaryError, Tool
from plico.retry import with_retry

log = logging.getLogger(__name__)

# Après une panne du modèle principal, on passe directement au secours pendant ce temps.
SKIP_PRIMARY_SECONDS = 600
# Au-delà du nombre d'appels simultanés permis, une analyse attend son tour au plus ce temps.
SLOT_WAIT_SECONDS = 60
T = TypeVar("T")


class GenerationUnavailable(ServiceUnavailable):
    """Aucun modèle de génération n'a répondu."""


class Model(Protocol):
    """Un modèle précis chez un fournisseur (ce que fournit chaque adaptateur)."""

    name: str
    provider: str

    @property
    def context_tokens(self) -> int: ...

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str: ...

    def chat(self, system: str, messages: list[Message], tools: list[Tool]) -> AssistantTurn:
        """Un tour de conversation avec outils : le modèle répond ou demande des outils."""
        ...


class ModelChain:
    """Essaie le modèle principal, puis le secours en cas d'erreur temporaire.

    Une seule tentative par modèle quand un secours suit (on bascule vite), deux pour le
    dernier modèle de la liste : c'est la dernière chance avant de renoncer.
    """

    def __init__(self, models: list[Model], max_concurrent: int = 0):
        self.models = models
        self.skip_primary_until = 0.0
        # Appels simultanés à la même clé d'IA (0 : sans limite). Le fournisseur limite le nombre de
        # requêtes par minute : au-delà, les analyses font la queue ici au lieu d'échouer chez lui.
        self.slots = threading.BoundedSemaphore(max_concurrent) if max_concurrent > 0 else None

    @property
    def context_tokens(self) -> int:
        # La fiche doit pouvoir être lue par le modèle de secours aussi.
        return min(model.context_tokens for model in self.models)

    @property
    def description(self) -> str:
        return " puis ".join(f"{m.provider}/{m.name}" for m in self.models)

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str:
        return self._first_answer(lambda model: model.generate(system, prompt, schema))

    def chat(self, system: str, messages: list[Message], tools: list[Tool]) -> AssistantTurn:
        # Un agent peut changer de modèle en cours de route : la conversation est au format
        # commun, et chaque adaptateur la traduit pour son modèle (voir AssistantTurn.raw).
        return self._first_answer(lambda model: model.chat(system, messages, tools))

    def _first_answer(self, call: Callable[[Model], T]) -> T:
        if self.slots is None:
            return self._try_models(call)
        if not self.slots.acquire(timeout=SLOT_WAIT_SECONDS):
            log.warning("Toutes les places d'appel au modèle sont prises depuis %s s", SLOT_WAIT_SECONDS)
            raise GenerationUnavailable(
                "Plico est très sollicité en ce moment : toutes les analyses en cours occupent le service "
                "d'IA. Réessayez dans une minute.")
        try:
            return self._try_models(call)
        finally:
            self.slots.release()

    def _try_models(self, call: Callable[[Model], T]) -> T:
        models = self.models
        if len(models) > 1 and time.monotonic() < self.skip_primary_until:
            models = models[1:]
        last_error: Exception | None = None
        for position, model in enumerate(models):
            last = position == len(models) - 1
            try:
                return with_retry(lambda: call(model), max_attempts=2 if last else 1)
            except TemporaryError as error:
                last_error = error
                if model is self.models[0] and len(self.models) > 1:
                    self.skip_primary_until = time.monotonic() + SKIP_PRIMARY_SECONDS
                    log.warning("%s indisponible (%s), repli sur %s", model.name, error, self.models[1].name)
        raise GenerationUnavailable(
            "Le modèle d'IA ne répond pas en ce moment (service surchargé ou quota atteint). "
            "Réessayez dans quelques minutes, ou utilisez le mode « Passages seuls »."
        ) from last_error
