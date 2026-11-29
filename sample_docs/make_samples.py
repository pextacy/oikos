"""Generate 12 synthetic household documents (PDF) plus ground truth for measuring extraction.

All vendors, people, addresses and numbers are fictional.
Run:  .venv/bin/python sample_docs/make_samples.py
"""

from __future__ import annotations

import json
from pathlib import Path

from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parent / "pdf"
TRUTH = Path(__file__).resolve().parent / "truth.json"

HOLDER = "Alex Rivera, 12 Juniper Lane, Maplewood"

DOCS: list[dict] = [
    {
        "file": "01_nimbus_fiber_bill_nov.pdf",
        "title": "Nimbus Fiber - Monthly Statement",
        "lines": [
            "Vendor: Nimbus Fiber",
            f"Customer: {HOLDER}",
            "Account number: 4401 2287 9931 5520",
            "Statement date: November 18, 2026",
            "Service: Fiber 500 plan (500 Mbps)",
            "",
            "Fiber 500 plan, monthly charge ............ $64.99",
            "Previous balance ......................... $0.00",
            "Amount due: $64.99",
            "Due date: December 8, 2026",
            "",
            "Pay by the due date to avoid a $10 late fee.",
            "Your plan is billed monthly. Thank you for choosing Nimbus Fiber.",
        ],
        "truth": {"doc_type": "bill", "vendor": "Nimbus Fiber", "amount": 64.99,
                  "dates": {"due": "2026-12-08"}},
    },
    {
        "file": "02_vantel_mobile_contract.pdf",
        "title": "Vantel Mobile - Service Agreement",
        "lines": [
            "Provider: Vantel Mobile",
            f"Subscriber: {HOLDER}",
            "Account number: 7781-0042-6619",
            "Plan: Unlimited 5G, 24-month contract",
            "Start date: January 15, 2025",
            "Monthly fee: $45.00 per month",
            "",
            "Term. The minimum term is 24 months. Minimum term ends: January 15, 2027.",
            "Renewal. This contract will automatically renew on a rolling monthly basis",
            "at the then-current list price (currently $55.00 per month).",
            "Renewal date: January 15, 2027",
            "Cancellation. To avoid automatic renewal, give 30 days' written notice",
            "before the renewal date.",
        ],
        "truth": {"doc_type": "contract", "vendor": "Vantel Mobile", "amount": 45.00, "auto_renew": True,
                  "notice_period_days": 30,
                  "dates": {"renewal": "2027-01-15", "notice_deadline": "2026-12-16"}},
    },
    {
        "file": "03_kelvinware_dishwasher_warranty.pdf",
        "title": "Kelvinware Appliances - Limited Warranty Certificate",
        "lines": [
            "Issued by: Kelvinware Appliances",
            f"Owner: {HOLDER}",
            "Product: Kelvinware DW-450 dishwasher",
            "Serial: KW-DW450-88213",
            "Purchase date: December 20, 2024",
            "Purchase price: $749.00",
            "",
            "This product is covered against defects in materials and workmanship",
            "for 24 months from the purchase date.",
            "Warranty expires: December 20, 2026",
            "Covered: pump, control board, door seal, labour.",
            "To claim, call Kelvinware support with your serial number before expiry.",
        ],
        "truth": {"doc_type": "warranty", "vendor": "Kelvinware Appliances", "amount": 749.00,
                  "dates": {"warranty_end": "2026-12-20"}},
    },
    {
        "file": "04_harbor_mutual_car_policy.pdf",
        "title": "Harbor Mutual Insurance - Auto Policy Declarations",
        "lines": [
            "Insurer: Harbor Mutual Insurance",
            f"Policyholder: {HOLDER}",
            "Policy number: HM-5520-1187-3304",
            "Vehicle: 2019 Corvane Sedan",
            "Effective date: January 4, 2026",
            "Policy period ends: January 4, 2027",
            "Annual premium: $1,284.00",
            "",
            "This policy renews automatically each year at the renewal premium we offer.",
            "Renewal date: January 4, 2027",
            "If you do not wish to renew, notify us at least 21 days before the renewal date.",
        ],
        "truth": {"doc_type": "policy", "vendor": "Harbor Mutual Insurance", "amount": 1284.00, "auto_renew": True,
                  "notice_period_days": 21,
                  "dates": {"renewal": "2027-01-04", "notice_deadline": "2026-12-14"}},
    },
    {
        "file": "05_streamly_subscription.pdf",
        "title": "Streamly - Subscription Receipt",
        "lines": [
            "Vendor: Streamly",
            f"Member: {HOLDER}",
            "Plan: Premium (4K, 4 screens)",
            "Monthly price: $22.99 per month",
            "Invoice date: November 3, 2026",
            "Next billing date: December 3, 2026",
            "",
            "Your membership renews automatically every month.",
            "Cancel at least 1 day before the next billing date to avoid being charged.",
            "Hours streamed this period: 41",
        ],
        "truth": {"doc_type": "subscription", "vendor": "Streamly", "amount": 22.99, "auto_renew": True,
                  "notice_period_days": 1,
                  "dates": {"renewal": "2026-12-03", "notice_deadline": "2026-12-02"}},
    },
    {
        "file": "06_flickbox_subscription.pdf",
        "title": "FlickBox - Membership Confirmation",
        "lines": [
            "Vendor: FlickBox",
            f"Member: {HOLDER}",
            "Plan: Standard with ads",
            "Monthly price: $11.99 per month",
            "Invoice date: November 12, 2026",
            "Next billing date: December 12, 2026",
            "",
            "Subscription renews automatically each month until cancelled.",
            "Cancel any time before the next billing date.",
            "Hours streamed this period: 6",
        ],
        "truth": {"doc_type": "subscription", "vendor": "FlickBox", "notice_period_days": 0, "amount": 11.99, "auto_renew": True,
                  "dates": {"renewal": "2026-12-12", "notice_deadline": "2026-12-12"}},
    },
    {
        "file": "07_cinemoth_subscription.pdf",
        "title": "Cinemoth - Subscription Receipt",
        "lines": [
            "Vendor: Cinemoth",
            f"Member: {HOLDER}",
            "Plan: Classic Films",
            "Monthly price: $8.99 per month",
            "Invoice date: November 27, 2026",
            "Next billing date: December 27, 2026",
            "",
            "Your subscription renews automatically every month.",
            "Cancel any time before the next billing date.",
            "Hours streamed this period: 0",
        ],
        "truth": {"doc_type": "subscription", "vendor": "Cinemoth", "notice_period_days": 0, "amount": 8.99, "auto_renew": True,
                  "dates": {"renewal": "2026-12-27", "notice_deadline": "2026-12-27"}},
    },
    {
        "file": "08_tunevault_subscription.pdf",
        "title": "Tunevault - Family Plan Receipt",
        "lines": [
            "Vendor: Tunevault",
            f"Member: {HOLDER}",
            "Plan: Family (6 accounts)",
            "Monthly price: $16.99 per month",
            "Invoice date: November 19, 2026",
            "Next billing date: December 19, 2026",
            "",
            "Renews automatically each month. Cancel any time in account settings.",
            "Hours streamed this period: 23",
        ],
        "truth": {"doc_type": "subscription", "vendor": "Tunevault", "notice_period_days": 0, "amount": 16.99, "auto_renew": True,
                  "dates": {"renewal": "2026-12-19", "notice_deadline": "2026-12-19"}},
    },
    {
        "file": "09_brightline_energy_bill.pdf",
        "title": "Brightline Energy - Electricity Bill",
        "lines": [
            "Vendor: Brightline Energy",
            f"Customer: {HOLDER}",
            "Account number: 3009 1145 2288",
            "Bill date: November 20, 2026",
            "Billing period: October 19 - November 18 (412 kWh)",
            "",
            "Energy charge ........................... $96.10",
            "Delivery charge ......................... $22.32",
            "Total due: $118.42",
            "Payment due: December 11, 2026",
        ],
        "truth": {"doc_type": "bill", "vendor": "Brightline Energy", "amount": 118.42,
                  "dates": {"due": "2026-12-11"}},
    },
    {
        "file": "10_oakridge_lease.pdf",
        "title": "Oakridge Property Management - Residential Lease Agreement",
        "lines": [
            "Landlord: Oakridge Property Management",
            f"Tenant: {HOLDER}",
            "Premises: Apartment 4B, 12 Juniper Lane",
            "Start date: June 1, 2026",
            "Lease ends: May 31, 2027",
            "Monthly rent: $1,650.00 per month, payable on the 1st",
            "",
            "Renewal. At the end of the term this lease renews automatically for another",
            "12 months unless either party gives 60 days' written notice.",
            "Renewal date: May 31, 2027",
            "Security deposit held: $1,650.00",
        ],
        "truth": {"doc_type": "contract", "vendor": "Oakridge Property Management", "amount": 1650.00,
                  "auto_renew": True, "notice_period_days": 60,
                  "dates": {"renewal": "2027-05-31", "notice_deadline": "2027-04-01"}},
    },
    {
        "file": "11_ironpulse_gym_membership.pdf",
        "title": "IronPulse Gym - Annual Membership",
        "lines": [
            "Vendor: IronPulse Gym",
            f"Member: {HOLDER}",
            "Member number: 2200-7713-0094",
            "Plan: Annual all-access membership",
            "Monthly fee: $39.00 per month",
            "Start date: January 10, 2026",
            "Renewal date: January 10, 2027",
            "",
            "Your membership auto-renews for another 12 months unless cancelled with",
            "30 days' notice before the renewal date.",
            "Visits in the last 60 days: 0",
        ],
        "truth": {"doc_type": "subscription", "vendor": "IronPulse Gym", "amount": 39.00, "auto_renew": True,
                  "notice_period_days": 30,
                  "dates": {"renewal": "2027-01-10", "notice_deadline": "2026-12-11"}},
    },
    {
        "file": "12_lumora_laptop_warranty.pdf",
        "title": "Lumora Computers - Warranty Registration",
        "lines": [
            "Retailer: Lumora Computers",
            f"Owner: {HOLDER}",
            "Product: Lumora Book 14 laptop",
            "Serial: LB14-3391-2207",
            "Purchase date: March 2, 2025",
            "Purchase price: $1,199.00",
            "",
            "Standard warranty: 2 years parts and labour, battery included.",
            "Warranty valid until: March 2, 2027",
            "Accidental damage is not covered.",
        ],
        "truth": {"doc_type": "warranty", "vendor": "Lumora Computers", "amount": 1199.00,
                  "dates": {"warranty_end": "2027-03-02"}},
    },
]


def render(doc: dict) -> None:
    c = canvas.Canvas(str(OUT / doc["file"]), pagesize=LETTER)
    w, h = LETTER
    c.setTitle(doc["title"])
    c.setFillGray(0.15)
    c.rect(0, h - 70, w, 70, fill=1, stroke=0)
    c.setFillGray(1)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(48, h - 44, doc["title"])
    c.setFillGray(0)
    c.setFont("Helvetica", 11)
    y = h - 110
    for line in doc["lines"]:
        c.drawString(48, y, line)
        y -= 18
    c.setFont("Helvetica-Oblique", 8)
    c.setFillGray(0.4)
    c.drawString(48, 40, "SYNTHETIC SAMPLE DOCUMENT for the Oikos demo. Fictional vendor and customer.")
    c.save()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    truth = {}
    for doc in DOCS:
        render(doc)
        truth[doc["file"]] = doc["truth"]
    TRUTH.write_text(json.dumps(truth, indent=2) + "\n")
    print(f"wrote {len(DOCS)} PDFs to {OUT}")


if __name__ == "__main__":
    main()
