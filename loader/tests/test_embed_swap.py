"""TDD tests: embedder swap to embeddinggemma-2:270m (factory task gemma-embed-eval).

Covers the programmer-1 brief requirements:
- R1  default model swapped (loader/embed.py + ui/server.py, identical defaults)
- R2  model-aware prompt prefixes (gemma v1/v2 any tag, nomic, unknown) applied at
      all three embed call sites: embed.main (doc), ask.cmd_search (query),
      ui hybrid_search (query)
- R3  model-aware embedding_sha (sha256 of "<model>\n<text>"): different model ->
      different sha, legacy sha1(text) rows become stale
- R4  post-embed validation (non-empty, finite, dim == 768) in loader and ui embed();
      ui vector-leg failures logged to stderr instead of silent `except: pass`
- R5  ui health check matching (startswith on full tag embeddinggemma-2:270m)

Pure unit tests: Ollama HTTP and Surreal rpc are faked; no network, no DB, no re-embed.
"""
import hashlib
import importlib.util
import json
import urllib.request
from pathlib import Path

import ask   # loader/ask.py (conftest puts loader/ on sys.path)
import embed  # loader/embed.py

ROOT = Path(__file__).resolve().parents[2]  # repo root

GEMMA = ("task: search result | query: ", "title: none | text: ")
NOMIC = ("search_query: ", "search_document: ")


def _load_ui_server():
    """ui/server.py is stdlib-only with no import side effects; load it by path."""
    spec = importlib.util.spec_from_file_location(
        "ui_server_under_test", ROOT / "ui" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UI = _load_ui_server()


def _fn(module, name):
    """Resolve a required function with a clean assertion (not AttributeError)."""
    fn = getattr(module, name, None)
    assert callable(fn), f"{module.__name__}.{name} is missing"
    return fn


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_ollama(monkeypatch, vec):
    """Patch urllib.request.urlopen to answer /api/embeddings with `vec`;
    return a dict capturing the request body sent by embed()."""
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp(json.dumps({"embedding": vec}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return captured


# ---------------------------------------------------------------- R2: prefixes
def test_prefixes_gemma_v2_full_tag():
    prefixes = _fn(embed, "prefixes")
    assert prefixes("embeddinggemma-2:270m") == GEMMA


def test_prefixes_gemma_family_any_tag():
    prefixes = _fn(embed, "prefixes")
    assert prefixes("embeddinggemma") == GEMMA
    assert prefixes("embeddinggemma:300m") == GEMMA
    assert prefixes("embeddinggemma-2") == GEMMA


def test_prefixes_nomic():
    prefixes = _fn(embed, "prefixes")
    assert prefixes("nomic-embed-text") == NOMIC
    assert prefixes("nomic-embed-text:v1.5") == NOMIC


def test_prefixes_unknown_model_empty():
    prefixes = _fn(embed, "prefixes")
    assert prefixes("bge-m3") == ("", "")
    assert prefixes("") == ("", "")


def test_ui_prefixes_identical_to_loader():
    ui_prefixes = _fn(UI, "prefixes")
    for model in ("embeddinggemma-2:270m", "embeddinggemma", "nomic-embed-text",
                  "nomic-embed-text:v1.5", "bge-m3", ""):
        assert ui_prefixes(model) == embed.prefixes(model), model


# ---------------------------------------------------------------- R1: defaults
# v2 tag embeddinggemma-2:270m is MLX-only in Ollama as of 2026-10-11 (fails on
# Windows) — default fell back to v1 embeddinggemma:300m (same 768d, same prefixes).
DEFAULT_MODEL = "embeddinggemma:300m"


def test_default_model_swapped_in_loader():
    assert embed.MODEL == DEFAULT_MODEL


def test_default_models_no_drift_between_loader_and_ui():
    assert UI.EMBED_MODEL == embed.MODEL == DEFAULT_MODEL


# ---------------------------------------------------------------- R3: sha
def test_vec_sha_includes_model():
    vec_sha = _fn(embed, "vec_sha")
    assert vec_sha("nomic-embed-text", "same text") != vec_sha(
        "embeddinggemma-2:270m", "same text")


def test_vec_sha_stable_and_64_hex():
    vec_sha = _fn(embed, "vec_sha")
    a = vec_sha("embeddinggemma-2:270m", "текст")
    assert a == vec_sha("embeddinggemma-2:270m", "текст")
    assert len(a) == 64 and all(c in "0123456789abcdef" for c in a)  # sha256 hex


def test_vec_sha_differs_for_different_text():
    vec_sha = _fn(embed, "vec_sha")
    assert vec_sha("m", "t1") != vec_sha("m", "t2")


def test_vec_sha_never_equals_legacy_text_only_sha1():
    # old format was sha1(text); a model swap must invalidate all legacy rows
    vec_sha = _fn(embed, "vec_sha")
    legacy = hashlib.sha1("текст".encode("utf-8")).hexdigest()
    assert vec_sha("embeddinggemma-2:270m", "текст") != legacy
    assert vec_sha("nomic-embed-text", "текст") != legacy


def test_needs_embedding_marks_legacy_rows_stale():
    # row embedded under the old text-only sha must re-embed after the swap
    txt = "some search text"
    row = {"search_txt": txt, "embedding": [0.1] * 768,
           "embedding_sha": hashlib.sha1(txt.encode("utf-8")).hexdigest()}
    _, stale = embed.needs_embedding(row)
    assert stale is True


def test_needs_embedding_fresh_row_not_stale():
    vec_sha = _fn(embed, "vec_sha")
    txt = "some search text"
    row = {"search_txt": txt, "embedding": [0.1] * 768,
           "embedding_sha": vec_sha(embed.MODEL, txt)}
    got, stale = embed.needs_embedding(row)
    assert stale is False
    assert got == txt


def test_needs_embedding_truncates_to_2000():
    row = {"search_txt": "x" * 2500, "embedding": None, "embedding_sha": None}
    got, stale = embed.needs_embedding(row)
    assert len(got) == 2000
    assert stale is True


# ---------------------------------------------------------------- R4: validation
def test_embed_rejects_wrong_dim(monkeypatch):
    _fake_ollama(monkeypatch, [0.1] * 767)
    try:
        embed.embed("hello")
        raised = None
    except RuntimeError as ex:
        raised = str(ex)
    assert raised and "dim" in raised


def test_embed_rejects_empty_vector(monkeypatch):
    _fake_ollama(monkeypatch, [])
    try:
        embed.embed("hello")
        raised = None
    except RuntimeError as ex:
        raised = str(ex)
    assert raised and "dim" in raised


def test_embed_rejects_nan(monkeypatch):
    vec = [0.1] * 768
    vec[5] = float("nan")
    _fake_ollama(monkeypatch, vec)
    try:
        embed.embed("hello")
        raised = None
    except RuntimeError as ex:
        raised = str(ex)
    assert raised and "nan" in raised.lower()


def test_embed_rejects_inf(monkeypatch):
    vec = [0.1] * 768
    vec[0] = float("inf")
    _fake_ollama(monkeypatch, vec)
    try:
        embed.embed("hello")
        raised = None
    except RuntimeError as ex:
        raised = str(ex)
    assert raised


def test_embed_accepts_valid_768_and_sends_contract_body(monkeypatch):
    captured = _fake_ollama(monkeypatch, [0.0] * 768)
    assert embed.embed("hello") == [0.0] * 768
    assert captured["body"] == {"model": embed.MODEL, "prompt": "hello"}


def test_ui_embed_rejects_nan_and_wrong_dim(monkeypatch):
    vec = [0.1] * 768
    vec[3] = float("nan")
    _fake_ollama(monkeypatch, vec)
    with_naN = False
    try:
        UI.embed("hello")
    except RuntimeError:
        with_naN = True
    _fake_ollama(monkeypatch, [0.1] * 2)
    with_short = False
    try:
        UI.embed("hello")
    except RuntimeError:
        with_short = True
    assert with_naN and with_short


def test_ui_embed_accepts_valid_vector(monkeypatch):
    _fake_ollama(monkeypatch, [0.25] * 768)
    assert UI.embed("hello") == [0.25] * 768


# ------------------------------------------------- R2: prefix application sites
def test_embed_main_applies_doc_prefix_and_writes_model_aware_sha(monkeypatch):
    """A1-adapted (recorded deviation, intent unchanged): main() now embeds in
    chunks (embed_batch) and writes batched UPDATEs (rpc_batch); the test
    asserts the same contract on the new call sites — doc prefix on every
    batch input text and the model-aware sha inside the UPDATE statement."""
    prefixes, vec_sha = _fn(embed, "prefixes"), _fn(embed, "vec_sha")
    row = {"key": "pat:x", "search_txt": "привязка " + "a" * 3000,
           "embedding": None, "embedding_sha": None}
    captured = {}

    def fake_rpc(q):
        if q.startswith("SELECT"):
            return [{"result": [dict(row)]}]
        captured["update"] = q
        return [{"result": []}]

    def fake_embed_batch(texts):
        captured["texts"] = list(texts)
        return [[0.1] * 768 for _ in texts]

    def fake_rpc_batch(stmts, tolerate=False, chunk=60):
        captured["stmts"] = list(stmts)
        return [("OK", [])] * len(stmts)

    monkeypatch.setattr(embed, "rpc", fake_rpc)
    monkeypatch.setattr(embed, "embed_batch", fake_embed_batch)
    monkeypatch.setattr(embed, "rpc_batch", fake_rpc_batch)
    embed.main()

    _, doc_prefix = prefixes(embed.MODEL)
    assert captured["texts"] == [doc_prefix + row["search_txt"][:2000]]
    assert vec_sha(embed.MODEL, row["search_txt"][:2000]) in captured["stmts"][0]


def test_ask_search_applies_query_prefix(monkeypatch, capsys):
    def fake_rpc(q):
        return [{"result": []}]

    captured = {}

    def fake_embed(text):
        captured["t"] = text
        return [0.1] * 768

    monkeypatch.setattr(ask, "rpc", fake_rpc)
    monkeypatch.setattr(embed, "embed", fake_embed)
    ask.cmd_search("demo uuid")
    capsys.readouterr()
    q_prefix, _ = embed.prefixes(embed.MODEL)
    assert captured["t"] == q_prefix + "demo uuid"


def test_ui_hybrid_search_applies_query_prefix(monkeypatch):
    captured = {}

    def fake_embed(text):
        captured["t"] = text
        return [0.1] * 768

    monkeypatch.setattr(UI, "surreal", lambda q, timeout=60: [{"result": []}])
    monkeypatch.setattr(UI, "embed", fake_embed)
    UI.hybrid_search("demo uuid")
    q_prefix, _ = UI.prefixes(UI.EMBED_MODEL)
    assert captured["t"] == q_prefix + "demo uuid"


# ------------------------------------- R4: ui vector-leg errors are logged
def test_ui_vector_leg_failure_logged_to_stderr(monkeypatch, capsys):
    monkeypatch.setattr(UI, "surreal", lambda q, timeout=60: [{"result": []}])

    def boom(text):
        raise RuntimeError("NaN in embedding")

    monkeypatch.setattr(UI, "embed", boom)
    res = UI.hybrid_search("привязка")
    err = capsys.readouterr().err
    assert res["results"] == []          # search still degrades to BM25-only
    assert "vector leg" in err           # ...but the failure is visible, not silent
    assert "NaN" in err


# ---------------------------------------------------------------- R5: health
def test_ui_model_available_matches_full_tag():
    model_available = _fn(UI, "model_available")
    names = ["nomic-embed-text:latest", "embeddinggemma:300m", "qwen3:0.6b"]
    assert model_available(names, "embeddinggemma:300m") is True    # exact tag (v1 default)
    assert model_available(names, "embeddinggemma") is True         # family prefix
    assert model_available(names, "embeddinggemma-2:270m") is False  # v2 not installed
    assert model_available([], "embeddinggemma:300m") is False
