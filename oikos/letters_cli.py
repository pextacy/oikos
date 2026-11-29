"""CLI for letters.

    python -m oikos.letters_cli draft <doc_id> [--kind cancel|warranty_claim|price_hike] [--persona normal|uncle] [--save]
    python -m oikos.letters_cli list [--status draft|sent]
    python -m oikos.letters_cli suggest [--within 30]
    python -m oikos.letters_cli sent <letter_id>

<doc_id> may also be a document file name (e.g. 02_vantel_mobile_contract.pdf) or a unique prefix of it.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from . import letters, store


def resolve_doc(ref: str) -> str:
    r = store.one("SELECT id FROM documents WHERE id=? OR name=?", (ref, ref))
    if r:
        return r["id"]
    rows = store.q("SELECT id FROM documents WHERE name LIKE ? OR id LIKE ?", (ref + "%", ref + "%"))
    if len(rows) == 1:
        return rows[0]["id"]
    raise SystemExit(f"no unique document matches {ref!r}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m oikos.letters_cli", description="Draft cancellation / notice letters.")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("draft", help="draft a letter for a document")
    d.add_argument("doc_id")
    d.add_argument("--kind", choices=list(letters.KINDS), default="cancel")
    d.add_argument("--persona", choices=["normal", "uncle"], default="normal")
    d.add_argument("--name", default="")
    d.add_argument("--address", default="")
    d.add_argument("--save", action="store_true", help="store it as a draft")
    d.add_argument("--json", action="store_true")
    ls = sub.add_parser("list", help="list stored letters")
    ls.add_argument("--status", choices=["draft", "sent"], default=None)
    sg = sub.add_parser("suggest", help="contracts whose notice deadline is near and no letter was sent")
    sg.add_argument("--within", type=int, default=30)
    st = sub.add_parser("sent", help="mark a letter as sent")
    st.add_argument("letter_id", type=int)
    args = p.parse_args(argv)

    if args.cmd == "draft":
        try:
            out = letters.draft(resolve_doc(args.doc_id), kind=args.kind, persona=args.persona,
                                sender={"name": args.name, "address": args.address})
        except (LookupError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.save:
            out["id"] = letters.save(out)
        if args.json:
            print(json.dumps(out, indent=2, default=str, ensure_ascii=False))
        else:
            print(letters.text_file(out))
            if out["ps"]:
                print(f"(not part of the letter) {out['ps']}")
            for w in out["warnings"]:
                print(f"! {w}")
            print(f"[written by {out['writer']} · fact check {'ok' if out['fact_check']['ok'] else 'FAILED'}"
                  + (f" · saved as #{out['id']}" if out.get("id") else "") + "]")
        return 0
    if args.cmd == "list":
        rows = letters.list_letters(status=args.status)
        if not rows:
            print("no letters")
        for r in rows:
            print(f"#{r['id']:<4} {r['status']:<5} {(r['sent_at'] or r['updated_at'])[:10]}  {r['vendor'] or '':<24} {r['subject']}")
        return 0
    if args.cmd == "suggest":
        for s in letters.suggestions(date.today(), within_days=args.within):
            print(f"{s['notice_deadline']}  ({s['days_left']:>3}d)  {s['vendor']:<24} {s['kind']:<10} {s['doc_id']}")
        return 0
    if args.cmd == "sent":
        try:
            r = letters.mark_sent(args.letter_id)
        except KeyError:
            print("no such letter", file=sys.stderr)
            return 2
        print(f"#{r['id']} marked sent at {r['sent_at']}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
