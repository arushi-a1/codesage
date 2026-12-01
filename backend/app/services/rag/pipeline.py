"""Ties together retrieval, the LangGraph tool-using agent, and a final
streaming completion. This is what the /chat SSE endpoint calls.

Flow:
  1. Do an upfront semantic search so the model starts with concrete
     context (cheap, always useful) rather than needing a tool round-trip
     for the common case.
  2. Run the bounded agent loop (services/agents/graph.py) so the model
     can pull more context on demand (read_file, list_directory, more
     search_code calls) for harder questions.
  3. Stream the final natural-language answer token-by-token.
"""
from __future__ import annotations

import json
from typing import AsyncGenerator, List, Optional

from pathlib import Path

from app.core.config import get_settings
from app.services.github_service import iter_source_files
from app.services.agents.graph import MODE_SYSTEM_PROMPTS, run_agent_context_gathering
from app.services.agents.tools import RepoToolContext
from app.services.indexing.embedder import get_openai_client
from app.services.rag.retriever import citations_from_chunks, format_context, retrieve

settings = get_settings()


async def stream_chat_response(
    collection_name: str,
    local_path: str,
    mode: str,
    history: List[dict],
    user_message: str,
    repo_name: Optional[str] = None,
) -> AsyncGenerator[dict, None]:
    """Yields SSE-ready event dicts: {"type": "citations"|"token"|"done"|"error", ...}."""
    try:
        seed_chunks = await retrieve(collection_name, user_message, top_k=6)
        # Ground the model in real source rather than isolated snippets: expand
        # the top hits into line-numbered file excerpts, and show the repo's
        # layout. Both are free (no LLM calls) and sharply cut hallucination.
        seed_context = "\n\n".join(
            part for part in (
                f"Repository: {repo_name}" if repo_name else "",
                _file_tree(local_path),
                _expanded_source(local_path, seed_chunks) or format_context(seed_chunks),
            ) if part
        )
        citations = citations_from_chunks(seed_chunks)

        yield {"type": "citations", "citations": citations}

        tool_ctx = RepoToolContext(collection_name=collection_name, local_path=local_path)
        seeded_history = history + [
            {
                "role": "system",
                "content": f"Initial retrieved context (may not be sufficient):\n\n{seed_context}",
            }
        ]
        agent_messages = await run_agent_context_gathering(
            tool_ctx, mode=mode, history=seeded_history, user_message=user_message
        )

        client = get_openai_client()
        system_prompt = MODE_SYSTEM_PROMPTS.get(mode, MODE_SYSTEM_PROMPTS["chat"])
        # Everything the agent gathered (seed context + tool results) goes into
        # the final user turn, next to the question. Models ground far better
        # on context there than on mid-conversation system messages (measured
        # on Gemini: invented code lines went from most to none). The agent's
        # own intermediate drafts are dropped; the final call writes afresh.
        gathered = "\n\n".join(
            m["content"] for m in _sanitize(agent_messages)
            if m["role"] == "system" and m["content"]
        )
        prior_turns = [
            {"role": m["role"], "content": m.get("content") or ""}
            for m in history if m.get("role") in ("user", "assistant")
        ]
        final_messages = [{"role": "system", "content": system_prompt}] + prior_turns + [
            {
                "role": "user",
                "content": (
                    f"Context gathered from the repository:\n\n{gathered}\n\n---\n\n"
                    f"Question: {user_message}\n\n"
                    "Answer in clear prose/markdown. Cite file paths and line ranges "
                    "inline like `path/to/file.py:12-40`. Ground every claim in the "
                    "context above: only quote code that appears there verbatim, "
                    "using the line numbers shown (but leave the `123|` prefixes out of "
                    "code blocks). If something you would need was "
                    "not shown, say so instead of guessing."
                ),
            }
        ]

        stream = await client.chat.completions.create(
            model=settings.openai_chat_model,
            messages=final_messages,
            temperature=0.2,
            stream=True,
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta:
                yield {"type": "token", "content": delta}

        yield {"type": "done"}

    except Exception as exc:  # noqa: BLE001
        yield {"type": "error", "message": str(exc)}


MAX_TREE_ENTRIES = 150
MAX_EXPANDED_CHARS = 20_000
WHOLE_FILE_MAX_CHARS = 6_000
EXCERPT_PADDING_LINES = 30


def _file_tree(local_path: str) -> str:
    try:
        paths = sorted(rel for rel, _ in iter_source_files(local_path, settings.max_file_size_kb))
    except OSError:
        return ""
    if not paths:
        return ""
    shown = paths[:MAX_TREE_ENTRIES]
    more = f"\n... and {len(paths) - len(shown)} more files" if len(paths) > len(shown) else ""
    return "Repository files:\n" + "\n".join(shown) + more


def _numbered(lines: List[str], first_line: int) -> str:
    return "\n".join(f"{first_line + i:>5}| {line}" for i, line in enumerate(lines))


def _expanded_source(local_path: str, chunks) -> str:
    """Line-numbered source for the files behind the top retrieval hits:
    whole files when small, otherwise a padded window around each hit."""
    base = Path(local_path).resolve()
    blocks, used, seen = [], 0, set()
    for c in chunks:
        key = (c.path, c.start_line)
        if key in seen:
            continue
        seen.add(key)
        target = (base / c.path).resolve()
        if base not in target.parents or not target.is_file():
            continue
        text = target.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        if len(text) <= WHOLE_FILE_MAX_CHARS:
            if (c.path, "whole") in seen:
                continue
            seen.add((c.path, "whole"))
            start, end = 1, len(lines)
        else:
            start = max(c.start_line - EXCERPT_PADDING_LINES, 1)
            end = min(c.end_line + EXCERPT_PADDING_LINES, len(lines))
        block = f"# {c.path} (lines {start}-{end})\n```\n{_numbered(lines[start - 1:end], start)}\n```"
        if used + len(block) > MAX_EXPANDED_CHARS:
            break
        blocks.append(block)
        used += len(block)
    return ("Relevant source (line-numbered):\n\n" + "\n\n".join(blocks)) if blocks else ""


def _sanitize(messages: List[dict]) -> List[dict]:
    """Drop tool_call scaffolding the final plain-completion call doesn't
    need to see verbatim, but keep tool results as readable context."""
    cleaned = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            cleaned.append({"role": "system", "content": f"[tool result]\n{m.get('content', '')}"})
        elif role == "assistant" and m.get("tool_calls") and not m.get("content"):
            continue  # skip empty assistant messages that only carried tool calls
        else:
            cleaned.append({"role": role, "content": m.get("content", "")})
    return cleaned


def sse_format(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"
