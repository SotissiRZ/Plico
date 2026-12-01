"""Relance des appels Gemini sur les erreurs temporaires (quota, panne serveur)."""
import re
import time
from collections.abc import Callable
from typing import TypeVar

import httpx
from google.genai import errors

try:  # le SDK google-genai 3.x passe par httpx2, les versions précédentes par httpx
    import httpx2

    TIMEOUT_ERRORS: tuple[type[Exception], ...] = (httpx.TimeoutException, httpx2.TimeoutException)
    # Coupure réseau, connexion refusée ou interrompue (inclut les délais dépassés).
    NETWORK_ERRORS: tuple[type[Exception], ...] = (httpx.TransportError, httpx2.TransportError)
except ImportError:
    TIMEOUT_ERRORS = (httpx.TimeoutException,)
    NETWORK_ERRORS = (httpx.TransportError,)
TEMPORARY_ERRORS = (errors.APIError, *NETWORK_ERRORS)

MAX_ATTEMPTS = 5
# Au-delà, le quota épuisé est celui de la journée : attendre n'a pas de sens.
MAX_SERVER_WAIT_SECONDS = 90
T = TypeVar("T")


def is_temporary(error: Exception) -> bool:
    """Quota (429), panne ou surcharge serveur (5xx), délai dépassé ou coupure réseau."""
    if isinstance(error, NETWORK_ERRORS):
        return True
    return isinstance(error, errors.APIError) and (error.code == 429 or error.code >= 500)


def server_retry_delay(error: Exception) -> float | None:
    """Attente demandée par Google (RetryInfo « retryDelay »: "59s"), si elle est indiquée."""
    def find(node):
        if isinstance(node, dict):
            if isinstance(node.get("retryDelay"), str):
                return node["retryDelay"]
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                if (found := find(child)) is not None:
                    return found
        return None

    delay = find(getattr(error, "details", None))
    match = re.fullmatch(r"(\d+(?:\.\d+)?)s", delay or "")
    return float(match.group(1)) if match else None


def with_retry(call: Callable[[], T], max_attempts: int = MAX_ATTEMPTS) -> T:
    for attempt in range(1, max_attempts + 1):
        try:
            return call()
        except TEMPORARY_ERRORS as error:
            if not is_temporary(error) or attempt == max_attempts:
                raise
            # Quota par minute : Google dit combien attendre, on respecte ce délai plutôt
            # que de deviner (un document de 50 pages dépasse le quota gratuit d'une minute).
            wait = server_retry_delay(error)
            if wait is not None and wait > MAX_SERVER_WAIT_SECONDS:
                raise
            time.sleep(wait + 1 if wait is not None else 2**attempt)
    raise RuntimeError("unreachable")
