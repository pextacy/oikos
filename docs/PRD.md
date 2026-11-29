# PRD — Oikos

## 0. Header
| Field | Value |
|---|---|
| Hackathon | Hacksgiving (Fly.io) |
| Link | https://fly.io/hacksgiving/ |
| Window | Mon 23 – Sun 29 Nov 2026. Deadline midnight PST on 29 Nov (**30 Nov 11:00 Istanbul**). Winners by email 1 Dec. |
| Prizes | Grand $2,500 · Second $1,500 · Weird Uncle $1,000 (strangest agent) |
| Requirements | Built that week · runs on Fly.io Sprites · uses ≥ 1 Sprites connector · public post tagging @flydotio · Google Form (code link, demo link, 1–2 sentences) · one entry per developer |
| Judges | Daniel Gafni (TypeSafe AI), Carter Rabasa (Box), Scott Johnston (Fly.io), Asaf Ashirov (Pinecone), Michael Chiang (Ollama), Robert-George Crupa (Apify) |
| Judging | No formal rubric. A video demo gives "bonus points". |
| Name | **Oikos**: the household, the root of economy |

## 1. Prize strategy
We can submit only one entry. So:
- **Usefulness** aims at Grand or Second. Household admin is a universal pain.
- **Connector breadth.** The judges come from **Box, Pinecone, Ollama, Apify**, so using all four in a way that's actually needed matters. Each judge sees their own product doing real work.
- **Weird Uncle:** the opt-in "Uncle Oikos" persona gives the same facts in the voice of a grumbling Thanksgiving uncle. It's memorable in the video, and it fits the Hacksgiving theme.

## 2. Problem
Households drown in paperwork:
- bills, insurance policies, rental and phone contracts, warranties, subscriptions;
- important dates are buried in PDFs: renewal, notice periods, end of warranty;
- people miss cancellation windows and get auto-renewed at higher prices;
- they forget warranties and pay for repairs that are covered;
- they don't notice price creep.

Existing tools need manual entry, or send private documents to a cloud model.

## 3. Solution
1. Drop documents into a Box folder (by phone scan or email-to-Box).
2. Oikos, running on a Sprite, reads each document with a **local Ollama model**:
   - document type,
   - vendor,
   - amounts,
   - key dates,
   - notice periods,
   - auto-renew flags.
3. It stores the meaning in **Pinecone** for Q&A and keeps a structured deadline table.
4. **Apify** watchers check vendors' public price pages and plan lists, and alert on increases or cheaper plans.
5. A weekly digest covers: due soon, cancel-by dates, price changes, and "you're paying for X you never use" (a heuristic from subscription docs plus bills).
6. Ask anything, and the answer comes with a link to the source document in Box.

## 4. Goals
- G1. Correct extraction of key dates on ≥ 90% of 12 synthetic sample docs. We report this as measured.
- G2. 4 connectors used, each necessary.
- G3. An end-to-end demo in < 2 minutes of video.
- G4. Uncle mode delivers the same facts as normal mode (factual-parity check in the video).

**Non-goals:** paying bills, logging in to vendor accounts, multi-tenant SaaS.

## 5. Honesty
Only synthetic documents in the repo and the video. Extraction can be wrong, so every deadline links to its source document for checking.
