"""Box watch → text (PDF / OCR) → extraction (Ollama) → deadlines (SQLite) → memory (Pinecone).

Robustness rules of `poll()`:
- one file's failure is recorded on that file and never stops the poll;
- files deleted or moved out of a source are marked `status='removed'` (their deadlines and memory are
  dropped; tags, notes and corrections stay, so the document comes back intact if the file reappears);
- byte-identical files (same sha256) are ingested once, across all sources; later copies get
  `status='duplicate'` and `duplicate_of` the original, and take over if the original is removed;
- files over the connector's size limit, or with no readable text, are skipped until they change.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from . import box, docmeta, extract, llm, obligations, store, vectors

log = logging.getLogger("oikos.ingest")
_lock = threading.Lock()


@dataclass
class PollResult:
    seen: int = 0
    ingested: list[str] = field(default_factory=list)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    source: str = ""
    removed: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)

PERMANENT_KV = "ingest.permanent_errors"   # {doc_id: version} that failed for reasons a retry can't fix


def doc_id_for(source: str, source_id: str) -> str:
    return hashlib.sha1(f"{source}:{source_id}".encode()).hexdigest()[:16]


def header_for(name: str, x: extract.Extraction) -> str:
    """A compact, retrievable summary of the structured fields."""
    d = x.dates
    parts = [f"Document: {name}", f"Type: {x.doc_type}", f"Vendor: {x.vendor}"]
    if x.item:
        parts.append(f"About: {x.item}")
    if x.amount.value is not None:
        parts.append(f"Amount: {x.amount.value:.2f} {x.amount.currency} ({x.period})")
    for label, val in (("Issued", d.issued), ("Due", d.due), ("Renews", d.renewal), ("Ends", d.end),
                       ("Warranty ends", d.warranty_end), ("Cancel/notice by", d.notice_deadline)):
        if val:
            parts.append(f"{label}: {val.isoformat()}")
    if x.auto_renew is not None:
        parts.append("Auto-renews: " + ("yes" if x.auto_renew else "no"))
    if x.notice_period_days is not None:
        parts.append(f"Notice period: {x.notice_period_days} days")
    if x.language or x.country:
        parts.append("Origin: " + " / ".join(v for v in (x.country, x.language) if v))
    return "\n".join(parts)


def _duplicate_of(doc_id: str, sha: str) -> dict[str, Any] | None:
    """The canonical (earliest ingested) *other* document with the same bytes, if this one is not it."""
    other = store.one("""SELECT id, name, ingested_at FROM documents WHERE sha256=? AND id != ? AND status='ingested'
                         ORDER BY ingested_at, id LIMIT 1""", (sha, doc_id))
    if not other:
        return None
    mine = store.one("SELECT status, ingested_at FROM documents WHERE id=?", (doc_id,))
    if mine and mine["status"] == "ingested" and (mine["ingested_at"], doc_id) < (other["ingested_at"], other["id"]):
        return None
    return dict(other)


def _record_duplicate(f: box.RemoteFile, sha: str, original: dict[str, Any]) -> dict[str, Any]:
    doc_id = doc_id_for(f.source, f.source_id)
    conn = store.db()
    conn.execute("DELETE FROM obligations WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
    conn.execute("""INSERT INTO documents(id, source, source_id, name, link, sha256, version, status, error, ingested_at,
                                          duplicate_of, needs_review)
                    VALUES (?,?,?,?,?,?,?,'duplicate',NULL,?,?,0)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name, link=excluded.link, sha256=excluded.sha256,
                      version=excluded.version, status='duplicate', error=NULL, duplicate_of=excluded.duplicate_of,
                      needs_review=0, ingested_at=excluded.ingested_at""",
                 (doc_id, f.source, f.source_id, f.name, f.link, sha, f.version, store.now(), original["id"]))
    conn.commit()
    store.event("duplicate", f"{f.name}: same file as {original['name']}, skipped")
    return {"doc_id": doc_id, "duplicate_of": original["id"], "extraction": None, "extractor": None,
            "review": [], "indexed": None, "category": None}


def ingest_bytes(f: box.RemoteFile, data: bytes) -> dict[str, Any]:
    doc_id = doc_id_for(f.source, f.source_id)
    sha = hashlib.sha256(data).hexdigest()
    original = _duplicate_of(doc_id, sha)
    if original:
        return _record_duplicate(f, sha, original)
    text = extract.mask_numbers(box.to_text(f.name, data))
    raw, extractor = extract.extract(text)
    prev = store.one("SELECT sha256 FROM documents WHERE id=?", (doc_id,))
    conn = store.db()
    conn.execute("""INSERT INTO documents(id, source, source_id, name, link, sha256, version, text, extraction, raw_extraction,
                                          extractor, confidence, needs_review, review_reasons, status, error, ingested_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,'[]','ingested',NULL,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name, link=excluded.link, sha256=excluded.sha256,
                      version=excluded.version, text=excluded.text, extraction=excluded.extraction,
                      raw_extraction=excluded.raw_extraction, extractor=excluded.extractor,
                      confidence=excluded.confidence, status='ingested', error=NULL, ingested_at=excluded.ingested_at""",
                 (doc_id, f.source, f.source_id, f.name, f.link, sha, f.version, text, raw.model_dump_json(),
                  raw.model_dump_json(), extractor, raw.confidence, store.now()))
    if prev and prev["sha256"] and prev["sha256"] != sha:
        # The file itself changed: a person's "checked" mark no longer applies.
        conn.execute("UPDATE documents SET reviewed=0 WHERE id=?", (doc_id,))
    conn.commit()
    docmeta.refresh(doc_id, reindex=True)
    row = store.one("SELECT extraction, review_reasons, needs_review, indexed, category FROM documents WHERE id=?", (doc_id,))
    x = extract.Extraction.model_validate_json(row["extraction"])
    reasons = json.loads(row["review_reasons"] or "[]")
    n = store.one("SELECT COUNT(*) n FROM obligations WHERE doc_id=?", (doc_id,))["n"]
    store.event("ingest", f"{f.name}: {x.doc_type} from {x.vendor or '?'} · {row['category']} · {n} dates · {extractor} · "
                f"{row['indexed']}" + (" · needs review" if row["needs_review"] else ""))
    try:
        from . import insights

        insights.check_bill_anomaly(doc_id)
    except Exception:  # an alert is a nicety; never fail an ingest over it
        log.exception("anomaly check failed for %s", f.name)
    try:
        from . import box_sync

        box_sync.on_ingested(doc_id)   # facts -> Box metadata, optional filing; no-op for local sources
    except Exception:  # Box write-back is a nicety; never fail an ingest over it
        log.exception("box write-back failed for %s", f.name)
    return {"doc_id": doc_id, "extraction": x, "extractor": extractor, "review": reasons, "indexed": row["indexed"],
            "category": row["category"]}


def _drop_derived(doc_id: str) -> None:
    """Forget a document's deadlines and memory (local chunks and Pinecone vectors)."""
    try:
        pc = vectors.pinecone()
    except Exception:
        pc = None
    if pc is not None:
        try:
            pc.delete_doc(doc_id)
        except Exception:
            log.warning("pinecone delete failed for %s", doc_id, exc_info=True)
    store.run("DELETE FROM obligations WHERE doc_id=?", (doc_id,))
    store.run("DELETE FROM chunks WHERE doc_id=?", (doc_id,))


def mark_removed(doc_id: str, why: str = "no longer in the source folder") -> None:
    """The file was deleted or moved away: keep the row (and the household's notes), drop what was derived."""
    row = store.one("SELECT name, status FROM documents WHERE id=?", (doc_id,))
    if not row or row["status"] == "removed":
        return
    _drop_derived(doc_id)
    store.run("UPDATE documents SET status='removed', error=?, needs_review=0 WHERE id=?", (why[:500], doc_id))
    # A byte-identical copy elsewhere takes over: clear its version so the next poll ingests it.
    store.run("UPDATE documents SET version='', duplicate_of=NULL WHERE duplicate_of=? AND status='duplicate'",
              (doc_id,))
    store.event("removed", f"{row['name']}: {why}")


def _permanent(exc: Exception) -> bool:
    return isinstance(exc, ValueError)     # too large, no text layer, unsupported type: retrying won't help


def _record_error(f: box.RemoteFile, exc: Exception) -> None:
    doc_id = doc_id_for(f.source, f.source_id)
    perm = dict(store.kv_get(PERMANENT_KV, {}) or {})
    if _permanent(exc):
        perm[doc_id] = f.version
    else:
        perm.pop(doc_id, None)
    store.kv_set(PERMANENT_KV, perm)
    store.run("""INSERT INTO documents(id, source, source_id, name, link, sha256, version, status, error, ingested_at)
                 VALUES (?,?,?,?,?,'',?, 'error', ?, ?)
                 ON CONFLICT(id) DO UPDATE SET status='error', error=excluded.error, version=excluded.version,
                   ingested_at=excluded.ingested_at""",
              (doc_id, f.source, f.source_id, f.name, f.link, f.version, str(exc)[:500], store.now()))
    store.event("error", f"{f.name}: {exc}")


def _source_tag(src: Any) -> str:
    """The `documents.source` value of a source's files: box | local | upload."""
    return str(getattr(src, "source", None) or getattr(src, "name", "?"))


def _filed_by_oikos(tag: str, source_id: str) -> bool:
    """A Box file Oikos itself filed out of the inbox (box.file_processed) is not 'removed'."""
    if tag != "box":
        return False
    try:
        from . import box_sync

        return box_sync.keeps(tag, source_id)
    except Exception:
        log.exception("filed-file check failed for %s", source_id)
        return False


def _sweep_removed(tag: str, listed: set[str], res: PollResult) -> None:
    """Mark documents of this source whose files were not in the (successful) listing as removed."""
    for r in store.q("SELECT id, source_id, name FROM documents WHERE source=? AND status != 'removed'", (tag,)):
        if r["source_id"] not in listed:
            if _filed_by_oikos(tag, r["source_id"]):
                continue           # Oikos moved it to the Filed folder in Box; it still exists
            try:
                mark_removed(r["id"])
                res.removed.append(r["name"])
            except Exception as exc:
                log.exception("could not mark %s removed", r["name"])
                res.errors.append(f"{r['name']}: remove failed: {exc}")


def _poll_file(src: Any, f: box.RemoteFile, res: PollResult, force: bool, permanent: dict[str, str]) -> None:
    doc_id = doc_id_for(f.source, f.source_id)
    row = store.one("SELECT version, status FROM documents WHERE source=? AND source_id=?", (f.source, f.source_id))
    if row and row["version"] == f.version and not force:
        if row["status"] in ("ingested", "duplicate"):
            res.skipped += 1
            return
        if row["status"] == "error" and permanent.get(doc_id) == f.version:
            res.skipped += 1           # e.g. too large / no text layer: wait until the file changes
            return
    try:
        data = src.download(f)
        out = ingest_bytes(f, data)
        if out.get("duplicate_of"):
            res.duplicates.append(f.name)
        else:
            res.ingested.append(f.name)
    except box.FileGone as exc:
        if row:
            mark_removed(doc_id, str(exc))
        res.removed.append(f.name)
    except Exception as exc:
        log.exception("ingest failed for %s", f.name)
        try:
            _record_error(f, exc)
        except Exception:
            log.exception("could not record the error for %s", f.name)
        res.errors.append(f"{f.name}: {exc}")


def poll(force: bool = False) -> list[PollResult]:
    """Process every new or changed file in every source. Safe to call repeatedly."""
    results = []
    with _lock:
        for src in box.sources():
            res = PollResult(source=src.name if hasattr(src, "name") else "?")
            try:
                files = src.list()
            except Exception as exc:
                res.errors.append(f"list failed: {exc}")
                store.event("error", f"{res.source}: list failed: {exc}")
                results.append(res)
                continue
            permanent = dict(store.kv_get(PERMANENT_KV, {}) or {})
            for f in files:
                res.seen += 1
                _poll_file(src, f, res, force, permanent)
            _sweep_removed(_source_tag(src), {f.source_id for f in files}, res)
            results.append(res)
        store.kv_set("last_poll", store.now())
    if any(r.ingested for r in results):
        try:
            from . import insights

            insights.check_budgets()
        except Exception:
            log.exception("budget check failed")
    return results


def _source_for(doc: dict[str, Any]):
    if doc["source"] == "box":
        return box.BoxSource()
    if doc["source"] == "upload":
        return box.uploads_source()
    return box.LocalSource()


def reread(doc_id: str) -> dict[str, Any]:
    """Download one document again and re-run extraction (keeps tags, notes and corrections)."""
    doc = store.one("SELECT * FROM documents WHERE id=?", (doc_id,))
    if not doc:
        raise KeyError(doc_id)
    src = _source_for(dict(doc))
    f = box.RemoteFile(doc["source"], doc["source_id"], doc["name"], doc["link"] or "", doc["version"] or "")
    with _lock:
        try:
            data = src.download(f)
            return ingest_bytes(f, data)
        except box.FileGone as exc:
            mark_removed(doc_id, str(exc))
            raise
        except Exception as exc:
            _record_error(f, exc)
            raise


def reindex_if_needed() -> int:
    """Re-embed when the embedder changed (e.g. Ollama came online after a hashed-embedding run)."""
    [_], current = llm.embed(["probe"])
    stale = store.q("SELECT DISTINCT doc_id FROM chunks WHERE embedder != ?", (current,))
    n = 0
    for r in stale:
        doc = store.one("SELECT * FROM documents WHERE id=?", (r["doc_id"],))
        if not doc or not doc["text"]:
            continue
        x = extract.Extraction.model_validate_json(doc["extraction"])
        meta = {"name": doc["name"], "link": doc["link"], "source": doc["source"], "doc_type": x.doc_type,
                "vendor": x.vendor, "item": x.item, "category": doc["category"], "header": header_for(doc["name"], x)}
        backend = vectors.index_document(doc["id"], doc["text"], meta)
        store.run("UPDATE documents SET indexed=? WHERE id=?", (backend, doc["id"]))
        n += 1
    if n:
        store.event("reindex", f"re-embedded {n} documents with {current}")
    return n


def documents() -> list[dict[str, Any]]:
    out = []
    for r in store.q("SELECT * FROM documents ORDER BY ingested_at DESC, name"):
        d = dict(r)
        d["x"] = extract.Extraction.model_validate_json(r["extraction"]) if r["extraction"] else None
        d["reasons"] = json.loads(r["review_reasons"] or "[]")
        d["tag_list"] = json.loads(r["tags"] or "[]")
        out.append(d)
    return out


def delete_document(doc_id: str) -> None:
    pc = None
    try:
        pc = vectors.pinecone()
    except RuntimeError:
        pass
    if pc is not None:
        try:
            pc.delete_doc(doc_id)
        except Exception:
            pass
    store.run("DELETE FROM documents WHERE id=?", (doc_id,))
