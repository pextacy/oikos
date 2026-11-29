# PHASES — Oikos

Today: Fri 27 Nov. **Deadline: Mon 30 Nov 11:00 Istanbul** (Sun midnight PST). Target: submit by Sun 29 Nov 22:00 TR.
Rules: no git commit/push without approval · no `.env` · tests only in Phase 5 · the owner makes the public post.

## Phase 0: Setup (27 Nov)
- The owner creates the Fly.io account (the hacksgiving link) and a Sprite. Connect Box, Pinecone, Ollama and Apify through the ecosystem page.
- Do a hello-world per connector, then fill in the **verify** items in DOCS.md.
- Create 12 synthetic sample docs: internet bill, phone contract with auto-renew, dishwasher warranty, car insurance policy, 4 streaming subscriptions, electricity bill, rent contract, gym membership, laptop warranty.
- **Exit:** a file dropped in Box is visible from the Sprite, and Ollama answers on the Sprite.

## Phase 1: Ingest + deadlines (27–28 Nov)
- OCR and extraction schema, the `notice_deadline` computation, the sqlite table, and the web UI deadlines view.
- **Exit:** all 12 docs ingested, with the deadline table correct (spot-checked).

## Phase 2: Memory + Q&A (28 Nov)
- Embeddings into Pinecone, `ask` with Box source links.
- **Exit:** 5 sample questions answered with the correct source.

## Phase 3: Watchers + digest + Uncle (28–29 Nov)
- An Apify actor on 1–2 public price pages (synthetic or a real public page), a diff, an alert.
- Weekly digest (normal and uncle) with the parity check.
- **Exit:** both digests are rendered, and the parity check passes.

## Phase 4: Polish (29 Nov)
- Scale-to-zero scheduling, error states, and a README (setup, connectors, privacy note).

## Phase 5: Tests (29 Nov, afternoon), the final build phase
- pytest: extraction schema validation, notice-deadline maths, digest parity check, price diff, retrieval returns the source id.
- **Exit:** green. Show the results to the owner.

## Phase 6: Ship (29 Nov, evening), with owner approval
- Ask before commit and push. Public repo.
- A demo video of about 90 seconds:
  1. Drop docs in Box.
  2. Deadlines appear.
  3. Ask "warranty on dishwasher?" and get the source.
  4. Price-hike alert.
  5. Uncle-mode digest.
- Claude drafts the post. The owner posts it (tagging @flydotio) and submits the Google Form before **30 Nov 11:00 TR**.

### Checklist
- [ ] Runs on a Sprite · ≥ 1 connector (target 4)
- [x] Built 23–29 Nov
- [ ] Public post tagging @flydotio
- [ ] Form: code link, demo link, description
