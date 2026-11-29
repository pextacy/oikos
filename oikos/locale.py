"""Country / language knowledge for reading household documents from anywhere.

Everything here is data plus small pure functions, so adding a language or a country is a table edit:

- `PROFILES`: per-country date order, default currency, decimal separator and main language;
- `MONTHS`: month names (folded: lower case, no diacritics) in en/de/fr/es/it/pt/nl;
- `KEYWORDS`: the heuristic extractor's labels per concept and language ("due", "renewal", ...);
- `STOPWORDS`: for `detect_language()`, a cheap stopword count (no heavy dependencies).

All keyword patterns are regex fragments written against `fold()`ed text, so "Fälligkeit",
"échéance" and "renovación" are matched as "falligkeit", "echeance" and "renovacion".

Config (all optional): `locale.country` (ISO 3166 alpha-2, the household's country),
`locale.home_currency` (ISO 4217), `locale.date_order` (auto | DMY | MDY | YMD).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

from . import config


# ------------------------------------------------------------------ folding

def fold(s: str) -> str:
    """Lower-case and strip diacritics *one character for one character*, so offsets in the folded
    string are offsets in the original ("Fällig am" -> "fallig am", same length)."""
    out = []
    for ch in s.replace("\u2019", "'").replace("\u2018", "'"):
        low = ch.lower()
        low = low[0] if low else ch
        base = unicodedata.normalize("NFKD", low)
        base = "".join(c for c in base if not unicodedata.combining(c))
        out.append(base[0] if len(base) == 1 else (low if len(low) == 1 else ch))
    return "".join(out)


# ------------------------------------------------------------------ countries

@dataclass(frozen=True)
class Profile:
    country: str
    date_order: str | None      # "DMY" | "MDY" | "YMD"; None = mixed in practice (e.g. Canada)
    currency: str
    decimal: str                # "." or ","
    language: str


def _p(country: str, order: str | None, cur: str, dec: str, lang: str) -> Profile:
    return Profile(country, order, cur, dec, lang)


PROFILES: dict[str, Profile] = {p.country: p for p in [
    _p("US", "MDY", "USD", ".", "en"), _p("CA", None, "CAD", ".", "en"), _p("MX", "DMY", "MXN", ".", "es"),
    _p("GB", "DMY", "GBP", ".", "en"), _p("IE", "DMY", "EUR", ".", "en"), _p("AU", "DMY", "AUD", ".", "en"),
    _p("NZ", "DMY", "NZD", ".", "en"), _p("IN", "DMY", "INR", ".", "en"), _p("ZA", "YMD", "ZAR", ",", "en"),
    _p("SG", "DMY", "SGD", ".", "en"), _p("HK", "DMY", "HKD", ".", "en"), _p("PH", "MDY", "PHP", ".", "en"),
    _p("NG", "DMY", "NGN", ".", "en"), _p("KE", "DMY", "KES", ".", "en"), _p("MY", "DMY", "MYR", ".", "en"),
    _p("DE", "DMY", "EUR", ",", "de"), _p("AT", "DMY", "EUR", ",", "de"), _p("CH", "DMY", "CHF", ".", "de"),
    _p("FR", "DMY", "EUR", ",", "fr"), _p("BE", "DMY", "EUR", ",", "fr"), _p("LU", "DMY", "EUR", ",", "fr"),
    _p("NL", "DMY", "EUR", ",", "nl"), _p("ES", "DMY", "EUR", ",", "es"), _p("PT", "DMY", "EUR", ",", "pt"),
    _p("IT", "DMY", "EUR", ",", "it"), _p("GR", "DMY", "EUR", ",", "el"), _p("FI", "DMY", "EUR", ",", "fi"),
    _p("BR", "DMY", "BRL", ",", "pt"), _p("AR", "DMY", "ARS", ",", "es"), _p("CL", "DMY", "CLP", ",", "es"),
    _p("CO", "DMY", "COP", ",", "es"), _p("PE", "DMY", "PEN", ".", "es"),
    _p("SE", "YMD", "SEK", ",", "sv"), _p("NO", "DMY", "NOK", ",", "no"), _p("DK", "DMY", "DKK", ",", "da"),
    _p("IS", "DMY", "ISK", ",", "is"), _p("PL", "DMY", "PLN", ",", "pl"), _p("CZ", "DMY", "CZK", ",", "cs"),
    _p("HU", "YMD", "HUF", ",", "hu"), _p("RO", "DMY", "RON", ",", "ro"), _p("BG", "DMY", "BGN", ",", "bg"),
    _p("TR", "DMY", "TRY", ",", "tr"), _p("UA", "DMY", "UAH", ",", "uk"), _p("IL", "DMY", "ILS", ".", "he"),
    _p("AE", "DMY", "AED", ".", "ar"), _p("SA", "DMY", "SAR", ".", "ar"), _p("EG", "DMY", "EGP", ".", "ar"),
    _p("JP", "YMD", "JPY", ".", "ja"), _p("CN", "YMD", "CNY", ".", "zh"), _p("KR", "YMD", "KRW", ".", "ko"),
    _p("TW", "YMD", "TWD", ".", "zh"), _p("TH", "DMY", "THB", ".", "th"), _p("ID", "DMY", "IDR", ",", "id"),
    _p("VN", "DMY", "VND", ",", "vi"),
]}

# Currency -> the country it most likely points at (EUR is decided by language, see guess_country).
_CURRENCY_COUNTRY = {p.currency: p.country for p in PROFILES.values() if p.currency != "EUR"}
_CURRENCY_COUNTRY.update({"USD": "US", "CHF": "CH"})
_EUR_BY_LANGUAGE = {"de": "DE", "fr": "FR", "es": "ES", "it": "IT", "pt": "PT", "nl": "NL", "en": "IE",
                    "el": "GR", "fi": "FI"}


def profile(country: str | None = None) -> Profile | None:
    """The profile for `country`, or for config `locale.country` when omitted. None when unknown."""
    c = country if country is not None else config.get("locale.country", None)
    return PROFILES.get(str(c).upper()) if c else None


def home_currency() -> str:
    """The household's currency: locale.home_currency, else the legacy `currency` key, else the
    configured country's currency, else USD."""
    cur = config.get("locale.home_currency", None) or config.get("currency", None)
    if not cur:
        p = profile()
        cur = p.currency if p else "USD"
    return str(cur).upper()


def default_currency() -> str:
    """Currency assumed for an amount printed without any symbol or code."""
    p = profile()
    return p.currency if p else home_currency()


def configured_date_order() -> str:
    """'DMY' | 'MDY' | 'YMD' when the household pinned one, else 'auto'."""
    v = str(config.get("locale.date_order", None) or config.get("date_order", "auto") or "auto").upper()
    aliases = {"DAYFIRST": "DMY", "DD/MM": "DMY", "MONTHFIRST": "MDY", "MM/DD": "MDY", "ISO": "YMD"}
    v = aliases.get(v, v)
    return v if v in ("DMY", "MDY", "YMD") else "auto"


# ------------------------------------------------------------------ months

MONTHS: dict[str, list[tuple[str, ...]]] = {
    "en": [("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",),
           ("june", "jun"), ("july", "jul"), ("august", "aug"), ("september", "sept", "sep"),
           ("october", "oct"), ("november", "nov"), ("december", "dec")],
    "de": [("januar", "janner", "jan"), ("februar", "feb"), ("marz", "mrz"), ("april", "apr"), ("mai",),
           ("juni", "jun"), ("juli", "jul"), ("august", "aug"), ("september", "sep"), ("oktober", "okt"),
           ("november", "nov"), ("dezember", "dez")],
    "fr": [("janvier", "janv"), ("fevrier", "fevr", "fev"), ("mars",), ("avril", "avr"), ("mai",),
           ("juin",), ("juillet", "juil"), ("aout",), ("septembre", "sept"), ("octobre", "oct"),
           ("novembre", "nov"), ("decembre", "dec")],
    "es": [("enero", "ene"), ("febrero", "feb"), ("marzo", "mar"), ("abril", "abr"), ("mayo", "may"),
           ("junio", "jun"), ("julio", "jul"), ("agosto", "ago"), ("septiembre", "setiembre", "sept", "sep"),
           ("octubre", "oct"), ("noviembre", "nov"), ("diciembre", "dic")],
    "it": [("gennaio", "gen"), ("febbraio", "feb"), ("marzo", "mar"), ("aprile", "apr"), ("maggio", "mag"),
           ("giugno", "giu"), ("luglio", "lug"), ("agosto", "ago"), ("settembre", "set"), ("ottobre", "ott"),
           ("novembre", "nov"), ("dicembre", "dic")],
    "pt": [("janeiro", "jan"), ("fevereiro", "fev"), ("marco", "mar"), ("abril", "abr"), ("maio", "mai"),
           ("junho", "jun"), ("julho", "jul"), ("agosto", "ago"), ("setembro", "set"), ("outubro", "out"),
           ("novembro", "nov"), ("dezembro", "dez")],
    "nl": [("januari", "jan"), ("februari", "feb"), ("maart", "mrt"), ("april", "apr"), ("mei",),
           ("juni", "jun"), ("juli", "jul"), ("augustus", "aug"), ("september", "sep"), ("oktober", "okt"),
           ("november", "nov"), ("december", "dec")],
}

MONTH_NUMBER: dict[str, int] = {}
for _lang, _months in MONTHS.items():
    for _i, _names in enumerate(_months, start=1):
        for _n in _names:
            MONTH_NUMBER.setdefault(_n, _i)

# Regex alternation of every (folded) month name, longest first.
MONTH_ALT = "|".join(sorted(MONTH_NUMBER, key=len, reverse=True))


# ------------------------------------------------------------------ keywords

# concept -> language -> regex fragments (on folded text). Order inside a language matters:
# the extractor tries them first to last, so put the specific labels before the generic ones.
KEYWORDS: dict[str, dict[str, list[str]]] = {
    "due": {
        "en": ["due date", "payment due", "due by", "due on", "please pay by", "pay by", "payable by"],
        "de": ["falligkeitsdatum", "fallig am", "falligkeit", "zahlbar bis", "zahlungsziel", "fallig"],
        "fr": ["date d'echeance de paiement", "echeance de paiement", "date limite de paiement", "a payer avant le",
               "payable le", "prelevement le"],
        "es": ["fecha de vencimiento", "fecha limite de pago", "pagar antes del", "vencimiento"],
        "it": ["data di scadenza", "da pagare entro", "pagare entro il", "scadenza pagamento", "scadenza"],
        "pt": ["data de vencimento", "pagar ate", "vencimento"],
        "nl": ["uiterste betaaldatum", "vervaldatum", "te betalen voor", "betalen voor"],
    },
    "renewal": {
        "en": ["renewal date", "auto-renews on", "renews on", "next renewal", "next billing date", "next payment",
               "renews"],
        "de": ["verlangerungsdatum", "verlangerung am", "verlangert sich am", "nachste verlangerung", "verlangerung"],
        "fr": ["date de renouvellement", "renouvellement le", "echeance annuelle", "reconduction le",
               "renouvellement"],
        "es": ["fecha de renovacion", "se renueva el", "proxima renovacion", "renovacion"],
        "it": ["data di rinnovo", "si rinnova il", "prossimo rinnovo", "rinnovo"],
        "pt": ["data de renovacao", "renova em", "proxima renovacao", "renovacao"],
        "nl": ["verlengingsdatum", "wordt verlengd op", "verlenging"],
    },
    "end": {
        "en": ["end date", "term ends", "expiry date", "expires on", "valid until", "lease ends",
               "policy period ends", "minimum term ends", "contract ends"],
        "de": ["vertragsende", "laufzeitende", "mindestlaufzeit bis", "gultig bis", "endet am"],
        "fr": ["date de fin", "fin du contrat", "valable jusqu'au", "expire le"],
        "es": ["fecha de fin", "fin del contrato", "valido hasta", "permanencia hasta"],
        "it": ["data di fine", "fine contratto", "valido fino al"],
        "pt": ["data de termino", "fim do contrato", "valido ate"],
        "nl": ["einddatum", "geldig tot", "looptijd tot"],
    },
    "warranty_end": {
        "en": ["warranty ends", "warranty expires", "coverage ends", "covered until", "warranty valid until",
               "warranty end"],
        "de": ["garantie endet am", "garantieende", "garantie bis"],
        "fr": ["garantie valable jusqu'au", "fin de garantie", "garantie jusqu'au"],
        "es": ["garantia valida hasta", "fin de la garantia", "garantia hasta"],
        "it": ["garanzia valida fino al", "scadenza garanzia", "garanzia fino al"],
        "pt": ["fim da garantia", "garantia ate"],
        "nl": ["einde garantie", "garantie tot"],
    },
    "issued": {
        "en": ["invoice date", "statement date", "bill date", "issued", "date of issue", "purchase date",
               "purchased", "start date", "effective date", "signed"],
        "de": ["rechnungsdatum", "ausgestellt am", "vertragsbeginn", "kaufdatum", "beginn"],
        "fr": ["date de facture", "date d'emission", "date d'effet", "date d'achat", "debut du contrat"],
        "es": ["fecha de factura", "fecha de emision", "fecha de inicio", "fecha de compra"],
        "it": ["data fattura", "data di emissione", "data di inizio", "data di acquisto"],
        "pt": ["data da fatura", "data de emissao", "data de inicio", "data de compra"],
        "nl": ["factuurdatum", "ingangsdatum", "aankoopdatum"],
        "*": ["date", "datum", "fecha", "data"],     # last resort
    },
    "amount": {
        "en": ["amount due", "total due", "balance due", "amount payable", "please pay", "total amount"],
        "de": ["rechnungsbetrag", "zu zahlender betrag", "gesamtbetrag", "zu zahlen"],
        "fr": ["montant a payer", "total a payer", "montant total", "net a payer"],
        "es": ["importe a pagar", "total a pagar", "importe total"],
        "it": ["totale da pagare", "importo da pagare", "importo totale"],
        "pt": ["valor a pagar", "total a pagar", "valor total"],
        "nl": ["te betalen bedrag", "totaalbedrag", "te betalen"],
        "*": ["total", "monthly fee", "monthly price", "monthly rent", "monthly charge", "membership fee",
              "annual premium", "premium", "purchase price", "price", "rent", "fee",
              "monatlicher grundpreis", "monatliche gebuhr", "monatlicher preis", "grundpreis", "monatsbeitrag",
              "jahresbeitrag", "betrag", "summe", "preis",
              "cotisation annuelle", "prime annuelle", "cotisation", "mensualite", "montant", "prix",
              "cuota mensual", "prima anual", "cuota", "importe", "precio",
              "canone mensile", "premio annuo", "canone", "importo", "prezzo",
              "mensalidade", "premio anual", "valor", "preco",
              "maandbedrag", "premie", "bedrag", "prijs", "amount"],
    },
    "vendor_label": {
        "*": ["vendor", "provider", "from", "issued by", "company", "landlord", "insurer", "retailer", "seller",
              "merchant", "supplier", "anbieter", "versicherer", "vermieter", "verkaufer", "lieferant",
              "fournisseur", "assureur", "vendeur", "bailleur", "proveedor", "aseguradora", "vendedor",
              "arrendador", "fornitore", "assicuratore", "venditore", "fornecedor", "seguradora",
              "leverancier", "verzekeraar", "verkoper", "verhuurder"],
    },
    "item_label": {
        "*": ["product", "item", "plan", "service", "vehicle", "property", "premises", "model", "tarif", "tariff",
              "produkt", "leistung", "geratepreis", "forfait", "produit", "offre", "formule", "bien assure",
              "producto", "tarifa", "servicio", "prodotto", "piano", "offerta", "servizio", "produto", "plano",
              "servico", "abonnement", "dienst"],
    },
    "account_label": {
        "*": ["account", "acct", "policy", "customer", "member", "card", "iban", "kundennummer", "vertragsnummer",
              "kunden-nr", "versicherungsnummer", "n° client", "numero client", "numero de contrat",
              "numero de police", "numero de cliente", "numero de poliza", "numero cliente", "codice cliente",
              "numero de conta", "klantnummer", "contractnummer", "polisnummer"],
    },
    "auto_renew_no": {
        "*": [r"(?:will not|does not|won't|doesn't) (?:automatically )?renew", r"no auto-?renew",
              r"verlangert sich nicht", r"keine automatische verlangerung", r"sans (?:tacite )?reconduction",
              r"pas de (?:tacite )?reconduction", r"no se renueva", r"sin renovacion automatica",
              r"non si rinnova", r"senza rinnovo automatico", r"nao (?:se )?renova", r"sem renovacao automatica",
              r"wordt niet (?:automatisch |stilzwijgend )?verlengd"],
    },
    "auto_renew_yes": {
        "*": [r"auto-?renew", r"automatically renew", r"renews automatically", r"rolling (?:monthly )?(?:basis|contract)",
              r"verlangert sich (?:automatisch|stillschweigend|jeweils)", r"automatische verlangerung",
              r"(?:tacite|tacitement) reconduc", r"reconduction tacite", r"renouvellement automatique",
              r"renouvel\w* automatiquement", r"se renueva automaticamente", r"renovacion automatica",
              r"rinnovo automatico", r"si rinnova automaticamente", r"tacito rinnovo",
              r"renovacao automatica", r"renova(?:-se)? automaticamente", r"wordt automatisch verlengd",
              r"stilzwijgend verlengd"],
    },
    "cancel_anytime": {
        "*": [r"cancel (?:at )?any ?time", r"jederzeit kundbar", r"jederzeit kundigen", r"monatlich kundbar",
              r"resiliable a tout moment", r"resiliable a tout instant", r"sans engagement",
              r"cancelar en cualquier momento", r"sin permanencia", r"disdire in qualsiasi momento",
              r"disdicibile in qualsiasi momento", r"cancelar a qualquer momento", r"sem fidelizacao",
              r"(?:altijd|maandelijks|dagelijks) opzegbaar"],
    },
    "notice_word": {
        "*": [r"notice", r"kundigungsfrist", r"kundigung", r"preavis", r"preaviso", r"preavviso", r"disdetta",
              r"aviso previo", r"pre-aviso", r"opzegtermijn", r"opzegging"],
    },
    "monthly": {
        "*": [r"per month", r"/\s?mo\b", r"monthly", r"each month", r"every month", r"a month\b", r"monatlich",
              r"pro monat", r"/\s?monat", r"mensuel", r"par mois", r"/\s?mois", r"mensual", r"al mes",
              r"por mes", r"mensile", r"al mese", r"mensal", r"maandelijks", r"per maand", r"/\s?maand"],
    },
    "yearly": {
        "*": [r"per year", r"/\s?yr\b", r"annual", r"yearly", r"each year", r"jahrlich", r"pro jahr",
              r"jahresbeitrag", r"annuel", r"par an\b", r"anual", r"al ano", r"por ano", r"annuale", r"annuo",
              r"all'anno", r"jaarlijks", r"per jaar"],
    },
    "once": {
        "*": [r"purchase price", r"one-time", r"one time payment", r"einmalig", r"prix d'achat", r"paiement unique",
              r"precio de compra", r"prezzo di acquisto", r"preco de compra", r"aankoopprijs", r"kaufpreis"],
    },
}

# Document type cue words (folded regex fragments).
TYPE_WORDS: dict[str, str] = {
    "warranty": r"warranty|guarantee|garantieschein|garantie(?:zertifikat|karte|urkunde)?\b|garantia|garanzia",
    "policy": r"insurance|insurer|policy ?(?:number|holder)|policyholder|premium|versicherung|versicherer|"
              r"assurance|assureur|seguro|aseguradora|assicurazion|polizza|poliza|apolice|verzekering|"
              r"\bpolis\b|cotisation|prime annuelle",
    "subscription": r"membership|subscription|stream(?:ing|ed)|billing date|abonnement|\babo\b|mitgliedschaft|"
                    r"adhesion|suscripcion|membresia|abbonamento|assinatura|lidmaatschap",
    "contract": r"lease|tenancy|agreement|contract|vertrag|contrat|contrato|contratto|\bbail\b|overeenkomst",
    "bill": r"invoice|\bbill\b|statement|amount due|total due|rechnung|facture|factura|fattura|\bfatura\b|"
            r"bolletta|factuur|nota fiscal|amount payable",
}

GENERIC_TITLE = (r"(?:tax\s+)?(?:invoice|bill|statement|receipt|rechnung|facture|factura|fattura|factuur|"
                 r"contract|agreement|vertrag|contrat|contrato|policy|page \d+.*|seite \d+.*|pagina \d+.*)")

# Number words that show up in notice periods and warranty terms.
NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "twelve": 12, "a": 1, "an": 1,
    "ein": 1, "eine": 1, "einen": 1, "einem": 1, "einer": 1, "zwei": 2, "drei": 3, "vier": 4, "sechs": 6,
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "six_fr": 6, "douze": 12,
    "uno": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "seis": 6, "doce": 12,
    "due": 2, "tre": 3, "quattro": 4, "sei": 6, "dodici": 12,
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "quatro_pt": 4, "doze": 12,
    "een": 1, "twee": 2, "drie": 3, "vier_nl": 4, "zes": 6, "twaalf": 12,
}
NUMBER_WORDS = {k.split("_")[0]: v for k, v in NUMBER_WORDS.items()}
NUMBER_ALT = r"\d{1,3}|" + "|".join(sorted((w for w in NUMBER_WORDS if w not in ("a", "an", "un", "due")),
                                           key=len, reverse=True))

UNIT_DAY = r"days?|tage?n?|jours?|dias?|giorni|giorno|dagen|dag"
UNIT_WEEK = r"weeks?|wochen?|semaines?|semanas?|settimane|settimana|weken|week"
UNIT_MONTH = r"months?|monate?n?|mois|meses|mes|mesi|mese|maanden|maand"
UNIT_YEAR = r"years?|yrs?|jahre?n?|ans?|anos?|anni|anno|jaar|jaren"


def unit_days(unit: str) -> int:
    u = fold(unit)
    if re.fullmatch(UNIT_DAY, u):
        return 1
    if re.fullmatch(UNIT_WEEK, u):
        return 7
    if re.fullmatch(UNIT_MONTH, u):
        return 30
    if re.fullmatch(UNIT_YEAR, u):
        return 365
    return 0


def number_value(token: str) -> int | None:
    t = fold(token).strip()
    if t.isdigit():
        return int(t)
    return NUMBER_WORDS.get(t)


def keywords(concept: str, languages: Iterable[str] | None = None) -> list[str]:
    """Labels for a concept. The detected language comes first, then English, then everything else."""
    table = KEYWORDS.get(concept, {})
    order: list[str] = []
    for lang in list(languages or []) + ["en"] + [k for k in table if k != "*"] + ["*"]:
        if lang in table and lang not in order:
            order.append(lang)
    out: list[str] = []
    for lang in order:
        for kw in table[lang]:
            kw = kw.replace(" ", r"[ \t]+")      # scanned text often has doubled spaces
            if kw not in out:
                out.append(kw)
    return out


def keyword_re(concept: str) -> str:
    return "|".join(keywords(concept))


# ------------------------------------------------------------------ language detection

STOPWORDS: dict[str, set[str]] = {
    "en": set("the and of to your for is this with you by on will be are please from at our we any if not "
              "before after".split()),
    "de": set("der die das und ist nicht mit sie ihr ihre ihren fur von zu den dem des auf bei wird eine einen "
              "einer bis zum zur sich oder".split()),
    "fr": set("le la les et des du est votre vos vous pour une avec sur au aux dans par ce cette qui nous "
              "sont".split()),
    "es": set("el los las y del es su sus usted para una con por que se al como esta este lo nos".split()),
    "it": set("il lo gli e di del della dei che per una con non sono al nel suo sua questo questa ai "
              "alla".split()),
    "pt": set("o os e do da dos das que para uma com seu sua voce nao em no na pelo pela este esta "
              "ao".split()),
    "nl": set("de het een en van is uw u voor met niet op te dat bij aan wordt zijn naar ook dit".split()),
}
_WORD = re.compile(r"[a-z']+")


def language_scores(text: str) -> dict[str, int]:
    words = _WORD.findall(fold(text or "")[:20000])
    scores = {lang: 0 for lang in STOPWORDS}
    for w in words:
        for lang, sw in STOPWORDS.items():
            if w in sw:
                scores[lang] += 1
    return scores


def detect_language(text: str) -> str | None:
    """ISO 639-1 code of the document's main language (en/de/fr/es/it/pt/nl), or None when unsure."""
    scores = language_scores(text)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (best, n1), (_, n2) = ranked[0], ranked[1]
    if n1 < 3 or n1 < n2 * 1.3:
        return None
    return best


def guess_country(text: str, currency: str | None = None, language: str | None = None) -> str | None:
    """Best guess at the country a document comes from: its currency, refined by its language."""
    lang = language if language is not None else detect_language(text)
    cur = (currency or "").upper()
    if cur == "EUR":
        return _EUR_BY_LANGUAGE.get(lang or "")
    if cur == "USD":
        return "US" if lang in (None, "en") else None
    if cur == "CHF":
        return "CH"
    if cur:
        return _CURRENCY_COUNTRY.get(cur)
    return None
