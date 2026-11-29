# Oikos

> **Oikos** (οἶκος) means *the household*. It is where the word *economy* comes from.

Oikos is a personal agent that keeps a household's paperwork for you. It runs on a **Fly.io Sprite**, and it works for households anywhere in the world. You drop bills, contracts, warranties and policies into a **Box** folder, in any common language or currency. Oikos then:

- **reads them** with **Ollama**: the type, vendor, amount, due date, renewal date, warranty end, notice period and whether the contract auto-renews. It understands documents in English, German, French, Spanish, Italian, Portuguese and Dutch. It handles US and European date orders and any currency, written either `1,234.56` or `1.234,56`.
- **computes cancel-by dates** (renewal date minus the notice period) in code, so the model is never trusted with the arithmetic.
- **remembers everything** in **Pinecone**. Ask "what's the warranty on the dishwasher?" and the answer links to the file in Box.
- **watches vendors' public price pages** with **Apify**. It warns you about a price rise and tells you the date by which you can still cancel.
- **drafts the letter for you**: a cancellation or non-renewal notice, a warranty claim, or a "keep my old price" request. Every date and amount is checked against the document.
- **sends a weekly digest** of what's due, what to cancel and why, what changed, and what you pay for but never use. It also estimates how much you'd save.
- **answers in your language.** Ask in Turkish, German, Japanese, Spanish or anything else; the answer comes back in that language. Dates, amounts, names and citations are masked while the model translates, so a translation can never change a fact (if one goes missing, you get the English answer instead).
- **acts as an agent, not just a search box.** With a GPU or a cloud model, Ollama tool calling lets it look things up, open documents, check the planner, add up spending and draft letters before it answers. Every answer shows its steps ("how Oikos found this") and only cites sources it actually used. On a CPU-only Sprite it uses the one-shot path, which answers the same questions in seconds.
- **writes back to Box.** Letters and digests are uploaded to `Oikos/Letters` and `Oikos/Digests`, and filed documents move to `Oikos/Filed`. Extracted facts can also be written as Box metadata where the API allows it (the Sprites Box connector doesn't proxy the metadata API today, so Oikos notices and stops trying).
- **finds vendors' price pages on its own** with Apify (Google Search → website crawler). It ranks the candidate pages and suggests watchers, but only adds them after you accept.
- **talks to you on Telegram.** Commands: `/due`, `/cancel`, `/digest`, `/uncle`, `/letter <vendor>`, `/done n`. You can also ask in plain words, or send a photo or PDF of a bill to file it. Only chats paired with a one-time code get an answer.
- **converts everything into your home currency** using the European Central Bank's free daily rates.

**Uncle mode 🦃.** The same digest, written by Uncle Oikos, a grumpy Thanksgiving uncle ("That's more channels than I had teeth"). A **parity check** compares every amount, date and vendor in his version with the normal digest, by value. If an LLM rewrite changes even one fact, Oikos rejects it and uses a template voice instead.

Built for [Hacksgiving](https://fly.io/hacksgiving/) (23–29 Nov 2026). The full feature list is in [docs/FEATURES.md](docs/FEATURES.md).

## How it fits together

```
Box "Oikos/Inbox" ──(Box connector)──► Sprite: oikos/ingest.py
                                         ├─ PDF text (pypdf) / photo OCR (Ollama vision or tesseract)
                                         ├─ mask IBANs (mod-97), cards (Luhn), long account numbers → keep last 4
                                         ├─ detect language + country; extract JSON ──(Ollama, schema-constrained)──►
                                         │    pydantic validation, multilingual regex gap-fill, date-order resolution
                                         ├─ notice_deadline = renewal − notice_period_days   (code, not LLM)
                                         ├─ deadlines ─► SQLite on the Sprite's disk (+ .ics with RRULE, CSV)
                                         └─ chunks + embeddings ──(Ollama embed)──► Pinecone (connector)
oikos/ask.py      question → Pinecone → Ollama answer citing [n] → link to the Box file
                  spend / "what's due this week" / list questions → computed from the data, not guessed
oikos/watch.py    Apify website-content-crawler on price pages → diff vs history and vs your bill → alerts
oikos/digest.py   facts → normal text → Uncle rewrite → parity check → web / Telegram / email / webhook
oikos/letters.py  cancellation, warranty-claim and price-increase letters, with a fact check
oikos/fx.py       ECB reference rates (cached 24 h, offline snapshot) → home-currency totals
oikos/planner.py, insights.py, docmeta.py   planner, budgets, forecast, savings, corrections, tags (FEATURES.md)
oikos/web.py      FastAPI UI behind a passcode, Box webhook, scheduler
```

### Connectors: no keys on the machine

Sprites connectors are HTTPS proxies at `https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/…`. The gateway adds the stored credential itself and identifies the Sprite from Fly.io's request signature, so **Oikos holds no Box, Pinecone, Apify or Ollama key**. At startup it finds the connectors through `GET /v1/gateway/list`, then re-checks them periodically, so a connector added later is picked up. To pin a connector by hand, set `OIKOS_GATEWAY_BOX=…` (and likewise for the others) or `gateway.base_urls` in `config/oikos.json`.

| Connector | What Oikos does with it | Without it |
|---|---|---|
| Box | lists, downloads and uploads files in `Oikos/Inbox`; every answer links to `app.box.com/file/<id>` | reads `sample_docs/pdf/` |
| Ollama | extraction, answers, embeddings, the Uncle rewrite, letters | regex extractor, hashed embeddings, template answers |
| Pinecone | vector memory (`oikos` index, cosine; a dimension mismatch moves to `oikos-<dim>`) | vectors kept in SQLite |
| Apify | `apify~website-content-crawler` reads the price pages | plain HTTP fetch |

Each connector falls back gracefully. The Connectors panel and `python -m oikos doctor` show which path is live, and how to fix one that isn't.

### Privacy and access

- **Most private:** run Ollama on the Sprite (`OIKOS_LOCAL_OLLAMA=1` at setup), so document text never leaves the machine. Oikos prefers a local Ollama whenever one answers.
- With only the **Ollama connector**, extraction runs on **Ollama Cloud**. That's convenient, but the text leaves the Sprite. The UI tells you which mode is active.
- Account numbers, IBANs and card numbers are masked to their last 4 digits before anything is stored, embedded or sent.
- The web UI is **locked**:
  - **With `OIKOS_PASSCODE` set:** a login page gives a signed session, and API calls can authenticate with `Authorization: Bearer <passcode>`.
  - **Without it:** Oikos answers only on the machine itself.
  - **Always public:** the health check, the fictional demo vendor pages (so Apify can read them) and the signed Box webhook.
- Secrets (passcode, Telegram, SMTP, webhook URL) come from the shell environment at runtime. Oikos never writes them to a file.

## Run it on a Sprite

```bash
# on your laptop
curl -fsSL https://sprites.dev/install.sh | sh && sprite login
sprite create oikos && sprite use oikos
# on the Sprites ecosystem page: connect Box, Pinecone, Apify (and optionally Ollama) and allow this sprite
sprite console
# inside the Sprite
git clone <this repo> oikos && cd oikos
OIKOS_PASSCODE='choose-a-long-one' OIKOS_LOCAL_OLLAMA=1 bash scripts/sprite_setup.sh
```

The script:

1. installs the dependencies;
2. optionally runs Ollama as a service and pulls the models;
3. prints what the connector gateway exposes;
4. registers `oikos` as a `sprite-env` service on port 8080;
5. checks that the service answers.

Then run `sprite url` to open the app. To make the URL public (Apify needs this to reach the demo vendor pages), run `sprite config update --url-auth public`. **Only do that with `OIKOS_PASSCODE` set.** Also pass `OIKOS_PUBLIC_URL=https://<sprite>-<org>.sprites.app`, or point `watch[]` at real public price pages.

**Scale-to-zero:** the Sprite sleeps when idle. When it wakes, the service restarts and catches up on the inbox. A Box webhook (`FILE.UPLOADED` → `POST /webhook/box`) wakes it when a file arrives; export `OIKOS_BOX_WEBHOOK_KEY` to verify the signatures.

## Run it locally

```bash
uv venv -p 3.12 .venv && uv pip install -p .venv -e '.[dev]'
.venv/bin/python -m oikos demo        # reset, ingest the 12 samples, watch prices before/after, both digests
.venv/bin/python -m oikos serve       # http://127.0.0.1:8080
.venv/bin/python -m oikos doctor      # what's connected, what's missing, how to fix it
.venv/bin/python -m oikos ask "What's the warranty on the dishwasher?"
.venv/bin/python -m oikos.letters_cli draft 02_ --kind cancel
```

If Ollama is installed locally (`ollama pull llama3.1:8b && ollama pull nomic-embed-text`), Oikos uses it automatically.

## Demo script (about 90 seconds)

1. Drop the 12 sample PDFs into Box `Oikos/Inbox`, then press **Check inbox**. The deadlines appear, with cancel-by dates in red.
2. Ask *"What's the warranty on the dishwasher?"* and get an answer with a link to the Box file. Then ask *"How much do we pay for streaming?"*.
3. Press **Demo: change the fictional vendors' prices**, then **Run watchers**. Two alerts appear: Streamly raised Premium from $22.99 to $24.99, and Nimbus Fiber lists a cheaper Fiber 500 deal.
4. Open **Letters** and draft the Vantel Mobile cancellation. It quotes the notice deadline (Dec 16, 2026), the masked account number, and passes the fact check.
5. Toggle **🦃 Uncle mode** and press **Generate digest**. Same facts, worse attitude, a "what I'd cancel" list worth $863.76 a year, and the parity badge shows ✓.

## Configuration

Settings that aren't secret live in `config/oikos.json`. Most of them can also be changed on the **Settings** page; those are stored in `data/settings.json`.

- **Locale:** `locale.country` (ISO-2, which sets the date order, currency and week start), `locale.home_currency`, `locale.date_order` (`auto`/`MDY`/`DMY`), `locale.week_start`.
- **Connectors:** set the mode with `OIKOS_<BOX|OLLAMA|PINECONE|APIFY>_MODE` = `auto|gateway|local|off`. The Ollama models, the Pinecone index and the API version are in the config file.
- **Delivery:** `digest.channel` is one of the following:

  | Channel | What to export in the shell |
  |---|---|
  | `web` | nothing |
  | `telegram` | `OIKOS_TELEGRAM_TOKEN`, `OIKOS_TELEGRAM_CHAT_ID` |
  | `email` | `OIKOS_SMTP_HOST/USER/PASSWORD`, `OIKOS_DIGEST_TO` |
  | `webhook` | `OIKOS_WEBHOOK_URL`, and set `digest.webhook_format` = `slack\|discord\|ntfy\|json` |

- **Telegram:** `OIKOS_TELEGRAM_TOKEN`, plus `OIKOS_TELEGRAM_CHAT_ID` or pairing from the `/telegram` page. Set `OIKOS_TELEGRAM_WEBHOOK_SECRET` to use webhook mode instead of long polling.
- **Box sync:** `box.write_metadata` (on), `box.file_processed`, `box.comment_on_review`, `box.shared_links` (all off). Run `python -m oikos.box_cli setup|webhook|writeback-all|status`. The webhook signature key comes from the Box Developer Console and goes into `OIKOS_BOX_WEBHOOK_KEY`.
- **Price-page discovery:** `discover.max_per_run` (3), `discover.auto_accept` (off), `discover.max_charge_usd` (0.25 per Apify run).
- **Web access:** `OIKOS_PASSCODE`, or `OIKOS_AUTH=off` when the Sprite URL is private to your organisation.

## Measured

- **Heuristic extractor:** `python -m oikos eval --heuristic` gives:
  - 12 original samples: 20/20 key dates, 52/52 fields.
  - 9 international samples (UK £, German €, French €, Japanese ¥, Canadian C$, Indian ₹, a two-page US contract, a noisy scan, a document with no dates): 13/13 key dates, 60/60 fields.
  - **Caveat:** the heuristic was written while looking at these samples, so the numbers are optimistic.
- **LLM path:** `python -m oikos eval` scores the LLM path the same way. Run it on the Sprite with your model.
- **Tests:** `pytest` runs 245 tests. They cover:
  - the extraction schema, international dates and amounts, and masking;
  - notice-deadline maths;
  - the parity check and LLM rejection;
  - the price diff;
  - retrieval returning the source document;
  - connector request shapes (gateway, Pinecone, Ollama);
  - database migrations;
  - FX;
  - auth and CSRF;
  - uploads;
  - letters;
  - the 40 household features.

## Honesty notes

- Every document, vendor, person and price page in this repo is **synthetic**. The demo vendor pages are served by Oikos itself and labelled as fictional.
- Extraction can be wrong. Every deadline links to its source document. Low-confidence reads, incomplete reads and ambiguous dates get a **needs review** badge, and you can correct them.
- Verified on a real Sprite (29 Nov 2026): `/gateway/list` returns `{available, connections}`; Box reads use `/2.0/...` and uploads use `/upload/files/content`; the Box connector refuses the metadata API; the Apify connector only proxies the async run API (`/v2/actors/<id>/runs`, `/v2/actor-runs/<id>`, `/v2/datasets/<id>/items`); Ollama Cloud serves chat (with credits) but not embeddings. Oikos handles each of these, and `oikos doctor` reports what your gateway does.
- The demo runs `llama3.1:8b` on the Sprite's CPU (about 10 tokens/s). It scores 100% on the 21-document extraction eval; computed answers (deadlines, totals, warranties) are instant, open questions take tens of seconds.
- If there are no ECB rates, FX falls back to a bundled snapshot dated 2025-10-01. Any amount Oikos can't convert is shown in its own currency and is never added to the total.
