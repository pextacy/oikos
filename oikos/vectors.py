"""Semantic memory: Pinecone through the Sprites connector, with a local SQLite fallback.

Chunks are always kept in SQLite as well (text + embedding), so the app keeps working,
and can re-index, if the connector is unplugged.

Pinecone facts (docs.pinecone.io, API 2026-04; the gateway resolves the index host, so data-plane
calls go to `indexes/<index>/<op>` per the Sprites ecosystem page):
  POST indexes                      create {name, dimension, metric, spec.serverless{cloud,region}}
                                    (API 2026-07 switched to a schema-only body, so we pin 2026-04)
  GET  indexes/<index>              describe -> {dimension, host, status.ready}
  POST indexes/<index>/vectors/upsert {vectors:[{id, values, metadata}], namespace}
  POST indexes/<index>/query        {vector, topK, includeMetadata, namespace, filter}
  GET  indexes/<index>/vectors/list ?namespace&prefix&limit&paginationToken -> {vectors:[{id}], pagination.next}
  POST indexes/<index>/vectors/delete {ids (<=1000) | deleteAll | filter, namespace}
Metadata is capped at 40 KB per record. An index has one fixed dimension: vectors of another
size go to a sibling index "<index>-<dim>" instead of failing.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from . import config, gateway, llm, store

log = logging.getLogger("oikos.vectors")

API_VERSION = "2026-04"
API_HEADERS = {"X-Pinecone-API-Version": API_VERSION, "Content-Type": "application/json",
               "Accept": "application/json"}

DEFAULT_PATHS = {
    "upsert": "indexes/{index}/vectors/upsert",
    "query": "indexes/{index}/query",
    "delete": "indexes/{index}/vectors/delete",
    "list": "indexes/{index}/vectors/list",
    "describe": "indexes/{index}",
    "create": "indexes",
}

META_LIMIT = 40_000            # Pinecone: 40 KB metadata per record
UPSERT_BATCH = 50              # 768-d floats + metadata ≈ 20 KB each; request cap is 2 MB / 1000 vectors
DELETE_BATCH = 1000


@dataclass
class Hit:
    doc_id: str
    chunk_id: str
    text: str
    score: float
    meta: dict[str, Any]


def chunk_text(text: str, size: int = 900, overlap: int = 150) -> list[str]:
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    chunks, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind("\n", start + size // 2, end)
            end = cut if cut > start else end
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [c for c in chunks if c]


def _clean_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Pinecone metadata: str, number, bool or list of str; no nulls; total ≤ 40 KB."""
    out: dict[str, Any] = {}
    for k, v in meta.items():
        if v is None or v == "":
            continue
        if isinstance(v, (str, bool, int, float)):
            out[k] = v
        elif isinstance(v, list):
            out[k] = [str(i) for i in v if i is not None]
        else:
            out[k] = str(v)
    size = len(json.dumps(out, ensure_ascii=False).encode())
    if size > META_LIMIT:
        # Trim the longest string fields (the chunk text first) until it fits.
        for k in sorted((k for k in out if isinstance(out[k], str)), key=lambda k: (k != "text", -len(out[k]))):
            over = len(json.dumps(out, ensure_ascii=False).encode()) - META_LIMIT
            if over <= 0:
                break
            raw = out[k].encode()
            out[k] = raw[:max(0, len(raw) - over - 64)].decode("utf-8", "ignore")
        if len(json.dumps(out, ensure_ascii=False).encode()) > META_LIMIT:
            out = {k: v for k, v in out.items() if not isinstance(v, list)}
    return out


def _dimension_of(desc: dict[str, Any]) -> int | None:
    if isinstance(desc.get("dimension"), int):
        return desc["dimension"]
    fields = ((desc.get("schema") or {}).get("fields") or {}) if isinstance(desc.get("schema"), dict) else {}
    for f in fields.values():
        if isinstance(f, dict) and isinstance(f.get("dimension"), int):
            return f["dimension"]
    return None


class Pinecone:
    def __init__(self) -> None:
        self.base_index = config.get("pinecone.index", "oikos")
        self.index = self.base_index
        self.namespace = config.get("pinecone.namespace", "household")
        self.paths = {**DEFAULT_PATHS, **(config.get("pinecone.paths") or {})}
        self.headers = {**API_HEADERS, "X-Pinecone-API-Version": config.get("pinecone.api_version", API_VERSION)}

    def _client(self):
        c = gateway.client("pinecone", timeout=float(config.get("pinecone.timeout_s", 60)))
        if c is None:
            raise RuntimeError("Pinecone connector not available")
        c.headers.update(self.headers)
        return c

    def _p(self, key: str, index: str | None = None) -> str:
        return self.paths[key].format(index=index or self.index)

    @staticmethod
    def _check(r, what: str) -> None:
        if r.status_code >= 400:
            raise gateway.GatewayError("pinecone", r.status_code, f"{what}: {r.text[:300]}")

    # ------------------------------------------------------------ index management

    def _index_name(self, dim: int) -> str:
        cached = store.kv_get(f"pinecone_index:{self.base_index}:{dim}")
        return cached or self.base_index

    def ensure_index(self, dim: int) -> str:
        """Make sure an index with this dimension exists and is ready; select and return its name."""
        cached = store.kv_get(f"pinecone_index:{self.base_index}:{dim}")
        if cached:
            self.index = cached
            return cached
        candidates = [self.base_index, f"{self.base_index}-{dim}"]
        with self._client() as c:
            for name in candidates:
                r = gateway.send(c, "GET", self._p("describe", name))
                if r.status_code == 200:
                    try:
                        have = _dimension_of(r.json())
                    except ValueError:
                        have = None
                    if have is not None and have != dim:
                        log.warning("pinecone index %s has dimension %s, embeddings have %s; trying %s",
                                    name, have, dim, candidates[-1] if name != candidates[-1] else "nothing")
                        continue
                    self._wait_ready(c, name, r)
                    break
                if r.status_code == 404:
                    self._create(c, name, dim)
                    break
                # The gateway policy may only allow data-plane endpoints: assume the index exists.
                log.info("pinecone describe %s -> HTTP %s; assuming it exists", name, r.status_code)
                break
            else:
                raise RuntimeError(f"Pinecone indexes {candidates} exist with a different dimension than {dim}; "
                                   f"set pinecone.index to a new name")
        store.kv_set(f"pinecone_index:{self.base_index}:{dim}", name)
        self.index = name
        return name

    def _create(self, c, name: str, dim: int) -> None:
        r = gateway.send(c, "POST", self._p("create"), json={
            "name": name, "dimension": dim, "metric": "cosine", "vector_type": "dense",
            "spec": {"serverless": {"cloud": config.get("pinecone.cloud", "aws"),
                                    "region": config.get("pinecone.region", "us-east-1")}},
            "deletion_protection": "disabled",
        })
        if r.status_code == 409:
            return
        if r.status_code not in (200, 201, 202):
            raise gateway.GatewayError("pinecone", r.status_code, f"create index {name}: {r.text[:300]}")
        log.info("created pinecone index %s (dim %s)", name, dim)
        self._wait_ready(c, name, r)

    def _wait_ready(self, c, name: str, first=None) -> None:
        deadline = time.monotonic() + float(config.get("pinecone.ready_timeout_s", 90))
        r = first
        while True:
            try:
                st = (r.json() if r is not None else {}).get("status") or {}
            except ValueError:
                st = {}
            if not st or st.get("ready") is True or time.monotonic() > deadline:
                return
            time.sleep(2)
            r = gateway.send(c, "GET", self._p("describe", name))
            if r.status_code != 200:
                return

    def _forget_index(self) -> None:
        store.run("DELETE FROM kv WHERE key LIKE ?", (f"pinecone_index:{self.base_index}:%",))

    # ------------------------------------------------------------ data plane

    def upsert(self, vectors: list[dict[str, Any]]) -> None:
        if not vectors:
            return
        dim = len(vectors[0]["values"])
        if any(len(v["values"]) != dim for v in vectors):
            raise ValueError("mixed vector dimensions in one upsert")
        self.ensure_index(dim)
        with self._client() as c:
            for i in range(0, len(vectors), UPSERT_BATCH):
                body = {"vectors": vectors[i:i + UPSERT_BATCH], "namespace": self.namespace}
                r = gateway.send(c, "POST", self._p("upsert"), json=body)
                if r.status_code in (400, 404) and i == 0:
                    # Index deleted in the console, or dimension changed: re-resolve once.
                    log.info("pinecone upsert HTTP %s (%s); re-checking the index", r.status_code, r.text[:160])
                    self._forget_index()
                    self.ensure_index(dim)
                    r = gateway.send(c, "POST", self._p("upsert"), json=body)
                self._check(r, "upsert")

    def list_ids(self, prefix: str) -> list[str]:
        ids: list[str] = []
        token = None
        with self._client() as c:
            for _ in range(100):   # ≤ 10k ids per document is plenty
                params = {"namespace": self.namespace, "prefix": prefix, "limit": 100}
                if token:
                    params["paginationToken"] = token
                r = gateway.send(c, "GET", self._p("list"), params=params)
                self._check(r, "list")
                data = r.json()
                ids += [v["id"] for v in data.get("vectors") or [] if isinstance(v, dict) and v.get("id")]
                token = (data.get("pagination") or {}).get("next")
                if not token:
                    break
        return ids

    def delete_ids(self, ids: list[str]) -> None:
        if not ids:
            return
        with self._client() as c:
            for i in range(0, len(ids), DELETE_BATCH):
                r = gateway.send(c, "POST", self._p("delete"), json={"ids": ids[i:i + DELETE_BATCH],
                                                                     "namespace": self.namespace})
                if r.status_code != 404:   # 404 = namespace/index already gone
                    self._check(r, "delete")

    def delete_doc(self, doc_id: str, keep: set[str] | None = None) -> None:
        """Delete a document's vectors (ids "<doc_id>#<n>"), except `keep`. Uses ID-prefix listing
        rather than delete-by-metadata, which serverless indexes have not always supported."""
        for name in self._known_indexes():
            self.index = name
            try:
                ids = self.list_ids(f"{doc_id}#")
            except gateway.GatewayError as exc:
                if exc.status == 404:
                    continue
                log.info("pinecone list failed (%s); deleting by metadata filter", exc)
                with self._client() as c:
                    r = gateway.send(c, "POST", self._p("delete"), json={
                        "filter": {"doc_id": {"$eq": doc_id}}, "namespace": self.namespace})
                    if r.status_code not in (200, 404):
                        self._check(r, "delete by filter")
                continue
            self.delete_ids([i for i in ids if not keep or i not in keep])

    def _known_indexes(self) -> list[str]:
        rows = store.q("SELECT value FROM kv WHERE key LIKE ?", (f"pinecone_index:{self.base_index}:%",))
        names = {json.loads(r["value"]) for r in rows} or {self.base_index}
        return sorted(names)

    def query(self, vec: list[float], embedder: str, k: int, flt: dict | None = None) -> list[Hit]:
        self.index = self._index_name(len(vec))
        f: dict[str, Any] = {"embedder": {"$eq": embedder}}
        if flt:
            f = {"$and": [f, flt]}
        with self._client() as c:
            r = gateway.send(c, "POST", self._p("query"), json={
                "vector": vec, "topK": k, "includeMetadata": True, "includeValues": False,
                "namespace": self.namespace, "filter": f})
            if r.status_code == 404:
                return []   # index or namespace not created yet
            self._check(r, "query")
            hits = []
            for m in r.json().get("matches", []) or []:
                md = m.get("metadata") or {}
                hits.append(Hit(md.get("doc_id", ""), m.get("id", ""), md.get("text", ""), float(m.get("score") or 0), md))
            return hits


def pinecone() -> Pinecone | None:
    mode = config.get("pinecone.mode", "auto")
    if mode == "off" or mode == "local":
        return None
    if gateway.base_url("pinecone"):
        return Pinecone()
    if mode == "gateway":
        raise RuntimeError("pinecone.mode=gateway but the Pinecone connector is not available")
    return None


def index_document(doc_id: str, text: str, meta: dict[str, Any]) -> str:
    """Chunk, embed and store a document. Returns the backend label ("pinecone:…" or "local:…")."""
    chunks = chunk_text(text)
    # A header chunk with the structured fields makes "what's the warranty on X" hit reliably.
    header = meta.get("header")
    if header:
        chunks = [header] + chunks
    vecs, embedder = llm.embed(chunks) if chunks else ([], llm.HASH_EMBEDDER)
    conn = store.db()
    rows = []
    md = {k: v for k, v in meta.items() if k != "header"}
    with conn:   # one transaction: a crash never leaves a document half-indexed
        conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        for i, (ch, v) in enumerate(zip(chunks, vecs)):
            cid = f"{doc_id}#{i}"
            conn.execute("INSERT INTO chunks(id, doc_id, ord, text, embedding, embedder) VALUES (?,?,?,?,?,?)",
                         (cid, doc_id, i, ch, json.dumps(v), embedder))
            rows.append({"id": cid, "values": v,
                         "metadata": _clean_meta({**md, "doc_id": doc_id, "chunk": i, "text": ch[:3000],
                                                  "embedder": embedder})})
    pc = None
    try:
        pc = pinecone()
    except RuntimeError as exc:
        log.warning("%s", exc)
    if pc is not None:
        try:
            # Upsert first (same ids overwrite), then drop chunks the new version no longer has.
            pc.upsert(rows)
            try:
                pc.delete_doc(doc_id, keep={r["id"] for r in rows})
            except Exception as exc:
                log.info("pinecone stale-chunk cleanup failed for %s: %s", doc_id, exc)
            return f"pinecone:{embedder}"
        except Exception as exc:
            log.warning("pinecone upsert failed, local only: %s", exc)
            store.event("error", f"Pinecone upsert failed for {doc_id}: {exc}")
    return f"local:{embedder}"


def _local_query(vec: list[float], embedder: str, k: int, doc_ids: set[str] | None = None) -> list[Hit]:
    hits = []
    for r in store.q("SELECT c.id, c.doc_id, c.text, c.embedding FROM chunks c WHERE c.embedder=?", (embedder,)):
        if doc_ids is not None and r["doc_id"] not in doc_ids:
            continue
        try:
            emb = json.loads(r["embedding"] or "[]")
        except ValueError:
            continue
        score = llm.cosine(vec, emb)
        hits.append(Hit(r["doc_id"], r["id"], r["text"], score, {}))
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:k]


def search(query: str, k: int = 5, flt: dict | None = None,
           doc_ids: set[str] | None = None) -> tuple[list[Hit], str]:
    """Return (hits, backend_label).

    Optional narrowing: `flt` is a Pinecone metadata filter (e.g. {"doc_type": {"$eq": "warranty"}});
    `doc_ids` restricts the local SQLite fallback, which has no metadata, to those documents.
    """
    [vec], embedder = llm.embed([query])
    pc = None
    try:
        pc = pinecone()
    except RuntimeError:
        pass
    if pc is not None:
        try:
            hits = pc.query(vec, embedder, k, flt)
            # Pinecone may hold chunks of documents deleted locally; drop those.
            if hits:
                known = {r["id"] for r in store.q(
                    f"SELECT id FROM documents WHERE id IN ({','.join('?' * len(hits))})", [h.doc_id for h in hits])}
                hits = [h for h in hits if h.doc_id in known]
            if hits:
                return hits, f"pinecone:{embedder}"
        except Exception as exc:
            log.warning("pinecone query failed, local fallback: %s", exc)
    return _local_query(vec, embedder, k, doc_ids), f"local:{embedder}"
