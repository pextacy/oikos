"""Generate the international synthetic sample set (sample_docs/extra/*.pdf + extra/truth.json).

All vendors, people, addresses and numbers are fictional. The 12 original samples
(make_samples.py, sample_docs/pdf) are untouched; the demo depends on them.
Run:  .venv/bin/python sample_docs/make_extra.py

Truth keys beyond the original set: "currency" (ISO 4217), "language" (ISO 639-1), "country"
(ISO 3166) and "expect_review" (review reasons that must be raised).
"""

from __future__ import annotations

import json
from pathlib import Path

from reportlab.lib.pagesizes import A4, LETTER
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parent / "extra"
TRUTH = OUT / "truth.json"

# A font with €, £, ¥ and ₹. STIX Two (SIL Open Font License) ships with macOS; elsewhere fall back
# to Helvetica, which has no ₹ glyph (the rupee is then written as "INR").
_FONT_PATHS = ["/System/Library/Fonts/Supplemental/STIXTwoText.ttf", "/usr/share/fonts/opentype/stix/STIXTwoText.otf"]
FONT, BOLD = "Helvetica", "Helvetica-Bold"
for _p in _FONT_PATHS:
    if Path(_p).exists():
        try:
            pdfmetrics.registerFont(TTFont("Uni", _p))
            FONT = BOLD = "Uni"
            break
        except Exception:
            pass
RUPEE = "₹" if FONT == "Uni" else "INR "

DOCS: list[dict] = [
    {
        "file": "e01_uk_brackenwood_energy_bill.pdf", "size": A4,
        "title": "Brackenwood Energy - Electricity Bill",
        "lines": [
            "Supplier: Brackenwood Energy Ltd",
            "Customer: Priya Hale, 4 Mallow Row, Kettleby KT4 9QX, United Kingdom",
            "Account number: 8812 3390 1174",
            "Bill date: 12/11/2026",
            "Billing period: 10/10/2026 to 09/11/2026",
            "Tariff: Fixed Saver 12M",
            "",
            "Electricity used: 284 kWh at 24.50p per kWh ........ £69.58",
            "Standing charge: 31 days at 53.35p ................ £16.54",
            "VAT at 5% ......................................... £4.31",
            "Amount due: £90.43",
            "Payment due: 03/12/2026",
            "",
            "We will collect this by Direct Debit on or after the due date.",
            "Questions? Call 0300 000 0000 or visit our help pages.",
        ],
        "truth": {"doc_type": "bill", "vendor": "Brackenwood Energy Ltd", "amount": 90.43, "currency": "GBP",
                  "language": "en", "country": "GB", "dates": {"due": "2026-12-03"}},
    },
    {
        "file": "e02_de_funkwelle_mobilfunkvertrag.pdf", "size": A4,
        "title": "Funkwelle Mobilfunk - Vertragsbestätigung",
        "lines": [
            "Anbieter: Funkwelle Mobilfunk GmbH",
            "Kunde: Jonas Berger, Lindenstraße 12, 10115 Berlin",
            "Kundennummer: 4471 0093 2281",
            "Tarif: Funkwelle Allnet 40 GB",
            "Vertragsbeginn: 01.03.2025",
            "Monatlicher Grundpreis: 39,99 € pro Monat",
            "Einmaliger Gerätepreis (Smartphone): 1.234,56 €",
            "",
            "Mindestvertragslaufzeit: 24 Monate, Laufzeitende: 28.02.2027.",
            "Der Vertrag verlängert sich automatisch um jeweils 12 Monate, wenn er nicht",
            "fristgerecht gekündigt wird. Kündigungsfrist: 3 Monate zum Laufzeitende.",
            "Verlängerung am: 01.03.2027",
            "Die Rechnung ist jeweils zum Monatsende fällig und wird per Lastschrift eingezogen.",
        ],
        "truth": {"doc_type": "contract", "vendor": "Funkwelle Mobilfunk GmbH", "amount": 39.99, "currency": "EUR",
                  "auto_renew": True, "notice_period_days": 90, "language": "de", "country": "DE",
                  "dates": {"renewal": "2027-03-01", "notice_deadline": "2026-12-01"}},
    },
    {
        "file": "e03_fr_clairval_assurance_habitation.pdf", "size": A4,
        "title": "Mutuelle Clairval - Contrat d'assurance habitation",
        "lines": [
            "Assureur : Mutuelle Clairval Assurances",
            "Assuré : Camille Roux, 8 rue des Tilleuls, 69003 Lyon",
            "Numéro de contrat : 5520 7781 0042",
            "Formule : Habitation Confort, appartement de 3 pièces",
            "Date d'effet : 15 janvier 2026",
            "Cotisation annuelle : 486,00 € par an, prélevée en une fois",
            "",
            "Le contrat est conclu pour un an et se renouvelle par tacite reconduction",
            "à chaque échéance annuelle. Échéance annuelle : 15 janvier 2027.",
            "Vous pouvez résilier votre contrat avec un préavis de deux mois avant",
            "l'échéance, par lettre ou par courriel.",
            "Franchise : 150,00 € par sinistre.",
        ],
        "truth": {"doc_type": "policy", "vendor": "Mutuelle Clairval Assurances", "amount": 486.0, "currency": "EUR",
                  "auto_renew": True, "notice_period_days": 60, "language": "fr", "country": "FR",
                  "dates": {"renewal": "2027-01-15", "notice_deadline": "2026-11-16"}},
    },
    {
        "file": "e04_jp_sakuraflix_subscription.pdf", "size": A4,
        "title": "Sakuraflix - Subscription Receipt",
        "lines": [
            "Vendor: Sakuraflix K.K.",
            "Member: Ken Mori, Tokyo",
            "Member ID: 3301-7720-4419",
            "Plan: Sakuraflix Premium (4K, 4 screens)",
            "Start date: 2026/03/21",
            "Monthly price: ¥1,490 per month (tax included)",
            "",
            "Your subscription auto-renews every month.",
            "Next billing date: 2026/12/21",
            "You can cancel any time from your account page.",
        ],
        "truth": {"doc_type": "subscription", "vendor": "Sakuraflix K.K.", "amount": 1490.0, "currency": "JPY",
                  "auto_renew": True, "notice_period_days": 0, "country": "JP",
                  "dates": {"renewal": "2026-12-21", "notice_deadline": "2026-12-21"}},
    },
    {
        "file": "e05_ca_maplewave_internet_bill.pdf", "size": LETTER,
        "title": "Maplewave Internet - Monthly Bill",
        "lines": [
            "Provider: Maplewave Internet Inc.",
            "Customer: Sam Tremblay, 55 Spruce Ave, Halifax NS",
            "Account number: 6620 1184 7731",
            "Statement date: 11/20/2026",
            "Plan: Maplewave Gigabit",
            "",
            "Gigabit plan, monthly charge .............. C$79.20",
            "HST ....................................... C$11.88",
            "Amount due: C$91.08",
            "Due date: 12/15/2026",
            "",
            "Billed monthly. Pre-authorized payment will be taken on the due date.",
        ],
        "truth": {"doc_type": "bill", "vendor": "Maplewave Internet Inc.", "amount": 91.08, "currency": "CAD",
                  "language": "en", "country": "CA", "dates": {"due": "2026-12-15"}},
    },
    {
        "file": "e06_in_shaktifit_gym_membership.pdf", "size": A4,
        "title": "ShaktiFit Gym - Membership Confirmation",
        "lines": [
            "Vendor: ShaktiFit Gym",
            "Member: Arjun Mehta, Indiranagar, Bengaluru",
            "Member number: 9100 2234 8871",
            "Plan: Gold membership, all branches",
            f"Membership fee: {RUPEE}2,499.00 per month",
            f"Annual value: {RUPEE}29,988.00 (GST included)",
            "Start date: 05/01/2026",
            "Renewal date: 05/01/2027",
            "",
            "Your membership auto-renews unless you give 15 days' notice before the",
            "renewal date at the front desk or by email.",
        ],
        "truth": {"doc_type": "subscription", "vendor": "ShaktiFit Gym", "amount": 2499.0, "currency": "INR",
                  "auto_renew": True, "notice_period_days": 15, "language": "en", "country": "IN",
                  "dates": {"renewal": "2027-01-05", "notice_deadline": "2026-12-21"}},
    },
    {
        "file": "e07_us_crestline_security_agreement.pdf", "size": LETTER,
        "title": "Crestline Home Security - Monitoring Agreement",
        "pages": [
            [
                "Provider: Crestline Home Security LLC",
                "Customer: Dana Brooks, 310 Willow Creek Rd, Fairview, OH",
                "Account number: 5512-0098-3321",
                "Start date: 02/01/2025",
                "",
                "1. Services. Crestline will monitor the alarm system installed at the premises",
                "24 hours a day and notify emergency services when an alarm signal is received.",
                "2. Equipment. Equipment remains the property of the customer once paid in full.",
                "3. Customer duties. The customer will test the system monthly and keep the",
                "emergency contact list up to date.",
                "4. Limitation of liability. Crestline is not an insurer. See section 9.",
                "(continued on page 2)",
            ],
            [
                "5. Charges. Monthly monitoring fee: $34.99 per month, billed on the 1st.",
                "6. Term. The initial term is 24 months from the start date.",
                "7. Renewal. This agreement automatically renews for successive 12-month terms.",
                "Renewal date: 02/01/2027",
                "8. Cancellation. To stop the renewal, send 60 days' written notice before the",
                "renewal date to cancellations@example.com.",
                "9. Insurance. Customer is responsible for obtaining any insurance.",
                "Signed electronically by both parties.",
            ],
        ],
        "truth": {"doc_type": "contract", "vendor": "Crestline Home Security LLC", "amount": 34.99, "currency": "USD",
                  "auto_renew": True, "notice_period_days": 60, "language": "en", "country": "US",
                  "dates": {"renewal": "2027-02-01", "notice_deadline": "2026-12-03"}},
    },
    {
        "file": "e08_noisy_bluegate_water_scan.pdf", "size": LETTER, "noisy": True,
        "title": "BLUEGATE WATER",
        "lines": [
            "Bluegate Water Co.   -   Utility lnvoice",
            "Cust0mer :  M. Okafor ,  21 Harrow St",
            "Acc0unt   number :  7731 0042 9918",
            "Statement  date :  Nov  14 , 2026",
            "  Water  usage   12.4 kgal  ....  $41.06",
            "  Sewer   ...........  $17.14   ' ,",
            "Amount  due :   $58.20",
            "Due  date :  Dec  9 , 2026",
            "~~ pIease pay by the due date ~~  .  ,",
        ],
        "truth": {"doc_type": "bill", "vendor": "Bluegate Water Co.", "amount": 58.20, "currency": "USD",
                  "dates": {"due": "2026-12-09"}},
    },
    {
        "file": "e09_northpeak_storage_no_dates.pdf", "size": LETTER,
        "title": "Northpeak Storage - Invoice",
        "lines": [
            "Vendor: Northpeak Storage",
            "Customer: Lee Navarro",
            "Unit: 5x10 indoor unit B-14",
            "Monthly rent: $89.00 per month",
            "Amount due: $89.00",
            "",
            "Thank you for storing with Northpeak.",
        ],
        "truth": {"doc_type": "bill", "vendor": "Northpeak Storage", "amount": 89.0, "currency": "USD",
                  "dates": {}, "expect_review": ["missing due date"]},
    },
]


def _page(c: canvas.Canvas, size, title: str, lines: list[str], noisy: bool, page_no: int, pages: int) -> None:
    w, h = size
    if noisy:
        # A grey, slightly rotated "scan": speckles and a crooked text block.
        c.setFillGray(0.93)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setFillGray(0.6)
        for i in range(160):
            c.circle((i * 97) % int(w), (i * 211) % int(h), 0.8, fill=1, stroke=0)
        c.saveState()
        c.translate(30, 20)
        c.rotate(0.8)
    c.setFillGray(0.15)
    c.rect(0, h - 70, w, 70, fill=1, stroke=0)
    c.setFillGray(1)
    c.setFont(BOLD, 16)
    c.drawString(48, h - 44, title + (f"  (page {page_no} of {pages})" if pages > 1 else ""))
    c.setFillGray(0.1 if noisy else 0)
    c.setFont(FONT, 11)
    y = h - 110
    for line in lines:
        c.drawString(48, y, line)
        y -= 18
    if noisy:
        c.restoreState()
    c.setFont(FONT, 8)
    c.setFillGray(0.4)
    c.drawString(48, 40, "SYNTHETIC SAMPLE DOCUMENT for the Oikos demo. Fictional vendor and customer.")


def render(doc: dict) -> None:
    size = doc.get("size", A4)
    c = canvas.Canvas(str(OUT / doc["file"]), pagesize=size)
    c.setTitle(doc["title"])
    pages = doc.get("pages") or [doc["lines"]]
    for i, lines in enumerate(pages, start=1):
        _page(c, size, doc["title"], lines, bool(doc.get("noisy")), i, len(pages))
        c.showPage()
    c.save()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    truth = {}
    for doc in DOCS:
        render(doc)
        truth[doc["file"]] = doc["truth"]
    TRUTH.write_text(json.dumps(truth, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {len(DOCS)} PDFs to {OUT} (font: {FONT})")


if __name__ == "__main__":
    main()
