"""Document sources: Box (through the Sprites Box connector) or a local folder fallback."""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import httpx

from . import config, gateway, llm

log = logging.getLogger("oikos.box")

SUPPORTED = (".pdf", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp")

MIB = 1024 * 1024


class FileTooLarge(ValueError):
    """The file is over the connector's size limit; it is skipped (not retried) until it changes."""


class FileGone(LookupError):
    """The file was deleted or moved out of the watched folder between listing and download."""


def max_download_bytes() -> int:
    """The Sprites gateway proxies at most 64 MiB per download (config box.max_download_mb)."""
    return int(float(config.get("box.max_download_mb", 64)) * MIB)


def max_upload_bytes() -> int:
    """The Sprites gateway accepts at most 50 MiB per upload (config box.max_upload_mb)."""
    return int(float(config.get("box.max_upload_mb", 50)) * MIB)


def _check_size(name: str, size: int | None, limit: int, what: str = "download") -> None:
    if size is not None and size > limit:
        raise FileTooLarge(f"{name} is too large to {what} ({size / MIB:.1f} MiB > {limit / MIB:.0f} MiB limit)")


@dataclass
class RemoteFile:
    source: str        # box | local | upload
    source_id: str
    name: str
    link: str
    version: str       # sha1 (Box) or mtime+size (local) — cheap change detection
    size: int | None = None   # bytes, when the source reports it


class BoxSource:
    """Box API v2 through the gateway. The gateway attaches the OAuth token; we never see it."""

    name = "box"

    def __init__(self) -> None:
        self.prefix = str(config.get("box.api_prefix", "2.0")).strip("/")
        self._folder_id: str | None = None

    def _client(self):
        c = gateway.client("box", timeout=90)
        if c is None:
            raise RuntimeError("Box connector not available (no gateway URL)")
        return c

    def _path(self, p: str) -> str:
        return f"{self.prefix}/{p}" if self.prefix else p

    @staticmethod
    def _upload_path(p: str) -> str:
        """Uploads go to upload.box.com, which the Sprites gateway exposes as /upload/... (no /2.0)."""
        prefix = str(config.get("box.upload_prefix", "upload")).strip("/")
        return f"{prefix}/{p}" if prefix else p

    def _items(self, c, folder_id: str) -> list[dict]:
        items: list[dict] = []
        offset = 0
        while True:
            r = c.get(self._path(f"folders/{folder_id}/items"),
                      params={"fields": "id,type,name,sha1,modified_at,size", "limit": 1000, "offset": offset})
            r.raise_for_status()
            data = r.json()
            entries = data.get("entries", [])
            items.extend(entries)
            offset += len(entries)
            if not entries or offset >= int(data.get("total_count", 0)):
                return items

    def folder_id(self, create: bool = False) -> str:
        if self._folder_id:
            return self._folder_id
        with self._client() as c:
            current = "0"
            for part in [p for p in str(config.get("box.folder", "Oikos/Inbox")).split("/") if p]:
                match = next((e for e in self._items(c, current)
                              if e.get("type") == "folder" and e.get("name") == part), None)
                if match is None:
                    if not create:
                        raise RuntimeError(f"Box folder '{config.get('box.folder')}' not found (missing '{part}')")
                    r = c.post(self._path("folders"), json={"name": part, "parent": {"id": current}})
                    r.raise_for_status()
                    match = r.json()
                current = str(match["id"])
        self._folder_id = current
        return current

    def list(self) -> list[RemoteFile]:
        try:
            return self._list()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404 or not self._folder_id:
                raise
            self._folder_id = None      # the inbox folder was moved or deleted: resolve the path again
            return self._list()

    def _list(self) -> list[RemoteFile]:
        with self._client() as c:
            fid = self.folder_id(create=True)
            out = []
            for e in self._items(c, fid):
                if e.get("type") == "file" and e.get("name", "").lower().endswith(SUPPORTED):
                    size = e.get("size")
                    out.append(RemoteFile("box", str(e["id"]), e["name"], f"https://app.box.com/file/{e['id']}",
                                          e.get("sha1") or e.get("modified_at") or "",
                                          int(size) if isinstance(size, (int, float)) else None))
            return out

    def download(self, f: RemoteFile) -> bytes:
        """Stream the file, refusing anything over the gateway's download limit."""
        limit = max_download_bytes()
        _check_size(f.name, f.size, limit)
        with self._client() as c:
            with c.stream("GET", self._path(f"files/{f.source_id}/content")) as r:
                if r.status_code in (404, 410):
                    raise FileGone(f"{f.name} is no longer in Box (HTTP {r.status_code})")
                r.raise_for_status()
                _check_size(f.name, int(r.headers.get("content-length") or 0) or None, limit)
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > limit:
                        raise FileTooLarge(f"{f.name} is larger than the {limit / MIB:.0f} MiB download limit")
                return bytes(buf)

    def upload(self, name: str, data: bytes) -> RemoteFile:
        """Upload into the inbox (Box uses upload.box.com; the gateway routes it under /upload)."""
        _check_size(name, len(data), max_upload_bytes(), "upload")
        with self._client() as c:
            import json as _json
            fid = self.folder_id(create=True)
            r = c.post(self._upload_path("files/content"),
                       files={"attributes": (None, _json.dumps({"name": name, "parent": {"id": fid}})),
                              "file": (name, data)})
            r.raise_for_status()
            e = r.json()["entries"][0]
            return RemoteFile("box", str(e["id"]), e["name"], f"https://app.box.com/file/{e['id']}", e.get("sha1", ""))


class LocalSource:
    """A folder on the Sprite's disk. Used when the Box connector isn't connected (and for offline demos)."""

    name = "local"

    def __init__(self, directory: Path | None = None, source: str = "local") -> None:
        self.dir = directory or config.resolve_path(config.get("box.local_dir", "sample_docs/pdf"))
        self.source = source

    def list(self) -> list[RemoteFile]:
        if not self.dir.exists():
            return []
        out = []
        for p in sorted(self.dir.iterdir()):
            if p.is_file() and p.suffix.lower() in SUPPORTED:
                st = p.stat()
                out.append(RemoteFile(self.source, p.name, p.name, f"/files/{self.source}/{p.name}",
                                      f"{int(st.st_mtime)}-{st.st_size}", st.st_size))
        return out

    def download(self, f: RemoteFile) -> bytes:
        p = self.dir / f.source_id
        if not p.is_file():
            raise FileGone(f"{f.name} is no longer in {self.dir}")
        _check_size(f.name, p.stat().st_size, max_download_bytes())
        return p.read_bytes()


def uploads_source() -> LocalSource:
    d = config.data_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return LocalSource(d, source="upload")


def primary_source() -> BoxSource | LocalSource:
    mode = config.get("box.mode", "auto")
    if mode == "local":
        return LocalSource()
    if mode in ("auto", "gateway") and gateway.base_url("box"):
        return BoxSource()
    if mode == "gateway":
        raise RuntimeError("box.mode=gateway but the Box connector is not available")
    return LocalSource()


def sources() -> Iterator[BoxSource | LocalSource]:
    yield primary_source()
    yield uploads_source()


def local_file_path(source: str, name: str) -> Path | None:
    base = uploads_source().dir if source == "upload" else LocalSource().dir
    p = (base / name).resolve()
    if base.resolve() not in p.parents or not p.is_file():
        return None
    return p


# ----------------------------------------------------------------- text

def to_text(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    if ext in (".txt", ".md"):
        return data.decode("utf-8", errors="replace")
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
        if text:
            return text
        raise ValueError("PDF has no text layer (scanned). Upload a photo/PNG instead so OCR can run.")
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        text = llm.ocr_image(data)
        if text:
            return text
        if shutil.which("tesseract"):
            proc = subprocess.run(["tesseract", "stdin", "stdout"], input=data, capture_output=True, timeout=120)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.decode("utf-8", errors="replace")
        raise ValueError("No OCR available: set ollama.vision_model (e.g. llama3.2-vision) or install tesseract")
    raise ValueError(f"unsupported file type {ext}")
