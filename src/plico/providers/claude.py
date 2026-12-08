"""Adaptateur Anthropic (Claude), avec le SDK officiel `anthropic`.

Points propres à Anthropic, gérés ici et nulle part ailleurs :
- sortie structurée par `messages.parse(output_format=<modèle Pydantic>)` : le SDK adapte le
  schéma aux règles de l'API et revalide la réponse ;
- pas de `temperature` (refusée par les modèles récents) : le raisonnement est réglé par l'effort ;
- refus de sécurité (`stop_reason == "refusal"`) : repli automatique côté serveur sur un autre
  modèle pour les modèles qui le permettent (paramètre `fallbacks`) ;
- pas d'API d'embeddings : la recherche reste chez un autre fournisseur (EMBEDDING_PROVIDER) ;
- appel d'outils : blocs `tool_use` dans la réponse, blocs `tool_result` dans le message
  suivant ; la réponse est renvoyée telle quelle (avec ses blocs de raisonnement signés).
"""
import anthropic
from pydantic import BaseModel

from plico.providers.base import (
    AssistantTurn, AuthError, Message, QuotaError, RequestError, TemporaryError, Tool, ToolCall,
    ToolResults, UserText,
)

PROVIDER = "anthropic"
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_CONTEXT_TOKENS = 200_000  # si l'API des modèles ne répond pas : valeur prudente
MAX_TOKENS = 16_000  # réponses et fiches tiennent largement dedans
REQUEST_TIMEOUT_SECONDS = 120
STRUCTURED_TIMEOUT_SECONDS = 300  # fiche en lecture intégrale : tout un dossier en entrée
EFFORT = "medium"  # profondeur de raisonnement ; c'est déjà la valeur par défaut de claude-opus-5-5
# Modèles acceptant le repli serveur en cas de refus de sécurité (mode « default » : l'API
# choisit le modèle de repli selon la catégorie du refus).
REFUSAL_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5",
                           "claude-opus-5", "claude-sonnet-5-5"}
REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def translate_error(error: Exception) -> Exception:
    """Erreur du SDK Anthropic -> erreur commune (base.py). Les autres sont rendues telles quelles."""
    if isinstance(error, anthropic.RateLimitError):
        retry_after = error.response.headers.get("retry-after", "")
        seconds = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else None
        return QuotaError(str(error.message), PROVIDER, retry_after=seconds)
    if isinstance(error, anthropic.InternalServerError):  # 5xx, dont 529 « overloaded »
        return TemporaryError(str(error.message), PROVIDER)
    if isinstance(error, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return AuthError(str(error.message), PROVIDER)
    if isinstance(error, anthropic.APIStatusError):  # 400, 404 (modèle inconnu), 422…
        return RequestError(f"{error.status_code} : {error.message}", PROVIDER)
    if isinstance(error, anthropic.APITimeoutError):
        return TemporaryError("délai de réponse dépassé", PROVIDER)
    if isinstance(error, anthropic.APIConnectionError):
        return TemporaryError(f"connexion impossible ({error})", PROVIDER)
    return error


def _call(function):
    try:
        return function()
    except Exception as error:
        translated = translate_error(error)
        if translated is error:
            raise
        raise translated from error


def _text(message) -> str:
    """Texte de la réponse ; les blocs de raisonnement (thinking) sont ignorés."""
    _check_refusal(message)
    return "".join(block.text for block in message.content if block.type == "text").strip()


def _check_refusal(message) -> None:
    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise RequestError(
            "le modèle a refusé de répondre" + (f" (catégorie : {category})" if category else ""), PROVIDER)


class AnthropicModel:
    provider = PROVIDER

    def __init__(self, model: str, api_key: str = "", context_tokens: int | None = None,
                 client: anthropic.Anthropic | None = None):
        if client is None:
            try:
                # Sans clé explicite, le SDK cherche lui-même (ANTHROPIC_API_KEY, profil `ant auth login`…).
                # Les relances sont faites par Plico (modèle de secours, délai de quota) : pas en double.
                options = {"max_retries": 0, "timeout": REQUEST_TIMEOUT_SECONDS}
                client = anthropic.Anthropic(api_key=api_key, **options) if api_key else anthropic.Anthropic(**options)
            except anthropic.AnthropicError as error:
                raise ValueError(
                    "Aucune clé Anthropic : renseignez LLM_API_KEY ou ANTHROPIC_API_KEY dans .env"
                ) from error
        self.client = client
        self.name = model
        self._context_tokens = context_tokens

    @property
    def context_tokens(self) -> int:
        """Taille de la fenêtre de lecture, demandée une fois à l'API des modèles."""
        if self._context_tokens is None:
            try:
                self._context_tokens = self.client.models.retrieve(self.name).max_input_tokens
            except Exception:
                self._context_tokens = None
            self._context_tokens = self._context_tokens or DEFAULT_CONTEXT_TOKENS
        return self._context_tokens

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str:
        messages = [{"role": "user", "content": prompt}]
        if schema is not None:
            # Sortie structurée : le SDK envoie le schéma (adapté) et valide la réponse.
            client = self.client.with_options(timeout=STRUCTURED_TIMEOUT_SECONDS)
            message = _call(lambda: client.messages.parse(
                model=self.name, max_tokens=MAX_TOKENS, system=system, messages=messages,
                output_format=schema))
            return _text(message)
        return _text(self._create(system, messages))

    def chat(self, system: str, messages: list[Message], tools: list[Tool]) -> AssistantTurn:
        message = self._create(system, [self._message(m) for m in messages], tools=[
            {"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools])
        _check_refusal(message)
        text = "".join(block.text for block in message.content if block.type == "text").strip()
        calls = [ToolCall(block.id, block.name, dict(block.input or {}))
                 for block in message.content if block.type == "tool_use"]
        return AssistantTurn(text, calls, self.name, raw=message.content)

    def _create(self, system: str, messages: list, **extra):
        request = {"model": self.name, "max_tokens": MAX_TOKENS, "system": system,
                   "messages": messages, "output_config": {"effort": EFFORT}, **extra}
        if self.name in REFUSAL_FALLBACK_MODELS:
            return _call(lambda: self.client.beta.messages.create(
                **request, betas=[REFUSAL_FALLBACK_BETA], fallbacks="default"))
        return _call(lambda: self.client.messages.create(**request))

    def _message(self, message: Message) -> dict:
        """Format commun -> message Anthropic."""
        if isinstance(message, UserText):
            return {"role": "user", "content": message.text}
        if isinstance(message, ToolResults):
            # Tous les résultats d'un tour dans UN message : le modèle continue d'appeler
            # plusieurs outils à la fois (les séparer l'en dissuaderait).
            return {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": r.call_id, "content": r.content, "is_error": r.is_error}
                for r in message.results]}
        if message.raw is not None and message.model == self.name:
            # Réponse renvoyée à l'identique : blocs de raisonnement signés compris.
            return {"role": "assistant", "content": message.raw}
        content: list[dict] = [{"type": "text", "text": message.text}] if message.text else []
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                    for c in message.tool_calls]
        return {"role": "assistant", "content": content or message.text}
