# CodeSage — AI Software Engineering Assistant

CodeSage is a self-hosted, Cursor-style AI coding assistant. Import a GitHub
repository, CodeSage indexes it (Tree-sitter → chunks → OpenAI embeddings →
Qdrant), and you get a streaming RAG chat that can answer questions about the
codebase, explain architecture, find bugs, suggest refactors, generate code
changes, and review pull requests — all backed by a LangGraph agent with
real tools (search, read file, propose diff).

## Demo

<!-- VIDEO: drag docs/screenshots/codesage-demo.webm into this README in GitHub's web editor and replace this line with the link it generates -->

Asking a question about an indexed repo ([pallets/itsdangerous](https://github.com/pallets/itsdangerous)). The answer cites real files and line ranges:

![CodeSage chat answer with code citations](docs/screenshots/codesage-chat.png)

| Architecture overview | Imported repositories |
|---|---|
| ![Architecture mode](docs/screenshots/codesage-architecture.png) | ![Repository list](docs/screenshots/codesage-repos.png) |

## Stack

| Layer         | Technology                                   |
|---------------|-----------------------------------------------|
| Frontend      | React + TypeScript + Vite, SSE streaming      |
| Backend       | FastAPI (async), LangGraph, JWT auth          |
| Database      | PostgreSQL (SQLAlchemy 2.0 async, Alembic)    |
| Cache/Queue   | Redis (rate limiting, job status, pub/sub)    |
| Vector store  | Qdrant                                        |
| Parsing       | Tree-sitter (Python, JS, TS, Go, Java, ...)   |
| LLM/Embeddings| OpenAI API                                    |
| Infra         | Docker Compose                                |

## Quick start

```bash
cp .env.example .env      # fill in OPENAI_API_KEY, GITHUB_TOKEN, secrets
docker compose up --build
```

- Frontend: http://localhost:5173
- Backend API docs: http://localhost:8000/docs
- Qdrant dashboard: http://localhost:6333/dashboard

## Docs

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — system design, data flow, agent graph
- [`docs/API.md`](docs/API.md) — REST + streaming endpoint reference
- [`docs/SETUP.md`](docs/SETUP.md) — local dev setup, env vars, migrations
- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) — running tests, adding a language, extending agent tools

## Core capabilities

1. **Repo import** — clone a GitHub repo (public or via PAT for private), track indexing status.
2. **Indexing** — Tree-sitter splits files into semantically meaningful chunks (functions, and one chunk per method plus a header for each class) rather than naive fixed-size windows; each chunk is embedded and upserted into Qdrant with file/line metadata. See [Retrieval evaluation](#retrieval-evaluation).
3. **RAG chat** — retrieval-augmented chat scoped to a repo, streamed token-by-token over SSE.
4. **Code generation** — agent proposes unified diffs grounded in retrieved context.
5. **PR review** — fetches a GitHub PR's diff, runs it through the agent for bug/style/security review.
6. **Bug detection & refactor suggestions** — dedicated agent nodes reasoning over retrieved code.
7. **Architecture explanation** — agent synthesizes a directory/module-level summary from indexed chunks.

## Retrieval evaluation

[`backend/evals/chunk_eval.py`](backend/evals/chunk_eval.py) measures how chunking affects code search. It is CodeSearchNet-style: each documented function's docstring summary becomes a query, and the docstrings are blanked out of the indexed code so retrieval can't just match the query text. A query is a hit@K if a top-K chunk contains the function's `def` line. Every variant uses the same embedding model, so only the chunking differs.

349 queries over [`pallets/click`](https://github.com/pallets/click) and [`psf/requests`](https://github.com/psf/requests), embedded with `jina-embeddings-v2-base-code`:

| Chunking | Chunks | Avg chars | Hit@1 | Hit@5 | Hit@10 | MRR@10 |
|---|---|---|---|---|---|---|
| Fixed 60-line windows | 398 | 1,429 | 0.370 | 0.711 | 0.837 | 0.515 |
| Fixed 20-line windows (size-matched) | 1,238 | 513 | 0.384 | 0.716 | 0.814 | 0.522 |
| Tree-sitter, whole classes (previous) | 412 | 1,023 | 0.481 | 0.696 | 0.811 | 0.579 |
| **Tree-sitter, method-level (current)** | 969 | 472 | **0.705** | **0.926** | **0.960** | **0.800** |

Embedding a whole class as one vector buried each method's meaning: whole-class chunks beat fixed windows at Hit@1 but were no better at Hit@5 or Hit@10. Splitting classes into per-method chunks (plus a header chunk with the signature and fields) nearly doubled Hit@1 over fixed windows.

Reproduce from `backend/`:

```bash
git clone --depth 1 https://github.com/pallets/click /tmp/eval/click
git clone --depth 1 https://github.com/psf/requests  /tmp/eval/requests
pip install fastembed
EMBED_MODEL=jinaai/jina-embeddings-v2-base-code \
    python -m evals.chunk_eval /tmp/eval/click/src /tmp/eval/requests/src
```

## License

MIT (sample/reference project).
