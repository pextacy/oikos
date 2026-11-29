"""Two-way Box: Oikos writes what it learned back into Box, not just reads from it.

Everything goes through the Sprites Box connector (an HTTPS proxy that injects the OAuth token), so
Oikos holds no Box keys. Every function is a no-op (returns ``{"ok": False, "skipped": ...}``) when the
document store is a local folder, i.e. when there is no Box connector.

What it does (Box API v2, developer.box.com/reference):

* **Write-back** (``write_back``): the extracted facts become a metadata instance on the file, on the
  free-form ``global.properties`` template, so no enterprise template is needed. They show in the Box
  web app's metadata panel and are searchable. Create = ``POST /files/{id}/metadata/global/properties``
  (409 ``tuple_already_exists`` if present), update = ``PUT`` with a JSON Patch body
  (``application/json-patch+json``).
* **Review comment** (``box.comment_on_review``): ``POST /comments`` on a file that needs a person's look.
* **Filing** (``box.file_processed``, default off because moving files is visible to the household):
  ``PUT /files/{id}`` with a new ``parent`` moves a processed file to ``<root>/Filed/<Category>/``.
  An "expected location" record keeps the ingest sweep from marking a filed file as removed (``keeps``).
* **Outputs** (``save_letter`` / ``save_digest``): uploads to ``<root>/Letters`` and ``<root>/Digests``
  via ``POST upload.box.com/api/2.0/files/content``; re-saving uploads a new version via
  ``POST .../files/{id}/content``. If the gateway does not route the upload host, the file is kept in
  ``<data_dir>/box_outbox`` and retried by ``flush_outbox``.
* **Webhook** (``ensure_webhook``): one FILE.UPLOADED / FILE.TRASHED / FILE.MOVED webhook on the inbox
  folder, pointing at ``<public_url>/webhook/box``. Idempotent (lists first, updates in place).
* **Shared links** (``box.shared_links``, default off): ``PUT /files/{id}?fields=shared_link`` with
  ``access`` = collaborators (default) or company; ``open`` only if ``box.shared_link_allow_open`` is set.

State lives in the ``kv`` table under ``box_sync.*`` keys. No secrets are stored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from . import box, config, gateway, store

log = logging.getLogger("oikos.box_sync")

# ------------------------------------------------------------------ config (all read with defaults)

TEMPLATE = "global/properties"
META_KEYS = ("oikos_type", "vendor", "amount", "currency", "due", "renewal", "notice_deadline", "warranty_end",
             "auto_renew", "needs_review", "category")
DEFAULT_TRIGGERS = ["FILE.UPLOADED", "FILE.TRASHED", "FILE.MOVED"]
SAFE_ACCESS = ("collaborators", "company")

KV_WRITTEN = "box_sync.written"       # {doc_id: hash of the metadata last written}
KV_COMMENTED = "box_sync.commented"   # {doc_id: hash of the review reasons last commented}
KV_FILED = "box_sync.filed"           # {box file id: {folder_id, path, doc_id, at}}  (expected location)
KV_FOLDERS = "box_sync.folders"       # {path: folder id}
KV_OUTPUTS = "box_sync.outputs"       # {"letter:12" | "digest:3": {file_id, name, folder, at}}
KV_WEBHOOK = "box_sync.webhook"       # {id, address, triggers, target, at}
KV_LINKS = "box_sync.links"           # {doc_id: shared link url}
KV_UPLOAD = "box_sync.upload_route"   # {ok: bool, at: epoch, error}
KV_OUTBOX = "box_sync.outbox"         # [{key, folder, name, path, at}]
KV_ERROR = "box_sync.last_error"      # {at, what, error}
KV_UNSUPPORTED = "box_sync.unsupported"  # {feature: {at, error}}: endpoints the Box connector refuses


def _flag(key: str, default: bool) -> bool:
    v = config.get(key, default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def root_path() -> str:
    """The Oikos folder in Box. Default: the parent of box.folder (``Oikos/Inbox`` -> ``Oikos``)."""
    explicit = config.get("box.root_folder")
    if explicit is not None:
        return str(explicit).strip("/")
    parts = [p for p in str(config.get("box.folder", "Oikos/Inbox")).split("/") if p]
    return "/".join(parts[:-1])


def _under_root(key: str, leaf: str) -> str:
    v = config.get(key)
    if v:
        return str(v).strip("/")
    r = root_path()
    return f"{r}/{leaf}" if r else leaf


def filed_path() -> str:
    return _under_root("box.filed_folder", "Filed")


def letters_path() -> str:
    return _under_root("box.letters_folder", "Letters")


def digests_path() -> str:
    return _under_root("box.digests_folder", "Digests")


CONFIG_KEYS = {
    "box.write_metadata": True, "box.comment_on_review": False, "box.file_processed": False,
    "box.file_needs_review": False, "box.root_folder": "<parent of box.folder>",
    "box.filed_folder": "<root>/Filed", "box.letters_folder": "<root>/Letters",
    "box.digests_folder": "<root>/Digests", "box.letter_ext": ".txt", "box.digest_ext": ".md",
    "box.upload_base_url": None, "box.upload_retry_s": 3600, "box.shared_links": False,
    "box.shared_link_access": "collaborators", "box.shared_link_allow_open": False,
    "box.webhook_triggers": DEFAULT_TRIGGERS,
}


# ------------------------------------------------------------------ plumbing

class BoxError(RuntimeError):
    def __init__(self, what: str, r: httpx.Response) -> None:
        self.status = r.status_code
        self.text = (r.text or "")[:500]
        try:
            body = r.json()
        except ValueError:
            body = {}
        self.body = body if isinstance(body, dict) else {}
        self.code = str(self.body.get("code") or "")
        hint = gateway.explain(r.status_code) if not self.code else ""
        msg = self.body.get("message") or (r.text or "")[:200]
        super().__init__(f"{what}: HTTP {r.status_code}{' ' + self.code if self.code else ''}"
                         f"{': ' + hint if hint else ''}{' - ' + msg if msg else ''}")


def enabled() -> tuple[bool, str]:
    """(True, "") when the document store is Box through the connector; else (False, why)."""
    try:
        src = box.primary_source()
    except Exception as exc:
        return False, str(exc)
    if not isinstance(src, box.BoxSource):
        return False, "document store is a local folder (no Box connector)"
    return True, ""


def _src() -> box.BoxSource:
    return box.BoxSource()


def _client():
    c = gateway.client("box", timeout=90)
    if c is None:
        raise RuntimeError("Box connector not available (no gateway URL)")
    return c


def _path(p: str) -> str:
    prefix = str(config.get("box.api_prefix", "2.0")).strip("/")
    return f"{prefix}/{p}" if prefix else p


def _upload_path(p: str) -> str:
    """upload.box.com endpoints: the Sprites gateway serves them as /upload/files/... (no /2.0)."""
    prefix = str(config.get("box.upload_prefix", "upload")).strip("/")
    return f"{prefix}/{p}" if prefix else p


def _req(c: httpx.Client, method: str, path: str, what: str, ok: tuple[int, ...] = (200, 201),
         **kw: Any) -> httpx.Response:
    r = gateway.send(c, method, _path(path), **kw)
    if r.status_code not in ok:
        raise BoxError(what, r)
    return r


def _kv(key: str, default: Any) -> Any:
    v = store.kv_get(key, default)
    return v if isinstance(v, type(default)) else default


def _kv_update(key: str, sub: str, value: Any) -> None:
    d = dict(_kv(key, {}))
    if value is None:
        d.pop(sub, None)
    else:
        d[sub] = value
    store.kv_set(key, d)


def _error(what: str, exc: Exception) -> dict[str, Any]:
    log.warning("box_sync %s failed: %s", what, exc)
    try:
        store.kv_set(KV_ERROR, {"at": store.now(), "what": what, "error": str(exc)[:500]})
    except Exception:
        pass
    return {"ok": False, "error": str(exc)}


def _hash(obj: Any) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


_BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\]+")


def safe_name(name: str, fallback: str = "Other") -> str:
    """A legal Box item name: no '/' '\\' or control chars, no trailing spaces, not '.'/'..', <= 255."""
    n = _BAD_NAME.sub("-", str(name or "")).strip().rstrip(".")
    if n in ("", ".", ".."):
        n = fallback
    return n[:255].rstrip()


def _doc(doc_id: str) -> dict[str, Any] | None:
    r = store.one("SELECT * FROM documents WHERE id=?", (doc_id,))
    return dict(r) if r else None


def _skip(why: str) -> dict[str, Any]:
    return {"ok": False, "skipped": why}


def _box_doc(doc_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(doc, None) for a Box-backed, ingested document; (None, skip-result) otherwise."""
    doc = _doc(doc_id)
    if not doc:
        return None, _skip(f"unknown document {doc_id}")
    if doc["source"] != "box":
        return None, _skip(f"document source is {doc['source']}, not Box")
    ok, why = enabled()
    if not ok:
        return None, _skip(why)
    return doc, None


# ------------------------------------------------------------------ folders

def _conflict_id(err: BoxError) -> str | None:
    """The id of the existing item from a 409 ``context_info.conflicts`` (a dict or a list)."""
    conf = (err.body.get("context_info") or {}).get("conflicts")
    if isinstance(conf, list):
        conf = conf[0] if conf else None
    if isinstance(conf, dict) and conf.get("id"):
        return str(conf["id"])
    return None


def ensure_folder(path: str, c: httpx.Client | None = None) -> str:
    """Folder id for a slash path under the Box root, creating missing parts. Cached in kv."""
    path = "/".join(safe_name(p) for p in path.split("/") if p.strip())
    if not path:
        return "0"
    cache = _kv(KV_FOLDERS, {})
    if path in cache:
        return str(cache[path])
    own = c is None
    c = c or _client()
    try:
        src = _src()
        current, walked = "0", []
        for part in path.split("/"):
            walked.append(part)
            sub = "/".join(walked)
            if sub in cache:
                current = str(cache[sub])
                continue
            match = next((e for e in src._items(c, current)
                          if e.get("type") == "folder" and str(e.get("name", "")).lower() == part.lower()), None)
            if match is not None:
                current = str(match["id"])
            else:
                try:
                    r = _req(c, "POST", "folders", f"create folder {sub}", json={"name": part, "parent": {"id": current}})
                    current = str(r.json()["id"])
                except BoxError as exc:
                    if exc.status != 409:
                        raise
                    cid = _conflict_id(exc)   # item_name_in_use: someone made it in the meantime
                    if not cid:
                        cid = next((str(e["id"]) for e in src._items(c, current)
                                    if e.get("type") == "folder" and str(e.get("name", "")).lower() == part.lower()),
                                   None)
                    if not cid:
                        raise
                    current = cid
            cache[sub] = current
        store.kv_set(KV_FOLDERS, cache)
        return current
    finally:
        if own:
            c.close()


def _forget_folders() -> None:
    store.kv_set(KV_FOLDERS, {})


def setup() -> dict[str, Any]:
    """Resolve (and create) the inbox, Filed, Letters and Digests folders."""
    ok, why = enabled()
    if not ok:
        return _skip(why)
    out: dict[str, Any] = {"ok": True, "folders": {}}
    try:
        out["folders"][str(config.get("box.folder", "Oikos/Inbox"))] = _src().folder_id(create=True)
        with _client() as c:
            for p in (filed_path(), letters_path(), digests_path()):
                out["folders"][p] = ensure_folder(p, c)
    except Exception as exc:
        return {**_error("setup", exc), "folders": out["folders"]}
    out["outbox"] = flush_outbox()
    return out


# ------------------------------------------------------------------ write-back (metadata + comment)

def metadata_for(doc: dict[str, Any]) -> dict[str, str]:
    """The flat string properties written to Box. Empty facts are left out (and removed on update)."""
    from .extract import Extraction   # local import: extract is heavy

    try:
        x = Extraction.model_validate_json(doc["extraction"]) if doc.get("extraction") else None
    except Exception:
        x = None
    m: dict[str, str] = {}
    if x is not None:
        m["oikos_type"] = x.doc_type
        if x.vendor:
            m["vendor"] = x.vendor
        if x.amount.value is not None:
            m["amount"] = f"{x.amount.value:.2f}"
            if x.amount.currency:
                m["currency"] = x.amount.currency
        for key in ("due", "renewal", "notice_deadline", "warranty_end"):
            v = getattr(x.dates, key)
            if v:
                m[key] = v.isoformat()
        if x.auto_renew is not None:
            m["auto_renew"] = "yes" if x.auto_renew else "no"
    m["needs_review"] = "yes" if doc.get("needs_review") else "no"
    if doc.get("category"):
        m["category"] = str(doc["category"])
    return m


def _not_supported(exc: BoxError) -> bool:
    """The Sprites Box connector answers 403 "endpoint is not supported by the Box connector" for
    APIs it doesn't proxy (metadata, at the time of writing). That's permanent, not a policy problem."""
    return exc.status == 403 and "not supported by the box connector" in exc.text.lower()


def _mark_unsupported(feature: str, exc: BoxError) -> None:
    seen = _kv(KV_UNSUPPORTED, {})
    if feature not in seen:
        log.info("Box connector does not support %s; Oikos stops trying (%s)", feature, exc)
        store.event("box", f"the Box connector doesn't support {feature}; skipped from now on")
    seen[feature] = {"at": store.now(), "error": str(exc)[:200]}
    store.kv_set(KV_UNSUPPORTED, seen)


def _write_metadata(c: httpx.Client, file_id: str, values: dict[str, str]) -> str:
    """Create the global.properties instance, or patch it if one exists. Returns created|updated|unchanged."""
    path = f"files/{file_id}/metadata/{TEMPLATE}"
    try:
        _req(c, "POST", path, "create metadata", json=values)
        return "created"
    except BoxError as exc:
        if exc.status != 409:   # 409 tuple_already_exists -> update instead
            raise
    current = _req(c, "GET", path, "read metadata").json()
    ops: list[dict[str, Any]] = []
    for k, v in values.items():
        if current.get(k) != v:
            ops.append({"op": "add", "path": f"/{k}", "value": v})   # add overwrites (RFC 6902)
    for k in META_KEYS:
        if k not in values and k in current:
            ops.append({"op": "remove", "path": f"/{k}"})
    if not ops:
        return "unchanged"
    _req(c, "PUT", path, "update metadata", content=json.dumps(ops),
         headers={"Content-Type": "application/json-patch+json"})
    return "updated"


def _review_message(doc: dict[str, Any]) -> str:
    try:
        reasons = json.loads(doc.get("review_reasons") or "[]")
    except ValueError:
        reasons = []
    lines = ["Oikos needs a person to check this document before trusting its dates and amounts."]
    lines += [f"- {r}" for r in reasons[:8] if r]
    lines.append(f"Open it in Oikos: {config.self_url()}/documents/{doc['id']}")
    return "\n".join(lines)


def write_back(doc_id: str, force: bool = False) -> dict[str, Any]:
    """Write the document's facts to Box as metadata (and a review comment if configured)."""
    doc, skip = _box_doc(doc_id)
    if skip:
        return skip
    assert doc is not None
    out: dict[str, Any] = {"ok": True, "doc_id": doc_id, "file_id": doc["source_id"]}
    values = metadata_for(doc)
    try:
        with _client() as c:
            if _flag("box.write_metadata", True) and "metadata" in _kv(KV_UNSUPPORTED, {}) and not force:
                out["metadata"] = "unsupported by the Box connector"
            elif _flag("box.write_metadata", True):
                h = _hash(values)
                if not force and _kv(KV_WRITTEN, {}).get(doc_id) == h:
                    out["metadata"] = "unchanged"
                else:
                    try:
                        out["metadata"] = _write_metadata(c, doc["source_id"], values)
                    except BoxError as exc:
                        if not _not_supported(exc):
                            raise
                        _mark_unsupported("metadata", exc)
                        out["metadata"] = "unsupported by the Box connector"
                    else:
                        _kv_update(KV_WRITTEN, doc_id, h)
                        if out["metadata"] != "unchanged":
                            store.event("box", f"{doc['name']}: facts written to Box metadata ({out['metadata']})")
            if doc.get("needs_review") and _flag("box.comment_on_review", False):
                h = _hash([doc.get("review_reasons"), doc.get("sha256")])
                if _kv(KV_COMMENTED, {}).get(doc_id) != h:
                    _req(c, "POST", "comments", "add comment",
                         json={"message": _review_message(doc), "item": {"type": "file", "id": doc["source_id"]}})
                    _kv_update(KV_COMMENTED, doc_id, h)
                    out["comment"] = "added"
                    store.event("box", f"{doc['name']}: review comment added in Box")
    except BoxError as exc:
        if exc.status in (404, 410):
            return {**_error("write-back", exc), "gone": True}
        return _error("write-back", exc)
    except Exception as exc:
        return _error("write-back", exc)
    out["values"] = values
    return out


# ------------------------------------------------------------------ filing (move) + expected location

def _get_file(c: httpx.Client, file_id: str, fields: str) -> dict[str, Any] | None:
    r = gateway.send(c, "GET", _path(f"files/{file_id}"), params={"fields": fields})
    if r.status_code in (404, 410):
        return None
    if r.status_code != 200:
        raise BoxError("get file", r)
    return r.json()


def file_document(doc_id: str) -> dict[str, Any]:
    """Move a processed Box file to <Filed>/<Category or doc_type>/ and remember where it went."""
    doc, skip = _box_doc(doc_id)
    if skip:
        return skip
    assert doc is not None
    if doc["status"] != "ingested":
        return _skip(f"document status is {doc['status']}")
    if doc.get("needs_review") and not _flag("box.file_needs_review", False):
        return _skip("needs review: left in the inbox until checked")
    from .extract import Extraction

    try:
        doc_type = Extraction.model_validate_json(doc["extraction"]).doc_type if doc.get("extraction") else "other"
    except Exception:
        doc_type = "other"
    leaf = safe_name(str(doc.get("category") or doc_type).title())   # "Internet & Phone", "Bill", ...
    path = f"{filed_path()}/{leaf}"
    fid = doc["source_id"]
    try:
        with _client() as c:
            try:
                folder_id = ensure_folder(path, c)
            except BoxError as exc:
                if exc.status != 404:
                    raise
                _forget_folders()   # a cached folder was deleted: resolve again
                folder_id = ensure_folder(path, c)
            rec = _kv(KV_FILED, {}).get(fid)
            info = _get_file(c, fid, "id,name,parent,item_status")
            if info is None:
                return _skip("file is no longer in Box")
            if str((info.get("parent") or {}).get("id")) == folder_id:
                _kv_update(KV_FILED, fid, {"folder_id": folder_id, "path": path, "doc_id": doc_id,
                                           "at": (rec or {}).get("at") or store.now()})
                return {"ok": True, "moved": False, "path": path, "folder_id": folder_id}
            # Record the expected location *before* moving, so a poll racing the move never sweeps it.
            _kv_update(KV_FILED, fid, {"folder_id": folder_id, "path": path, "doc_id": doc_id, "at": store.now()})
            body: dict[str, Any] = {"parent": {"id": folder_id}}
            try:
                r = _req(c, "PUT", f"files/{fid}", "move file", json=body, params={"fields": "id,name,parent"})
            except BoxError as exc:
                if exc.status != 409:   # name already used in the target folder: keep both, rename ours
                    if rec:
                        _kv_update(KV_FILED, fid, rec)
                    else:
                        _kv_update(KV_FILED, fid, None)
                    raise
                stem, ext = os.path.splitext(info.get("name") or doc["name"])
                body["name"] = safe_name(f"{stem} ({fid[-6:]}){ext}")
                r = _req(c, "PUT", f"files/{fid}", "move file", json=body, params={"fields": "id,name,parent"})
            name = r.json().get("name") or doc["name"]
            if name != doc["name"]:
                store.run("UPDATE documents SET name=? WHERE id=?", (name, doc_id))
            store.event("box", f"{doc['name']}: filed in Box under {path}")
            return {"ok": True, "moved": True, "path": path, "folder_id": folder_id, "name": name}
    except Exception as exc:
        return _error("file", exc)


def keeps(source: str, source_id: str) -> bool:
    """True if a Box file missing from the inbox listing was filed by Oikos and is still there.

    Called by ingest's removal sweep. A filed file that was trashed, deleted or moved somewhere else by
    a person returns False (and its record is dropped), so it is marked removed as before. A network
    error returns True: a transient failure must never drop a household's documents.
    """
    if source != "box":
        return False
    rec = _kv(KV_FILED, {}).get(str(source_id))
    if not rec:
        return False
    try:
        with _client() as c:
            info = _get_file(c, str(source_id), "id,item_status,parent")
    except BoxError as exc:
        if exc.status in (401, 403, 429) or exc.status >= 500:
            return True
        log.warning("filed-file check failed for %s: %s", source_id, exc)
        return True
    except Exception as exc:
        log.info("filed-file check for %s deferred: %s", source_id, exc)
        return True
    parent = str((info or {}).get("parent", {}).get("id") or "")
    if info is None or info.get("item_status", "active") != "active" or parent != str(rec.get("folder_id")):
        _kv_update(KV_FILED, str(source_id), None)
        return False
    return True


# ------------------------------------------------------------------ uploads (letters, digests)

class UploadNotRouted(RuntimeError):
    """The connector does not route Box's upload host (upload.box.com)."""


def _upload_clients() -> list[httpx.Client]:
    """Upload through box.upload_base_url (a second gateway base for upload.box.com) if configured,
    then through the regular Box connector, in case the gateway maps upload paths itself."""
    out = []
    base = config.get("box.upload_base_url") or os.environ.get("OIKOS_GATEWAY_BOX_UPLOAD")
    if base:
        out.append(httpx.Client(base_url=str(base).rstrip("/") + "/", timeout=httpx.Timeout(120, connect=10.0),
                                follow_redirects=True, headers={"User-Agent": "oikos/0.1 (+sprites)"}))
    out.append(_client())
    return out


def _not_routed(r: httpx.Response) -> bool:
    """A response that did not come from Box's upload API (wrong host behind the gateway)."""
    if r.status_code in (405, 501):
        return True
    try:
        body = r.json()
    except ValueError:
        return r.status_code < 500     # an HTML/empty page; a 5xx is retried as a Box error instead
    if not isinstance(body, dict):
        return True
    if r.status_code in (200, 201):
        return not isinstance(body.get("entries"), list) or not body["entries"]
    return False


def _multipart(attrs: dict[str, Any], name: str, data: bytes) -> list[tuple[str, tuple]]:
    # attributes MUST precede file, or Box answers 400 metadata_after_file_contents.
    return [("attributes", (None, json.dumps(attrs), "application/json")),
            ("file", (name, data, "application/octet-stream"))]


def _upload_once(c: httpx.Client, folder_id: str, name: str, data: bytes, file_id: str | None) -> dict[str, Any]:
    if file_id:
        path, attrs, what = f"files/{file_id}/content", {"name": name}, "upload new version"
    else:
        path, attrs, what = "files/content", {"name": name, "parent": {"id": folder_id}}, "upload file"
    r = gateway.send(c, "POST", _upload_path(path), files=_multipart(attrs, name, data), retries=1)
    if _not_routed(r):
        raise UploadNotRouted(f"{what}: HTTP {r.status_code} (the connector may not route upload.box.com)")
    if r.status_code not in (200, 201):
        raise BoxError(what, r)
    return r.json()["entries"][0]


def _upload_via(c: httpx.Client, folder_path: str, folder_id: str, name: str, data: bytes,
                file_id: str | None) -> dict[str, Any]:
    try:
        return _upload_once(c, folder_id, name, data, file_id)
    except BoxError as exc:
        if exc.status == 409 and _conflict_id(exc):          # same name in the folder: add a new version
            return _upload_once(c, folder_id, name, data, _conflict_id(exc))
        if exc.status != 404:
            raise
    if file_id:                                              # our earlier upload was deleted: upload afresh
        try:
            return _upload_once(c, folder_id, name, data, None)
        except BoxError as exc:
            if exc.status == 409 and _conflict_id(exc):
                return _upload_once(c, folder_id, name, data, _conflict_id(exc))
            if exc.status != 404:
                raise
    _forget_folders()                                        # the cached folder may be gone: resolve again
    with _client() as c0:
        folder_id = ensure_folder(folder_path, c0)
    try:
        return _upload_once(c, folder_id, name, data, None)
    except BoxError as exc:
        if exc.status == 404:   # a fresh folder still 404s: this route does not reach Box's upload API
            raise UploadNotRouted(f"{exc} (the connector may not route upload.box.com)") from exc
        raise


def upload(folder_path: str, name: str, data: bytes, key: str | None = None) -> dict[str, Any]:
    """Upload (or add a new version of) ``name`` in ``folder_path``. Falls back to the local outbox."""
    name = safe_name(name, "oikos.txt")
    try:
        box._check_size(name, len(data), box.max_upload_bytes(), "upload")
    except box.FileTooLarge as exc:
        return _error("upload", exc)
    route = _kv(KV_UPLOAD, {})
    retry_s = float(config.get("box.upload_retry_s", 3600))
    if route.get("ok") is False and time.time() - float(route.get("at", 0)) < retry_s:
        return _to_outbox(folder_path, name, data, key, route.get("error") or "upload not routed")
    known = _kv(KV_OUTPUTS, {}).get(key) if key else None
    try:
        with _client() as c0:
            folder_id = ensure_folder(folder_path, c0)
        last: Exception | None = None
        for c in _upload_clients():
            with c:
                try:
                    e = _upload_via(c, folder_path, folder_id, name, data, (known or {}).get("file_id"))
                except UploadNotRouted as exc:
                    last = exc
                    continue
            store.kv_set(KV_UPLOAD, {"ok": True, "at": time.time()})
            rec = {"file_id": str(e["id"]), "name": e.get("name", name), "folder": folder_path, "at": store.now(),
                   "link": f"https://app.box.com/file/{e['id']}", "new_version": bool(known)}
            if key:
                _kv_update(KV_OUTPUTS, key, rec)
            return {"ok": True, **rec}
        assert last is not None
        store.kv_set(KV_UPLOAD, {"ok": False, "at": time.time(), "error": str(last)})
        return _to_outbox(folder_path, name, data, key, str(last))
    except Exception as exc:
        return _error("upload", exc)


def _outbox_dir() -> Path:
    d = config.data_dir() / "box_outbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _to_outbox(folder_path: str, name: str, data: bytes, key: str | None, why: str) -> dict[str, Any]:
    sub = _outbox_dir() / safe_name(folder_path.replace("/", "_"))
    sub.mkdir(parents=True, exist_ok=True)
    p = sub / name
    p.write_bytes(data)
    box_list = [o for o in _kv(KV_OUTBOX, []) if o.get("path") != str(p)]
    box_list.append({"key": key, "folder": folder_path, "name": name, "path": str(p), "at": store.now()})
    store.kv_set(KV_OUTBOX, box_list)
    store.event("box", f"{name}: Box upload unavailable ({why[:120]}); kept on the Sprite for later")
    return {"ok": False, "saved_locally": str(p), "reason": why, "queued": True}


def flush_outbox() -> dict[str, Any]:
    """Retry uploads that fell back to the local outbox."""
    pending = list(_kv(KV_OUTBOX, []))
    if not pending:
        return {"uploaded": 0, "pending": 0}
    store.kv_set(KV_UPLOAD, {})   # force one fresh routing attempt
    done = 0
    for o in pending:
        p = Path(o.get("path", ""))
        if not p.is_file():
            continue
        res = upload(o["folder"], o["name"], p.read_bytes(), o.get("key"))
        if not res.get("ok"):
            break
        done += 1
        store.kv_set(KV_OUTBOX, [x for x in _kv(KV_OUTBOX, []) if x.get("path") != str(p)])
        p.unlink(missing_ok=True)
    return {"uploaded": done, "pending": len(_kv(KV_OUTBOX, []))}


def _slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-")[:n] or "vendor"


def save_letter(letter_id: int) -> dict[str, Any]:
    """Upload a drafted letter (subject + body, never the uncle P.S.) to <root>/Letters/."""
    ok, why = enabled()
    if not ok:
        return _skip(why)
    from . import letters

    lt = letters.get(int(letter_id))
    if not lt:
        return _skip(f"unknown letter {letter_id}")
    ext = str(config.get("box.letter_ext", ".txt"))
    ext = ext if ext in (".txt", ".md") else ".txt"
    name = f"{(lt.get('created_at') or store.now())[:10]} {lt['kind']} {_slug(lt.get('vendor') or '')} #{lt['id']}{ext}"
    res = upload(letters_path(), name, letters.text_file(lt).encode("utf-8"), key=f"letter:{lt['id']}")
    if res.get("ok"):
        store.event("box", f"Letter #{lt['id']} saved to Box ({res['folder']}/{res['name']})")
    return res


def save_digest(digest_id: int) -> dict[str, Any]:
    """Upload a digest's text to <root>/Digests/."""
    ok, why = enabled()
    if not ok:
        return _skip(why)
    from . import digest

    d = digest.get(int(digest_id))
    if not d:
        return _skip(f"unknown digest {digest_id}")
    ext = str(config.get("box.digest_ext", ".md"))
    ext = ext if ext in (".txt", ".md") else ".md"
    name = f"{(d.get('created_at') or store.now())[:10]} digest {d.get('persona') or 'normal'} #{d['id']}{ext}"
    res = upload(digests_path(), name, (d.get("text") or "").encode("utf-8"), key=f"digest:{d['id']}")
    if res.get("ok"):
        store.event("box", f"Digest #{d['id']} saved to Box ({res['folder']}/{res['name']})")
    return res


# ------------------------------------------------------------------ webhook

def _webhooks(c: httpx.Client) -> list[dict[str, Any]]:
    out, marker = [], None
    for _ in range(50):
        params: dict[str, Any] = {"limit": 200}
        if marker:
            params["marker"] = marker
        data = _req(c, "GET", "webhooks", "list webhooks", params=params).json()
        out.extend(data.get("entries") or [])
        marker = data.get("next_marker")
        if not marker:
            break
    return out


def ensure_webhook(public_url: str | None = None) -> dict[str, Any]:
    """Create or update the inbox webhook to <public_url>/webhook/box. Idempotent.

    Box hands out the signature keys only in the Developer Console (Webhooks > Manage signature keys);
    put the primary key in OIKOS_BOX_WEBHOOK_KEY (and the secondary in OIKOS_BOX_WEBHOOK_KEY2).
    """
    ok, why = enabled()
    if not ok:
        return _skip(why)
    base = str(public_url or config.self_url()).rstrip("/")
    if not base.startswith("https://"):
        return _skip(f"Box must reach the webhook over HTTPS on port 443; {base} is not public HTTPS "
                     "(set OIKOS_PUBLIC_URL to the Sprite URL and make it public: sprite url update --auth public)")
    address = base + "/webhook/box"
    triggers = list(config.get("box.webhook_triggers", DEFAULT_TRIGGERS) or DEFAULT_TRIGGERS)
    try:
        folder_id = _src().folder_id(create=True)
        with _client() as c:
            mine = None
            for w in _webhooks(c):
                t = w.get("target") or {}
                if str(t.get("id")) == folder_id and t.get("type") == "folder":
                    mine = w
                    break
            body = {"target": {"id": folder_id, "type": "folder"}, "address": address, "triggers": triggers}
            action = "created"
            if mine is None:
                try:
                    w = _req(c, "POST", "webhooks", "create webhook", json=body).json()
                except BoxError as exc:
                    if exc.status != 409:   # already exists for this target+app+user but not listed yet
                        raise
                    mine = next((x for x in _webhooks(c) if str((x.get("target") or {}).get("id")) == folder_id), None)
                    if mine is None:
                        raise
            if mine is not None:
                # The list returns mini objects (id, type, target); read the full one for address/triggers.
                full = _req(c, "GET", f"webhooks/{mine['id']}", "read webhook").json()
                if full.get("address") == address and sorted(full.get("triggers") or []) == sorted(triggers):
                    w, action = full, "unchanged"
                else:
                    w = _req(c, "PUT", f"webhooks/{mine['id']}", "update webhook",
                             json={"address": address, "triggers": triggers}).json()
                    action = "updated"
        rec = {"id": str(w.get("id")), "address": address, "triggers": triggers, "target": folder_id,
               "at": store.now(), "action": action}
        store.kv_set(KV_WEBHOOK, rec)
        if action != "unchanged":
            store.event("box", f"Box webhook {action}: {', '.join(triggers)} -> {address}")
        return {"ok": True, **rec, "signature_key_set": bool(os.environ.get("OIKOS_BOX_WEBHOOK_KEY")),
                "note": "Signature keys are only shown in the Box Developer Console (Webhooks > Manage signature "
                        "keys). Set OIKOS_BOX_WEBHOOK_KEY (and OIKOS_BOX_WEBHOOK_KEY2) at runtime."}
    except Exception as exc:
        return _error("webhook", exc)


# ------------------------------------------------------------------ shared links

def shared_link(doc_id: str, create: bool = True) -> dict[str, Any]:
    """Read (or create) a Box shared link for a source document. Off unless box.shared_links is set.

    Access is collaborators (only people already invited to the file) or company; never open unless
    box.shared_link_allow_open is explicitly true.
    """
    if not _flag("box.shared_links", False):
        return _skip("box.shared_links is off")
    doc, skip = _box_doc(doc_id)
    if skip:
        return skip
    assert doc is not None
    cached = _kv(KV_LINKS, {}).get(doc_id)
    if cached:
        return {"ok": True, "url": cached, "cached": True}
    access = str(config.get("box.shared_link_access", "collaborators")).lower()
    if access not in SAFE_ACCESS and not (access == "open" and _flag("box.shared_link_allow_open", False)):
        access = "collaborators"
    fid = doc["source_id"]
    try:
        with _client() as c:
            info = _get_file(c, fid, "id,shared_link")
            if info is None:
                return _skip("file is no longer in Box")
            sl = info.get("shared_link")
            made = False
            if not sl and create:
                sl = _req(c, "PUT", f"files/{fid}", "create shared link", params={"fields": "shared_link"},
                          json={"shared_link": {"access": access}}).json().get("shared_link")
                made = True
        if not sl or not sl.get("url"):
            return _skip("no shared link")
        _kv_update(KV_LINKS, doc_id, sl["url"])
        if made:
            store.event("box", f"{doc['name']}: shared link created ({sl.get('access') or access})")
        return {"ok": True, "url": sl["url"], "access": sl.get("effective_access") or sl.get("access"), "created": made}
    except Exception as exc:
        return _error("shared link", exc)


def link_for(doc_id: str) -> str | None:
    """Best link to show next to an answer: the shared link if enabled, else the document's own link."""
    res = shared_link(doc_id, create=True) if _flag("box.shared_links", False) else {}
    if res.get("ok"):
        return res["url"]
    doc = _doc(doc_id)
    return (doc or {}).get("link")


# ------------------------------------------------------------------ wiring

def on_ingested(doc_id: str) -> dict[str, Any]:
    """Called by ingest.ingest_bytes after a document is stored. Never raises."""
    try:
        doc = _doc(doc_id)
        if not doc or doc["source"] != "box":
            return _skip("not a Box document")
        out = {"write_back": write_back(doc_id)}
        if _flag("box.file_processed", False):
            out["file"] = file_document(doc_id)
        return out
    except Exception as exc:
        return _error("on_ingested", exc)


def writeback_all(file_too: bool = False, force: bool = False) -> dict[str, Any]:
    ok, why = enabled()
    if not ok:
        return _skip(why)
    done, failed, filed = 0, [], 0
    for r in store.q("SELECT id, name FROM documents WHERE source='box' AND status='ingested' ORDER BY ingested_at"):
        res = write_back(r["id"], force=force)
        if res.get("ok"):
            done += 1
        else:
            failed.append(f"{r['name']}: {res.get('error') or res.get('skipped')}")
        if file_too or _flag("box.file_processed", False):
            fr = file_document(r["id"])
            filed += 1 if fr.get("moved") else 0
    return {"ok": not failed, "written": done, "filed": filed, "failed": failed}


def status() -> dict[str, Any]:
    """Snapshot for the UI. Reads local state only (no Box calls)."""
    ok, why = enabled()
    route = _kv(KV_UPLOAD, {})
    return {
        "enabled": ok, "reason": why or None,
        "folders": {"inbox": str(config.get("box.folder", "Oikos/Inbox")), "filed": filed_path(),
                    "letters": letters_path(), "digests": digests_path()},
        "folder_ids": _kv(KV_FOLDERS, {}),
        "settings": {
            "write_metadata": _flag("box.write_metadata", True),
            "comment_on_review": _flag("box.comment_on_review", False),
            "file_processed": _flag("box.file_processed", False),
            "shared_links": _flag("box.shared_links", False),
            "shared_link_access": str(config.get("box.shared_link_access", "collaborators")),
        },
        "written": len(_kv(KV_WRITTEN, {})), "commented": len(_kv(KV_COMMENTED, {})),
        "filed": len(_kv(KV_FILED, {})), "outputs": len(_kv(KV_OUTPUTS, {})), "shared_links": len(_kv(KV_LINKS, {})),
        "webhook": _kv(KV_WEBHOOK, {}) or None,
        "webhook_signature_key_set": bool(os.environ.get("OIKOS_BOX_WEBHOOK_KEY")),
        "upload_routed": route.get("ok") if route else None,
        "outbox_pending": len(_kv(KV_OUTBOX, [])),
        "last_error": _kv(KV_ERROR, {}) or None,
    }
