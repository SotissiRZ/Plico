import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    database_url: str
    gemini_api_key: str
    embedding_model: str
    embedding_dim: int
    generation_model: str
    fallback_model: str = ""


def load_settings() -> Settings:
    load_dotenv()
    return Settings(
        database_url=os.getenv("DATABASE_URL", "postgresql://ao:ao@localhost:5433/ao"),
        gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
        embedding_model=os.getenv("EMBEDDING_MODEL", "gemini-embedding-001"),
        embedding_dim=int(os.getenv("EMBEDDING_DIM", "768")),
        generation_model=os.getenv("GENERATION_MODEL", "gemini-3.8-flash"),
        fallback_model=os.getenv("GENERATION_FALLBACK_MODEL", "gemini-3.5-flash-lite"),
    )
