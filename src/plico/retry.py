"""Relance des appels aux fournisseurs d'IA sur les erreurs temporaires, quel que soit le fournisseur."""
import time
from collections.abc import Callable
from typing import TypeVar

from plico.providers.base import TemporaryError

MAX_ATTEMPTS = 5
# Au-delà, le quota épuisé est celui de la journée : attendre n'a pas de sens.
MAX_SERVER_WAIT_SECONDS = 90
T = TypeVar("T")


def with_retry(call: Callable[[], T], max_attempts: int = MAX_ATTEMPTS) -> T:
    for attempt in range(1, max_attempts + 1):
        try:
            return call()
        except TemporaryError as error:
            if attempt == max_attempts:
                raise
            # Quota par minute : le fournisseur dit combien attendre, on respecte ce délai
            # plutôt que de deviner (un document de 50 pages dépasse le quota gratuit d'une minute).
            wait = error.retry_after
            if wait is not None and wait > MAX_SERVER_WAIT_SECONDS:
                raise
            time.sleep(wait + 1 if wait is not None else 2**attempt)
    raise RuntimeError("unreachable")
