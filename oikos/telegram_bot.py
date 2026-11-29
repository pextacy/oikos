"""Two-way Telegram bot: ask Oikos questions, get deadlines, draft letters, and send it documents.

Transport
* Long polling (`start()` runs getUpdates with timeout=50 in a daemon thread, the offset is kept in the
  kv table), or a webhook (`handle_update(update)` behind POST /telegram/webhook, verified with the
  `X-Telegram-Bot-Api-Secret-Token` header against env OIKOS_TELEGRAM_WEBHOOK_SECRET).
* Mode: env OIKOS_TELEGRAM_MODE = polling | webhook | off. Default: webhook when
  OIKOS_TELEGRAM_WEBHOOK_SECRET is set, else polling.
* The bot token comes from env OIKOS_TELEGRAM_TOKEN only. It is never logged and is scrubbed from every
  error message (including httpx's own request log lines).
* The API base URL is env OIKOS_TELEGRAM_API_BASE or config `telegram.api_base` (default
  https://api.telegram.org), so a local fake Bot API can stand in for Telegram.

Access control (household data)
* Only chats listed in env OIKOS_TELEGRAM_CHAT_ID (comma-separated) or paired into the
  `telegram_allow` table are answered. Everyone else gets one polite refusal (throttled) and nothing else.
* Pairing: `new_pairing_code()` makes a short one-time code (valid 10 min, stored as a SHA-256 hash in
  kv). Sending `/start <code>` from a chat adds it to the allow-list. Failed attempts are rate limited.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.util
import json
import logging
import os
import random
import re
import secrets
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from . import config, store

log = logging.getLogger("oikos.telegram")

TOKEN_ENV = "OIKOS_TELEGRAM_TOKEN"
CHAT_ENV = "OIKOS_TELEGRAM_CHAT_ID"
SECRET_ENV = "OIKOS_TELEGRAM_WEBHOOK_SECRET"
MODE_ENV = "OIKOS_TELEGRAM_MODE"
BASE_ENV = "OIKOS_TELEGRAM_API_BASE"

OFFSET_KV = "telegram.offset"
PAIRING_KV = "telegram.pairing"
LAST_WEBHOOK_UPDATE_KV = "telegram.webhook_last_update"

POLL_TIMEOUT = 50
CONFLICT_WAIT = 60.0                      # seconds between getUpdates retries after a 409
MAX_MESSAGE = 4096
MAX_CAPTION = 1024
MAX_FILE_BYTES = 20 * 1024 * 1024        # the Bot API's getFile download limit
PAIRING_TTL = 10 * 60
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
CODE_LEN = 8
MAX_PAIR_FAILS = 5                        # per chat, per PAIRING_TTL window
REFUSAL_EVERY = 10 * 60                   # seconds between two refusals to the same stranger
HISTORY_TURNS = 8
DUE_DAYS = 14

REFUSAL = ("Sorry, this is a private household assistant and this chat isn't paired with it. "
           "If this is your household, open Oikos (web page Telegram, or `python -m oikos` CLI), create a "
           "pairing code and send /start <code> here.")

HELP = """Oikos keeps your household paperwork. Ask me anything, for example "when does the car insurance renew?"

/due  what's due in the next 14 days (numbered)
/done <n>  mark item n of the last /due list as done
/cancel  cancel-by dates and what I'd cancel
/digest  the current weekly digest
/alerts  open price alerts
/letter <vendor>  draft a cancellation letter (.txt)
/uncle  Uncle Oikos voice · /normal  plain voice
/help  this list

Send a photo or PDF of a bill, contract or warranty and I'll file it and read it."""

UNCLE_HELP_PS = "\n\nUncle Oikos here. Same facts, more opinions. Type /normal if you can't handle it."

# ------------------------------------------------------------------ secrets & logging hygiene

_TOKEN_RX = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")


def _token() -> str:
    return (os.environ.get(TOKEN_ENV) or "").strip()


def scrub(text: Any) -> str:
    """Remove the bot token (and anything shaped like one) from a string."""
    s = str(text)
    tok = _token()
    if tok:
        s = s.replace(tok, "***")
    return _TOKEN_RX.sub("bot***", s)


class _ScrubFilter(logging.Filter):
    """httpx logs every request URL at INFO, and the Bot API URL contains the token. Redact it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = scrub(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


_FILTER = _ScrubFilter()
for _name in ("httpx", "httpcore", "oikos.telegram"):
    _lg = logging.getLogger(_name)
    if not any(isinstance(f, _ScrubFilter) for f in _lg.filters):
        _lg.addFilter(_FILTER)


# ------------------------------------------------------------------ configuration

def enabled() -> bool:
    return bool(_token()) and mode() != "off"


def mode() -> str:
    m = (os.environ.get(MODE_ENV) or str(config.get("telegram.mode", "") or "")).strip().lower()
    if m in ("polling", "webhook", "off"):
        return m
    return "webhook" if os.environ.get(SECRET_ENV) else "polling"


def api_base() -> str:
    return (os.environ.get(BASE_ENV) or str(config.get("telegram.api_base", "") or "")
            or "https://api.telegram.org").rstrip("/")


def env_chats() -> set[int]:
    out: set[int] = set()
    for part in (os.environ.get(CHAT_ENV) or "").split(","):
        part = part.strip()
        if re.fullmatch(r"-?\d{1,20}", part):
            out.add(int(part))
    return out


# ------------------------------------------------------------------ Bot API client

class TelegramError(Exception):
    def __init__(self, code: int, description: str, retry_after: float | None = None) -> None:
        super().__init__(scrub(f"Telegram API error {code}: {description}"))
        self.code = code
        self.description = scrub(description)
        self.retry_after = retry_after


class TelegramNetworkError(Exception):
    """A network failure talking to the Bot API (message already scrubbed of the token)."""


def _url(method: str) -> str:
    return f"{api_base()}/bot{_token()}/{method}"


def call(method: str, params: dict[str, Any] | None = None, files: dict[str, Any] | None = None,
         timeout: float = 30, retries_429: int = 2, client: httpx.Client | None = None) -> Any:
    """Call a Bot API method and return `result`. Retries a 429 (honouring retry_after, capped) a few times.

    Raises TelegramError for API errors, TelegramNetworkError (scrubbed) for network errors.
    """
    if not _token():
        raise TelegramError(0, f"{TOKEN_ENV} is not set")
    attempt = 0
    while True:
        try:
            if files:
                data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
                        for k, v in (params or {}).items() if v is not None}
                r = (client.post if client else httpx.post)(_url(method), data=data, files=files, timeout=timeout)
            else:
                r = (client.post if client else httpx.post)(_url(method), json=params or {}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise TelegramNetworkError(scrub(exc)) from None
        try:
            body = r.json()
        except ValueError:
            body = {"ok": False, "description": r.text[:200]}
        if r.status_code == 200 and body.get("ok"):
            return body.get("result")
        desc = str(body.get("description") or r.reason_phrase or "error")
        retry_after = (body.get("parameters") or {}).get("retry_after")
        code = int(body.get("error_code") or r.status_code)
        if code == 429 and attempt < retries_429:
            wait = min(float(retry_after or 1), 30.0)
            log.warning("Telegram rate limit on %s, retrying in %.0fs", method, wait)
            time.sleep(wait)
            attempt += 1
            continue
        raise TelegramError(code, desc, float(retry_after) if retry_after else None)


def send_message(chat_id: int, text: str, **extra: Any) -> int:
    """Send text, split under 4096 characters on line boundaries. Returns how many parts were sent."""
    from .digest import split_message

    text = text if text and text.strip() else "(empty)"
    parts = split_message(text, MAX_MESSAGE - 96)
    for part in parts:
        call("sendMessage", {"chat_id": chat_id, "text": part, "disable_web_page_preview": True, **extra})
    return len(parts)


def send_document(chat_id: int, filename: str, data: bytes, caption: str = "", mime: str = "text/plain") -> Any:
    params: dict[str, Any] = {"chat_id": chat_id}
    if caption:
        params["caption"] = caption[:MAX_CAPTION]
    return call("sendDocument", params, files={"document": (filename, data, mime)}, timeout=60)


def _action(chat_id: int, action: str = "typing") -> None:
    try:
        call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10, retries_429=0)
    except Exception:
        pass


_me_cache: dict[str, Any] = {}


def get_me(refresh: bool = False) -> dict[str, Any] | None:
    """getMe, cached for 5 minutes. None (with the error kept for the status page) when it fails."""
    now = time.time()
    if not refresh and _me_cache.get("at", 0) > now - 300:
        return _me_cache.get("me")
    try:
        me = call("getMe", timeout=10, retries_429=0)
        _me_cache.update(me=me, at=now, error=None)
    except Exception as exc:
        _me_cache.update(me=None, at=now, error=scrub(exc))
    return _me_cache.get("me")


# ------------------------------------------------------------------ storage (own tables, created on demand)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_allow (
  chat_id INTEGER PRIMARY KEY, title TEXT, username TEXT, kind TEXT, paired_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS telegram_chat_state (
  chat_id INTEGER PRIMARY KEY, persona TEXT, last_due TEXT, history TEXT, updated_at TEXT);
"""
_ensured: set[str] = set()
_kv_lock = threading.Lock()


def _ensure() -> None:
    key = str(config.data_dir())
    if key in _ensured:
        return
    store.db().executescript(_SCHEMA)
    _ensured.add(key)


def paired_chats() -> list[dict[str, Any]]:
    _ensure()
    return [dict(r) for r in store.q("SELECT * FROM telegram_allow ORDER BY paired_at")]


def all_chats() -> list[int]:
    """Every chat Oikos may talk to: the env list plus the paired allow-list."""
    ids = set(env_chats()) | {int(r["chat_id"]) for r in paired_chats()}
    return sorted(ids)


def is_allowed(chat_id: int) -> bool:
    if chat_id in env_chats():
        return True
    _ensure()
    return store.one("SELECT 1 FROM telegram_allow WHERE chat_id=?", (int(chat_id),)) is not None


def pair_chat(chat: dict[str, Any]) -> None:
    _ensure()
    title = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or None
    store.run("""INSERT INTO telegram_allow(chat_id, title, username, kind, paired_at) VALUES (?,?,?,?,?)
                 ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, username=excluded.username,
                   kind=excluded.kind""",
              (int(chat["id"]), (title or "")[:80] or None, (chat.get("username") or "")[:64] or None,
               chat.get("type"), store.now()))
    store.event("telegram", f"paired Telegram chat {chat['id']}")


def unpair(chat_id: int) -> bool:
    _ensure()
    found = store.one("SELECT 1 FROM telegram_allow WHERE chat_id=?", (int(chat_id),)) is not None
    store.run("DELETE FROM telegram_allow WHERE chat_id=?", (int(chat_id),))
    store.run("DELETE FROM telegram_chat_state WHERE chat_id=?", (int(chat_id),))
    if found:
        store.event("telegram", f"unpaired Telegram chat {chat_id}")
    return found


def _state(chat_id: int) -> dict[str, Any]:
    _ensure()
    r = store.one("SELECT * FROM telegram_chat_state WHERE chat_id=?", (int(chat_id),))
    d = dict(r) if r else {"chat_id": chat_id, "persona": None, "last_due": None, "history": None}
    for k in ("last_due", "history"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    return d


def _save_state(chat_id: int, **fields: Any) -> None:
    st = _state(chat_id)
    st.update(fields)
    store.run("""INSERT INTO telegram_chat_state(chat_id, persona, last_due, history, updated_at) VALUES (?,?,?,?,?)
                 ON CONFLICT(chat_id) DO UPDATE SET persona=excluded.persona, last_due=excluded.last_due,
                   history=excluded.history, updated_at=excluded.updated_at""",
              (int(chat_id), st.get("persona"), json.dumps(st.get("last_due") or []),
               json.dumps((st.get("history") or [])[-2 * HISTORY_TURNS:]), store.now()))


def chat_persona(chat_id: int) -> str:
    p = _state(chat_id).get("persona") or config.get("persona", "normal")
    return "uncle" if p == "uncle" else "normal"


# ------------------------------------------------------------------ pairing codes

def _hash_code(code: str) -> str:
    return hashlib.sha256(("oikos-telegram-pair:" + code).encode()).hexdigest()


def _norm_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def new_pairing_code() -> dict[str, Any]:
    """A one-time pairing code, valid 10 minutes. Only its hash is stored. Returns {code, expires_at, ...}."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
    exp = time.time() + PAIRING_TTL
    with _kv_lock:
        pending = [p for p in (store.kv_get(PAIRING_KV, []) or []) if p.get("exp", 0) > time.time()]
        pending.append({"h": _hash_code(code), "exp": exp})
        store.kv_set(PAIRING_KV, pending[-10:])
    shown = f"{code[:4]}-{code[4:]}"
    store.event("telegram", "new Telegram pairing code created (valid 10 minutes)")
    return {"code": shown, "command": f"/start {shown}", "expires_at": exp,
            "expires_at_iso": datetime.fromtimestamp(exp, timezone.utc).isoformat(timespec="seconds"),
            "valid_minutes": PAIRING_TTL // 60}


def _redeem(code: str) -> bool:
    h = _hash_code(_norm_code(code))
    with _kv_lock:
        pending = [p for p in (store.kv_get(PAIRING_KV, []) or []) if p.get("exp", 0) > time.time()]
        hit = next((p for p in pending if hmac.compare_digest(p.get("h", ""), h)), None)
        if hit:
            pending.remove(hit)            # one-time
        store.kv_set(PAIRING_KV, pending)
    return hit is not None


def pending_codes() -> int:
    return len([p for p in (store.kv_get(PAIRING_KV, []) or []) if p.get("exp", 0) > time.time()])


_fails: dict[int, list[float]] = {}
_refused: dict[int, float] = {}
_guard_lock = threading.Lock()


def _too_many_fails(chat_id: int) -> bool:
    now = time.time()
    with _guard_lock:
        recent = [t for t in _fails.get(chat_id, []) if t > now - PAIRING_TTL]
        _fails[chat_id] = recent
        return len(recent) >= MAX_PAIR_FAILS


def _note_fail(chat_id: int) -> None:
    with _guard_lock:
        _fails.setdefault(chat_id, []).append(time.time())


def _refuse(chat_id: int) -> None:
    """Tell a stranger, politely and at most once per 10 minutes, that this bot is private."""
    now = time.time()
    with _guard_lock:
        if _refused.get(chat_id, 0) > now - REFUSAL_EVERY:
            return
        _refused[chat_id] = now
        if len(_refused) > 5000:
            _refused.clear()
    try:
        call("sendMessage", {"chat_id": chat_id, "text": REFUSAL}, retries_429=0)
    except Exception as exc:
        log.info("could not send refusal: %s", scrub(exc))


# ------------------------------------------------------------------ formatting helpers

def _abs_link(link: str | None) -> str:
    link = (link or "").strip()
    if link.startswith("/"):
        return config.self_url() + link
    return link


def _voice(text: str, persona_name: str, seed: str) -> str:
    """Section-marked text ('[due] ...') in the chat's voice. The uncle template keeps every fact line verbatim."""
    from . import persona

    if persona_name == "uncle":
        return persona.template_uncle(text, seed=seed)
    return persona.strip_markers(text)


def _sources_block(sources: list[dict[str, Any]]) -> str:
    lines = []
    for s in sources or []:
        link = _abs_link(s.get("link"))
        name = s.get("name") or s.get("doc") or "document"
        n = s.get("n")
        lines.append(f"[{n}] {name}" + (f": {link}" if link else "") if n else f"- {name}" + (f": {link}" if link else ""))
    return ("\n\nSources:\n" + "\n".join(lines)) if lines else ""


# ------------------------------------------------------------------ commands

def cmd_help(chat_id: int, arg: str) -> str:
    return HELP + (UNCLE_HELP_PS if chat_persona(chat_id) == "uncle" else "")


def cmd_due(chat_id: int, arg: str) -> str:
    from . import planner
    from .fmt import day, days_left, money

    today = date.today()
    rows = [d for d in planner.table(today=today, horizon_days=DUE_DAYS)
            if d.days_left <= DUE_DAYS and (d.days_left >= 0 or getattr(d, "overdue", False))]
    _save_state(chat_id, last_due=[{"key": d.key, "label": d.label, "date": d.date.isoformat()} for d in rows])
    if not rows:
        return _voice(f"[empty] Nothing is due in the next {DUE_DAYS} days.", chat_persona(chat_id), f"due{today}")
    lines = [f"[due] Due in the next {DUE_DAYS} days:"]
    for i, d in enumerate(rows, 1):
        amt = f" {money(d.amount, d.currency)}" if d.amount is not None else ""
        who = f" ({d.assignee})" if getattr(d, "assignee", None) else ""
        src = f" Source: {d.doc_name}" if d.doc_name else ""
        lines.append(f"{i}. {day(d.date)} ({days_left(d.days_left)}): {d.label}{amt}{who}.{src}")
    lines += ["", "Reply /done <n> when one is handled."]
    return _voice("\n".join(lines), chat_persona(chat_id), f"due{today}")


def cmd_done(chat_id: int, arg: str) -> str:
    from . import planner

    items = _state(chat_id).get("last_due") or []
    if not arg.strip().isdigit():
        return "Which one? Send /due first, then /done <n> (for example /done 2)."
    n = int(arg.strip())
    if not items:
        return "Send /due first, so I know which list you mean."
    if not 1 <= n <= len(items):
        return f"There is no item {n}; the last /due list had {len(items)}."
    it = items[n - 1]
    planner.set_state(it["key"], "done", note="marked done from Telegram")
    return f"Done: {it['label']} ({it['date']}). It's off the list."


def cmd_cancel(chat_id: int, arg: str) -> str:
    from . import digest
    from .fmt import day, days_left, money

    f = digest.facts()
    lines: list[str] = []

    def when(it: dict) -> str:
        return f"{day(date.fromisoformat(it['date']))} ({days_left(it['days_left'])})"

    def renews(it: dict) -> str:
        if not it.get("renews"):
            return ""
        amt = f" at {money(it['renew_amount'], it['renew_currency'])}" if it.get("renew_amount") else ""
        return f" Renews {day(date.fromisoformat(it['renews']))}{amt}."

    if f.get("cancel"):
        lines.append("[cancel] Cancel-by dates (notice deadlines):")
        lines += [f"- {when(it)}: {it['label']}.{renews(it)} Source: {it['doc']}" for it in f["cancel"]]
        lines.append("")
    if f.get("missed"):
        lines.append("[missed] Cancel-by dates that already passed (ask the vendor anyway):")
        lines += [f"- {when(it)}: {it['label']}.{renews(it)} Source: {it['doc']}" for it in f["missed"]]
        lines.append("")
    if f.get("recommend"):
        lines.append("[recommend] What I'd cancel or change:")
        lines += [digest._rec_line(r) for r in f["recommend"]]
        if f.get("potential_savings_yearly"):
            lines.append(f"Possible savings: about {money(f['potential_savings_yearly'], f['currency'])} a year.")
        lines.append("")
    if not lines:
        lines = [f"[empty] No cancel-by dates in the next {f.get('horizon_days', 45)} days and nothing to cancel."]
    else:
        lines.append("Send /letter <vendor> and I'll draft the cancellation.")
    return _voice("\n".join(lines).strip(), chat_persona(chat_id), f"cancel{f.get('today')}")


def cmd_digest(chat_id: int, arg: str) -> str:
    from . import digest

    p = chat_persona(chat_id)
    d = digest.latest(p)
    if not d or str(d.get("created_at", ""))[:10] != store.now()[:10]:
        d = digest.build(persona_name=p, deliver=False)
    return d["text"]


def cmd_alerts(chat_id: int, arg: str) -> str:
    from . import watch

    alerts = watch.open_alerts()
    if not alerts:
        return _voice("[empty] No open price alerts. The watched vendors kept their prices.", chat_persona(chat_id), "al")
    lines = ["[alerts] Price alerts:"] + [f"- {a['message']}" for a in alerts[:20]]
    return _voice("\n".join(lines), chat_persona(chat_id), "alerts")


def _uncle_or_normal(chat_id: int, set_to: str) -> str:
    _save_state(chat_id, persona=set_to)
    if set_to == "uncle":
        return "Uncle Oikos speaking. Same numbers, more opinions. Pass the gravy and ask me something."
    return "Back to the plain voice. Same facts, fewer opinions."


def cmd_uncle(chat_id: int, arg: str) -> str:
    return _uncle_or_normal(chat_id, "uncle")


def cmd_normal(chat_id: int, arg: str) -> str:
    return _uncle_or_normal(chat_id, "normal")


def _cancellable_docs(vendor_query: str) -> list[dict[str, Any]]:
    from . import ingest, letters
    from .fmt import norm_name, same_vendor

    q = norm_name(vendor_query)
    out = []
    for d in ingest.documents():
        x = d.get("x")
        if not x or d.get("status") != "ingested" or d.get("archived") or d.get("duplicate_of"):
            continue
        if x.doc_type not in letters.CANCELLABLE:
            continue
        name = norm_name(x.vendor or "")
        if same_vendor(vendor_query, x.vendor or "") or (q and len(q) >= 3 and q in name):
            out.append(d)
    return out


def cmd_letter(chat_id: int, arg: str) -> str | None:
    from . import letters

    vendor = arg.strip()
    if not vendor:
        return "Which vendor? For example: /letter Vantel Mobile"
    docs = _cancellable_docs(vendor)
    if not docs:
        return (f"I don't have a contract, subscription or policy from '{vendor[:60]}'. "
                "Check the spelling, or send me the document first.")
    vendors = sorted({d["x"].vendor for d in docs})
    if len(vendors) > 1:
        return "Which one did you mean? " + "; ".join(vendors[:8])
    doc = docs[0]                     # ingest.documents() is newest first
    _action(chat_id, "upload_document")
    persona_name = chat_persona(chat_id)
    letter = letters.draft(doc["id"], kind="cancel", persona=persona_name)
    lid = None
    try:
        lid = letters.save(letter)
    except Exception as exc:
        log.warning("could not save the letter draft: %s", scrub(exc))
    slug = re.sub(r"[^a-z0-9]+", "-", (letter.get("vendor") or "letter").lower()).strip("-") or "letter"
    fc = letter.get("fact_check") or {}
    cap = [f"Cancellation letter for {letter['vendor']} ({letter['doc_name']})."]
    cap.append("Fact check passed." if fc.get("ok") else "Fact check found a problem: open it in Oikos before sending.")
    if letter.get("to_email"):
        cap.append(f"Send to: {letter['to_email']}")
    cap += letter.get("warnings") or []
    if lid:
        cap.append(f"Saved as draft #{lid}: {config.self_url()}/letters/{lid}")
    if letter.get("ps"):
        cap.append(letter["ps"])
    send_document(chat_id, f"oikos-cancel-{slug}.txt", letters.text_file(letter).encode("utf-8"), "\n".join(cap))
    return None


COMMANDS: dict[str, Callable[[int, str], str | None]] = {
    "help": cmd_help, "due": cmd_due, "done": cmd_done, "cancel": cmd_cancel, "digest": cmd_digest,
    "alerts": cmd_alerts, "uncle": cmd_uncle, "normal": cmd_normal, "letter": cmd_letter,
}


# ------------------------------------------------------------------ free text questions

def _agent_module() -> Any | None:
    """oikos.agent (built separately) if it exists and has run(); otherwise None."""
    try:
        if importlib.util.find_spec("oikos.agent") is None:
            return None
        mod = importlib.import_module("oikos.agent")
        return mod if callable(getattr(mod, "run", None)) else None
    except Exception as exc:
        log.warning("oikos.agent is present but failed to import: %s", scrub(exc))
        return None


def answer(chat_id: int, question: str) -> str:
    from . import ask

    persona_name = chat_persona(chat_id)
    st = _state(chat_id)
    history = list(st.get("history") or [])
    result: dict[str, Any] | None = None
    agent = _agent_module()
    if agent is not None:
        try:
            out = agent.run(question, persona_name, history)
            if isinstance(out, str):
                result = {"answer": out, "sources": []}
            elif isinstance(out, dict) and (out.get("answer") or out.get("text")):
                result = {"answer": out.get("answer") or out.get("text"), "sources": out.get("sources") or []}
        except Exception:
            log.exception("agent.run failed; falling back to ask.ask")
    if result is None:
        result = ask.ask(question, persona_name=persona_name)
    text = str(result.get("answer") or ask.NO_ANSWER).strip()
    history += [{"role": "user", "content": question[:1000]}, {"role": "assistant", "content": text[:2000]}]
    _save_state(chat_id, history=history)
    return text + _sources_block(result.get("sources") or [])


# ------------------------------------------------------------------ document capture

MAGIC = {".pdf": (b"%PDF",), ".png": (b"\x89PNG\r\n\x1a\n",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",)}
MIME_EXT = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
            "text/plain": ".txt", "text/markdown": ".md"}
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")


def _content_ok(ext: str, data: bytes) -> bool:
    if not data:
        return False
    if ext in MAGIC:
        return data.startswith(MAGIC[ext])
    if ext == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext in (".txt", ".md"):
        try:
            data.decode("utf-8")
            return b"\x00" not in data[:4096]
        except UnicodeDecodeError:
            return False
    return False


def _safe_name(raw: str, ext: str) -> str:
    stem = Path((raw or "").replace("\\", "/").split("/")[-1]).stem
    stem = re.sub(r"[^\w.\-]+", "_", stem).strip(" ._")[:80] or "document"   # no spaces: links stay clean
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"telegram-{stamp}-{stem}{ext}"


def download_file(file_id: str, size_hint: int | None = None) -> bytes:
    """getFile + download, refusing anything over 20 MB (the Bot API limit)."""
    if size_hint and size_hint > MAX_FILE_BYTES:
        raise ValueError("too large")
    info = call("getFile", {"file_id": file_id}, timeout=30)
    if int(info.get("file_size") or 0) > MAX_FILE_BYTES:
        raise ValueError("too large")
    path = info.get("file_path")
    if not path:
        raise ValueError("Telegram returned no file path")
    url = f"{api_base()}/file/bot{_token()}/{path}"
    buf = bytearray()
    try:
        with httpx.stream("GET", url, timeout=120) as r:
            if r.status_code != 200:
                raise TelegramError(r.status_code, "file download failed")
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_FILE_BYTES:
                    raise ValueError("too large")
    except httpx.HTTPError as exc:
        raise TelegramNetworkError(scrub(exc)) from None
    return bytes(buf)


def _store_file(name: str, data: bytes) -> tuple[str, str, str]:
    """Save into the Box inbox when the connector is on, else the local uploads folder.

    Returns (source, source_id, where) so the document row can be found after ingest.poll()."""
    from . import box

    src = box.primary_source()
    if isinstance(src, box.BoxSource):
        try:
            rf = src.upload(name, data)
            return "box", rf.source_id, "your Box inbox"
        except Exception as exc:
            store.event("error", f"Box upload from Telegram failed for {name}, keeping it locally: {scrub(exc)}")
    d = box.uploads_source().dir
    p = d / name
    i = 2
    while p.exists():
        p = d / f"{Path(name).stem} ({i}){Path(name).suffix}"
        i += 1
    p.write_bytes(data)
    return "upload", p.name, "Oikos's local uploads folder"


def _describe_doc(doc_id: str, name: str, where: str, is_image: bool) -> str:
    from . import extract
    from .fmt import day, money

    r = store.one("SELECT * FROM documents WHERE id=?", (doc_id,))
    if not r:
        return f"Saved {name} to {where}. It's queued; I'll read it on the next inbox check."
    if r["status"] == "duplicate":
        orig = store.one("SELECT name FROM documents WHERE id=?", (r["duplicate_of"],)) if r["duplicate_of"] else None
        return f"I already have this exact file{' (' + orig['name'] + ')' if orig else ''}. Nothing new to read."
    if r["status"] == "error":
        err = scrub(r["error"] or "unknown error")
        if is_image:
            hint = "" if config.get("ollama.vision_model") else (
                " To read photos, set ollama.vision_model (for example llama3.2-vision) on the Settings page "
                "or in config/oikos.json, or install tesseract on the Sprite.")
            return (f"I stored the photo as {name} in {where}, but I couldn't read it ({err[:160]}).{hint} "
                    "A PDF with a text layer always works.")
        return f"I stored {name} in {where}, but couldn't read it: {err[:200]}"
    x = extract.Extraction.model_validate_json(r["extraction"]) if r["extraction"] else None
    if not x:
        return f"Saved {name} to {where}."
    lines = [f"Filed {name} in {where}.", f"Type: {x.doc_type}", f"Vendor: {x.vendor or 'unknown'}"]
    if x.item:
        lines.append(f"About: {x.item}")
    if x.amount.value is not None:
        per = {"monthly": " a month", "yearly": " a year"}.get(x.period, "")
        lines.append(f"Amount: {money(x.amount.value, x.amount.currency)}{per}")
    dt = x.dates
    for label, v in (("Issued", dt.issued), ("Due", dt.due), ("Renews", dt.renewal), ("Ends", dt.end),
                     ("Warranty ends", dt.warranty_end), ("Cancel by", dt.notice_deadline)):
        if v:
            lines.append(f"{label}: {day(v)}")
    if x.auto_renew:
        lines.append("Auto-renews: yes")
    if r["needs_review"]:
        try:
            reasons = json.loads(r["review_reasons"] or "[]")
        except ValueError:
            reasons = []
        why = "; ".join(str(x_) for x_ in reasons[:3])
        lines.append("Needs review" + (f": {why}" if why else "") + ". Check it in Oikos.")
    link = _abs_link(r["link"])
    if link:
        lines.append(f"File: {link}")
    return "\n".join(lines)


def handle_file(chat_id: int, msg: dict[str, Any]) -> str:
    from . import ingest

    if msg.get("photo"):
        sizes = [p for p in msg["photo"] if int(p.get("file_size") or 0) <= MAX_FILE_BYTES]
        if not sizes:
            return "That photo is larger than 20 MB, the most Telegram lets a bot download."
        best = max(sizes, key=lambda p: (int(p.get("width", 0)) * int(p.get("height", 0)), int(p.get("file_size") or 0)))
        file_id, size, ext, raw_name = best["file_id"], best.get("file_size"), ".jpg", "photo"
    else:
        doc = msg["document"]
        raw_name = doc.get("file_name") or "document"
        ext = Path(raw_name).suffix.lower() or MIME_EXT.get(doc.get("mime_type") or "", "")
        if ext == ".jpeg":
            ext = ".jpg"
        from .box import SUPPORTED

        if ext not in SUPPORTED:
            return f"I can read PDF, PNG, JPG, WEBP, TXT and MD files, not {ext or 'this file type'}."
        file_id, size = doc["file_id"], doc.get("file_size")
    if size and int(size) > MAX_FILE_BYTES:
        return "That file is larger than 20 MB, the most Telegram lets a bot download. Upload it in the web UI instead."
    _action(chat_id, "typing")
    try:
        data = download_file(file_id, int(size or 0) or None)
    except ValueError as exc:
        if "too large" in str(exc):
            return "That file is larger than 20 MB, the most Telegram lets a bot download."
        return f"I couldn't download that file: {scrub(exc)[:200]}"
    except Exception as exc:
        log.warning("Telegram download failed: %s", scrub(exc))
        return "I couldn't download that file from Telegram. Try again in a minute."
    if not _content_ok(ext, data):
        return f"That doesn't look like a real {ext} file, so I didn't keep it."
    name = _safe_name(raw_name, ext)
    source, source_id, where = _store_file(name, data)
    store.event("upload", f"Telegram: saved {name} to {source}")
    try:
        ingest.poll()
    except Exception as exc:
        log.exception("ingest after Telegram upload failed")
        return f"Saved {name} to {where}, but reading it failed: {scrub(exc)[:200]}. I'll retry on the next check."
    doc_id = ingest.doc_id_for(source, source_id)
    return _describe_doc(doc_id, name, where, ext in IMAGE_EXT)


# ------------------------------------------------------------------ update dispatch

_COMMAND_RX = re.compile(r"^/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]{3,64}))?(?:\s+(.*))?$", re.S)


def _reply(chat_id: int, text: str | None) -> None:
    if text:
        send_message(chat_id, text)


def _handle_start(chat: dict[str, Any], arg: str) -> None:
    chat_id = int(chat["id"])
    if is_allowed(chat_id):
        _reply(chat_id, "This chat is already paired with Oikos.\n\n" + cmd_help(chat_id, ""))
        return
    code = arg.strip()
    if not code:
        _refuse(chat_id)
        return
    if _too_many_fails(chat_id):
        log.warning("Telegram pairing: too many failed attempts from chat %s", chat_id)
        return
    if _redeem(code):
        pair_chat(chat)
        _reply(chat_id, "Paired. This chat can now talk to Oikos.\n\n" + HELP)
        return
    _note_fail(chat_id)
    store.event("telegram", f"failed Telegram pairing attempt from chat {chat_id}")
    _reply(chat_id, "That pairing code is wrong or expired. Create a new one in Oikos and try again.")


def handle_update(update: dict[str, Any]) -> None:
    """Process one Bot API update (from getUpdates or the webhook). Never raises."""
    try:
        _handle(update)
    except Exception as exc:
        log.error("Telegram update %s failed: %s", update.get("update_id"), scrub(exc))
        chat_id = ((update.get("message") or {}).get("chat") or {}).get("id")
        if chat_id is not None and is_allowed(int(chat_id)):
            try:
                send_message(int(chat_id), "Something went wrong on my side. Try again in a minute.")
            except Exception:
                pass


def _handle(update: dict[str, Any]) -> None:
    msg = update.get("message")
    if not isinstance(msg, dict):
        return                              # edits, channel posts, callbacks: ignored
    chat = msg.get("chat") or {}
    if "id" not in chat:
        return
    chat_id = int(chat["id"])
    text = (msg.get("text") or "").strip()
    m = _COMMAND_RX.match(text) if text.startswith("/") else None
    if m and m.group(1).lower() == "start":
        _handle_start(chat, m.group(3) or "")
        return
    if not is_allowed(chat_id):
        _refuse(chat_id)
        return
    if m:
        name, arg = m.group(1).lower(), (m.group(3) or "").strip()
        fn = COMMANDS.get(name)
        if fn is None:
            _reply(chat_id, f"I don't know /{name}. " + "Send /help for what I can do.")
            return
        if name in ("cancel", "digest", "letter"):
            _action(chat_id)
        _reply(chat_id, fn(chat_id, arg))
        return
    if msg.get("photo") or msg.get("document"):
        _reply(chat_id, handle_file(chat_id, msg))
        return
    if text:
        _action(chat_id)
        _reply(chat_id, answer(chat_id, text[:1000]))
        return
    _reply(chat_id, "Send me a question, a command (/help), or a photo or PDF of a document.")


def handle_webhook_update(update: dict[str, Any]) -> None:
    """Webhook entry: drops a redelivered update (Telegram retries on slow replies), then handles it."""
    uid = update.get("update_id")
    if isinstance(uid, int):
        with _kv_lock:
            last = store.kv_get(LAST_WEBHOOK_UPDATE_KV, 0) or 0
            if uid <= int(last):
                return
            store.kv_set(LAST_WEBHOOK_UPDATE_KV, uid)
    handle_update(update)


def verify_webhook(header_value: str | None) -> bool:
    secret = os.environ.get(SECRET_ENV) or ""
    if not secret or not header_value:
        return False
    return hmac.compare_digest(secret.encode(), header_value.encode())


def set_webhook(url: str | None = None) -> dict[str, Any]:
    """Register this Sprite's /telegram/webhook with Telegram (needs a public https URL and the secret)."""
    secret = os.environ.get(SECRET_ENV)
    if not secret:
        raise RuntimeError(f"set {SECRET_ENV} first")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
        raise RuntimeError(f"{SECRET_ENV} may only use A-Z, a-z, 0-9, _ and - (1-256 characters)")
    url = url or f"{config.self_url()}/telegram/webhook"
    if not url.startswith("https://"):
        raise RuntimeError(f"Telegram webhooks need a public https URL (got {url}); set OIKOS_PUBLIC_URL")
    call("setWebhook", {"url": url, "secret_token": secret, "allowed_updates": ["message"],
                        "drop_pending_updates": False})
    return {"url": url}


# ------------------------------------------------------------------ long polling

_thread: threading.Thread | None = None
_stop = threading.Event()
_status: dict[str, Any] = {"running": False, "last_ok": None, "last_error": None, "updates": 0, "conflict": False}


def _poll_loop() -> None:
    backoff = 1.0
    conflict_logged = False
    _status.update(running=True, last_error=None)
    log.info("Telegram long polling started")
    with httpx.Client() as client:
        while not _stop.is_set():
            offset = store.kv_get(OFFSET_KV)
            params: dict[str, Any] = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message"]}
            if offset:
                params["offset"] = int(offset)
            try:
                updates = call("getUpdates", params, timeout=POLL_TIMEOUT + 15, retries_429=0, client=client) or []
            except TelegramError as exc:
                _status["last_error"] = exc.description
                if exc.code == 429:
                    wait = min(float(exc.retry_after or 5), 300.0)
                    log.warning("Telegram rate limit on getUpdates; waiting %.0fs", wait)
                elif exc.code == 409:
                    _status["conflict"] = True
                    if not conflict_logged:
                        log.error("Telegram 409 Conflict: %s. Either a webhook is set for this bot (polling and "
                                  "webhooks can't run together; set OIKOS_TELEGRAM_MODE=webhook, or call deleteWebhook "
                                  "to go back to polling) or another Oikos instance is polling the same token. "
                                  "Retrying every %.0fs.", exc.description, CONFLICT_WAIT)
                        conflict_logged = True
                    wait = CONFLICT_WAIT
                elif exc.code in (401, 404):
                    log.error("Telegram rejected the bot token (HTTP %s). Check %s; retrying in 5 minutes.",
                              exc.code, TOKEN_ENV)
                    wait = 300.0
                else:
                    log.warning("Telegram getUpdates failed: %s", exc)
                    wait = min(backoff, 60.0)
                    backoff = min(backoff * 2, 60.0)
                _stop.wait(wait)
                continue
            except Exception as exc:          # network trouble: back off exponentially with jitter
                wait = min(backoff, 60.0) * (0.8 + 0.4 * random.random())
                _status["last_error"] = scrub(exc)
                log.warning("Telegram polling network error (%s); retrying in %.0fs", scrub(exc), wait)
                backoff = min(backoff * 2, 60.0)
                _stop.wait(wait)
                continue
            backoff = 1.0
            conflict_logged = False
            _status.update(last_ok=store.now(), last_error=None, conflict=False)
            for u in updates:
                uid = u.get("update_id")
                if isinstance(uid, int):
                    store.kv_set(OFFSET_KV, uid + 1)      # commit first: a poisonous update is never replayed
                _status["updates"] += 1
                handle_update(u)
    _status["running"] = False
    log.info("Telegram long polling stopped")


def start() -> bool:
    """Start the bot for the configured mode. Polling: a daemon thread (idempotent). Returns True if polling."""
    global _thread
    if not _token():
        return False
    m = mode()
    if m == "off":
        return False
    if m == "webhook":
        def _register() -> None:
            try:
                info = set_webhook()
                log.info("Telegram webhook registered at %s", info["url"])
            except Exception as exc:
                _status["last_error"] = scrub(exc)
                log.warning("Telegram webhook not registered: %s", scrub(exc))
        threading.Thread(target=_register, name="oikos-telegram-webhook", daemon=True).start()
        return False
    if _thread and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_poll_loop, name="oikos-telegram", daemon=True)
    _thread.start()
    return True


def stop(timeout: float = 2.0) -> None:
    _stop.set()
    if _thread:
        _thread.join(timeout)


# ------------------------------------------------------------------ push

def notify(text: str) -> int:
    """Send a message to every allowed chat (env list + paired). Returns how many chats got it."""
    if not _token() or not text.strip():
        return 0
    sent = 0
    for chat_id in all_chats():
        try:
            send_message(chat_id, text)
            sent += 1
        except Exception as exc:
            log.warning("Telegram notify to %s failed: %s", chat_id, scrub(exc))
            store.event("error", f"Telegram notify to chat {chat_id} failed: {scrub(exc)}")
    return sent


def register_jobs(scheduler: Any) -> None:
    """No extra jobs: the weekly digest already sends (digest.channel=telegram), polling is its own thread."""
    return None


def status() -> dict[str, Any]:
    me = get_me() if _token() else None
    env = sorted(env_chats())
    return {
        "configured": bool(_token()), "mode": mode() if _token() else "off",
        "webhook_secret_set": bool(os.environ.get(SECRET_ENV)),
        "bot": {"username": me.get("username"), "name": me.get("first_name"), "id": me.get("id")} if me else None,
        "bot_error": _me_cache.get("error"),
        "polling": bool(_thread and _thread.is_alive()), "last_ok": _status.get("last_ok"),
        "last_error": _status.get("last_error"), "conflict": _status.get("conflict"),
        "updates": _status.get("updates"), "env_chats": env,
        "paired": [c for c in paired_chats() if int(c["chat_id"]) not in env],
        "pending_codes": pending_codes() if _token() else 0, "api_base_custom": api_base() != "https://api.telegram.org",
        "webhook_url": f"{config.self_url()}/telegram/webhook",
    }
