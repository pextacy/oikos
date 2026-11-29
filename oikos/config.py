"""Non-secret settings from config/oikos.json. Secrets never live here."""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("OIKOS_CONFIG", ROOT / "config" / "oikos.json"))


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        cfg = json.load(fh)
    # Non-secret runtime overrides, handy on a Sprite (e.g. OIKOS_PUBLIC_URL=https://oikos-x.sprites.app).
    if os.environ.get("OIKOS_PUBLIC_URL"):
        cfg["public_url"] = os.environ["OIKOS_PUBLIC_URL"].rstrip("/")
    if os.environ.get("OIKOS_PERSONA"):
        cfg["persona"] = os.environ["OIKOS_PERSONA"]
    if os.environ.get("OIKOS_PORT"):
        cfg["port"] = int(os.environ["OIKOS_PORT"])
    for name in ("box", "ollama", "pinecone", "apify"):
        env = os.environ.get(f"OIKOS_{name.upper()}_MODE")
        if env:
            cfg[name]["mode"] = env
    return cfg


# Settings edited in the UI (feature: settings page) live in <data_dir>/settings.json as dotted keys.
# They overlay config/oikos.json. Only whitelisted, non-secret keys can be set this way.
SETTABLE = {
    "persona": str, "poll_minutes": int, "review_confidence": float,
    "locale.country": str, "locale.home_currency": str, "locale.date_order": str, "locale.week_start": str,
    "digest.day": str, "digest.hour": int, "digest.channel": str, "digest.horizon_days": int,
    "reminders.enabled": bool, "reminders.days": list, "reminders.hour": int,
    "household.name": str, "household.address": str,
    "insights.anomaly_pct": float,
}
_overlay_cache: dict[str, Any] = {"mtime": None, "data": {}}


def _settings_path() -> Path:
    base = load().get("data_dir", "data")
    p = Path(base)
    return (p if p.is_absolute() else ROOT / p) / "settings.json"


def overlay() -> dict[str, Any]:
    p = _settings_path()
    try:
        mtime = p.stat().st_mtime
    except FileNotFoundError:
        _overlay_cache.update(mtime=None, data={})
        return {}
    if _overlay_cache["mtime"] != mtime:
        try:
            _overlay_cache.update(mtime=mtime, data=json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            _overlay_cache.update(mtime=mtime, data={})
    return _overlay_cache["data"]


def coerce(key: str, value: Any) -> Any:
    kind = SETTABLE[key]
    if kind is bool:
        return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    if kind is list:
        if isinstance(value, list):
            return [int(v) for v in value]
        return [int(v) for v in str(value).replace(" ", "").split(",") if v.strip().lstrip("-").isdigit()]
    return kind(value)


def save_settings(values: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist UI settings. Unknown keys are rejected; empty strings clear a key."""
    data = dict(overlay())
    for key, value in values.items():
        if key not in SETTABLE:
            raise KeyError(f"setting '{key}' cannot be changed from the UI")
        if value is None or value == "":
            data.pop(key, None)
            continue
        data[key] = coerce(key, value)
    if "digest.day" in data and data["digest.day"] not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        raise ValueError("digest.day must be mon..sun")
    if "digest.channel" in data and data["digest.channel"] not in ("web", "telegram", "email", "webhook"):
        raise ValueError("digest.channel must be web, telegram, email or webhook")
    if "locale.country" in data:
        data["locale.country"] = data["locale.country"].strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", data["locale.country"]):
            raise ValueError("locale.country must be a 2-letter ISO 3166 code, e.g. US, DE, JP")
    if "locale.home_currency" in data:
        data["locale.home_currency"] = data["locale.home_currency"].strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", data["locale.home_currency"]):
            raise ValueError("locale.home_currency must be a 3-letter ISO 4217 code, e.g. USD, EUR, JPY")
    if "locale.date_order" in data:
        data["locale.date_order"] = data["locale.date_order"].strip().upper()
        if data["locale.date_order"] not in ("AUTO", "DMY", "MDY", "YMD"):
            raise ValueError("locale.date_order must be auto, DMY, MDY or YMD")
        if data["locale.date_order"] == "AUTO":
            data.pop("locale.date_order")
    if "locale.week_start" in data:
        data["locale.week_start"] = data["locale.week_start"].strip().lower()[:3]
        if data["locale.week_start"] not in ("mon", "sun", "sat"):
            raise ValueError("locale.week_start must be mon, sun or sat")
    if "digest.hour" in data and not 0 <= data["digest.hour"] <= 23:
        raise ValueError("digest.hour must be 0-23")
    p = _settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    _overlay_cache["mtime"] = None
    return data


def get(path: str, default: Any = None) -> Any:
    if path in SETTABLE:
        ov = overlay()
        if path in ov:
            return ov[path]
    node: Any = load()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def data_dir() -> Path:
    p = Path(get("data_dir", "data"))
    if not p.is_absolute():
        p = ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def resolve_path(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else ROOT / path


def self_url() -> str:
    return str(get("public_url", "http://127.0.0.1:8080")).rstrip("/")
