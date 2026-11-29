# PLAN — Oikos

## 1. Architecture
```
Phone/email → Box "Oikos/Inbox"
                 │ (Box connector: list/download/webhook — verify)
                 ▼
Sprite (Fly.io)  oikos/ingest.py ── OCR (tesseract / ollama vision model) ── extract JSON (ollama, local)
                 │                               │
                 │                               └─► obligations table (sqlite on Sprite volume)
                 └─► embeddings (ollama embed model) ─► Pinecone (connector) {doc_id, vendor, type, dates}
oikos/watch.py ── Apify actor (website content / custom) on vendor price pages ── diff vs last ─► alerts
oikos/ask.py   ── Pinecone query → context → ollama answer + Box link
oikos/digest.py── weekly (scheduler) → email/Telegram (owner choice); persona = normal | uncle
oikos/web.py   ── FastAPI UI: inbox status, deadlines, alerts, ask box
```

## 2. Extraction schema
```json
{ "doc_type": "bill|contract|warranty|policy|subscription|other",
  "vendor": "", "amount": {"value": 0, "currency": "TRY"}, "period": "monthly|yearly|once",
  "dates": { "issued": "", "due": "", "renewal": "", "warranty_end": "", "notice_deadline": "" },
  "auto_renew": true, "notice_period_days": 30, "account_last4": "1234", "confidence": 0.0 }
```
- Validation with pydantic. If confidence is < 0.6 or a date is missing, the document gets a "needs review" badge in the UI.
- `notice_deadline` = renewal − notice_period_days, computed in code, not by the LLM.

## 3. Connectors (verify exact APIs on fly.io/sprites/ecosystem)
| Connector | Use | Why it's necessary |
|---|---|---|
| Box | source of truth for documents, plus source links in answers | Where families already put scans |
| Ollama | local extraction, embeddings, answers | Privacy: documents never leave the Sprite |
| Pinecone | semantic memory across documents | Q&A over years of paperwork |
| Apify | price-page watchers | Detects price creep the documents can't show |

## 4. Scheduling & scale-to-zero
- The Sprite wakes on a Box webhook (if the connector supports it) or on a 30-minute poll, plus a weekly digest job. It sleeps otherwise.
- State: a sqlite file on the Sprite's persistent storage. Pinecone holds the vectors.

## 5. Uncle persona
- The digest renderer takes the same `facts` object. The persona prompt only rewrites the wording, and a parity check confirms every number and date appears unchanged (regex over the amounts and dates).

## 6. Risks
| Risk | Mitigation |
|---|---|
| Connector API unknowns | First hour: read the ecosystem docs and do a hello-world for each connector. If one is blocked, cut it (Apify is optional). |
| Ollama model too slow on a small Sprite | Use a small model (e.g. 3–8B) and OCR first. Batch the ingest. |
| Time (≈ 2.5 days) | Order: Box + Ollama extraction → deadlines UI → Pinecone Q&A → digest + uncle → Apify |
