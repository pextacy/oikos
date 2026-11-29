# Household features (40)

Pages: `/planner`, `/calendar`, `/money`, `/year/<y>`, `/vendors`, `/vendor/<name>`, `/documents`, `/doc/<id>/manage`,
`/watchers`, `/history`, `/settings`. Code: `docmeta.py`, `planner.py`, `insights.py`, `backup.py`, `featdb.py`,
`features_routes.py`, templates `f_*.html`. Tests: `test/test_features.py`.

Everything is global. Amounts show in the home currency (`locale.home_currency`, or the country's currency).
Other currencies are converted with `fx.py`. An amount with no known rate is listed separately, per currency,
and never summed as if it were home currency. Categories and usage lines are read in en/de/fr/es/it/pt/nl.
The calendar week starts on the country's usual first day.

**Documents**
1. Correct what the extractor read (dates, amounts, type…). Corrections survive re-reads, and the deadlines are recomputed.
2. "Mark as checked" clears the needs-review badge. It comes back if the file itself changes.
3. Tags.
4. Notes.
5. Document search and filters (text, type, category, tag, active/archived/needs-review).
6. Duplicate files are flagged and counted once.
7. Re-read a single document.
8. Archive/restore. Archived documents leave deadlines, totals and the digest.
9. Automatic spending category (multilingual), which you can override.

**Deadlines**
10. Done/snooze (shares the home page's done list).
11. Your own reminders: one-off, monthly or yearly, with an optional amount.
12. Household members, with a deadline or a whole document assigned to someone.
13. Payment log ("Paid" marks the bill done), with totals per month and per vendor.
14. Planner filters: kind, urgency, text, person, next N days, done/snoozed.
15. Month calendar view.
16. Exports: deadlines CSV, documents CSV, a planner .ics feed (includes reminders) and a single-deadline .ics.

**Money**
17. Recurring cost by category, with each category's share.
18. Monthly budgets per category, with an over-budget alert (de-duplicated).
19. A 12-month forecast of outgoings (yearly items land in their month, reminders are included).
20. Price-history chart per watched plan (inline SVG).
21. Savings tracker ("I cancelled this": the document is archived and the saving counted; can be undone).
22. Bill anomaly alert: a bill more than X% above that vendor's earlier bills.
23. Vendor pages: documents, deadlines, price history, alerts, payments, "check prices now".
24. Warranty vault: cover left (%), ending/expired.
25. Subscription audit: cost per use from usage lines, worst value first (currency-neutral bands).
26. Year in review: bills, payments, run-rate, cancellations, warranties ending.

**Price watch**
27. Add, pause and remove watched price pages from the UI.
28. Alert history, with restore.
29. Check one vendor now.
30. Dismiss all alerts.

**Ask**
31. Question history, with "ask again" and a clear button.
32. Computed answers for time windows ("what's due this week / before Jan 5 / in décembre").
33. Computed list answers ("which warranties are still active?", "what auto-renews?").

**Digest and notifications**
34. Digest history and a past-digest viewer.
35. Webhook delivery channel (Slack / Discord / ntfy / JSON; `OIKOS_WEBHOOK_URL` lives in the shell).
36. "What changed since <date>" (documents, alerts, payments, cancellations, edits).
37. Daily reminders N days before (`reminders.days`), each sent once, through the digest channel.

**System**
38. Settings page: country, home currency, date order, week start, digest/reminder schedule and more. Validated, and applied without a restart.
39. Backup download/restore (JSON, all tables).
40. Activity log with filter and pagination.

# Round 2: 40 more

Pages: `/assets` (household), `/contacts`, `/bank`, `/reports`, `/search`, `/agenda`, `/emergency`, `/tax/<y>`, `/trash`,
`/vendor/<name>/timeline`. Code: `household.py`, `bank.py`, `reports.py`, `household_routes.py`, `features_cli.py`,
templates `f2_*.html`. Tests: `test/test_features2.py`.

**Inventory and upkeep**
1. Inventory of what you own (serial numbers: last 4 only).
2. Warranty auto-link and suggestions.
3. Return windows as deadlines.
4. Maintenance schedules in the planner.
5. Maintenance log, which moves the next due date and counts the cost.

**Money between people**
6. Income (weekly/fortnightly/monthly/quarterly/yearly).
7. Net monthly cash flow (income − costs − goal saving).
8. Cost sharing (default, per category, per document).
9. Settle-up balances and transfers (payments with "How" = `member:Name`).
10. Savings goals.
11. Contributions, with the monthly amount needed to reach the goal.

**Bank**
12. Bank CSV import, any bank: delimiter, header language, decimal and sign style, debit/credit columns and date order are all detected.
13. Account/card/IBAN numbers masked to the last 4. The file is never written to disk.
14. Transactions matched to bills and deadlines: a payment is logged and the bill marked done.
15. Recurring charges with no document behind them ("unknown subscriptions").
16. Documents vs bank: expected vs actually paid.
17. Re-imports are idempotent, and an import can be undone.

**Reports**
18. Missing monthly bills (with an alert).
19. Price creep on your own documents.
20. Free-trial tracker (in the planner).
21. Renegotiation candidates.
22. Alternative offers and the possible saving.
23. Household health score.
24. Data-quality report.
25. Retention: documents that could be shredded (never ones tagged tax/keep).

**Views**
26. Global search.
27. Tax report per year, with CSV.
28. Monthly spend snapshots and the trend.
29. Onboarding checklist.
30. Printable agenda.
31. Per-member agenda and .ics feed.
32. Printable emergency sheet.
33. Vendor contact book.
34. Vendor timeline.

**Other**
35. Household notes board (pinned notes appear on the emergency sheet).
36. Trash with restore and purge (auto-empties after 30 days).
37. Preview of upcoming reminders.
38. Inventory value (never mixes currencies).
39. CSV import/export of inventory and contacts.
40. `python -m oikos.features_cli` plus a JSON API at `/api/household/<what>`.
