"""Clé d'IA personnelle : un utilisateur peut faire passer SES requêtes par SA clé.

- Seule la GÉNÉRATION (réponses, agent, fiche) utilise sa clé. La recherche garde le modèle
  d'embeddings de Plico : tout l'index doit être calculé par un seul modèle, sinon les
  vecteurs ne sont pas comparables.
- La clé est chiffrée en base (Fernet : AES + signature) avec PLICO_SECRET_KEY, qui n'est que
  dans la configuration du serveur. Une copie de la base seule ne livre donc aucune clé. Elle
  n'est jamais renvoyée au navigateur : seulement ses 4 derniers caractères.
- Fournisseurs permis : ceux dont Plico connaît l'adresse. Pas d'adresse libre (« compatible »,
  Ollama) : le serveur pourrait sinon être amené à appeler n'importe quelle machine, y compris
  de son propre réseau interne.
- Avec sa clé, l'utilisateur n'a plus de quota de requêtes à l'IA : c'est lui qui paie.
"""
import hashlib
import logging
from dataclasses import replace

import psycopg
from cryptography.fernet import Fernet, InvalidToken

from plico.config import PROVIDERS, Settings
from plico.errors import AppError, ServiceUnavailable
from plico.providers import make_generator
from plico.providers.base import AuthError, ProviderError, RequestError, TemporaryError

log = logging.getLogger(__name__)
ALLOWED_PROVIDERS = ("gemini", "anthropic", "openai", "xai", "mistral", "deepseek", "groq", "openrouter")
TEST_PROMPT = ("Réponds uniquement par OK.", "Test de connexion de Plico : réponds OK.")


def _cipher(settings: Settings) -> Fernet:
    if not settings.secret_key:
        raise AppError("Les clés personnelles ne sont pas activées sur ce serveur (PLICO_SECRET_KEY manquant).", 503)
    try:
        return Fernet(settings.secret_key.encode())
    except ValueError as error:
        raise AppError("PLICO_SECRET_KEY est mal formée : générez-la avec « python -m plico secret-key ».", 503) from error


def new_secret_key() -> str:
    return Fernet.generate_key().decode()


def key_info(user_row: dict) -> dict | None:
    """Ce que l'interface peut savoir de la clé : fournisseur, modèle, 4 derniers caractères."""
    if not user_row.get("has_own_key"):
        return None
    return {"provider": user_row["llm_provider"], "model": user_row["llm_model"],
            "last4": user_row.get("llm_key_last4")}


class OwnKeyGenerator:
    """Le générateur de l'utilisateur, avec des messages qui parlent de SA clé (pas de .env)."""

    def __init__(self, chain, provider: str):
        self.chain, self.provider = chain, provider

    @property
    def context_tokens(self) -> int:
        return self.chain.context_tokens

    def _call(self, method: str, *args, **kwargs):
        try:
            return getattr(self.chain, method)(*args, **kwargs)
        except AuthError as error:
            raise AppError(f"Votre clé API personnelle ({self.provider}) est refusée : vérifiez-la ou retirez-la "
                           "dans « Mon compte ».", 502) from error

    def generate(self, *args, **kwargs):
        return self._call("generate", *args, **kwargs)

    def chat(self, *args, **kwargs):
        return self._call("chat", *args, **kwargs)


def build_generator(settings: Settings, provider: str, model: str, api_key: str) -> OwnKeyGenerator:
    """Générateur avec la clé de l'utilisateur : même code que celui de Plico, autre réglage."""
    user_settings = replace(settings, llm_provider=provider, llm_model=model, llm_fallback_model="",
                            llm_api_key=api_key, llm_base_url=PROVIDERS[provider][0] or "", llm_context_tokens=None)
    try:
        return OwnKeyGenerator(make_generator(user_settings), provider)
    except ValueError as error:
        raise AppError(str(error), 422) from error


def save_key(connection: psycopg.Connection, settings: Settings, user_id: int, provider: str, model: str,
             api_key: str, test: bool = True) -> dict:
    """Vérifie la clé par un petit appel (quelques jetons), puis l'enregistre chiffrée."""
    if provider not in ALLOWED_PROVIDERS:
        raise AppError(f"Fournisseur non pris en charge : {provider}.", 422)
    model, api_key = model.strip(), api_key.strip()
    if not model or len(api_key) < 8:
        raise AppError("Indiquez le modèle et la clé API.", 422)
    cipher = _cipher(settings)
    if test:
        generator = build_generator(settings, provider, model, api_key)
        try:
            generator.generate(*TEST_PROMPT)
        except AppError:
            raise
        except RequestError as error:
            raise AppError(f"Le fournisseur refuse la requête (modèle « {model} » inconnu ?) : {error}", 422) from error
        except (TemporaryError, ServiceUnavailable) as error:
            raise AppError("Le fournisseur ne répond pas pour l'instant : réessayez dans quelques minutes.", 503) from error
        except ProviderError as error:
            raise AppError(f"Clé non vérifiée : {error}", 422) from error
    connection.execute(
        "UPDATE users SET llm_provider = %s, llm_model = %s, llm_key_encrypted = %s, llm_key_last4 = %s "
        "WHERE id = %s", (provider, model, cipher.encrypt(api_key.encode()).decode(), api_key[-4:], user_id))
    connection.commit()
    return {"provider": provider, "model": model, "last4": api_key[-4:]}


def clear_key(connection: psycopg.Connection, user_id: int) -> None:
    connection.execute("UPDATE users SET llm_provider = NULL, llm_model = NULL, llm_key_encrypted = NULL, "
                       "llm_key_last4 = NULL WHERE id = %s", (user_id,))
    connection.commit()


def stored_key(connection: psycopg.Connection, settings: Settings, user_id: int) -> dict | None:
    """Clé déchiffrée d'un compte (usage interne du serveur, jamais renvoyée au navigateur)."""
    row = connection.execute("SELECT llm_provider, llm_model, llm_key_encrypted FROM users WHERE id = %s",
                             (user_id,)).fetchone()
    if not row or not row[2]:
        return None
    try:
        api_key = _cipher(settings).decrypt(row[2].encode()).decode()
    except InvalidToken:
        # PLICO_SECRET_KEY a changé : la clé ne peut plus être lue, l'utilisateur doit la ressaisir.
        log.warning("Clé personnelle illisible pour le compte %s (PLICO_SECRET_KEY changée ?)", user_id)
        raise AppError("Votre clé API personnelle n'est plus lisible : enregistrez-la de nouveau dans « Mon compte ».", 409)
    return {"provider": row[0], "model": row[1], "api_key": api_key}


class GeneratorResolver:
    """Quel modèle pour cette requête ? Celui de l'utilisateur s'il a une clé, sinon celui de Plico.

    Renvoie (générateur, clé personnelle ?) : avec sa clé, pas de quota de requêtes à l'IA."""

    def __init__(self, settings: Settings, platform):
        self.settings, self.platform = settings, platform  # platform : fonction -> générateur de Plico
        self.cache: dict[tuple, OwnKeyGenerator] = {}

    def for_user(self, connection: psycopg.Connection, user_id: int) -> tuple[object, bool]:
        key = stored_key(connection, self.settings, user_id) if self.settings.secret_key else None
        if key is None:
            return self.platform(), False
        cache_key = (user_id, key["provider"], key["model"], hashlib.sha256(key["api_key"].encode()).hexdigest())
        if cache_key not in self.cache:
            self.cache = {k: v for k, v in self.cache.items() if k[0] != user_id}  # une seule par compte
            self.cache[cache_key] = build_generator(self.settings, key["provider"], key["model"], key["api_key"])
        return self.cache[cache_key], True
