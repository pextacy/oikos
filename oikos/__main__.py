"""Command line: python -m oikos <command>."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys


def _home() -> str:
    from . import locale as _loc
    return _loc.home_currency()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="oikos", description="Household paperwork agent on a Fly.io Sprite.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the web UI, webhook and scheduler")
    sp = sub.add_parser("poll", help="ingest new documents from Box (or the local fallback folder)")
    sp.add_argument("--force", action="store_true", help="re-read every document")
    sub.add_parser("watch", help="run the price watchers once")
    sd = sub.add_parser("digest", help="build the digest")
    sd.add_argument("--persona", choices=["normal", "uncle"], default=None)
    sd.add_argument("--deliver", action="store_true", help="send via the configured channel")
    sa = sub.add_parser("ask", help="ask a question about your documents")
    sa.add_argument("question", nargs="+")
    sa.add_argument("--persona", choices=["normal", "uncle"], default="normal")
    sub.add_parser("deadlines", help="print the deadline table")
    sub.add_parser("status", help="show connector status")
    se = sub.add_parser("eval", help="measure extraction accuracy on the synthetic samples")
    se.add_argument("--heuristic", action="store_true", help="skip the LLM")
    sub.add_parser("reindex", help="re-embed documents whose embedder changed")
    sr = sub.add_parser("reset", help="delete local state (data/oikos.sqlite3)")
    sr.add_argument("--yes", action="store_true")
    sdm = sub.add_parser("demo", help="reset, ingest the samples, run watchers (prices before/after), build both digests")
    sdm.add_argument("--no-reset", action="store_true", help="keep the current state")
    sdm.add_argument("--today", help="pretend today is YYYY-MM-DD (default: the real date)")
    sdm.add_argument("--yes", action="store_true", help="don't ask before deleting local state")
    sub.add_parser("doctor", help="check config and connectors and print fixes")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    if args.cmd == "serve":
        from .web import serve

        serve()
        return 0

    from . import config, store

    if args.cmd == "reset":
        if not args.yes:
            print("This deletes", config.data_dir() / "oikos.sqlite3", "- rerun with --yes")
            return 1
        _reset_state()
        print("state reset")
        return 0

    if args.cmd == "demo":
        return demo(reset=not args.no_reset, today=args.today, yes=args.yes)

    if args.cmd == "doctor":
        return doctor()

    if args.cmd == "poll":
        from . import ingest

        for r in ingest.poll(force=args.force):
            print(f"[{r.source}] seen {r.seen}, ingested {len(r.ingested)}, unchanged {r.skipped}, errors {len(r.errors)}")
            for e in r.errors:
                print("  error:", e)
        n = ingest.reindex_if_needed()
        if n:
            print(f"re-embedded {n} documents")
        return 0

    if args.cmd == "watch":
        from . import watch

        for r in watch.run_all():
            print(json.dumps(r))
        return 0

    if args.cmd == "digest":
        from . import digest

        res = digest.build(args.persona, deliver=args.deliver)
        print(res["text"])
        print("\n---\nparity:", json.dumps(res["parity"]), "| writer:", res["writer"], "| delivered:", res["delivered"])
        return 0 if res["parity"].get("ok") else 2

    if args.cmd == "ask":
        from . import ask

        res = ask.ask(" ".join(args.question), args.persona)
        print(res["answer"])
        for s in res["sources"]:
            print(f"  [{s['n']}] {s['name']}  {s['link']}")
        print("  via", res["method"])
        return 0

    if args.cmd == "deadlines":
        from . import obligations
        from .fmt import day, money

        width = shutil.get_terminal_size((120, 20)).columns
        for d in obligations.table():
            amt = money(d.amount, d.currency) if d.amount is not None else ""
            line = f"{day(d.date):>13}  {d.days_left:>4}d  {d.kind_label:<28} {amt:>10}  {d.label}"
            print(line[:width])
        return 0

    if args.cmd == "status":
        from . import gateway, llm

        b = llm.backend()
        print(json.dumps({"gateway": gateway.status(),
                          "ollama": b.label("extract") if b else None,
                          "box_mode": config.get("box.mode"), "pinecone_mode": config.get("pinecone.mode"),
                          "apify_mode": config.get("apify.mode")}, indent=2))
        return 0

    if args.cmd == "eval":
        from . import evaluate

        r = evaluate.run(use_llm=not args.heuristic)
        for d in r["per_doc"]:
            mark = "ok " if d["ok"] else "ERR"
            print(f"{mark} {d['file']:<42} {d['extractor']}" + ("" if d["ok"] else "  " + "; ".join(d["problems"])))
        print()
        for name, s in (r.get("sets") or {"original": r}).items():
            if not s.get("key_dates_total"):
                continue
            print(f"{name:>8}: key dates {s['key_dates_correct']}/{s['key_dates_total']} ({s['key_date_accuracy']:.0%}) · "
                  f"fields {s['fields_correct']}/{s['fields_total']} · docs fully correct {s['docs_fully_correct']}/{s['docs']}")
        return 0

    if args.cmd == "reindex":
        from . import ingest

        print("re-embedded", ingest.reindex_if_needed())
        return 0
    return 1


def _reset_state() -> None:
    from . import config, store

    store.reset_connection()
    for suffix in ("", "-wal", "-shm"):
        (config.data_dir() / f"oikos.sqlite3{suffix}").unlink(missing_ok=True)


def _demo_fetcher():
    """Read a watched page normally; if it is one of Oikos's own demo vendor pages and no server is
    running, serve it in-process so `oikos demo` works without `oikos serve`."""
    from . import config, watch

    client = None

    def fetch(url: str) -> tuple[str, str]:
        nonlocal client
        try:
            return watch.fetch(url)
        except Exception:
            base = config.self_url()
            if not url.startswith(base):
                raise
            if client is None:
                import os

                os.environ.setdefault("OIKOS_NO_SCHEDULER", "1")
                from fastapi.testclient import TestClient

                from .web import app
                client = TestClient(app)
            r = client.get(url[len(base):] or "/")
            r.raise_for_status()
            return watch.html_to_text(r.text), "in-process demo page"

    return fetch


def demo(reset: bool = True, today: str | None = None, yes: bool = False) -> int:
    """The video script in one command: fresh state → samples → watchers before/after → both digests."""
    from datetime import date

    from . import config, digest, ingest, obligations, store, watch

    t = date.fromisoformat(today) if today else None
    if reset:
        if not yes and sys.stdin.isatty():
            ans = input(f"Reset local state in {config.data_dir()}? [y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                print("aborted")
                return 1
        _reset_state()
        print("1. state reset")
    store.kv_set("demo_prices_changed", False)
    n = sum(len(r.ingested) for r in ingest.poll(force=not reset))
    errors = [e for r in ingest.poll() for e in r.errors]
    print(f"2. ingested {n} documents" + (f" ({len(errors)} errors)" if errors else ""))
    rows = obligations.table(today=t)
    print(f"   {len(rows)} deadlines; next: " + "; ".join(f"{d.date} {d.label}" for d in rows[:3]))
    fetch = _demo_fetcher()
    before = watch.run_all(fetcher=fetch)
    print("3. watchers (old prices): " + ", ".join(f"{r['vendor']} {r.get('current', {}) and r['current']['price']}"
                                                   if r.get("current") else f"{r['vendor']}: {r.get('error', 'no plan')}"
                                                   for r in before))
    store.kv_set("demo_prices_changed", True)
    after = watch.run_all(fetcher=fetch)
    new = [a for r in after for a in r.get("alerts", [])]
    print(f"4. vendors changed prices -> {len(new)} new alert(s):")
    for a in watch.open_alerts():
        if a["kind"] != "watch_error":
            print("   -", a["message"])
    rc = 0
    for p in ("normal", "uncle"):
        res = digest.build(p, today=t)
        print(f"\n===== {p} digest ({res['writer']}, parity {'OK' if res['parity'].get('ok') else 'FAILED'}) =====")
        print(res["text"])
        rc |= 0 if res["parity"].get("ok") else 2
    print("\nOpen the UI with: python -m oikos serve")
    return rc


def doctor() -> int:
    """Check config and connectors; print what is wrong and how to fix it. Exit 1 on a hard failure."""
    import os

    import httpx

    from . import config, gateway

    results: list[tuple[str, str, str]] = []   # (level, what, fix)

    def ok(what: str) -> None:
        results.append(("OK", what, ""))

    def warn(what: str, fix: str) -> None:
        results.append(("WARN", what, fix))

    def fail(what: str, fix: str) -> None:
        results.append(("FAIL", what, fix))

    # --- config
    try:
        cfg = config.load()
        ok(f"config loaded from {config.CONFIG_PATH}")
    except Exception as exc:
        fail(f"config can't be read: {exc}", f"fix the JSON in {config.CONFIG_PATH}")
        cfg = {}
    try:
        d = config.data_dir()
        probe = d / ".doctor"
        probe.write_text("ok")
        probe.unlink()
        ok(f"data dir writable: {d}")
    except Exception as exc:
        fail(f"data dir not writable: {exc}", "set data_dir in config/oikos.json to a writable path")
    dg = config.get("digest", {}) or {}
    if str(dg.get("day", "sun")).lower()[:3] not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        fail(f"digest.day is {dg.get('day')!r}", 'use one of "mon".."sun"')
    channel = dg.get("channel", "web")
    need = {"telegram": ["OIKOS_TELEGRAM_TOKEN", "OIKOS_TELEGRAM_CHAT_ID"],
            "email": ["OIKOS_SMTP_HOST", "OIKOS_SMTP_USER", "OIKOS_SMTP_PASSWORD", "OIKOS_DIGEST_TO"],
            "webhook": ["OIKOS_WEBHOOK_URL"]}.get(channel, [])
    missing = [k for k in need if not os.environ.get(k)
               and not (k == "OIKOS_TELEGRAM_CHAT_ID" and dg.get("telegram_chat_id"))
               and not (k == "OIKOS_DIGEST_TO" and dg.get("email_to"))]
    if channel not in ("web", "telegram", "email", "webhook"):
        fail(f"digest.channel is {channel!r}", 'use "web", "telegram", "email" or "webhook"')
    elif missing:
        warn(f"digest channel {channel}: {', '.join(missing)} not set", f"export {' '.join(k + '=...' for k in missing)} "
             "in this shell (never write them to a file)")
    else:
        ok(f"digest channel: {channel}")
    cur = _home()
    if not (len(cur) == 3 and cur.isalpha() and cur.isupper()):
        warn(f"home currency is {cur!r}", 'set locale.home_currency to an ISO 4217 code such as "USD", "EUR", "GBP"')
    for i, e in enumerate(config.get("watch", []) or []):
        miss = [k for k in ("vendor", "url", "plan") if not e.get(k)]
        if miss:
            fail(f"watch[{i}] is missing {', '.join(miss)}", "every watcher needs vendor, url and plan")

    # --- gateway / connectors
    found = gateway.status()
    for p in gateway.PROVIDERS:
        mode = config.get(f"{p}.mode", "auto")
        if mode == "off":
            ok(f"{p}: off by config")
        elif found.get(p):
            ok(f"{p}: connector at {found[p]}")
        elif mode == "gateway":
            fail(f"{p}: mode is 'gateway' but no connector was found",
                 f"connect {p} on the Sprites ecosystem page for this sprite, or set OIKOS_GATEWAY_{p.upper()}, "
                 f"or set {p}.mode to auto")
        else:
            warn(f"{p}: no connector, using the local fallback",
                 f"connect {p} on the Sprites ecosystem page (or set OIKOS_GATEWAY_{p.upper()}) to use it")

    # --- Ollama models
    from . import llm

    o = config.get("ollama", {}) or {}
    if config.get("ollama.mode", "auto") != "off":
        b = llm.backend(refresh=True)
        if b is None:
            warn("Ollama not reachable: heuristic extraction, hashed embeddings, template answers",
                 "run `ollama serve` on the Sprite (OIKOS_LOCAL_OLLAMA=1 at setup) or connect the Ollama connector")
        elif b.kind == "local":
            try:
                tags = httpx.get(b.base + "/api/tags", timeout=5).json().get("models", [])
                have = {m.get("name", "") for m in tags} | {m.get("name", "").split(":")[0] for m in tags}
                used = {"extract_model": b.model_extract, "chat_model": b.model_chat, "embed_model": b.model_embed}
                for role in ("extract_model", "chat_model", "embed_model"):
                    m = o.get(role)
                    if m and m not in have and m.split(":")[0] not in have:
                        sub = used[role]
                        if role != "embed_model" and sub and sub != m and (sub in have or sub.split(":")[0] in have):
                            warn(f"Ollama model {m} ({role}) is not pulled; using {sub} meanwhile",
                                 f"ollama pull {m} (or set ollama.{role} to {sub})")
                        else:
                            fail(f"Ollama model {m} ({role}) is not pulled", f"ollama pull {m}")
                ok(f"Ollama local at {b.base} (chat {b.model_chat}, extract {b.model_extract}, embed {b.model_embed})")
            except Exception as exc:
                warn(f"couldn't list Ollama models: {exc}", "check `ollama list`")
        else:
            ok(f"Ollama via connector ({b.model_chat}); note: document text leaves the Sprite")

    # --- public URL for Apify
    pub = config.self_url()
    local_pub = any(h in pub for h in ("127.0.0.1", "localhost", "0.0.0.0"))
    uses_self = any("{self}" in str(e.get("url", "")) for e in config.get("watch", []) or [])
    if uses_self and found.get("apify") and local_pub:
        warn(f"watchers use {{self}} = {pub}, which Apify's cloud can't reach",
             "run `sprite url update --auth public` and export OIKOS_PUBLIC_URL=<your sprite url>")
    if uses_self:
        try:
            httpx.get(pub + "/healthz", timeout=3).raise_for_status()
            ok(f"web UI answers at {pub}")
        except Exception:
            warn(f"nothing answers at {pub}", "start the UI with `python -m oikos serve` (watchers read its demo pages)")

    # --- samples
    local_dir = config.resolve_path(config.get("box.local_dir", "sample_docs/pdf"))
    if not found.get("box"):
        n = len(list(local_dir.glob("*"))) if local_dir.exists() else 0
        if n:
            ok(f"{n} files in the local fallback folder {local_dir}")
        else:
            warn(f"no documents in {local_dir}", "run `python sample_docs/make_samples.py` or connect Box")

    for level, what, fix in results:
        print(f"[{level:<4}] {what}")
        if fix:
            print(f"       fix: {fix}")
    bad = sum(1 for r in results if r[0] == "FAIL")
    warns = sum(1 for r in results if r[0] == "WARN")
    print(f"\n{len(results) - bad - warns} ok, {warns} warnings, {bad} failures")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
