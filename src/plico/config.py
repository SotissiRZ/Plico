"""Configuration lue dans .env : base de données et fournisseurs d'IA (génération, embeddings).

La génération et les embeddings se règlent séparément : on peut rédiger avec un fournisseur
et indexer avec un autre (certains, comme xAI, ne proposent pas d'embeddings).
"""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Fournisseur -> (adresse de l'API compatible OpenAI, variable de la clé). Gemini a son adaptateur.
PROVIDERS = {
    "gemini": (None, "GEMINI_API_KEY"),
    "anthropic": (None, "ANTHROPIC_API_KEY"),  # Claude, adaptateur dédié (SDK officiel)
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None),  # modèles locaux, sans clé
    "compatible": (None, None),  # toute autre API compatible OpenAI : LLM_BASE_URL obligatoire
}
GEMINI_DEFAULTS = {"model": "gemini-3.8-flash", "fallback": "gemini-3.5-flash-lite",
                   "embedding": "gemini-embedding-001"}
DEFAULT_MODELS = {"gemini": GEMINI_DEFAULTS["model"], "anthropic": "claude-opus-5-5"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    llm_provider: str = "gemini"
    llm_model: str = ""
    llm_fallback_model: str = ""
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_context_tokens: int | None = None
    embedding_provider: str = "gemini"
    embedding_model: str = ""
    embedding_dim: int = 768
    embedding_api_key: str = ""
    embedding_base_url: str = ""
    # Mise en ligne : cookie de session réservé à HTTPS, et quotas par compte et par jour
    # (les administrateurs n'en ont pas).
    secure_cookies: bool = False
    # Derrière un proxy HTTPS (serve --proxy) : nombre de proxys de confiance qui ajoutent chacun
    # l'adresse vue à X-Forwarded-For (1 pour Railway ou Caddy seul).
    proxy_hops: int = 1
    daily_ai_requests: int = 40
    daily_pages: int = 300
    max_pages_total: int = 5000
    # Connexions à la base que chaque processus du serveur web garde ouvertes (au plus).
    db_pool_size: int = 20
    # Appels simultanés à la clé d'IA de Plico, par processus (0 : sans limite) ; les suivants attendent.
    llm_max_concurrent: int = 8
    # Suivi des erreurs (Sentry), facultatif : sans adresse SENTRY_DSN, rien n'est envoyé nulle part.
    sentry_dsn: str = ""
    # Double authentification obligatoire pour les administrateurs (PLICO_ADMIN_2FA, « 1 » par défaut).
    admin_2fa_required: bool = False
    sentry_environment: str = "production"
    # Clé de chiffrement des clés d'IA personnelles (python -m plico secret-key). Vide : désactivé.
    secret_key: str = ""
    # Fichiers : « local » (dossier data/pdfs) ou « s3 » (Cloudflare R2 ou tout stockage compatible S3).
    storage_backend: str = "local"
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = "auto"
    s3_backup_bucket: str = ""  # sauvegardes de la base ; vide : le même bucket, sous _sauvegardes/
    backup_keep_days: int = 14
    # E-mails (rappels, mot de passe oublié, veille). Par l'API de Brevo si BREVO_API_KEY est défini,
    # sinon par SMTP si SMTP_HOST l'est ; sinon ils sont écrits dans le journal du serveur.
    brevo_api_key: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "Plico <plico@localhost>"
    public_url: str = "http://127.0.0.1:8000"  # adresse du site, pour les liens dans les e-mails
    reminder_hour: int = 8  # heure locale du récapitulatif quotidien
    veille_hour: int = 6  # heure locale de la collecte quotidienne des avis (avant les rappels)
    # Boîte des alertes e-mail des portails (IMAP). Vide : seules les alertes collées sont lues.
    alert_address: str = ""  # alertes@ton-domaine.com ; chaque compte reçoit alertes+code@ton-domaine.com
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"

    @property
    def limits(self) -> dict[str, int]:
        return {"ia": self.daily_ai_requests, "pages": self.daily_pages, "pages_total": self.max_pages_total}


def _env(*names: str, default: str = "") -> str:
    """Première variable définie (même vide : « vide » est un choix, ex. pas de secours)."""
    for name in names:
        if name and name in os.environ:
            return os.environ[name].strip()
    return default


def _provider(variable: str) -> str:
    provider = _env(variable, default="gemini").lower()
    if provider not in PROVIDERS:
        raise ValueError(f"{variable}={provider} inconnu. Choix possibles : {', '.join(PROVIDERS)}")
    return provider


def _storage() -> str:
    backend = _env("PLICO_STORAGE", default="local").lower()
    if backend not in ("local", "s3"):
        raise ValueError(f"PLICO_STORAGE={backend} inconnu. Choix possibles : local, s3")
    return backend


def load_settings() -> Settings:
    load_dotenv()
    llm = _provider("LLM_PROVIDER")
    embedding = _provider("EMBEDDING_PROVIDER")
    gemini_llm = llm == "gemini"
    context = _env("LLM_CONTEXT_TOKENS")
    return Settings(
        database_url=_env("DATABASE_URL", default="postgresql://ao:ao@localhost:5433/ao"),
        llm_provider=llm,
        # Anciens noms (GENERATION_MODEL…) toujours lus : un .env existant continue de marcher.
        llm_model=_env("LLM_MODEL", "GENERATION_MODEL", default=DEFAULT_MODELS.get(llm, "")),
        llm_fallback_model=_env("LLM_FALLBACK_MODEL", "GENERATION_FALLBACK_MODEL",
                                default=GEMINI_DEFAULTS["fallback"] if gemini_llm else ""),
        llm_api_key=_env("LLM_API_KEY", PROVIDERS[llm][1] or ""),
        llm_base_url=_env("LLM_BASE_URL", default=PROVIDERS[llm][0] or ""),
        llm_context_tokens=int(context) if context else None,
        embedding_provider=embedding,
        embedding_model=_env("EMBEDDING_MODEL",
                             default=GEMINI_DEFAULTS["embedding"] if embedding == "gemini" else ""),
        embedding_dim=int(_env("EMBEDDING_DIM", default="768")),
        embedding_api_key=_env("EMBEDDING_API_KEY", PROVIDERS[embedding][1] or ""),
        embedding_base_url=_env("EMBEDDING_BASE_URL", default=PROVIDERS[embedding][0] or ""),
        secure_cookies=_env("PLICO_SECURE_COOKIES", default="0").lower() in ("1", "true", "oui", "yes"),
        proxy_hops=int(_env("PLICO_PROXY_HOPS", default="1")),
        daily_ai_requests=int(_env("PLICO_DAILY_AI_REQUESTS", default="40")),
        daily_pages=int(_env("PLICO_DAILY_PAGES", default="300")),
        max_pages_total=int(_env("PLICO_MAX_PAGES_TOTAL", default="5000")),
        db_pool_size=int(_env("PLICO_DB_POOL_SIZE", default="20")),
        llm_max_concurrent=int(_env("PLICO_LLM_MAX_CONCURRENT", default="8")),
        sentry_dsn=_env("SENTRY_DSN"),
        admin_2fa_required=_env("PLICO_ADMIN_2FA", default="1").lower() not in ("0", "false", "non", "no"),
        sentry_environment=_env("SENTRY_ENVIRONMENT", default="production"),
        secret_key=_env("PLICO_SECRET_KEY"),
        storage_backend=_storage(),
        s3_endpoint_url=_env("S3_ENDPOINT_URL").rstrip("/"),
        s3_bucket=_env("S3_BUCKET"),
        s3_access_key_id=_env("S3_ACCESS_KEY_ID"),
        s3_secret_access_key=_env("S3_SECRET_ACCESS_KEY"),
        s3_region=_env("S3_REGION", default="auto"),
        s3_backup_bucket=_env("S3_BACKUP_BUCKET"),
        backup_keep_days=int(_env("BACKUP_KEEP_DAYS", default="14")),
        brevo_api_key=_env("BREVO_API_KEY"),
        smtp_host=_env("SMTP_HOST"),
        smtp_port=int(_env("SMTP_PORT", default="587")),
        smtp_user=_env("SMTP_USER"),
        smtp_password=_env("SMTP_PASSWORD"),
        smtp_from=_env("MAIL_FROM", "SMTP_FROM", default="Plico <plico@localhost>"),
        public_url=_env("PLICO_PUBLIC_URL", default="http://127.0.0.1:8000").rstrip("/"),
        reminder_hour=int(_env("PLICO_REMINDER_HOUR", default="8")),
        veille_hour=int(_env("PLICO_VEILLE_HOUR", default="6")),
        alert_address=_env("PLICO_ALERT_ADDRESS"),
        imap_host=_env("IMAP_HOST"),
        imap_port=int(_env("IMAP_PORT", default="993")),
        imap_user=_env("IMAP_USER"),
        imap_password=_env("IMAP_PASSWORD"),
        imap_folder=_env("IMAP_FOLDER", default="INBOX"),
    )
