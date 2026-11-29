"""Household-side metadata on documents: corrections, tags, notes, archive, review, duplicates, categories.

The extractor's own answer is kept in `documents.raw_extraction`. `documents.extraction` is always
the *effective* answer: raw + the household's corrections (`documents.overrides`). Every re-read
re-applies the corrections, so fixing a wrong date once is enough.
"""

from __future__ import annotations

import json
import re
from typing import Any

from . import extract, featdb as fdb, fmt, store
from . import locale as loc

CATEGORIES = ["streaming", "music", "internet & phone", "utilities", "insurance", "housing", "fitness",
              "electronics & appliances", "other"]

# Fields a person can correct from the document page (dotted paths into the Extraction model).
EDITABLE = ["doc_type", "vendor", "item", "amount.value", "amount.currency", "period", "dates.issued", "dates.due",
            "dates.renewal", "dates.end", "dates.warranty_end", "auto_renew", "notice_period_days"]


# ------------------------------------------------------------------ categories

# Rules run on locale.fold()ed text (lower case, no accents), with keywords in several languages, so
# "Stromrechnung", "électricité", "seguro de hogar" and "abbonamento palestra" all land correctly.
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("music", re.compile(r"\b(music|musik|musique|musica|muziek|tune|songs?|playlist|audio|podcast|hor(?:buch|book))", re.I)),
    ("streaming", re.compile(r"stream|films?|filme?|movies?|series|serien|cinema|kino|\btv\b|television|fernsehen|"
                             r"watch|peliculas?|video on demand|vod\b", re.I)),
    ("internet & phone", re.compile(r"fib(?:er|re|ra)|glasfaser|broadband|breitband|internet|mbps|gbit|dsl\b|mobile|"
                                    r"mobil|movil|cellulare|phone|telefon|telephone|telefono|5g|4g|lte|sim\b|cellular|"
                                    r"handy|forfait", re.I)),
    ("utilities", re.compile(r"energy|energie|energia|electric|strom|electricite|electricidad|elettricita|kwh|\bgas\b|"
                             r"\bgaz\b|water|wasser|\beau\b|\bagua\b|acqua|utility|utilities|heating|heizung|"
                             r"chauffage|calefaccion|fernwarme|district heat", re.I)),
    ("insurance", re.compile(r"insurance|insurer|versicherung|assurance|seguro|assicurazion|verzekering|premium|"
                             r"policyholder|versicherungsnehmer|assure|coverage", re.I)),
    ("housing", re.compile(r"lease|rent|tenancy|landlord|apartment|flat\b|mortgage|property|miete|mietvertrag|vermieter|"
                           r"wohnung|loyer|bail\b|bailleur|alquiler|arrendamiento|arrendador|affitto|locazione|huur|"
                           r"hypothek|hypotheque|hipoteca|mutuo", re.I)),
    ("fitness", re.compile(r"\bgym\b|fitness|yoga|pilates|workout|sport|gimnasio|palestra|salle de sport|studio", re.I)),
    ("electronics & appliances", re.compile(r"laptop|notebook|dishwasher|geschirrspuler|lave-vaisselle|lavavajillas|"
                                            r"fridge|refrigerator|kuhlschrank|refrigerateur|washer|washing machine|"
                                            r"waschmaschine|lave-linge|lavadora|appliance|computer|ordinateur|"
                                            r"electronics|elektronik|warranty|garantie|garantia|garanzia", re.I)),
]


def categorize(x: extract.Extraction, text: str = "") -> str:
    """Spending category from the structured fields first, then the opening of the text (any language)."""
    if x.doc_type == "policy":
        return "insurance"
    hay_fields = loc.fold(f"{x.vendor} {x.item}")
    hay_text = loc.fold((text or "")[:800])
    for hay in (hay_fields, hay_text):
        for cat, rx in _RULES:
            if x.doc_type == "warranty" and cat != "electronics & appliances":
                continue
            if rx.search(hay):
                return cat
    return "electronics & appliances" if x.doc_type == "warranty" else "other"


# ------------------------------------------------------------------ corrections

def _set_path(d: dict[str, Any], path: str, value: Any) -> None:
    node = d
    parts = path.split(".")
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value


def apply_overrides(x: extract.Extraction, overrides: dict[str, Any]) -> extract.Extraction:
    if not overrides:
        return x
    data = x.model_dump(mode="json")
    for path, value in overrides.items():
        if path in EDITABLE:
            _set_path(data, path, value)
    data.get("dates", {}).pop("notice_deadline", None)
    y = extract.Extraction.model_validate(data)
    return extract.compute_notice_deadline(y)


def _parse_date(v: Any):
    import inspect

    params = inspect.signature(extract.parse_date).parameters
    if "dayfirst" in params:
        return extract.parse_date(v, dayfirst=_dayfirst())
    if "order" in params:
        o = loc.configured_date_order()
        return extract.parse_date(v, order=None if o == "auto" else o)
    return extract.parse_date(v)


def _dayfirst() -> bool | None:
    order = loc.configured_date_order()
    if order == "auto":
        p = loc.profile()
        order = (p.date_order if p else None) or "auto"
    return {"DMY": True, "MDY": False}.get(order)


def clean_override_value(path: str, value: Any) -> Any:
    """Normalise a form value; raises ValueError when it can't be understood."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    v = value.strip() if isinstance(value, str) else value
    if path.startswith("dates."):
        # ISO first (what the date picker sends), then any spelling the extractor understands,
        # honouring the household's date order for ambiguous 03/04/2026.
        d = _parse_date(v)
        if d is None:
            raise ValueError(f"{path}: '{value}' is not a date (use YYYY-MM-DD)")
        return d.isoformat()
    if path == "amount.value":
        # Any spelling: "1,284.00", "1.284,00", "9,99 €", "CHF 12.50", "¥1200".
        found = fmt.find_money(str(v))
        n = found[0][1] if found else fmt.parse_number(re.sub(r"[^\d.,\s-]", "", str(v)))
        if n is None:
            raise ValueError(f"amount: '{value}' is not a number")
        if n < 0:
            raise ValueError("amount can't be negative")
        return n
    if path == "amount.currency":
        code = fmt.SYMBOL_TO_CODE.get(str(v).strip(), str(v).strip().upper())
        if not re.fullmatch(r"[A-Z]{3}", code):
            raise ValueError(f"currency: '{value}' is not an ISO 4217 code (e.g. USD, EUR, JPY, CHF)")
        return code
    if path == "notice_period_days":
        if not str(v).isdigit():
            raise ValueError("notice period must be a whole number of days")
        return int(v)
    if path == "auto_renew":
        low = str(v).lower()
        if low in ("yes", "true", "1", "on"):
            return True
        if low in ("no", "false", "0", "off"):
            return False
        return None
    if path == "doc_type" and v not in ("bill", "contract", "warranty", "policy", "subscription", "other"):
        raise ValueError(f"unknown document type '{v}'")
    if path == "period" and v not in ("monthly", "yearly", "once", "unknown"):
        raise ValueError(f"unknown period '{v}'")
    return v


def get_row(doc_id: str) -> dict[str, Any]:
    r = fdb.one("SELECT * FROM documents WHERE id=?", (doc_id,))
    if not r:
        raise KeyError(doc_id)
    return dict(r)


def overrides_of(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row.get("overrides") or "{}")


def set_overrides(doc_id: str, values: dict[str, Any]) -> dict[str, Any]:
    """Merge corrections (None/empty clears one) and refresh everything derived from the document."""
    row = get_row(doc_id)
    ov = overrides_of(row)
    for path, raw in values.items():
        if path != "category" and path not in EDITABLE:
            raise KeyError(f"'{path}' is not an editable field")
        if path == "category":
            v = (raw or "").strip()
            if v and v not in CATEGORIES:
                raise ValueError(f"unknown category '{v}'")
        else:
            v = clean_override_value(path, raw)
        if v is None or v == "":
            ov.pop(path, None)
        else:
            ov[path] = v
    fdb.run("UPDATE documents SET overrides=? WHERE id=?", (json.dumps(ov, sort_keys=True), doc_id))
    refresh(doc_id)
    store.event("correct", f"{row['name']}: corrected {', '.join(sorted(values)) or 'nothing'}")
    return ov


def effective_changes(doc_id: str) -> list[dict[str, Any]]:
    """For the doc page: which fields differ from what the extractor read."""
    row = get_row(doc_id)
    ov = overrides_of(row)
    raw = row.get("raw_extraction") or row.get("extraction")
    if not raw:
        return []
    x = extract.Extraction.model_validate_json(raw).model_dump(mode="json")
    out = []
    for path, val in sorted(ov.items()):
        node: Any = x
        for p in path.split("."):
            node = node.get(p) if isinstance(node, dict) else None
        out.append({"field": path, "read": node if path != "category" else None, "now": val})
    return out


def refresh(doc_id: str, reindex: bool = True) -> None:
    """Recompute effective extraction, category, review state, duplicates, obligations and memory."""
    from . import ingest, obligations, vectors  # local import: ingest imports this module

    row = get_row(doc_id)
    raw = row.get("raw_extraction") or row.get("extraction")
    if not raw:
        return
    ov = overrides_of(row)
    x = apply_overrides(extract.Extraction.model_validate_json(raw), ov)
    category = ov.get("category") or categorize(x, row.get("text") or "")
    dup = find_duplicate(doc_id, row.get("sha256") or "")
    reasons = extract.review_reasons(x)
    if ov:
        # A person has looked at this document and fixed it; low model confidence no longer matters.
        reasons = [r for r in reasons if not r.startswith("low confidence")]
    if dup:
        reasons.append(f"possible duplicate of {dup['name']}")
    needs = int(bool(reasons) and not row.get("reviewed"))
    fdb.run("""UPDATE documents SET extraction=?, category=?, duplicate_of=?, needs_review=?, review_reasons=?
                 WHERE id=?""", (x.model_dump_json(), category, dup["id"] if dup else None, needs,
                                  json.dumps(reasons), doc_id))
    obligations.replace_for(doc_id, x)
    if reindex and row.get("text"):
        meta = {"name": row["name"], "link": row["link"], "source": row["source"], "doc_type": x.doc_type,
                "vendor": x.vendor, "item": x.item, "category": category, "header": ingest.header_for(row["name"], x)}
        backend = vectors.index_document(doc_id, row["text"], meta)
        fdb.run("UPDATE documents SET indexed=? WHERE id=?", (backend, doc_id))


# ------------------------------------------------------------------ duplicates

def find_duplicate(doc_id: str, sha: str) -> dict[str, Any] | None:
    """The earliest *other* document with identical bytes (same PDF uploaded twice, or in Box and uploads)."""
    if not sha:
        return None
    r = fdb.one("""SELECT id, name FROM documents WHERE sha256=? AND id != ? AND status='ingested'
                     AND (duplicate_of IS NULL OR duplicate_of != ?) ORDER BY ingested_at, id LIMIT 1""",
                  (sha, doc_id, doc_id))
    return dict(r) if r else None


# ------------------------------------------------------------------ review, tags, notes, archive

def mark_reviewed(doc_id: str, reviewed: bool = True) -> None:
    row = get_row(doc_id)
    reasons = json.loads(row.get("review_reasons") or "[]")
    fdb.run("UPDATE documents SET reviewed=?, needs_review=? WHERE id=?",
              (int(reviewed), int(bool(reasons) and not reviewed), doc_id))
    store.event("review", f"{row['name']}: {'marked as checked' if reviewed else 'back to needs review'}")


def normalise_tag(t: str) -> str:
    return re.sub(r"[^\w &-]", "", t.strip().lower())[:30].strip()


def tags_of(row: dict[str, Any]) -> list[str]:
    return json.loads(row.get("tags") or "[]")


def set_tags(doc_id: str, tags: list[str]) -> list[str]:
    clean = sorted({normalise_tag(t) for t in tags if normalise_tag(t)})
    get_row(doc_id)
    fdb.run("UPDATE documents SET tags=? WHERE id=?", (json.dumps(clean), doc_id))
    return clean


def add_tag(doc_id: str, tag: str) -> list[str]:
    return set_tags(doc_id, tags_of(get_row(doc_id)) + [tag])


def remove_tag(doc_id: str, tag: str) -> list[str]:
    t = normalise_tag(tag)
    return set_tags(doc_id, [x for x in tags_of(get_row(doc_id)) if x != t])


def all_tags() -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for r in fdb.q("SELECT tags FROM documents WHERE tags IS NOT NULL"):
        for t in json.loads(r["tags"] or "[]"):
            counts[t] = counts.get(t, 0) + 1
    return sorted(counts.items())


def set_notes(doc_id: str, notes: str) -> None:
    get_row(doc_id)
    fdb.run("UPDATE documents SET notes=? WHERE id=?", ((notes or "").strip()[:5000] or None, doc_id))


def set_archived(doc_id: str, archived: bool = True) -> None:
    row = get_row(doc_id)
    fdb.run("UPDATE documents SET archived=? WHERE id=?", (int(archived), doc_id))
    store.event("archive", f"{row['name']}: {'archived' if archived else 'restored'}")


# ------------------------------------------------------------------ search

def search(rows: list[dict[str, Any]], q: str = "", doc_type: str = "", tag: str = "", category: str = "",
           show: str = "active") -> list[dict[str, Any]]:
    """Filter the document list. `show` is active | archived | review | all."""
    words = [w for w in re.split(r"\s+", q.lower().strip()) if w]
    out = []
    for d in rows:
        if show == "active" and d.get("archived"):
            continue
        if show == "archived" and not d.get("archived"):
            continue
        if show == "review" and not d.get("needs_review"):
            continue
        x = d.get("x")
        if doc_type and (not x or x.doc_type != doc_type):
            continue
        if tag and normalise_tag(tag) not in d.get("tag_list", []):
            continue
        if category and d.get("category") != category:
            continue
        if words:
            hay = " ".join([d["name"], d.get("notes") or "", " ".join(d.get("tag_list", [])), d.get("category") or "",
                            (x.vendor + " " + x.item + " " + x.doc_type) if x else "", (d.get("text") or "")]).lower()
            if not all(w in hay for w in words):
                continue
        out.append(d)
    return out
