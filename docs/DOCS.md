# DOCS — Oikos

## 1. Hackathon facts (page read 27 Nov 2026)
| Item | Value |
|---|---|
| Page | https://fly.io/hacksgiving/ |
| Dates | Mon 23 Nov → Sun 29 Nov 2026. Deadline **midnight PST on 29 Nov** (= 30 Nov 08:00 UTC = **11:00 Istanbul**). Winners emailed **Tue 1 Dec 2026**. |
| What to build | A personal agent that runs on a Sprite. One afternoon or the whole week. |
| Requirements | Built during the week · runs on Fly.io Sprites · uses ≥ 1 Sprites connector |
| Submit | (1) Build. (2) Share a post on X/Bluesky/LinkedIn/Reddit with a short demo, tagging **@flydotio**. (3) Google Form (linked on the page): code link, demo link, 1–2 sentences. |
| Rules | One entry per developer · any AI tools allowed · follow the Fly.io ToS · questions to customer-success@email.fly.io |
| Prizes | Grand $2,500 · Second $1,500 · Weird Uncle Award $1,000 (strangest agent) |
| Judges | TypeSafe AI, Box, Fly.io, Pinecone, Ollama, Apify representatives |
| Video | Doesn't affect the score, but earns "bonus points" |

## 2. Sprites
- A Sprite is Fly.io's agent sandbox: a hardware-isolated Linux computer, with persistence you control, that starts fast, stays always on and scales to zero when idle.
- Preinstalled: Claude Code, Codex, Gemini CLI, Antigravity, Cursor, Pi, Grok. Bring your own model subscription.
- Sign up: https://fly.io/app/sign-up?s=hacksgiving · Pricing (Free plan covers it): https://fly.io/pricing
- Product: https://fly.io/sprites · Ecosystem and connectors: https://fly.io/sprites/ecosystem/#connectors/meta · Docs: https://docs.fly.io
- Connectors are pre-built links to services. Credentials never enter the computer.
- **verify:** the Sprite CLI commands (create, ssh/exec, persistence settings, scheduling), and the API surface and auth model of the Box, Pinecone, Ollama and Apify connectors.

## 3. Libraries
FastAPI, pydantic, APScheduler, pytesseract (or an Ollama vision model), pdfplumber, the Ollama Python client, the Pinecone client (if the connector exposes a standard API), apify-client.

## 4. Config (`config/oikos.json`)
```json
{ "box_folder": "Oikos/Inbox", "poll_minutes": 30, "digest": { "day": "sun", "hour": 9, "channel": "email" },
  "persona": "normal", "ollama": { "extract_model": "llama3.1:8b", "embed_model": "nomic-embed-text" },
  "watch": [{ "vendor": "ExampleTel", "url": "https://example.com/plans" }] }
```
The model names are placeholders: pick what runs well on the Sprite. Secrets (model subscription, any non-connector keys) are entered at runtime.

## 5. Verified 27 Nov 2026 (docs.fly.io/sprites, fly.io/sprites/ecosystem)
- **Connectors = HTTPS gateway**: `https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>`. No Authorization header; the gateway authenticates the Sprite by Fly.io request signature and injects the stored credential. Calls from outside a Sprite → 401; a connection with no access policy → 403 (deny-all by default; allow by name prefix / labels / all).
- Discovery: `GET https://api.sprites.dev/v1/gateway/list` → `gateway_base_url`, `usage_snippet`, `setup_url`. Oikos parses this defensively (`oikos/gateway.py`) and allows manual overrides.
- **Ollama connector = Ollama Cloud**, not a local server. For "documents never leave the Sprite", install Ollama on the Sprite (`scripts/sprite_setup.sh` with `OIKOS_LOCAL_OLLAMA=1`).
- Box: OAuth, read/download/upload; uploads ≤ 50 MiB, downloads ≤ 64 MiB per response. Pinecone: `indexes/<index>/query`, `…/vectors/upsert` (gateway resolves index host; from a summary, not verbatim). Apify: run actors + read outputs (paths not documented; Oikos uses `v2/acts/<actor>/run-sync-get-dataset-items`).
- CLI: `sprite create|use|console|exec|url|checkpoint create|restore`. Services: `sprite-env services create <name> --cmd … --args a,b --http-port 8080 [--needs x]`; logs at `/.sprite/logs/services/<name>.log`. URL `https://<sprite>-<org>.sprites.app`, auth `sprite` by default, `sprite url update --auth public` to open it.
- Idle Sprites pause; cold boots drop processes, only services restart. Services do not keep a Sprite awake.
- **Still unverified until run on a real Sprite:** exact JSON shape of `/gateway/list`, whether Box base URL already includes `/2.0` (config `box.api_prefix`), whether Ollama Cloud serves `/api/embed` (falls back to hashed embeddings), `sprite-env info` output.
