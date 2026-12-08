"""Fabriques : créent le bon adaptateur selon la configuration (.env).

Le reste de Plico ne voit que deux interfaces : un générateur (generate) et un embedder
(embed_documents / embed_query / embed_queries). Changer de fournisseur = changer .env.
"""
from plico.config import PROVIDERS, Settings


def _require_key(provider: str, api_key: str, variable: str) -> None:
    key_variable = PROVIDERS[provider][1]
    if key_variable and not api_key:
        raise ValueError(
            f"Clé API manquante pour « {provider} » : renseignez {variable} ou {key_variable} dans .env"
        )


def make_generator(settings: Settings):
    from plico.providers.chain import ModelChain  # import tardif : évite une boucle avec errors.py

    provider = settings.llm_provider
    if not settings.llm_model:
        raise ValueError("LLM_MODEL est vide : indiquez le modèle de génération dans .env")
    if provider != "anthropic":  # le SDK Anthropic trouve seul ses identifiants (clé, profil)
        _require_key(provider, settings.llm_api_key, "LLM_API_KEY")
    names = [settings.llm_model]
    if settings.llm_fallback_model and settings.llm_fallback_model != settings.llm_model:
        names.append(settings.llm_fallback_model)
    if provider == "gemini":
        from plico.providers.gemini import GeminiModel  # SDK Google chargé seulement si utilisé

        models = [GeminiModel(settings.llm_api_key, name, settings.llm_context_tokens) for name in names]
    elif provider == "anthropic":
        from plico.providers.claude import AnthropicModel

        models = [AnthropicModel(name, settings.llm_api_key, settings.llm_context_tokens) for name in names]
    else:
        from plico.providers.openai_compat import OpenAICompatClient, OpenAICompatModel

        client = OpenAICompatClient(provider, settings.llm_base_url, settings.llm_api_key)
        models = [OpenAICompatModel(client, name, settings.llm_context_tokens) for name in names]
    return ModelChain(models, settings.llm_max_concurrent)


def make_embedder(settings: Settings):
    provider = settings.embedding_provider
    if provider == "anthropic":
        raise ValueError(
            "Anthropic ne propose pas de modèle d'embeddings : garde un autre EMBEDDING_PROVIDER "
            "(gemini, openai, mistral, ollama…) pour la recherche."
        )
    if not settings.embedding_model:
        raise ValueError("EMBEDDING_MODEL est vide : indiquez le modèle d'embeddings dans .env")
    _require_key(provider, settings.embedding_api_key, "EMBEDDING_API_KEY")
    if provider == "gemini":
        from plico.providers.gemini import GeminiEmbedder

        return GeminiEmbedder(settings.embedding_api_key, settings.embedding_model, settings.embedding_dim)
    from plico.providers.openai_compat import OpenAICompatClient, OpenAICompatEmbedder

    client = OpenAICompatClient(provider, settings.embedding_base_url, settings.embedding_api_key)
    # L'option « dimensions » n'existe que chez OpenAI ; ailleurs, la taille est celle du modèle.
    return OpenAICompatEmbedder(client, settings.embedding_model, settings.embedding_dim,
                                send_dimensions=provider == "openai")
