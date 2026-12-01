"""Centralized application configuration.

All environment-derived settings live here so the rest of the codebase
never touches os.environ directly. See .env.example for every supported
variable and docs/SETUP.md for explanations.
"""
from functools import lru_cache
from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Auth ---
    jwt_secret_key: str = "insecure-dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 14

    # --- OpenAI ---
    openai_api_key: str = ""
    # Optional: point at any OpenAI-compatible API (e.g. Gemini's
    # https://generativelanguage.googleapis.com/v1beta/openai/). Empty = OpenAI.
    openai_base_url: str = ""
    openai_chat_model: str = "gpt-4.1"
    # Optional cheaper model for the agent's tool-calling loop (several calls
    # per question). Empty = use openai_chat_model for everything.
    openai_agent_model: str = ""
    openai_embedding_model: str = "text-embedding-3-small"
    openai_embedding_dim: int = 1536
    # Chunks per embeddings request. Lower it for providers with small
    # tokens-per-minute quotas (Gemini free tier: 30k TPM -> use 16).
    embedding_batch_size: int = 64

    # --- GitHub ---
    github_token: str = ""

    # --- Postgres ---
    database_url: str = "postgresql+asyncpg://codesage:codesage@localhost:5432/codesage"

    # --- Redis ---
    redis_url: str = "redis://localhost:6379/0"

    # --- Qdrant ---
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection_prefix: str = "codesage"

    # --- App ---
    environment: str = "development"
    cors_origins: str = "http://localhost:5173"
    repo_clone_dir: str = "/data/repos"
    max_file_size_kb: int = 800
    chunk_max_tokens: int = 400

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
