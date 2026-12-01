"""Compute embeddings for all Pattern nodes via local Ollama (embeddinggemma:300m, 768d)
and store them in SurrealDB for semantic search. Deterministic: text -> vector only,
no LLM generation, so it cannot hallucinate content into the graph.

EmbeddingGemma requires its trained prompt prefixes, applied by the CALLER (embed()
itself is prefix-agnostic so queries and documents can use their own prefix):
  query    -> "task: search result | query: "   (ask.py, ui/server.py)
  document -> "title: none | text: "            (main() below)
nomic-embed-text -> "search_query: " / "search_document: "; unknown models -> no prefix.
embedding_sha = sha256("<model>\n<text>") — model-aware, so a model swap auto-invalidates
all stored vectors instead of silently reusing the previous embedder's output.
"""
import hashlib
import json
import math
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from load_graph import rpc, esc, rid  # reuse REST plumbing
from surreal_client import rpc_batch  # A1 batched UPDATE transport

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("EMBED_MODEL", "embeddinggemma:300m")

EMB_CHUNK = 32   # texts per /api/embed POST (A1; worst case ~50 KB per POST)
UPD_CHUNK = 40   # UPDATE statements per Surreal POST (A1; ~320 KB worst case)

GEMMA_QUERY_PREFIX = "task: search result | query: "
GEMMA_DOC_PREFIX = "title: none | text: "
NOMIC_QUERY_PREFIX = "search_query: "
NOMIC_DOC_PREFIX = "search_document: "


def prefixes(model: str):
    """Model-aware prompt prefixes: (query_prefix, doc_prefix). EmbeddingGemma
    (v1 or v2, any tag) and nomic-embed-text are trained WITH their prefixes; any
    other model gets empty prefixes (raw text, legacy behavior). Keep this helper
    byte-identical to the copy in ui/server.py (not importable there: the UI is a
    standalone stdlib-only process); loader/tests pins their equality."""
    if model.startswith("embeddinggemma"):
        return GEMMA_QUERY_PREFIX, GEMMA_DOC_PREFIX
    if model.startswith("nomic-embed-text"):
        return NOMIC_QUERY_PREFIX, NOMIC_DOC_PREFIX
    return "", ""


def _validate_vector(vec):
    """Fail loudly on empty / wrong-dim / non-finite vectors (Gemma forbids fp16 and
    Ollama has a known empty-embedding bug) instead of silently poisoning the index."""
    if not vec or len(vec) != 768:
        raise RuntimeError(f"unexpected embedding dim {len(vec) if vec else 0}")
    if not all(math.isfinite(x) for x in vec):
        raise RuntimeError("embedding vector has non-finite values (NaN/inf)")


def embed(text: str):
    body = json.dumps({"model": MODEL, "prompt": text}).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/embeddings", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        vec = json.loads(r.read())["embedding"]
    _validate_vector(vec)
    return vec


def embed_batch(texts):
    """A1 batch document embeddings: ONE POST to /api/embed for a list of
    texts (order of outputs == order of inputs; the batch endpoint is
    self-deterministic — plan probe F3). Every vector passes the same
    _validate_vector as the single path (dim 768, finite).

    Query-time embeddings stay on the single embed() (/api/embeddings),
    untouched and bit-identical (plan probe F4)."""
    body = json.dumps({"model": MODEL, "input": list(texts)}).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/embed", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.loads(r.read())["embeddings"]
    if len(out) != len(texts):
        raise RuntimeError(f"embed batch size mismatch: {len(out)} != {len(texts)}")
    for vec in out:
        _validate_vector(vec)
    return out


def vec_sha(model: str, text: str):
    """Model-aware vector cache key: sha256("<model>\n<text>"). Hashing the model id
    together with the text makes a model swap invalidate every stored vector — a
    text-only sha would silently reuse the previous embedder's stale vectors."""
    return hashlib.sha256(f"{model}\n{text}".encode("utf-8")).hexdigest()


def needs_embedding(row):
    """Re-embed when the vector is missing OR was computed from different text or a
    different model: load_graph upserts with MERGE, which preserves the stored
    embedding while search_txt or the embed model may have changed — the sha
    mismatch catches both."""
    txt = row["search_txt"][:2000]
    return txt, (not row.get("embedding") or row.get("embedding_sha") != vec_sha(MODEL, txt))


def main():
    _, doc_prefix = prefixes(MODEL)
    out = rpc("SELECT key, search_txt, embedding, embedding_sha FROM pattern WHERE search_txt != '';")
    rows = []
    for r in out[0]["result"]:
        txt, stale = needs_embedding(r)
        if stale:
            r["_txt"] = txt
            rows.append(r)
    print(f"patterns to embed: {len(rows)}")
    # A1: chunked batch embed (one /api/embed POST per EMB_CHUNK texts) +
    # batched UPDATEs (UPD_CHUNK statements per Surreal POST); selection
    # logic, doc prefix, per-text model-aware sha and the statement format
    # are unchanged. Zero stale rows -> zero network calls after the SELECT.
    for c0 in range(0, len(rows), EMB_CHUNK):
        chunk = rows[c0:c0 + EMB_CHUNK]
        vecs = embed_batch([doc_prefix + r["_txt"] for r in chunk])
        stmts = [f"UPDATE {rid(r['key'])} SET embedding = {esc(vec)}, "
                 f"embedding_sha = {esc(vec_sha(MODEL, r['_txt']))};"
                 for r, vec in zip(chunk, vecs)]
        rpc_batch(stmts, tolerate=False, chunk=UPD_CHUNK)
        done = c0 + len(chunk)
        for k in range(c0 + 1, done + 1):
            if k % 20 == 0:
                print(f"  {k}/{len(rows)}")
    print("embeddings done")


if __name__ == "__main__":
    main()
