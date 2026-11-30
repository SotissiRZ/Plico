"""Erreurs : un message clair pour l'utilisateur, le détail technique dans le journal.

Principe : le code métier lève des erreurs précises (AppError et ses sous-classes) ou
laisse passer celles des bibliothèques ; `explain` les traduit en un seul endroit, pour
l'interface web comme pour la ligne de commande.
"""
import psycopg
from google.genai import errors as genai_errors

from ao_rag.retry import NETWORK_ERRORS, TIMEOUT_ERRORS


class AppError(Exception):
    """Erreur prévue, avec un message destiné à l'utilisateur (pas au développeur)."""

    status = 400

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        if status is not None:
            self.status = status


class InvalidDocument(AppError):
    """Le fichier envoyé ne peut pas être indexé (vide, corrompu, protégé, illisible)."""

    status = 422


class ServiceUnavailable(AppError):
    """Un service extérieur (Gemini, base de données) ne répond pas : réessayer plus tard."""

    status = 503


def explain(error: Exception) -> AppError | None:
    """Traduit une erreur connue en AppError ; None si elle est inattendue (bug)."""
    if isinstance(error, AppError):
        return error
    if isinstance(error, psycopg.OperationalError):
        return ServiceUnavailable(
            "La base de données ne répond pas. Vérifie qu'elle est lancée "
            "(docker compose up -d)."
        )
    if isinstance(error, genai_errors.APIError):
        message = str(error.message or "")
        if error.code in (401, 403) or "API key" in message:
            return AppError(
                "La clé Gemini est refusée : vérifie GEMINI_API_KEY dans le fichier .env.", 502
            )
        if error.code == 429:
            return ServiceUnavailable(
                "Quota Gemini atteint. Attends une minute avant de réessayer, "
                "ou vérifie les limites de ton compte."
            )
        if error.code >= 500:
            return ServiceUnavailable(
                "Gemini est surchargé ou en panne. Réessaie dans quelques instants."
            )
        return AppError(f"Gemini a refusé la requête ({error.code}) : {message}", 502)
    if isinstance(error, TIMEOUT_ERRORS):
        return ServiceUnavailable("Gemini met trop de temps à répondre. Réessaie dans un instant.")
    if isinstance(error, NETWORK_ERRORS):
        return ServiceUnavailable("Impossible de joindre Gemini : vérifie la connexion internet.")
    return None
