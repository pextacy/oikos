"""Canonical formatting shared by the digest, answers and the parity check.

Output is always English with currency-correct symbols ("$1,284.00", "€9.99", "C$12.99",
"¥1,200", "CHF 12.50"). Parsing (`parse_number`, `find_money`) accepts the other common
spellings and both number conventions ("1.234,56 EUR", "9,99 €", "USD 64.99", "$1284"), so the
parity check and the price watcher compare *values*, not strings.
"""

from __future__ import annotations

import re
from datetime import date

# Output symbols (English conventions). Codes without an entry print as "CHF 12.50".
SYMBOL = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹", "CAD": "C$", "AUD": "A$",
          "NZD": "NZ$", "HKD": "HK$", "SGD": "S$", "BRL": "R$", "MXN": "MX$", "KRW": "₩", "TRY": "₺",
          "RUB": "₽", "ILS": "₪", "VND": "₫", "PHP": "₱"}
SYMBOL_TO_CODE = {"US$": "USD", "C$": "CAD", "CA$": "CAD", "A$": "AUD", "AU$": "AUD", "NZ$": "NZD",
                  "HK$": "HKD", "S$": "SGD", "R$": "BRL", "MX$": "MXN",
                  "$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR", "₩": "KRW", "₺": "TRY",
                  "₽": "RUB", "₪": "ILS", "₫": "VND", "₱": "PHP"}
# ISO 4217 codes we recognise in text ("CHF 12.50", "12,50 EUR"). Any 3-letter code still formats.
ISO_CODES = ("USD EUR GBP JPY INR CAD AUD NZD CHF CNY HKD SGD SEK NOK DKK PLN CZK HUF RON BGN ISK "
             "BRL MXN ARS CLP COP PEN ZAR KRW TWD THB MYR IDR PHP VND ILS AED SAR QAR TRY RUB UAH EGP NGN KES").split()
CODE_ALIASES = {c: c for c in ISO_CODES}
ZERO_DECIMAL = {"JPY", "KRW", "VND", "CLP", "ISK", "IDR", "HUF", "TWD", "COP", "UGX", "PYG"}


def money(value: float | None, currency: str = "USD") -> str:
    if value is None:
        return "?"
    cur = (currency or "USD").upper()
    sym = SYMBOL.get(cur)
    num = f"{value:,.0f}" if cur in ZERO_DECIMAL else f"{value:,.2f}"
    return f"{sym}{num}" if sym else f"{cur} {num}"


def day(d: date) -> str:
    """e.g. 'Dec 8, 2026' — the exact token the parity check looks for."""
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def days_left(n: int) -> str:
    if n < 0:
        return "1 day ago" if n == -1 else f"{-n} days ago"
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    return f"in {n} days"


# ------------------------------------------------------------------ parsing

# A number with optional thousands separators and an optional 1-2 digit decimal part, in either
# the English (1,284.00) or the continental (1.284,00) convention.
NUM = r"\d{1,3}(?:[., ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_SYMS = "|".join(re.escape(k) for k in sorted(SYMBOL_TO_CODE, key=len, reverse=True))
_CODES = "|".join(ISO_CODES)
MONEY_RE = re.compile(
    rf"(?<![A-Za-z])(?P<sym>{_SYMS})\s?(?P<n1>{NUM})(?![\d])"
    rf"|(?<![\w.,])(?P<code>{_CODES})\s?(?P<n2>{NUM})(?![\d])"
    rf"|(?<![\w.,$€£¥₹₩₺₽₪₫₱])(?P<n3>{NUM})\s?(?P<suf>[€£¥₹₩₺₽₪₫₱$](?!\s?\d)|(?:{_CODES})\b)"
)


def parse_number(s: str) -> float | None:
    """'1,284.00' / '1.284,00' / '9,99' / '1284' / '1 284,00' -> float."""
    s = s.strip().replace(" ", " ")
    if not s:
        return None
    s = s.replace(" ", "")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        thou = "." if dec == "," else ","
        s = s.replace(thou, "").replace(dec, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        parts = s.split(sep)
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = parts[0] + "." + parts[1]          # decimal separator
        else:
            s = "".join(parts)                     # thousands separators
    try:
        return float(s)
    except ValueError:
        return None


def find_money(text: str) -> list[tuple[str, float, int, int]]:
    """All amounts in `text` as (currency, value, start, end)."""
    out = []
    for m in MONEY_RE.finditer(text):
        if m.group("sym"):
            cur, num = SYMBOL_TO_CODE[m.group("sym")], m.group("n1")
        elif m.group("code"):
            cur, num = m.group("code").upper(), m.group("n2")
        else:
            suf = m.group("suf")
            cur = SYMBOL_TO_CODE.get(suf) or suf.upper()
            num = m.group("n3")
        v = parse_number(num)
        if v is not None:
            out.append((cur, round(v, 2), m.start(), m.end()))
    return out


def norm_name(s: str) -> str:
    """Normalise a vendor/plan name for matching: case, punctuation, legal suffixes."""
    s = re.sub(r"[^a-z0-9]+", " ", (s or "").lower().replace("&", " and "))
    s = re.sub(r"\b(inc|llc|llp|ltd|limited|co|corp|corporation|company|gmbh|ag|plc|sa|sas|sarl|srl|spa|"
               r"bv|nv|pty|pte|kk|oy|ab|the)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def same_vendor(a: str, b: str) -> bool:
    """'Nimbus Fiber' ~ 'nimbus-fiber' ~ 'Nimbus Fiber, Inc.'; 'Nimbus' ~ 'Nimbus Fiber' (word prefix)."""
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return False
    if na == nb or na.replace(" ", "") == nb.replace(" ", ""):
        return True
    short, long_ = sorted((na, nb), key=len)
    return len(short) >= 4 and (long_.startswith(short + " ") or long_.endswith(" " + short))
