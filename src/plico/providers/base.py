"""Erreurs communes à tous les fournisseurs d'IA (Gemini, OpenAI, xAI, Mistral, Ollama…).

Chaque adaptateur traduit les erreurs de SON fournisseur dans ces quelques classes. Le reste
de Plico (relances, messages à l'utilisateur, repli sur le modèle de secours) ne connaît
qu'elles : changer de fournisseur ne demande donc qu'un nouvel adaptateur.
"""


class ProviderError(Exception):
    """Erreur renvoyée par un fournisseur d'IA."""

    def __init__(self, message: str, provider: str):
        super().__init__(message)
        self.provider = provider


class TemporaryError(ProviderError):
    """Surcharge, panne (5xx), délai dépassé ou coupure réseau : réessayer a un sens."""

    def __init__(self, message: str, provider: str, retry_after: float | None = None):
        super().__init__(message, provider)
        self.retry_after = retry_after  # attente demandée par le fournisseur, en secondes


class QuotaError(TemporaryError):
    """Quota atteint (429). retry_after distingue le quota par minute de celui du jour."""


class AuthError(ProviderError):
    """Clé API absente, invalide ou refusée."""


class RequestError(ProviderError):
    """Requête refusée (modèle inconnu, option non prise en charge…) : réessayer ne sert à rien."""
