"""Erreurs : un message clair pour l'utilisateur, le détail technique dans le journal.

Principe : le code métier lève des erreurs précises (AppError et ses sous-classes) ou
laisse passer celles des bibliothèques ; `explain` les traduit en un seul endroit, pour
l'interface web comme pour la ligne de commande. Les erreurs des fournisseurs d'IA arrivent
déjà traduites en erreurs communes (plico/providers/base.py) : aucun fournisseur n'est cité ici.
"""
import psycopg
from psycopg_pool import PoolTimeout

from plico.providers.base import AuthError, ProviderError, QuotaError, RequestError, TemporaryError

DAILY_QUOTA_SECONDS = 90  # au-delà, le quota épuisé est celui de la journée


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
    """Un service extérieur (IA, base de données) ne répond pas : réessayer plus tard."""

    status = 503


def explain(error: Exception) -> AppError | None:
    """Traduit une erreur connue en AppError ; None si elle est inattendue (bug)."""
    if isinstance(error, AppError):
        return error
    if isinstance(error, PoolTimeout):  # toutes les connexions sont prises : affluence, pas panne
        return ServiceUnavailable("Plico est très sollicité en ce moment : réessayez dans un instant.")
    if isinstance(error, psycopg.OperationalError):
        return ServiceUnavailable(
            "La base de données ne répond pas. Vérifiez qu'elle est lancée "
            "(docker compose up -d)."
        )
    if isinstance(error, ProviderError):
        who = f"Le service d'IA ({error.provider})"
        if isinstance(error, QuotaError):
            if error.retry_after and error.retry_after > DAILY_QUOTA_SECONDS:
                return ServiceUnavailable(
                    f"{who} a atteint son quota pour aujourd'hui. Réessayez plus tard, "
                    "ou passez à un forfait supérieur ou à un autre fournisseur dans .env."
                )
            return ServiceUnavailable(
                f"{who} a atteint son quota. Attendez une minute avant de réessayer, "
                "ou vérifiez les limites de votre compte."
            )
        if isinstance(error, TemporaryError):
            return ServiceUnavailable(
                f"{who} est surchargé ou injoignable ({error}). Réessayez dans quelques instants."
            )
        if isinstance(error, AuthError):
            return AppError(f"{who} refuse la clé API : vérifiez la clé dans le fichier .env.", 502)
        if isinstance(error, RequestError):
            return AppError(f"{who} a refusé la requête : {error}", 502)
    return None
