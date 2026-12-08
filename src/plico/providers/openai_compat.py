"""Adaptateur pour toute API compatible OpenAI : OpenAI, xAI (Grok), Mistral, DeepSeek, Groq,
OpenRouter, Ollama ou LM Studio en local…

Ces services exposent les mêmes routes (/chat/completions, /embeddings) : un seul adaptateur,
écrit avec httpx, sans SDK propre à un fournisseur. Appel d'outils : champ « tools » de la
requête, « tool_calls » dans la réponse, messages de rôle « tool » pour les résultats.
"""
import json

import httpx
from pydantic import BaseModel

from plico.embeddings import normalize
from plico.providers.base import (
    AssistantTurn, AuthError, Message, QuotaError, RequestError, TemporaryError, Tool, ToolCall,
    ToolResults, UserText,
)
from plico.retry import with_retry

DEFAULT_CONTEXT_TOKENS = 128_000
REQUEST_TIMEOUT_SECONDS = 60
STRUCTURED_TIMEOUT_SECONDS = 180
EMBED_BATCH_SIZE = 50
# Champs d'un message de l'assistant à lui renvoyer tels quels (raisonnement compris : DeepSeek
# le réclame pendant un enchaînement d'outils) ; les autres sont propres à la réponse.
REPLAYED_FIELDS = ("role", "content", "tool_calls", "reasoning_content", "reasoning_details")


class OpenAICompatClient:
    def __init__(self, provider: str, base_url: str, api_key: str, transport: httpx.BaseTransport | None = None):
        if not base_url:
            raise ValueError(f"Adresse de l'API manquante pour « {provider} » : renseignez LLM_BASE_URL.")
        self.provider = provider
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = httpx.Client(base_url=base_url.rstrip("/") + "/", headers=headers, transport=transport)

    def post(self, path: str, body: dict, timeout: float) -> dict:
        try:
            response = self.http.post(path, json=body, timeout=timeout)
        except httpx.TimeoutException as error:
            raise TemporaryError("délai de réponse dépassé", self.provider) from error
        except httpx.TransportError as error:
            raise TemporaryError(f"connexion impossible ({error})", self.provider) from error
        if response.status_code < 400:
            return response.json()
        try:
            message = response.json().get("error", {})
            message = message.get("message", "") if isinstance(message, dict) else str(message)
        except ValueError:
            message = response.text[:300]
        message = f"{response.status_code} : {message or response.reason_phrase}"
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after", "")
            seconds = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else None
            raise QuotaError(message, self.provider, retry_after=seconds)
        if response.status_code >= 500:
            raise TemporaryError(message, self.provider)
        if response.status_code in (401, 403):
            raise AuthError(message, self.provider)
        raise RequestError(message, self.provider)


class OpenAICompatModel:
    def __init__(self, client: OpenAICompatClient, model: str, context_tokens: int | None = None):
        self.client = client
        self.provider = client.provider
        self.name = model
        # Pas de route standard pour connaître la fenêtre : réglage LLM_CONTEXT_TOKENS, sinon 128 000.
        self.context_tokens = context_tokens or DEFAULT_CONTEXT_TOKENS

    def generate(self, system: str, prompt: str, schema: type[BaseModel] | None = None) -> str:
        body = {
            "model": self.name,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "temperature": 0.1,
        }
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": schema.__name__, "schema": schema.model_json_schema()}}
        timeout = STRUCTURED_TIMEOUT_SECONDS if schema is not None else REQUEST_TIMEOUT_SECONDS

        def degrade(text: str) -> bool:
            if schema is not None and body["response_format"]["type"] == "json_schema":
                # Schéma strict non pris en charge : JSON simple, schéma donné dans les consignes.
                body["response_format"] = {"type": "json_object"}
                body["messages"][0]["content"] = (
                    f"{system}\n\nRéponds uniquement par un objet JSON conforme à ce schéma :\n"
                    f"{json.dumps(schema.model_json_schema(), ensure_ascii=False)}")
                return True
            return False

        message = self._complete(body, timeout, degrade)
        return (message.get("content") or "").strip()

    def chat(self, system: str, messages: list[Message], tools: list[Tool]) -> AssistantTurn:
        body = {
            "model": self.name,
            "messages": [{"role": "system", "content": system}]
                        + [m for message in messages for m in self._messages(message)],
            "tools": [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools],
            "temperature": 0.1,
        }
        message = self._complete(body, REQUEST_TIMEOUT_SECONDS)
        calls = []
        for position, call in enumerate(message.get("tool_calls") or []):
            function = call.get("function") or {}
            arguments, invalid = function.get("arguments") or "{}", ""
            try:  # les arguments arrivent en texte JSON, parfois mal formé
                arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
                if not isinstance(arguments, dict):
                    raise ValueError
            except ValueError:
                arguments, invalid = {}, str(function.get("arguments"))[:200]
            calls.append(ToolCall(call.get("id") or f"appel-{position}", function.get("name", ""),
                                  arguments, invalid))
        raw = {key: message[key] for key in REPLAYED_FIELDS if key in message}
        return AssistantTurn((message.get("content") or "").strip(), calls, self.name, raw=raw)

    def _complete(self, body: dict, timeout: float, degrade=lambda _text: False) -> dict:
        """POST /chat/completions -> message de la réponse.

        Tous les services n'acceptent pas toutes les options : on s'adapte au refus, une fois
        chacune (`degrade` propose un repli propre à la requête)."""
        for _ in range(3):
            try:
                data = self.client.post("chat/completions", body, timeout)
                return data["choices"][0]["message"]
            except RequestError as error:
                text = str(error).lower()
                if "temperature" in text and "temperature" in body:
                    body.pop("temperature")  # certains modèles de raisonnement l'interdisent
                elif not degrade(text):
                    raise
        raise RequestError("requête refusée par le service", self.provider)

    def _messages(self, message: Message) -> list[dict]:
        """Format commun -> messages OpenAI (un résultat d'outil = un message « tool »)."""
        if isinstance(message, UserText):
            return [{"role": "user", "content": message.text}]
        if isinstance(message, ToolResults):
            return [{"role": "tool", "tool_call_id": r.call_id,
                     "content": f"Erreur : {r.content}" if r.is_error else r.content} for r in message.results]
        if message.raw and message.model == self.name:
            return [{**message.raw, "role": "assistant"}]
        replay: dict = {"role": "assistant", "content": message.text or None}
        if message.tool_calls:
            replay["tool_calls"] = [
                {"id": c.id, "type": "function",
                 "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)}}
                for c in message.tool_calls]
        return [replay]


class OpenAICompatEmbedder:
    def __init__(self, client: OpenAICompatClient, model: str, dimension: int, send_dimensions: bool = True):
        self.client = client
        self.model = model
        self.dimension = dimension
        self.send_dimensions = send_dimensions  # option « dimensions » (OpenAI) : pas partout
        self.name = f"{client.provider}/{model}"

    def _embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            body = {"model": self.model, "input": texts[start : start + EMBED_BATCH_SIZE]}
            if self.send_dimensions:
                body["dimensions"] = self.dimension
            data = with_retry(lambda: self.client.post("embeddings", body, REQUEST_TIMEOUT_SECONDS))
            for item in sorted(data["data"], key=lambda d: d["index"]):
                if len(item["embedding"]) != self.dimension:
                    raise RequestError(
                        f"le modèle d'embeddings renvoie des vecteurs de {len(item['embedding'])} "
                        f"dimensions, mais EMBEDDING_DIM vaut {self.dimension}", self.client.provider)
                vectors.append(normalize(item["embedding"]))
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text])[0]

    def embed_queries(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts)
