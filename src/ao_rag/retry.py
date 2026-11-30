"""Relance des appels Gemini sur les erreurs temporaires (quota, panne serveur)."""
import time
from collections.abc import Callable
from typing import TypeVar

import httpx
from google.genai import errors

try:  # le SDK google-genai 3.x passe par httpx2, les versions précédentes par httpx
    import httpx2

    TIMEOUT_ERRORS: tuple[type[Exception], ...] = (httpx.TimeoutException, httpx2.TimeoutException)
except ImportError:
    TIMEOUT_ERRORS = (httpx.TimeoutException,)
TEMPORARY_ERRORS = (errors.APIError, *TIMEOUT_ERRORS)

MAX_ATTEMPTS = 5
T = TypeVar("T")


def is_temporary(error: Exception) -> bool:
    """Quota (429), panne ou surcharge serveur (5xx), ou délai dépassé."""
    if isinstance(error, TIMEOUT_ERRORS):
        return True
    return isinstance(error, errors.APIError) and (error.code == 429 or error.code >= 500)


def with_retry(call: Callable[[], T], max_attempts: int = MAX_ATTEMPTS) -> T:
    for attempt in range(1, max_attempts + 1):
        try:
            return call()
        except TEMPORARY_ERRORS as error:
            if not is_temporary(error) or attempt == max_attempts:
                raise
            time.sleep(2**attempt)
    raise RuntimeError("unreachable")
