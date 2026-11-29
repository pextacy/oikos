"""Connector request shapes (Pinecone, Ollama) against mocked HTTP, and SQLite migrations."""

import json
import sqlite3

import httpx
import pytest

from oikos import config, gateway, llm, store, vectors

PC_BASE = "https://api.sprites.dev/v1/gateway/pinecone/conn_p"


class FakePinecone:
    """Just enough of the Pinecone REST API (via the gateway) to check what Oikos sends."""

    def __init__(self, index_dim=None):
        self.indexes = {} if index_dim is None else {"oikos": index_dim}
        self.vectors: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.split("/conn_p/", 1)[1]
        body = json.loads(req.content) if req.content else {}
        self.requests.append((req.method, path, body))
        assert req.headers["X-Pinecone-API-Version"] == "2026-04"
        assert "authorization" not in req.headers and "api-key" not in req.headers
        parts = path.split("/")
        if req.method == "POST" and path == "indexes":
            if body["name"] in self.indexes:
                return httpx.Response(409, json={"error": {"code": "ALREADY_EXISTS"}})
            self.indexes[body["name"]] = body["dimension"]
            return httpx.Response(201, json={"name": body["name"], "dimension": body["dimension"],
                                             "status": {"ready": True}})
        if req.method == "GET" and len(parts) == 2:
            if parts[1] not in self.indexes:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND"}})
            return httpx.Response(200, json={"name": parts[1], "dimension": self.indexes[parts[1]],
                                             "status": {"ready": True, "state": "Ready"}})
        index = parts[1]
        op = "/".join(parts[2:])
        if index not in self.indexes:
            return httpx.Response(404, json={"error": "index not found"})
        if op == "vectors/upsert":
            for v in body["vectors"]:
                if len(v["values"]) != self.indexes[index]:
                    return httpx.Response(400, json={"message": "dimension mismatch"})
                self.vectors[f"{index}/{v['id']}"] = v
            return httpx.Response(200, json={"upsertedCount": len(body["vectors"])})
        if op == "vectors/list":
            prefix = req.url.params.get("prefix", "")
            ids = sorted(k.split("/", 1)[1] for k in self.vectors if k.startswith(f"{index}/{prefix}"))
            return httpx.Response(200, json={"vectors": [{"id": i} for i in ids], "namespace": req.url.params.get("namespace")})
        if op == "vectors/delete":
            assert "filter" not in body, "serverless: delete by ids, not by metadata filter"
            for i in body["ids"]:
                self.vectors.pop(f"{index}/{i}", None)
            return httpx.Response(200, json={})
        if op == "query":
            emb = body["filter"]["embedder"]["$eq"]
            matches = [{"id": v["id"], "score": 0.9, "metadata": v["metadata"]}
                       for k, v in self.vectors.items() if k.startswith(index + "/") and v["metadata"]["embedder"] == emb]
            return httpx.Response(200, json={"matches": matches[: body["topK"]]})
        return httpx.Response(404)


@pytest.fixture
def pinecone_fake(monkeypatch):
    fake = FakePinecone()
    config.load()["pinecone"]["mode"] = "auto"
    monkeypatch.setenv("OIKOS_GATEWAY_PINECONE", PC_BASE)

    def client(provider, timeout=60):
        assert provider == "pinecone"
        return httpx.Client(base_url=PC_BASE + "/", transport=httpx.MockTransport(fake))
    monkeypatch.setattr(gateway, "client", client)
    return fake


def _add_doc(doc_id):
    store.run("INSERT INTO documents(id, source, source_id, name, sha256, status, ingested_at) VALUES (?,?,?,?,?,?,?)",
              (doc_id, "local", doc_id, doc_id + ".pdf", "x", "ingested", store.now()))


def test_pinecone_index_upsert_query_and_stale_cleanup(pinecone_fake):
    _add_doc("d1")
    text = "\n".join(f"Line {i}: dishwasher warranty runs until 2027 and covers parts." for i in range(60))
    label = vectors.index_document("d1", text, {"name": "d1.pdf", "header": "Dishwasher warranty", "tags": ["a", None]})
    assert label == "pinecone:hash-v1"
    methods = [(m, p) for m, p, _ in pinecone_fake.requests]
    assert ("GET", "indexes/oikos") in methods and ("POST", "indexes") in methods
    create = next(b for m, p, b in pinecone_fake.requests if p == "indexes")
    assert create["dimension"] == 768 and create["metric"] == "cosine" and "serverless" in create["spec"]
    up = next(b for m, p, b in pinecone_fake.requests if p.endswith("vectors/upsert"))
    assert up["namespace"] == "household" and up["vectors"][0]["id"] == "d1#0"
    md = up["vectors"][0]["metadata"]
    assert md["doc_id"] == "d1" and md["embedder"] == "hash-v1" and md["tags"] == ["a"]
    n_before = len(pinecone_fake.vectors)
    assert n_before > 2

    # Re-index a shorter version: same ids overwritten, extra chunks removed by id (prefix list).
    vectors.index_document("d1", "Dishwasher warranty until 2027.", {"name": "d1.pdf"})
    assert sorted(pinecone_fake.vectors) == ["oikos/d1#0"]
    lst = next((m, p, b) for m, p, b in pinecone_fake.requests if p.endswith("vectors/list"))
    assert lst[0] == "GET"

    hits, backend = vectors.search("dishwasher warranty")
    assert backend == "pinecone:hash-v1" and hits[0].doc_id == "d1"


def test_pinecone_dimension_mismatch_uses_sibling_index(pinecone_fake):
    pinecone_fake.indexes["oikos"] = 384   # an index someone made with another embedder
    _add_doc("d2")
    assert vectors.index_document("d2", "Internet bill 49.99", {"name": "d2.pdf"}).startswith("pinecone:")
    assert pinecone_fake.indexes["oikos-768"] == 768
    assert any(k.startswith("oikos-768/d2#") for k in pinecone_fake.vectors)
    hits, backend = vectors.search("internet bill")
    assert backend.startswith("pinecone:") and hits[0].doc_id == "d2"
    vectors.Pinecone().delete_doc("d2")
    assert not pinecone_fake.vectors


def test_pinecone_failure_falls_back_to_local(monkeypatch):
    config.load()["pinecone"]["mode"] = "auto"
    monkeypatch.setenv("OIKOS_GATEWAY_PINECONE", PC_BASE)
    monkeypatch.setattr(gateway.time, "sleep", lambda s: None)
    monkeypatch.setattr(gateway, "client", lambda p, timeout=60: httpx.Client(
        base_url=PC_BASE + "/", transport=httpx.MockTransport(lambda r: httpx.Response(403))))
    _add_doc("d3")
    assert vectors.index_document("d3", "Car insurance renews 2027-03-01", {"name": "d3.pdf"}) == "local:hash-v1"
    hits, backend = vectors.search("car insurance")
    assert backend == "local:hash-v1" and hits[0].doc_id == "d3"


def test_metadata_is_capped_at_40kb():
    md = vectors._clean_meta({"text": "x" * 60_000, "name": "n", "nothing": None})
    assert len(json.dumps(md).encode()) <= vectors.META_LIMIT and md["name"] == "n" and "nothing" not in md


# ------------------------------------------------------------------ Ollama


class FakeOllama:
    def __init__(self, models=("llama3.1:8b", "nomic-embed-text:latest"), embed=True, prefix="/api"):
        self.models, self.embed, self.prefix = list(models), embed, prefix
        self.posts: list[tuple[str, dict]] = []
        self.up = True

    def get(self, url, **kw):
        if not self.up:
            raise httpx.ConnectError("refused")
        if url.endswith(self.prefix + "/tags") and (self.prefix or "/api/" not in url):
            return httpx.Response(200, json={"models": [{"name": m} for m in self.models]})
        return httpx.Response(404, text="404 page not found")

    def post(self, url, json=None, **kw):
        if not self.up:
            raise httpx.ConnectError("refused")
        self.posts.append((url, json))
        if url.endswith("/embed"):
            if not self.embed:
                return httpx.Response(401, json={"error": "unauthorized"})
            if not any(m.split(":")[0] == json["model"].split(":")[0] for m in self.models):
                return httpx.Response(404, json={"error": f'model "{json["model"]}" not found, try pulling it first'})
            return httpx.Response(200, json={"embeddings": [[0.1, 0.2, 0.3] for _ in json["input"]]})
        if url.endswith("/chat"):
            return httpx.Response(200, json={"message": {"role": "assistant", "content": '{"ok": true}'}})
        return httpx.Response(404)


def _patch_ollama(monkeypatch, fake):
    monkeypatch.setattr(llm.httpx, "get", fake.get)
    monkeypatch.setattr(llm.httpx, "post", fake.post)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)


def test_local_ollama_chat_uses_schema_format_and_num_ctx(monkeypatch):
    fake = FakeOllama()
    _patch_ollama(monkeypatch, fake)
    config.load()["ollama"]["mode"] = "auto"
    b = llm.backend(refresh=True)
    assert b.kind == "local" and b.model_extract == "llama3.1:8b"
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    assert llm.parse_json(llm.chat([{"role": "user", "content": "hi"}], fmt=schema, which="extract")) == {"ok": True}
    url, body = fake.posts[-1]
    assert url == "http://127.0.0.1:11434/api/chat"
    assert body["format"] == schema and body["options"]["num_ctx"] >= 8192 and body["stream"] is False
    vecs, emb = llm.embed(["a", "b"])
    assert emb == "ollama-local:nomic-embed-text" and len(vecs) == 2
    assert fake.posts[-1][1]["input"] == ["a", "b"]


def test_backend_is_redetected_when_ollama_comes_up_later(monkeypatch):
    fake = FakeOllama()
    fake.up = False
    _patch_ollama(monkeypatch, fake)
    config.load()["ollama"]["mode"] = "auto"
    config.load()["ollama"]["backend_ttl_s"] = 0
    assert llm.backend() is None
    assert llm.embed(["x"])[1] == llm.HASH_EMBEDDER
    fake.up = True
    assert llm.backend().kind == "local"


def test_missing_embed_model_falls_back_to_hash(monkeypatch):
    fake = FakeOllama(models=("llama3.1:8b",))
    _patch_ollama(monkeypatch, fake)
    config.load()["ollama"]["mode"] = "auto"
    assert llm.backend(refresh=True).embed_ok is False
    vecs, emb = llm.embed(["hello"])
    assert emb == llm.HASH_EMBEDDER and len(vecs[0]) == 768
    assert not any(u.endswith("/embed") for u, _ in fake.posts)   # no doomed call


def test_gateway_ollama_cloud_no_structured_outputs_and_embed_fallback(monkeypatch):
    fake = FakeOllama(models=("gpt-oss:120b", "gemma3:27b"), embed=False)
    fake.up = True
    _patch_ollama(monkeypatch, fake)
    base = "https://api.sprites.dev/v1/gateway/ollama/conn_o"
    monkeypatch.setenv("OIKOS_GATEWAY_OLLAMA", base)
    config.load()["ollama"]["mode"] = "gateway"
    config.load()["ollama"]["cloud_model"] = "gpt-oss:20b-cloud"
    b = llm.backend(refresh=True)
    assert b.kind == "gateway" and b.model_chat == "gpt-oss:120b"   # 20b not listed -> fallback
    out = llm.chat([{"role": "system", "content": "Extract."}, {"role": "user", "content": "doc"}], fmt="json")
    url, body = fake.posts[-1]
    assert url == base + "/api/chat"
    assert "format" not in body and "JSON object" in body["messages"][0]["content"]
    assert llm.parse_json(out) == {"ok": True}
    assert llm.embed(["x"])[1] == llm.HASH_EMBEDDER
    n = len(fake.posts)
    assert llm.embed(["y"])[1] == llm.HASH_EMBEDDER
    assert len(fake.posts) == n   # embed unsupported is remembered


def test_gateway_ollama_without_api_prefix(monkeypatch):
    fake = FakeOllama(models=("gpt-oss:20b",), prefix="")
    _patch_ollama(monkeypatch, fake)
    base = "https://gw.test/ollama"
    monkeypatch.setenv("OIKOS_GATEWAY_OLLAMA", base)
    config.load()["ollama"]["mode"] = "gateway"
    b = llm.backend(refresh=True)
    assert b.api_prefix == "" and b.model_chat == "gpt-oss:20b"
    llm.chat([{"role": "user", "content": "hi"}])
    assert fake.posts[-1][0] == base + "/chat"


def test_post_retries_503_then_raises_clear_error(monkeypatch):
    calls = []

    def post(url, json=None, **kw):
        calls.append(url)
        return httpx.Response(503 if len(calls) < 2 else 404, json={"error": 'model "m" not found'})
    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    with pytest.raises(llm.OllamaError) as e:
        llm._post(llm.Backend("local", "http://x", "m", "m", "e"), "api/chat", {"model": "m"})
    assert e.value.status == 404 and "not found" in e.value.message and len(calls) == 2


def test_parse_json_variants():
    assert llm.parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert llm.parse_json('Sure! {"a": {"b": 2}} hope that helps') == {"a": {"b": 2}}
    assert llm.parse_json("[1, 2]") is None and llm.parse_json("") is None


# ------------------------------------------------------------------ SQLite migrations


def test_migrates_an_old_database(tmp_path):
    path = config.data_dir() / "oikos.sqlite3"
    store.reset_connection()
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE documents (id TEXT PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL,
            name TEXT NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL, ingested_at TEXT NOT NULL);
        CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO kv VALUES ('pinecone_index_ok', '"oikos:768"');
        INSERT INTO documents VALUES ('a', 'box', '1', 'bill.pdf', 'h', 'ingested', '2026-11-01');
    """)
    old.commit()
    old.close()
    cols = {r["name"] for r in store.q("PRAGMA table_info(documents)")}
    assert {"version", "indexed", "needs_review", "extraction"} <= cols
    assert set(store.MIGRATIONS["documents"]) <= cols
    row = store.one("SELECT * FROM documents WHERE id='a'")
    assert row["name"] == "bill.pdf" and row["needs_review"] == 0 and row["version"] is None
    assert store.one("PRAGMA user_version")[0] == len(store.DATA_MIGRATIONS)
    assert store.kv_get("pinecone_index_ok") is None
    # Idempotent: a second process start changes nothing.
    store.reset_connection()
    assert {r["name"] for r in store.q("PRAGMA table_info(documents)")} == cols


def test_store_is_safe_across_threads():
    import threading

    store.db()
    errors = []

    def work(i):
        try:
            for j in range(25):
                store.event("t", f"{i}-{j}")
                store.kv_set(f"k{i}", j)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    ts = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    assert store.one("SELECT count(*) n FROM events WHERE kind='t'")["n"] == 150
    assert store.one("PRAGMA journal_mode")[0] == "wal"
