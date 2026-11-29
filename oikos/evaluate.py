"""Measure extraction accuracy against the synthetic samples (PRD goal G1).

Two sets, reported separately:
- "original": sample_docs/truth.json + sample_docs/pdf (the 12 demo documents);
- "extra":    sample_docs/extra/truth.json + sample_docs/extra (international documents).

`run()` keeps its original shape (top-level numbers = the original set, which the demo and tests
rely on) and adds `sets` = {"original": {...}, "extra": {...}}. `per_doc` lists both sets; extra files
are prefixed with "extra/". `python -m oikos.evaluate [--heuristic]` prints both summaries.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import box, config, extract, fmt

SETS = {
    "original": ("sample_docs/truth.json", "sample_docs/pdf"),
    "extra": ("sample_docs/extra/truth.json", "sample_docs/extra"),
}


def _check(x: extract.Extraction, t: dict[str, Any]) -> tuple[list[str], int, int, int, int]:
    problems: list[str] = []
    date_total = date_ok = field_total = field_ok = 0
    for k, v in t.get("dates", {}).items():
        date_total += 1
        got = getattr(x.dates, k)
        if got and got.isoformat() == v:
            date_ok += 1
        else:
            problems.append(f"{k}: want {v} got {got}")
    checks: dict[str, tuple[Any, Any]] = {"doc_type": (x.doc_type, t["doc_type"]),
                                          "vendor": (fmt.norm_name(x.vendor), fmt.norm_name(t["vendor"])),
                                          "amount": (x.amount.value, t["amount"])}
    for k, attr in (("auto_renew", None), ("notice_period_days", None), ("currency", "amount.currency"),
                    ("language", None), ("country", None)):
        if k in t:
            got = x.amount.currency if attr else getattr(x, k)
            checks[k] = (got, t[k])
    for k, (got, want) in checks.items():
        field_total += 1
        if got == want:
            field_ok += 1
        else:
            problems.append(f"{k}: want {want!r} got {got!r}")
    if "expect_review" in t:
        field_total += 1
        reasons = extract.review_reasons(x)
        missing = [r for r in t["expect_review"] if not any(r in got for got in reasons)]
        if missing:
            problems.append(f"review: want {missing} in {reasons}")
        else:
            field_ok += 1
    return problems, date_total, date_ok, field_total, field_ok


def run_set(name: str = "original", use_llm: bool = True) -> dict[str, Any]:
    truth_rel, dir_rel = SETS[name]
    truth_path = config.ROOT / truth_rel
    if not truth_path.exists():
        return {"set": name, "docs": 0, "docs_fully_correct": 0, "key_dates_correct": 0, "key_dates_total": 0,
                "key_date_accuracy": None, "fields_correct": 0, "fields_total": 0, "per_doc": []}
    truth = json.loads(truth_path.read_text(encoding="utf-8"))
    pdf_dir = config.ROOT / dir_rel
    per_doc: list[dict[str, Any]] = []
    date_total = date_ok = field_total = field_ok = 0
    for fname, t in truth.items():
        text = extract.mask_numbers(box.to_text(fname, (pdf_dir / fname).read_bytes()))
        if use_llm:
            x, label = extract.extract(text)
        else:
            x, label = extract.extract_heuristic(text), "heuristic"
        problems, dt, do, ft, fo = _check(x, t)
        date_total, date_ok, field_total, field_ok = date_total + dt, date_ok + do, field_total + ft, field_ok + fo
        per_doc.append({"file": fname if name == "original" else f"{name}/{fname}", "extractor": label,
                        "ok": not problems, "problems": problems})
    return {"set": name, "docs": len(truth), "docs_fully_correct": sum(d["ok"] for d in per_doc),
            "key_dates_correct": date_ok, "key_dates_total": date_total,
            "key_date_accuracy": round(date_ok / date_total, 3) if date_total else None,
            "fields_correct": field_ok, "fields_total": field_total, "per_doc": per_doc}


def run(use_llm: bool = True) -> dict[str, Any]:
    sets = {name: run_set(name, use_llm) for name in SETS}
    out = {k: v for k, v in sets["original"].items() if k != "set"}
    out["per_doc"] = [d for s in sets.values() for d in s["per_doc"]]
    out["sets"] = sets
    out["extra"] = {k: v for k, v in sets["extra"].items() if k != "per_doc"}
    return out


def summary_line(s: dict[str, Any]) -> str:
    acc = f"{s['key_date_accuracy']:.0%}" if s["key_date_accuracy"] is not None else "n/a"
    return (f"{s['set']}: key dates {s['key_dates_correct']}/{s['key_dates_total']} ({acc}) · "
            f"fields {s['fields_correct']}/{s['fields_total']} · docs fully correct "
            f"{s['docs_fully_correct']}/{s['docs']}")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    r = run(use_llm="--heuristic" not in argv)
    for d in r["per_doc"]:
        mark = "ok " if d["ok"] else "ERR"
        print(f"{mark} {d['file']:<48} {d['extractor']}" + ("" if d["ok"] else "  " + "; ".join(d["problems"])))
    print()
    for s in r["sets"].values():
        print(summary_line(s))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
