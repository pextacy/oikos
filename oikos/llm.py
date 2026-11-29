"""Ollama: extraction, answers, embeddings.

Preferred: an Ollama server running *on the Sprite* (documents never leave the machine).
Alternative: the Sprites Ollama connector (Ollama Cloud through the gateway, no key on the box).
Fallback: no LLM. Callers then use deterministic code paths (heuristic extractor, hashed
embeddings, template answers), and the UI says so.

API facts (docs.ollama.com): POST /api/chat {model, messages, stream, format, options, keep_alive};
`format` is "json" or a JSON schema (local only: "Cloud models currently do not support structured
outputs", docs.ollama.com/cloud). POST /api/embed {model, input: [..]} -> {embeddings: [[..]]}.
Errors are {"error": "..."}; 404 = model not found (not pulled).

The backend choice is cached for a short TTL, so an Ollama that starts after Oikos (a service
racing on wake, or `ollama serve` started by hand) is picked up without a restart.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import shutil
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import config, gateway

log = logging.getLogger("oikos.llm")


@dataclass
class Backend:
    kind: str          # local | gateway
    base: str
    model_chat: str
    model_extract: str
    model_embed: str
    api_prefix: str = "api"                       # gateway may map to ollama.com or ollama.com/api
    models: tuple[str, ...] = ()                  # names the server reported (empty = unknown)
    embed_ok: bool | None = field(default=None, compare=False)  # None = untested

    def label(self, which: str = "chat") -> str:
        model = {"chat": self.model_chat, "extract": self.model_extract, "embed": self.model_embed}[which]
        return f"ollama-{self.kind}:{model}"

    @property
    def structured_outputs(self) -> bool:
        return self.kind == "local" or bool(config.get("ollama.cloud_structured_outputs", False))


class OllamaError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


# Keys: "b" -> Backend | None, "t" -> monotonic time of detection, "reason" -> why None.
_backend_cache: dict[str, Any] = {}
_lock = threading.Lock()
_pulling: set[str] = set()
_warned: set[str] = set()


def _warn_once(key: str, msg: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(msg, *args)


def _model_names(data: Any) -> tuple[str, ...]:
    out = []
    for m in (data or {}).get("models", []) if isinstance(data, dict) else []:
        if isinstance(m, dict):
            name = m.get("name") or m.get("model")
            if isinstance(name, str):
                out.append(name)
    return tuple(out)


def _has(models: tuple[str, ...], name: str, known: bool = False) -> bool:
    """Is `name` among `models`? An empty list from a server that may not list models (the
    connector) means unknown -> assume yes; pass known=True for a local server's real list."""
    if not models and not known:
        return True
    want = {name, name if ":" in name else f"{name}:latest"}
    return any(m in want for m in models)


def _local_tags(url: str) -> tuple[str, ...] | None:
    try:
        r = httpx.get(url.rstrip("/") + "/api/tags", timeout=2)
        if r.status_code == 200:
            try:
                return _model_names(r.json())
            except ValueError:
                return ()
    except Exception:
        pass
    return None


def _local_alive(url: str) -> bool:
    return _local_tags(url) is not None


def _is_embed_model(name: str) -> bool:
    return any(t in name.lower() for t in ("embed", "bge", "minilm", "e5-"))


def _pick_local(o: dict[str, Any], models: tuple[str, ...]) -> tuple[str, str, str]:
    chat, extract, emb = o["chat_model"], o["extract_model"], o["embed_model"]
    gen = [m for m in models if not _is_embed_model(m)]
    for role, name in (("extract", extract), ("chat", chat)):
        if not _has(models, name, True):
            _warn_once(f"missing:{name}", "Ollama model %s (%s) is not pulled; run `ollama pull %s`%s",
                       name, role, name, f" (using {gen[0]} meanwhile)" if gen else "")
            _maybe_pull(o["local_url"], name)
    if gen:
        if not _has(models, extract, True):
            extract = gen[0]
        if not _has(models, chat, True):
            chat = gen[0]
    if not _has(models, emb, True):
        _warn_once(f"missing:{emb}", "Ollama embedding model %s is not pulled; run `ollama pull %s` "
                   "(hashed embeddings until then)", emb, emb)
        _maybe_pull(o["local_url"], emb)
    return chat, extract, emb


def _maybe_pull(url: str, model: str) -> None:
    """Optionally pull a missing model in the background (ollama.auto_pull, off by default:
    an 8B model is ~5 GB and the pull should be a visible, deliberate step)."""
    if not config.get("ollama.auto_pull", False) or model in _pulling:
        return
    _pulling.add(model)

    def _run() -> None:
        try:
            log.info("pulling Ollama model %s ...", model)
            r = httpx.post(url.rstrip("/") + "/api/pull", json={"model": model, "stream": False}, timeout=3600)
            log.info("pull %s -> HTTP %s", model, r.status_code)
            _backend_cache.clear()
        except Exception as exc:
            log.warning("pull %s failed: %s", model, exc)
        finally:
            _pulling.discard(model)

    threading.Thread(target=_run, name=f"ollama-pull-{model}", daemon=True).start()


def _cloud_name(name: str) -> str:
    # Local Ollama addresses cloud models as "<model>-cloud"; the direct ollama.com API does not.
    return name[:-len("-cloud")] if name.endswith("-cloud") else name


def _probe_gateway(base: str) -> tuple[str, tuple[str, ...]] | str:
    """Find the path prefix the Ollama connector expects and the models it lists.
    Returns (api_prefix, models) or an error string."""
    last = "unreachable"
    for prefix in ("api", ""):
        try:
            r = httpx.get(f"{base}/{prefix + '/' if prefix else ''}tags", timeout=8)
        except Exception as exc:
            return f"connector unreachable: {exc}"
        if r.status_code == 200:
            try:
                return prefix, _model_names(r.json())
            except ValueError:
                return prefix, ()
        if r.status_code in (401, 403):
            return f"HTTP {r.status_code}: {gateway.explain(r.status_code)}"
        last = f"HTTP {r.status_code}"
    # /tags not served (or not allowed by the endpoint policy): assume the standard /api layout.
    log.info("ollama connector /api/tags -> %s; assuming /api/* paths", last)
    return "api", ()


def _pick_cloud(o: dict[str, Any], models: tuple[str, ...]) -> str:
    want = _cloud_name(o.get("cloud_model") or o["chat_model"])
    if _has(models, want):
        return want
    prefs = [_cloud_name(m) for m in (o.get("cloud_model_fallbacks") or
                                      ["gpt-oss:20b", "gpt-oss:120b", "qwen3:32b", "gemma3:27b"])]
    for p in prefs:
        if _has(models, p):
            chosen = p
            break
    else:
        gen = [m for m in models if not _is_embed_model(m)]
        chosen = gen[0] if gen else want
    _warn_once(f"cloud:{want}", "Ollama Cloud does not list %s; using %s (set ollama.cloud_model)", want, chosen)
    return chosen


def _detect() -> tuple[Backend | None, str]:
    mode = config.get("ollama.mode", "auto")
    o = config.get("ollama") or {}
    if mode == "off":
        return None, "ollama.mode=off"
    reason = ""
    if mode in ("auto", "local"):
        local_url = o.get("local_url", "http://127.0.0.1:11434")
        tags = _local_tags(local_url)
        if tags is None and not _waited_local and shutil.which("ollama"):
            # Just woken from sleep: the Ollama service may still be starting. Give it a moment once
            # per process rather than fall over to the (paid) connector for the next ten minutes.
            _waited_local.append(True)
            deadline = time.monotonic() + float(config.get("ollama.local_wait_s", 8))
            while tags is None and time.monotonic() < deadline:
                time.sleep(1)
                tags = _local_tags(local_url)
        if tags is not None:
            chat, extract, emb = _pick_local({**o, "local_url": local_url}, tags)
            b = Backend("local", local_url.rstrip("/"), chat, extract, emb, "api", tags)
            if not _has(tags, emb, True):
                b.embed_ok = False   # not pulled: skip the doomed call, re-checked on the next detect
            return b, ""
        reason = f"no Ollama at {local_url}"
    if mode in ("auto", "gateway"):
        if time.monotonic() < _gateway_bad.get("until", 0.0):
            return None, (reason + "; " if reason else "") + f"Ollama connector: {_gateway_bad.get('why')}"
        base = gateway.base_url("ollama")
        if not base:
            return None, (reason + "; " if reason else "") + "no Ollama connector"
        probe = _probe_gateway(base)
        if isinstance(probe, str):
            log.warning("Ollama connector not usable: %s", probe)
            return None, f"Ollama connector: {probe}"
        prefix, models = probe
        cloud = _pick_cloud(o, models)
        return Backend("gateway", base, cloud, cloud, o.get("embed_model", "nomic-embed-text"), prefix, models), ""
    return None, reason or f"ollama.mode={mode}"


def backend(refresh: bool = False) -> Backend | None:
    """The Ollama to use, re-detected every ollama.backend_ttl_s seconds (default 60) unless a
    local server was found (then ollama.local_ttl_s, default 600, or until a call fails)."""
    with _lock:
        if "b" in _backend_cache and not refresh:
            b = _backend_cache["b"]
            ttl = float(config.get("ollama.local_ttl_s", 600) if (b is not None and b.kind == "local")
                        else config.get("ollama.backend_ttl_s", 60))
            if time.monotonic() - _backend_cache.get("t", 0.0) < ttl:
                return b
        prev = _backend_cache.get("b")
        chosen, reason = _detect()
        if (prev is None) != (chosen is None) or (prev and chosen and prev.kind != chosen.kind):
            log.info("ollama backend: %s", chosen.label("chat") if chosen else f"none ({reason})")
        _backend_cache.update(b=chosen, t=time.monotonic(), reason=reason)
        return chosen


def unavailable_reason() -> str:
    """Why backend() is None (for the status panel)."""
    return str(_backend_cache.get("reason") or "")


_gateway_bad: dict[str, Any] = {}     # {until: monotonic, why}: the connector refused chats (e.g. no credits)
_waited_local: list[bool] = []       # waited once for a local Ollama that is still starting


_cpu_cache: dict[str, tuple[float, bool]] = {}


def _no_local_gpu(b: Backend) -> bool:
    """A Linux box with no GPU device nodes, serving Ollama on localhost (e.g. a Sprite)."""
    import os
    import sys
    local = any(h in b.base for h in ("127.0.0.1", "localhost", "[::1]"))
    gpu = any(os.path.exists(p) for p in ("/dev/nvidia0", "/dev/kfd", "/dev/dri/renderD128"))
    return local and sys.platform.startswith("linux") and not gpu


def on_cpu(b: Backend) -> bool:
    """Is the local chat model running without a GPU? Ollama's /api/ps reports size_vram per loaded
    model; 0 means CPU. Unknown (not loaded yet, or an error) counts as GPU so nothing is disabled
    by mistake; the answer is cached for ten minutes."""
    if b.kind != "local":
        return False
    hit = _cpu_cache.get(b.model_chat)
    if hit and time.monotonic() - hit[0] < 600:
        return hit[1]
    cpu = False
    try:
        for m in httpx.get(f"{b.base}/api/ps", timeout=3).json().get("models", []):
            if m.get("name") == b.model_chat or m.get("model") == b.model_chat:
                cpu = int(m.get("size_vram") or 0) == 0
                break
        else:
            return _no_local_gpu(b)            # not loaded yet: judge by the machine
    except Exception:
        return False
    _cpu_cache[b.model_chat] = (time.monotonic(), cpu)
    return cpu


def warm_up() -> None:
    """Load the local chat model into memory after a wake, so the first question isn't a cold start."""
    try:
        b = backend()
        if b is None or b.kind != "local" or not config.get("ollama.warm_up", True):
            return
        httpx.post(f"{b.base}/api/generate", json={"model": b.model_chat, "prompt": "", "keep_alive":
                                                   config.get("ollama.keep_alive", "30m")}, timeout=300)
        log.info("ollama: %s loaded", b.model_chat)
    except Exception as exc:
        log.info("ollama warm-up skipped: %s", exc)


def _invalidate() -> None:
    _backend_cache["t"] = -1e18   # forces re-detection on the next backend() call


def _url(b: Backend, path: str) -> str:
    p = path.lstrip("/")
    if p.startswith("api/"):
        p = p[4:]
    return f"{b.base}/{b.api_prefix + '/' if b.api_prefix else ''}{p}"


def _err_text(r: httpx.Response) -> str:
    try:
        data = r.json()
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])
    except ValueError:
        pass
    return r.text[:300]


RETRY_STATUS = {429, 500, 502, 503, 504}


def _post(b: Backend, path: str, body: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
    """POST with retries (ollama.retries, default 2) and exponential backoff on connection errors,
    429 and 5xx. Raises OllamaError with Ollama's error message on other HTTP errors."""
    timeout = float(timeout or config.get("ollama.timeout_s", 180))
    retries = int(config.get("ollama.retries", 2))
    delay = float(config.get("ollama.backoff_s", 1.5))
    url = _url(b, path)
    for attempt in range(retries + 1):
        try:
            r = httpx.post(url, json=body, timeout=httpx.Timeout(timeout, connect=10.0))
        except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError) as exc:
            if attempt >= retries:
                _invalidate()   # server went away: re-detect (maybe fall over to the connector)
                raise
            log.info("ollama %s: %s (retry %d)", path, exc, attempt + 1)
        except httpx.TimeoutException:
            raise   # a 3-minute generation timing out will not improve by retrying immediately
        else:
            if r.status_code == 200:
                return r.json()
            msg = _err_text(r)
            if r.status_code not in RETRY_STATUS or attempt >= retries:
                if r.status_code == 404 and "not found" in msg.lower():
                    model = str(body.get("model", ""))
                    _warn_once(f"404:{b.kind}:{model}", "Ollama (%s) has no model %s: %s%s", b.kind, model, msg,
                               " — run `ollama pull " + model + "`" if b.kind == "local" else "")
                    if b.kind == "local":
                        _maybe_pull(b.base, model)
                elif r.status_code in (401, 403) and b.kind == "gateway":
                    msg = f"{msg} ({gateway.explain(r.status_code)})"
                if b.kind == "gateway" and path.endswith("chat") and r.status_code in (401, 402, 403):
                    # No credits / not allowed: every chat will fail the same way. Stop using the
                    # connector for a while (heuristics, or a local Ollama if one comes up, instead).
                    _gateway_bad.update(until=time.monotonic() + float(config.get("ollama.gateway_bad_ttl_s", 900)),
                                        why=f"HTTP {r.status_code}: {msg[:120]}")
                    _invalidate()
                raise OllamaError(r.status_code, msg)
            log.info("ollama %s HTTP %s: %s (retry %d)", path, r.status_code, msg[:120], attempt + 1)
        time.sleep(delay)
        delay *= 2
    raise AssertionError("unreachable")


def _json_instruction(fmt: Any) -> str:
    if isinstance(fmt, dict):
        return ("Respond with a single JSON object and nothing else (no prose, no code fences). "
                "It must match this JSON schema:\n" + json.dumps(fmt))
    return "Respond with a single JSON object and nothing else (no prose, no code fences)."


def _with_instruction(messages: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    msgs = [dict(m) for m in messages]
    for m in msgs:
        if m.get("role") == "system":
            m["content"] = f"{m.get('content', '')}\n\n{text}"
            return msgs
    return [{"role": "system", "content": text}] + msgs


def chat(messages: list[dict[str, str]], *, fmt: Any = None, which: str = "chat",
         temperature: float = 0.0, timeout: float | None = None) -> str | None:
    """Return the assistant message content, or None when no LLM is available or it failed."""
    b = backend()
    if b is None:
        return None
    body: dict[str, Any] = {
        "model": b.model_extract if which == "extract" else b.model_chat,
        "messages": messages,
        "stream": False,
        # num_predict caps a reply that loops (small models can repeat until the HTTP timeout).
        "options": {"temperature": temperature, "num_predict": int(config.get("ollama.num_predict", 1500))},
    }
    if b.kind == "local":
        # Ollama's default context (2-4k tokens) silently truncates a 12k-character document.
        body["options"]["num_ctx"] = int(config.get("ollama.num_ctx", 8192))
        body["keep_alive"] = config.get("ollama.keep_alive", "30m")
    if fmt is not None:
        if b.structured_outputs:
            body["format"] = fmt
        else:
            body["messages"] = _with_instruction(messages, _json_instruction(fmt))
    try:
        try:
            data = _post(b, "api/chat", body, timeout)
        except OllamaError as exc:
            # Older local servers reject a schema `format`; plain JSON mode still works.
            if exc.status == 400 and isinstance(body.get("format"), dict):
                body["format"] = "json"
                data = _post(b, "api/chat", body, timeout)
            else:
                raise
        msg = data.get("message") or {}
        content = msg.get("content") or ""
        if not content and fmt is not None and msg.get("thinking"):
            content = msg["thinking"]   # reasoning models sometimes put the JSON there
        return content
    except Exception as exc:
        log.warning("ollama chat failed (%s): %s", b.label(which), exc)
        return None


def parse_json(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    candidates = [text] + ([fence.group(1)] if fence else [])
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        candidates.append(m.group(0))
    for c in candidates:
        try:
            data = json.loads(c)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    return None


# ---------------------------------------------------------------- embeddings

HASH_EMBEDDER = "hash-v1"
_TOKEN = re.compile(r"[a-z0-9]+")


def hash_embed(text: str, dim: int | None = None) -> list[float]:
    """Deterministic bag-of-words + bigram feature hashing. Weak but local and dependency-free."""
    dim = dim or int(config.get("ollama.embed_dim", 768))
    vec = [0.0] * dim
    toks = _TOKEN.findall(text.lower())
    feats = toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:])]
    for f in feats:
        h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
        vec[h % dim] += 1.0 if (h >> 63) & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _ollama_embed(b: Backend, texts: list[str]) -> list[list[float]] | None:
    batch = int(config.get("ollama.embed_batch", 32))
    out: list[list[float]] = []
    for i in range(0, len(texts), batch):
        part = texts[i:i + batch]
        body: dict[str, Any] = {"model": b.model_embed, "input": part}
        if b.kind == "local":
            body["keep_alive"] = config.get("ollama.keep_alive", "30m")
        data = _post(b, "api/embed", body, timeout=float(config.get("ollama.embed_timeout_s", 120)))
        vecs = data.get("embeddings")
        if not vecs or len(vecs) != len(part) or not all(isinstance(v, list) and v for v in vecs):
            return None
        out.extend(vecs)
    if out and len({len(v) for v in out}) != 1:
        return None
    return out


def embed(texts: list[str]) -> tuple[list[list[float]], str]:
    """Embed texts. Returns (vectors, embedder_id). Falls back to hashed embeddings, so the
    embedder id must be stored with every vector and only like-for-like vectors compared."""
    if not texts:
        return [], HASH_EMBEDDER
    b = backend()
    if b is not None and b.embed_ok is not False:
        try:
            vecs = _ollama_embed(b, texts)
            if vecs:
                b.embed_ok = True
                return vecs, b.label("embed")
            b.embed_ok = False
        except Exception as exc:
            # Ollama Cloud may not serve /api/embed; remember that until the next backend re-detect.
            if b.kind == "gateway" or (isinstance(exc, OllamaError) and exc.status in (400, 404, 501)):
                b.embed_ok = False
            log.warning("ollama embed failed (%s), using hashed embeddings: %s", b.label("embed"), exc)
    return [hash_embed(t) for t in texts], HASH_EMBEDDER


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def ocr_image(data: bytes) -> str | None:
    """Read text from a photo with an Ollama vision model, if one is configured."""
    import base64

    model = config.get("ollama.vision_model")
    b = backend()
    if not model or b is None:
        return None
    if b.kind == "gateway":
        model = _cloud_name(model)
    try:
        out = _post(b, "api/chat", {
            "model": model, "stream": False, "options": {"temperature": 0},
            "messages": [{"role": "user", "content": "Transcribe all text in this document image exactly. Output only the text.",
                          "images": [base64.b64encode(data).decode()]}],
        })
        return (out.get("message") or {}).get("content")
    except Exception as exc:
        log.warning("vision OCR failed: %s", exc)
        return None
