"""Ce que tous les fournisseurs d'IA ont en commun : erreurs et format de l'appel d'outils.

Chaque adaptateur traduit les erreurs de SON fournisseur dans ces quelques classes. Le reste
de Plico (relances, messages à l'utilisateur, repli sur le modèle de secours) ne connaît
qu'elles : changer de fournisseur ne demande donc qu'un nouvel adaptateur. Il en va de même
pour les messages d'une boucle agentique (bas du fichier).
"""
from dataclasses import dataclass, field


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


# --- Appel d'outils : un format commun, traduit par chaque adaptateur ------------------
#
# Chaque fournisseur a son propre format : Gemini parle de « function_call » et
# « function_response », Anthropic de blocs « tool_use » et « tool_result », les API
# compatibles OpenAI de « tool_calls » et de messages « tool ». L'agent (plico/agent.py)
# ne manipule que les classes ci-dessous ; chaque adaptateur fait la traduction dans les
# deux sens. Changer de fournisseur ne change donc rien à la boucle agentique.


@dataclass(frozen=True)
class Tool:
    """Un outil proposé au modèle : son nom, à quoi il sert, et ses paramètres (schéma JSON)."""

    name: str
    description: str
    parameters: dict


@dataclass(frozen=True)
class ToolCall:
    """Le modèle demande d'exécuter un outil. `invalid` : arguments illisibles (JSON cassé)."""

    id: str
    name: str
    arguments: dict
    invalid: str = ""


@dataclass(frozen=True)
class ToolResult:
    """Ce que l'outil renvoie au modèle, rattaché à l'appel par son identifiant."""

    call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class UserText:
    text: str


@dataclass(frozen=True)
class AssistantTurn:
    """Un tour du modèle : du texte, et éventuellement des appels d'outils.

    `raw` garde la réponse telle que le fournisseur l'a renvoyée, pour la lui renvoyer à
    l'identique au tour suivant : certains modèles y joignent leur raisonnement signé (blocs
    « thinking » chez Anthropic, « thought_signature » chez Gemini) et le réclament. Elle n'est
    réutilisée que par le même modèle (`model`) ; un autre modèle reçoit la version commune.
    """

    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    raw: object = None


@dataclass(frozen=True)
class ToolResults:
    results: list[ToolResult]


Message = UserText | AssistantTurn | ToolResults
