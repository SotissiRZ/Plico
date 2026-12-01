"""Adaptateur Google Gemini : génération et embeddings.

Tout ce qui est propre à Gemini (SDK google-genai, format des erreurs, réglages) reste ici.
Appel d'outils : « function_call » dans la réponse, « function_response » au tour suivant.
Gemini 3 signe son raisonnement (thought_signature) et refuse un appel d'outil renvoyé sans
sa signature : la réponse est donc renvoyée telle quelle au même modèle.
"""
import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from plico.embeddings import normalize
from plico.providers.base import (
    AssistantTurn, AuthError, Message, QuotaError, RequestError, TemporaryError, Tool, ToolCall,
    ToolResults, UserText,
)
from plico.retry import with_retry

try:  # le SDK google-genai 3.x passe par httpx2, les versions précédentes par httpx
    import httpx2

    _NETWORK_ERRORS: tuple[type[Exception], ...] = (httpx.TransportError, httpx2.TransportError)
    _TIMEOUT_ERRORS: tuple[type[Exception], ...] = (httpx.TimeoutException, httpx2.TimeoutException)
except ImportError:
    _NETWORK_ERRORS = (httpx.TransportError,)
    _TIMEOUT_ERRORS = (httpx.TimeoutException,)

PROVIDER = "gemini"
DEFAULT_CONTEXT_TOKENS = 128_000
REQUEST_TIMEOUT_SECONDS = 25  # une réponse prend quelques secondes ; au-delà, surcharge
STRUCTURED_TIMEOUT_SECONDS = 180  # une fiche en lecture intégrale peut lire tout un dossier
CHAT_TIMEOUT_SECONDS = 60  # un tour d'agent relit les passages déjà retrouvés
# Signature de remplacement prévue par Google pour un historique venu d'un autre modèle.
FOREIGN_SIGNATURE = b"skip_thought_signature_validator"
EMBED_BATCH_SIZE = 50


def _retry_delay(details) -> float | None:
    """Attente demandée par Google (RetryInfo « retryDelay »: "59s"), si elle est indiquée."""
    if isinstance(details, dict):
        delay = details.get("retryDelay")
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                return None
        details = list(details.values())
    if isinstance(details, list):
        for child in details:
            if (found := _retry_delay(child)) is not None:
                return found
    return None


def translate_error(error: Exception) -> Exception:
    """Erreur Gemini -> erreur commune (base.py). Les autres erreurs sont rendues telles quelles."""
    if isinstance(error, genai_errors.APIError):
        message = str(error.message or error)
        if error.code == 429:
            return QuotaError(message, PROVIDER, retry_after=_retry_delay(error.details))
        if error.code >= 500:
            return TemporaryError(message, PROVIDER)
        if error.code in (401, 403) or "API key" in message:
            return AuthError(message, PROVIDER)
        return RequestError(f"{error.code} : {message}", PROVIDER)
    if isinstance(error, _TIMEOUT_ERRORS):
        return TemporaryError("délai de réponse dépassé", PROVIDER)
    if isinstance(error, _NETWORK_ERRORS):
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


class GeminiModel:
    provider = PROVIDER

    def __init__(self, api_key: str, model: str, context_tokens: int | None = None):
        self.client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_SECONDS * 1000)
        )
        self.name = model
        self._context_tokens = context_tokens

    @property
    def context_tokens(self) -> int:
        """Taille de la fenêtre de lecture, demandée une fois à l'API (sinon valeur prudente)."""
        if self._context_tokens is None:
            try:
                self._context_tokens = self.client.models.get(model=self.name).input_token_limit
            except Exception:
                self._context_tokens = None
            self._context_tokens = self._context_tokens or DEFAULT_CONTEXT_TOKENS
        return self._context_tokens

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str:
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.1,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
        )
        if schema is not None:
            # Sortie structurée : le modèle doit produire un JSON conforme au schéma.
            config.response_mime_type = "application/json"
            config.response_json_schema = schema.model_json_schema()
            config.http_options = types.HttpOptions(timeout=STRUCTURED_TIMEOUT_SECONDS * 1000)
        response = _call(lambda: self.client.models.generate_content(
            model=self.name, contents=prompt, config=config))
        return (response.text or "").strip()

    def chat(self, system: str, messages: list[Message], tools: list[Tool]) -> AssistantTurn:
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.1,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t.name, description=t.description,
                                          parameters_json_schema=t.parameters) for t in tools])],
            # Le SDK sait exécuter lui-même des fonctions Python : désactivé, c'est l'agent
            # de Plico qui exécute les outils (et montre chaque étape).
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            http_options=types.HttpOptions(timeout=CHAT_TIMEOUT_SECONDS * 1000),
        )
        contents = [self._content(m) for m in messages]
        response = _call(lambda: self.client.models.generate_content(
            model=self.name, contents=contents, config=config))
        content = response.candidates[0].content if response.candidates else None
        parts = (content.parts if content else None) or []
        text = "".join(p.text for p in parts if p.text and not p.thought).strip()
        calls = [ToolCall(p.function_call.id or f"appel-{i}", p.function_call.name, dict(p.function_call.args or {}))
                 for i, p in enumerate(parts) if p.function_call]
        return AssistantTurn(text, calls, self.name, raw=content)

    def _content(self, message: Message) -> types.Content:
        """Format commun -> contenu Gemini."""
        if isinstance(message, UserText):
            return types.Content(role="user", parts=[types.Part(text=message.text)])
        if isinstance(message, ToolResults):
            return types.Content(role="user", parts=[
                types.Part(function_response=types.FunctionResponse(
                    id=r.call_id, name=r.name,
                    response={"error": r.content} if r.is_error else {"result": r.content}))
                for r in message.results])
        if isinstance(message.raw, types.Content) and message.model == self.name:
            return message.raw  # avec ses signatures de raisonnement
        parts = [types.Part(text=message.text)] if message.text else []
        for position, call in enumerate(message.tool_calls):
            parts.append(types.Part(
                function_call=types.FunctionCall(id=call.id, name=call.name, args=call.arguments),
                # Seul le premier appel d'un tour porte une signature.
                thought_signature=FOREIGN_SIGNATURE if position == 0 else None))
        return types.Content(role="model", parts=parts)


class GeminiEmbedder:
    """Embeddings normalisés : une dimension réduite (768) ne l'est pas par l'API."""

    def __init__(self, api_key: str, model: str, dimension: int):
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.dimension = dimension
        self.name = f"{PROVIDER}/{model}"

    def _embed(self, texts: list[str], task_type: str) -> list[list[float]]:
        config = types.EmbedContentConfig(task_type=task_type, output_dimensionality=self.dimension)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = texts[start : start + EMBED_BATCH_SIZE]
            response = with_retry(lambda: _call(lambda: self.client.models.embed_content(
                model=self.model, contents=batch, config=config)))
            vectors.extend(normalize(item.values) for item in response.embeddings)
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts, "RETRIEVAL_DOCUMENT")

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], "RETRIEVAL_QUERY")[0]

    def embed_queries(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts, "RETRIEVAL_QUERY")

