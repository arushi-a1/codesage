"""Code-search retrieval eval: CodeSage's chunker vs. fixed-size windows.

CodeSearchNet-style setup: every documented function's docstring summary is
a natural-language query, and its ground truth is that function. Docstrings
are blanked out of the indexed source (line numbers preserved) so retrieval
can't simply match the query text. A query is a hit@K if any of the top-K
chunks by cosine similarity contains the function's `def` line. Every
variant uses the same embedding model, so only the chunking differs.

Variants:
  fixed_60_lines   60-line windows, 10-line overlap (CodeSage's fallback)
  fixed_20_lines   20-line windows, 5-line overlap (size-matched baseline)
  ast_whole_class  Tree-sitter definitions, each class kept as one chunk
                   (CodeSage's previous behavior)
  ast_codesage     the current chunker: methods are their own chunks,
                   plus a class-header chunk

Usage (from backend/, with app dependencies installed):
    git clone --depth 1 https://github.com/pallets/click /tmp/eval/click
    git clone --depth 1 https://github.com/psf/requests  /tmp/eval/requests
    pip install fastembed
    EMBED_MODEL=jinaai/jina-embeddings-v2-base-code \\
        python -m evals.chunk_eval /tmp/eval/click/src /tmp/eval/requests/src

Leave EMBED_MODEL unset to use the app's configured embedding API instead
(note: free-tier Gemini allows 1,000 embedded texts per day; this eval needs
about 3,000).
"""
from __future__ import annotations

import ast
import asyncio
import bisect
import hashlib
import json
import os
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.indexing.chunker import (  # noqa: E402
    DEFINITION_NODE_TYPES, MAX_CHUNK_CHARS, CodeChunk, _chunk_by_lines,
    _extract_name, _split_large_text, chunk_source, get_parser,
)

CACHE = Path(os.environ.get("EMB_CACHE", "/tmp/eval/emb_cache.json"))
EMBED_MODEL = os.environ.get("EMBED_MODEL", "")
KS = (1, 5, 10)


# ---------- corpus ---------------------------------------------------------

def blank_docstrings(source: str):
    """Return (source with docstrings replaced by `pass`/blank lines, queries)."""
    lines = source.splitlines()
    queries = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            continue
        body = node.body
        if not (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("__"):
            summary = " ".join((ast.get_docstring(node) or "").split("\n\n")[0].split())
            if len(summary.split()) >= 5:
                queries.append({"name": node.name, "def_line": node.lineno, "query": summary})
        s, e = body[0].lineno, body[0].end_lineno
        indent = lines[s - 1][: len(lines[s - 1]) - len(lines[s - 1].lstrip())]
        lines[s - 1] = indent + "pass"
        for i in range(s, e):
            lines[i] = ""
    return "\n".join(lines) + "\n", queries


# ---------- chunking variants ---------------------------------------------

def fixed_windows(path, source, window, overlap):
    lines = source.splitlines()
    out, i = [], 0
    while i < len(lines):
        text = "\n".join(lines[i:i + window])
        if text.strip():
            out.append(CodeChunk(path=path, language="python", start_line=i + 1,
                                 end_line=min(i + window, len(lines)), text=text))
        i += window - overlap
    return out


def ast_whole_class(path, source):
    """CodeSage's previous chunker: top-level definitions, classes whole."""
    src = source.encode("utf-8")
    tree = get_parser("python").parse(src)
    defs = DEFINITION_NODE_TYPES["python"]
    out = []

    def walk(node, depth):
        if node.type in defs and depth <= 2:
            text = src[node.start_byte:node.end_byte].decode("utf-8", "replace")
            for part in _split_large_text(text, MAX_CHUNK_CHARS):
                out.append(CodeChunk(path=path, language="python",
                                     start_line=node.start_point[0] + 1,
                                     end_line=node.end_point[0] + 1, text=part,
                                     symbol=_extract_name(node, src), kind="definition"))
            return
        for child in node.children:
            walk(child, depth + 1)

    walk(tree.root_node, 0)
    return out or _chunk_by_lines(path, source, "python")


VARIANTS = {
    "fixed_60_lines": lambda p, s: fixed_windows(p, s, 60, 10),
    "fixed_20_lines": lambda p, s: fixed_windows(p, s, 20, 5),
    "ast_whole_class": ast_whole_class,
    "ast_codesage": chunk_source,
}


_LINE_STARTS: dict = {}


def true_span(chunk: CodeChunk, source: str):
    """Actual line span of a chunk's text, located in the source (some
    variants give every sub-split part its parent's line range)."""
    starts = _LINE_STARTS.get(source)
    if starts is None:
        starts = _LINE_STARTS[source] = [0] + [i + 1 for i, ch in enumerate(source) if ch == "\n"]
    hint = starts[min(max(chunk.start_line - 1, 0), len(starts) - 1)]
    pos = source.find(chunk.text, hint)
    if pos < 0:
        pos = source.find(chunk.text)
    if pos < 0:  # e.g. header chunks joined from non-contiguous lines
        return chunk.start_line, chunk.end_line
    return (bisect.bisect_right(starts, pos),
            bisect.bisect_right(starts, pos + max(len(chunk.text) - 1, 0)))


# ---------- embedding (cached on disk) -------------------------------------

_model = None


async def _embed(texts):
    global _model
    if EMBED_MODEL:
        if _model is None:
            from fastembed import TextEmbedding
            _model = TextEmbedding(EMBED_MODEL)
        return [v.tolist() for v in _model.embed(texts, batch_size=32)]
    from app.services.indexing.embedder import embed_chunks_in_batches
    return await embed_chunks_in_batches(texts)


def _key(text):
    return hashlib.sha1((EMBED_MODEL + "\0" + text).encode()).hexdigest()


async def embed_all(texts, cache):
    todo = list(dict.fromkeys(t for t in texts if _key(t) not in cache))
    print(f"  embedding {len(todo)} new texts ({len(texts) - len(todo)} cached)", flush=True)
    for i in range(0, len(todo), 160):
        batch = todo[i:i + 160]
        for t, v in zip(batch, await _embed(batch)):
            cache[_key(t)] = v
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache))
    m = np.array([cache[_key(t)] for t in texts], dtype=np.float32)
    return m / np.linalg.norm(m, axis=1, keepdims=True)


# ---------- main -------------------------------------------------------------

async def main(roots):
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    files, queries = {}, []
    for root in roots:
        base = Path(root)
        for p in sorted(base.rglob("*.py")):
            rel = f"{base.parent.name}/{p.relative_to(base)}"
            files[rel], qs = blank_docstrings(p.read_text())
            queries += [dict(q, path=rel) for q in qs]
    print(f"{len(files)} files, {len(queries)} queries", flush=True)

    qvec = await embed_all([q["query"] for q in queries], cache)
    results = {}
    for name, fn in VARIANTS.items():
        chunks = [(c, rel) for rel, src in files.items() for c in fn(rel, src) if c.text.strip()]
        spans = [true_span(c, files[rel]) for c, rel in chunks]
        sims = qvec @ (await embed_all([c.text for c, _ in chunks], cache)).T
        hits, rr = {k: 0 for k in KS}, 0.0
        for qi, q in enumerate(queries):
            top = np.argsort(-sims[qi])[:max(KS)]
            rank = next((r for r, ci in enumerate(top)
                         if chunks[ci][1] == q["path"]
                         and spans[ci][0] <= q["def_line"] <= spans[ci][1]), None)
            if rank is not None:
                rr += 1 / (rank + 1)
                for k in KS:
                    hits[k] += rank < k
        n = len(queries)
        results[name] = {
            "chunks": len(chunks),
            "avg_chunk_chars": round(float(np.mean([len(c.text) for c, _ in chunks]))),
            **{f"hit@{k}": round(hits[k] / n, 3) for k in KS},
            "mrr@10": round(rr / n, 3),
        }
        print(name, results[name], flush=True)
    print(json.dumps({"embed_model": EMBED_MODEL or "app default",
                      "queries": len(queries), "files": len(files),
                      "results": results}, indent=1))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
