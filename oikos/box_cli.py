"""Box two-way sync from the command line.

    python -m oikos.box_cli setup                 # create Oikos/{Inbox,Filed,Letters,Digests}, flush the outbox
    python -m oikos.box_cli webhook [--url URL]   # create/update the inbox webhook -> URL/webhook/box
    python -m oikos.box_cli writeback-all [--file] [--force]
    python -m oikos.box_cli letter ID | digest ID # upload a letter / digest to Box
    python -m oikos.box_cli status

All commands print JSON. They do nothing (and say why) when the document store is a local folder.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import box_sync


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m oikos.box_cli", description="Oikos <-> Box two-way sync")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", help="create the Oikos folders in Box and retry queued uploads")
    w = sub.add_parser("webhook", help="create or update the inbox webhook")
    w.add_argument("--url", help="public base URL (default: public_url / OIKOS_PUBLIC_URL)")
    wb = sub.add_parser("writeback-all", help="write metadata for every ingested Box document")
    wb.add_argument("--file", action="store_true", help="also move them into Filed/<Category>/")
    wb.add_argument("--force", action="store_true", help="rewrite even if unchanged")
    sub.add_parser("status", help="show the sync state")
    lt = sub.add_parser("letter", help="upload a drafted letter to Box")
    lt.add_argument("id", type=int)
    dg = sub.add_parser("digest", help="upload a digest to Box")
    dg.add_argument("id", type=int)
    a = ap.parse_args(argv)

    if a.cmd == "setup":
        out = box_sync.setup()
    elif a.cmd == "webhook":
        out = box_sync.ensure_webhook(a.url)
    elif a.cmd == "writeback-all":
        out = box_sync.writeback_all(file_too=a.file, force=a.force)
    elif a.cmd == "letter":
        out = box_sync.save_letter(a.id)
    elif a.cmd == "digest":
        out = box_sync.save_digest(a.id)
    else:
        out = box_sync.status()
    print(json.dumps(out, indent=2, default=str))
    return 0 if out.get("ok", True) or out.get("skipped") or a.cmd == "status" else 1


if __name__ == "__main__":
    sys.exit(main())
