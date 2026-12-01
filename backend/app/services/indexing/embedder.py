"""Wraps the OpenAI embeddings endpoint with batching and retry."""
from __future__ import annotations

from typing import List

from openai import AsyncOpenAI
from tenacity import retry, stop_after_attempt, wait_random_exponential

from app.core.config import get_settings

settings = get_settings()
_client: AsyncOpenAI | None = None


def get_openai_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url or None,
            timeout=120.0,  # fail visibly instead of hanging on a stalled upstream
        )
    return _client


# Patient enough to ride out a per-minute quota window (free-tier providers
# such as Gemini rate-limit embeddings by tokens/minute).
@retry(wait=wait_random_exponential(multiplier=4, min=5, max=65), stop=stop_after_attempt(8))
async def embed_batch(texts: List[str]) -> List[List[float]]:
    """Embed up to ~100 short/medium code chunks per call."""
    if not texts:
        return []
    client = get_openai_client()
    response = await client.embeddings.create(
        model=settings.openai_embedding_model,
        input=texts,
    )
    return [item.embedding for item in response.data]


async def embed_chunks_in_batches(texts: List[str], batch_size: int | None = None) -> List[List[float]]:
    batch_size = batch_size or settings.embedding_batch_size
    vectors: List[List[float]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        vectors.extend(await embed_batch(batch))
    return vectors
