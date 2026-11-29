"""Command line for the household features:  python -m oikos.features_cli <command>

  planner [--days N]          open deadlines (incl. reminders, returns, maintenance, trials)
  money                       recurring cost by category, budgets, savings
  forecast                    next 12 months
  audit                       subscription cost per use
  vault                       warranties and cover left
  health                      household health score
  search QUERY                search everything
  agenda [--days N] [--member NAME]
  bank-import FILE [--currency CUR]   import a bank CSV (not kept; numbers masked)
  unknown-subscriptions       recurring bank charges with no document behind them
  missing-bills               monthly bills that should have arrived
  remind                      send today's reminders now
  snapshot                    record this month's recurring cost
  backup FILE / restore FILE  JSON backup of everything
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .fmt import day, days_left, money


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="oikos.features_cli", description="Oikos household features")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("planner")
    sp.add_argument("--days", type=int, default=45)
    for name in ("money", "forecast", "audit", "vault", "health", "unknown-subscriptions", "missing-bills", "remind",
                 "snapshot"):
        sub.add_parser(name)
    ss = sub.add_parser("search")
    ss.add_argument("query", nargs="+")
    sa = sub.add_parser("agenda")
    sa.add_argument("--days", type=int, default=7)
    sa.add_argument("--member", default=None)
    sb = sub.add_parser("bank-import")
    sb.add_argument("file")
    sb.add_argument("--currency", default=None)
    for name in ("backup", "restore"):
        x = sub.add_parser(name)
        x.add_argument("file")
    args = p.parse_args(argv)

    from . import backup, bank, household, insights, planner, reports  # noqa: F401  (household: side tables)

    cur = insights.base_currency()
    if args.cmd == "planner":
        for d in planner.table(horizon_days=args.days):
            amt = money(d.amount, d.currency) if d.amount is not None else ""
            who = f" [{d.assignee}]" if getattr(d, "assignee", None) else ""
            print(f"{day(d.date):>13}  {days_left(d.days_left):>12}  {d.kind_label:<26} {amt:>11}  {d.label}{who}")
        return 0
    if args.cmd == "money":
        for c in insights.by_category():
            extra = f" + {insights.money_list(c['unconverted'])}" if c["unconverted"] else ""
            print(f"{c['category']:<26} {money(c['monthly'], cur):>12}/mo{extra}")
        print(f"{'total':<26} {money(insights.total_monthly(), cur):>12}/mo")
        for b in insights.budget_status():
            print(f"budget {b['category']}: {money(b['spent'], cur)} of {money(b['limit'], cur)}" + (" OVER" if b["over"] else ""))
        s = insights.savings_summary()
        if s["items"]:
            print(f"saved so far: {money(s['so_far'], cur)} ({money(s['monthly'], cur)}/mo)")
        return 0
    if args.cmd == "forecast":
        for m in insights.forecast(12):
            print(f"{m['label']:<9} {money(m['total'], cur):>12}" + (f" + {insights.money_list(m['unconverted'])}"
                                                                    if m["unconverted"] else ""))
        return 0
    if args.cmd == "audit":
        for a in insights.subscription_audit():
            pu = money(a["per_use"], a["per_use_currency"]) if a["per_use"] is not None else "—"
            print(f"{a['vendor']:<24} {money(a['monthly'], a['currency']):>10}/mo  per use {pu:>9}  {a['verdict']}")
        return 0
    if args.cmd == "vault":
        for w in insights.warranty_vault():
            pct = f"{w['pct_left']:.0%}" if w["pct_left"] is not None else "?"
            print(f"{(w['item'] or w['vendor']):<34} until {day(w['end'])}  ({days_left(w['days_left'])}, {pct} left) {w['state']}")
        return 0
    if args.cmd == "health":
        h = reports.health()
        print(f"Household health: {h['score']}/100")
        for c in h["checks"]:
            print(f"  {c['value']:>5.0%}  {c['label']}: {c['detail']}")
        return 0
    if args.cmd == "search":
        for r in reports.search(" ".join(args.query)):
            print(f"[{r['type']}] {r['title']}  {r['detail']}")
        return 0
    if args.cmd == "agenda":
        a = reports.agenda(args.days, args.member)
        for d in a["days"]:
            print(day(d["date"]))
            for i in d["items"]:
                print(f"   - {i.label}" + (f" {money(i.amount, i.currency)}" if i.amount is not None else ""))
        return 0
    if args.cmd == "bank-import":
        r = bank.import_csv(Path(args.file).read_bytes(), Path(args.file).name, args.currency)
        print(json.dumps(r, default=str))
        return 0
    if args.cmd == "unknown-subscriptions":
        for r in bank.unknown_subscriptions():
            print(f"{r['example'][:40]:<40} {r['rhythm']:<8} {money(r['typical'], r['currency']):>10}  next ≈ {r['next_expected']}")
        return 0
    if args.cmd == "missing-bills":
        for m in reports.missing_bills():
            print(f"{m['vendor']}: last {day(m['last_bill'])}, expected {day(m['expected'])} ({m['days_late']} days late)")
        return 0
    if args.cmd == "remind":
        r = planner.send_nudges()
        print(r["text"] or "nothing to remind about today")
        return 0
    if args.cmd == "snapshot":
        print(json.dumps(reports.snapshot()))
        return 0
    if args.cmd == "backup":
        Path(args.file).write_text(backup.dumps(), encoding="utf-8")
        print("wrote", args.file)
        return 0
    if args.cmd == "restore":
        print(json.dumps(backup.restore(json.loads(Path(args.file).read_text(encoding="utf-8")))))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
