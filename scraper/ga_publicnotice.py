"""GA Public Notice foreclosure scraper — georgiapublicnotice.com (Georgia Press Assoc).

georgiapublicnotice.com is the same "Public Notice" ASP.NET WebForms platform
(shared base in :mod:`scraper.publicnotice_base`) as tnpublicnotice.com /
ncnotices.com. Restricted to the N GA mountain counties: fannin, gilmer,
lumpkin, rabun, towns, union, white. Tax-sale foreclosures go to the Tax tab
and mortgage/deed-of-trust foreclosures to the Mtg tab; quiet-title /
tax-redemption title actions and post-tax-sale proceedings (excess-fund
interpleaders, equity of redemption) are filtered out.
"""
from __future__ import annotations
import logging
import re
import sys
from datetime import date, timedelta
from typing import List, Optional

from .base import PropertyData
from .config import (
    config,
    GAFORECLOSURES_BASE_URL,
    GAFORECLOSURES_TURNSTILE_SITE_KEY,
    GAFORECLOSURES_CATEGORIES,
    GA_MOUNTAIN_COUNTIES,
)
from .publicnotice_base import (
    LOOKBACK_DAYS,
    PublicNoticeScraper,
    MORTGAGE_FC_PATTERNS,
    TAX_FC_PATTERNS,
    STRONG_TAX_FC_PATTERNS,
    ADDRESS_RE,
    _is_recent_publication,
    extract_street_address,
    normalize_notice_text,
)
from .rawlog import log_raw

logger = logging.getLogger(__name__)

COUNTY_SET = set(GA_MOUNTAIN_COUNTIES)

# Parcel street address inside GA sheriff's-sale notices -- anchored on the
# "known as" / "located on" / "Property address:" phrasing that precedes each
# parcel's street address. Suffix list covers the mortgage-notice phrasings
# ("commonly known as 412 Necowa Cove Overlook", "known as 157 Seaborn Drive")
# as well as the sheriff's-sale ones; longer alternatives come first so a
# suffix is never matched as a prefix of itself.
_GA_PARCEL_ADDR_RE = re.compile(
    r"(?:known as|located on|property\s+address)\s*:?\s+"
    r"(\d{1,5}\s+[A-Za-z0-9.]+(?:\s+[A-Za-z0-9.]+){0,4}"
    r"\s+(?:STREET|ST|AVENUE|AVE|BOULEVARD|BLVD|DRIVE|DR|ROAD|RD|LANE|LN|"
    r"HIGHWAY|HWY|CIRCLE|CIR|PARKWAY|PKWY|PIKE|WAY|TRAIL|TRL|HEIGHTS|"
    r"ESTATES|OVERLOOK|RIDGE|RUN|PASS|HOLLOW|MEADOWS|MEADOW|GLEN|COVE|"
    r"PARK|LOOP|BEND|POINTE|POINT|KNOLL|CREST|SUMMIT|VISTA|GAP|FORD|MILL|"
    r"SPRINGS|SPRING|CREEK|BRANCH|FALLS|SQUARE|PLAZA|CROSSING|XING|TRACE|"
    r"WALK|PATH|TERRACE|TER|COURT|CT|PLACE|PL|ALLEY)\.?)",
    re.IGNORECASE,
)


def _clean_street(addr: Optional[str]) -> Optional[str]:
    """Drop alias chains ("375 Tanglewood Circle nka 254 Tanglewood Circle")."""
    if not addr:
        return None
    return re.split(r"\s+(?:nka|aka|fka|now\s+known\s+as)\s+", addr,
                    flags=re.IGNORECASE)[0].strip()
# Fallback when only a parcel number is given (e.g. Towns County notices).
_GA_PARCEL_NO_RE = re.compile(r"Tax Map\s*&\s*Parcel[:\s]+([0-9A-Za-z]+)", re.IGNORECASE)

# Sale date inside a GA sheriff's-sale notice, e.g. "September 1st, 2026" or
# "the same being July 7, 2026".
_SALE_DATE_RE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})",
    re.IGNORECASE,
)

# GA tax sales are statutorily held on the FIRST TUESDAY of the month.
_FIRST_TUESDAY_RE = re.compile(
    r"first\s+Tuesday\s+in\s+(January|February|March|April|May|June|July|"
    r"August|September|October|November|December)\s*,?\s*(\d{4})",
    re.IGNORECASE,
)

# Sale-language anchors: the auction date is stated next to one of these.
# Used to keep the security-deed / plat / recording date from being read as
# the sale date.
_SALE_ANCHOR_RE = re.compile(
    r"(?:hours\s+of\s+sale|public\s+outcry|will\s+sell|sold\s+at|sell\s+at|"
    r"tax\s+sale|sheriff'?s\s+sale)",
    re.IGNORECASE,
)
# Numeric sale dates ("will on 12/1/2026 sell at public outcry").
_NUMERIC_SALE_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")

# Split a single (bundled) GA tax-sale notice into its per-parcel blocks.
_PARCEL_SPLIT_RE = re.compile(
    r"(?:File\s+#:\s*\d+\s*Map/Parcel Number:|Map\s*&\s*Parcel:|Map/Parcel Number:)\s*"
    r"(.+?)\s+Defendant",
    re.IGNORECASE,
)
# A single-property notice (GA security-deed / power-of-sale mortgage sales)
# carries one parcel and never has the bundled
# "File #: N Map/Parcel Number: X ... Defendant" shape that _PARCEL_SPLIT_RE
# needs, so its labeled parcel number is the fallback listing key.
# Verified live against the GA mountain-county inventory: "Tax Parcel ID:
# 059-029", "Tax Parcel No. 0041062", "APN: 0041-00151", "PIN: 0041062",
# "BEING KNOWN AS PARCEL 0034D 002".
_GA_LABELED_PARCEL_RE = re.compile(
    r"(?:Tax\s+Parcel(?:\s+(?:ID|No\.?|Number))?|"
    r"Tax\s+Map\s*(?:&|and)\s*Parcel(?:\s+Number)?|"
    r"\bMap\s*(?:&|/|and)\s*Parcel(?:\s+Number)?|"
    r"\bAPN\b|\bPIN\b|"
    r"Parcel\s+(?:ID|No\.?|Number))\s*[:#.]?\s*"
    r"([0-9]{1,8}[A-Za-z]?(?:[-\s][0-9]{1,6}[A-Za-z]?){0,2})",
    re.IGNORECASE,
)
# Acreage within a single parcel block. Two forms:
#   * the legal body -- "containing 1,236.7 acres, more or less" (authoritative)
#     / "being 1.045 acres" (mortgage-notice phrasing)
#   * the parcel-line shorthand -- "063 001 / 1236.70 AC" / "2.07 Acs"
# Both may carry thousands commas, so the captured number is passed through
# ``_normalize_acres`` before use.
_CONTAINING_ACRES_RE = re.compile(
    r"(?:containing|being)\s+([\d,]+(?:\.\d+)?)\s+acres?\b", re.IGNORECASE)
# Parcel-line shorthand (".45 Ac", "1236.70 AC", "2.07 Acs"). The integer part
# is optional so a leading-dot decimal like ".45 Ac" is not misread as 45.
_LINE_ACRES_RE = re.compile(
    r"([\d,]+(?:\.[\d,]+)?|\.\d+)\s*(?:Acs?|AC)\b", re.IGNORECASE)

# Signals that a notice is a QUIET-TITLE / TAX-REDEMPTION title-clearing
# proceeding (post-tax-sale), NOT an upcoming tax-sale foreclosure.
_QUIET_TITLE_PATTERNS = [
    r"petition\s+to\s+establish\s+title",
    r"establish\s+title\s+against\s+all\s+the\s+world",
    r"quiet\s+title",
    r"tax\s+sale\s+redemption",
    r"tax\s+deed\s+redemption",
    r"redeem(?:s|ed|ing)?\s+the\s+tax\s+deed",
    r"order\s+for\s+service\s+by\s+publication",
]
# Post-tax-sale proceedings that are NOT upcoming foreclosure sales.
_POST_SALE_PATTERNS = [
    r"excess\s+funds",
    r"surplus\s+funds",
    r"interpleader",
    r"petition\s+for\s+interpleader",
    r"equity\s+of\s+redemption",
    r"foreclosure\s+of\s+equity",
]

# "NOTICE OF FORECLOSURE OF RIGHT TO REDEEM PROPERTY AFTER TAX SALE"
# (O.C.G.A. §§ 48-4-45/48-4-46) is NOT purchasable inventory: the property
# was ALREADY sold at a prior sheriff tax sale, and this court action
# forecloses the former owner's 12-month statutory redemption right.
# Measured 2026-12-03: 6 of 6 active rentals rows (Troup) and 3 active
# mountains rows (Rabun) were this notice type — the board advertised
# already-sold houses as upcoming sales. A plain GA tax sale notice says
# "sell ... the following described property", never "foreclose the right
# to redeem", and the surviving-lien aside ("the right of redemption of
# any taxing authority", in every mortgage notice) does not match either
# pattern — measured over all 292 GA rows with stored notice text.
_RIGHT_TO_REDEEM_PATTERNS = [
    r"foreclos\w*\s+(?:of\s+)?(?:the\s+|all\s+|any\s+|their\s+|your\s+|its\s+)*"
    r"right[s]?\s+(?:to\s+redeem|of\s+redemption)",
    r"the\s+right\s+to\s+redeem\s+the\s+following\s+described\s+property",
]


def is_right_to_redeem(text: str) -> bool:
    """True for the post-tax-sale redemption-foreclosure notice type.

    Notices arrive with OCR line breaks inside the title ("FORECLOSURE |
    OF RIGHT TO REDEEM | PROPERTY"), so whitespace is collapsed first.
    """
    if not text:
        return False
    flat = re.sub(r"\s+", " ", text.lower())
    return any(re.search(p, flat) for p in _RIGHT_TO_REDEEM_PATTERNS)

# Georgia mortgage/bank foreclosures use "Security Deed" + "Power of Sale"
# (the GA equivalent of NC/TN's "deed of trust" / "substitute trustee"). The
# shared MORTGAGE_FC_PATTERNS lacks these GA terms, so without them every
# bank power-of-sale sale fell through to "non-foreclosure" and was dropped
# instead of landing on the Mtg tab (verified 2026-09-22 from raw JSONL).
GA_MORTGAGE_FC_PATTERNS = [
    r"security deed",
    r"power of sale",
    r"sale under (?:the )?(?:notarial )?power",
    r"notice of sale under power",
    r"notarial(?:ly)? conveyanced?",
]


def _ga_has_mortgage(low: str) -> bool:
    """True when *low* (lowercased notice) reads as a GA bank/mortgage sale."""
    return any(re.search(p, low)
               for p in MORTGAGE_FC_PATTERNS + GA_MORTGAGE_FC_PATTERNS)


def _ga_has_strong_tax(low: str) -> bool:
    """Strong GA tax-sale signals: the shared authoritative set plus the GA
    statutory tax-sale language (OCGA 48-4 sheriff tax sales)."""
    return any(re.search(p, low) for p in STRONG_TAX_FC_PATTERNS) or bool(
        re.search(r"tax\s+sale\s+law|sale\s+(?:of\s+)?(?:real\s+property\s+)?"
                  r"for\s+the\s+(?:purpose\s+of\s+)?.*?taxes|taxes\s+levied|"
                  r"levied\s+(?:upon|on|against)|\b48-4\b|\bocga\b|"
                  r"paying\s+(?:of\s+)?(?:delinquent\s+)?taxes",
                  low))

# Civil / file / case action numbers (for de-duplicating same legal case).
_CASE_NO_RE = re.compile(
    r"(?:CIVIL ACTION|FILE|CASE|ACTION)\s+NO\.?\s*([A-Za-z]+\d+)",
    re.IGNORECASE,
)

# County patterns used to pull the *property* county out of a notice body
# (bundled notices may be returned by every county's checkbox search).
_COUNTY_IN_TEXT_PATTERNS = (
    r"COUNTY OF\s+([A-Z][A-Za-z]+)",
    r"([A-Z][A-Za-z]+)\s+County\s*Courthouse",
    r"County:\s*([A-Z][A-Za-z]+)",
    r"([A-Z][A-Za-z]+)\s+County\s*,?\s*(?:Georgia|GA)\b",
    r"STATE OF GEORGIA,?\s*COUNTY OF\s+([A-Z][A-Za-z]+)",
)


class GAPublicNoticeScraper(PublicNoticeScraper):
    """Scraper for GA tax-foreclosure notices from georgiapublicnotice.com."""

    SOURCE_NAME = "ga_publicnotice"
    BASE_URL = GAFORECLOSURES_BASE_URL
    TURNSTILE_SITE_KEY = GAFORECLOSURES_TURNSTILE_SITE_KEY
    RUN_TITLE = "GA PUBLIC NOTICE FORECLOSURES"

    def __init__(
        self,
        search_type: str = "foreclosure",
        delay: float = 1.5,
        use_proxy: bool = False,
        solve_captcha: bool = True,
        lookback_days: int = LOOKBACK_DAYS,
    ):
        # Proxy OFF by default: the container egresses from the same residential
        # IP the operator browses from, and Cloudflare accepts it — but the
        # configured proxy is an IONOS *datacenter* exit that (a) is distrusted
        # and (b) IP-mismatches the 2captcha token, causing rejections. Verified
        # 2026-09-22: browser + container share ip=45.26.156.11 (residential);
        # proxy swaps it for 74.208.178.108 (IONOS). Turnstile failures are the
        # camoufox-in-Docker fingerprint (camoufox#311), NOT the IP.
        super().__init__(search_type=search_type, delay=delay,
                         use_proxy=use_proxy, solve_captcha=solve_captcha,
                         lookback_days=lookback_days)

    def _get_target_counties(self) -> set[str]:
        return COUNTY_SET

    def _county_from_grid_text(self, full_text: str) -> Optional[str]:
        """Pull the GA property county from a grid-row's text.

        The georgiapublicnotice.com result grid lists each notice with its
        newspaper/county label, typically ``County: <Name>`` on the row. Because
        the site's county checkboxes do not reliably filter by the *property*
        county (selecting "Rabun" can return Lumpkin newspaper notices), we
        trust the county named in the row text rather than the checkbox -- the
        notice's own county label reflects the sheriff's-sale jurisdiction.
        """
        return self._county_from_notice_text(full_text)

    @staticmethod
    def _is_quiet_title(text: str) -> bool:
        if not text:
            return False
        return any(re.search(p, text.lower()) for p in _QUIET_TITLE_PATTERNS)

    @staticmethod
    def _is_post_sale(text: str) -> bool:
        if not text:
            return False
        return any(re.search(p, text.lower()) for p in _POST_SALE_PATTERNS)

    @staticmethod
    def _extract_case_number(text: str) -> Optional[str]:
        if not text:
            return None
        m = _CASE_NO_RE.search(text)
        return m.group(1) if m else None

    @staticmethod
    def _is_tax_foreclosure(text: str) -> bool:
        """Authoritative check: keep only upcoming tax-sale foreclosures.

        Rejects quiet-title / tax-redemption title actions and post-sale
        proceedings outright; then applies the shared tax-vs-mortgage
        classifier (county-trustee sales for delinquent property taxes).
        Always rejects deed-of-trust / mortgage foreclosures (bank loan
        defaults), even when the notice mentions taxes as a surviving lien.
        """
        if not text:
            return False
        low = text.lower()
        if GAPublicNoticeScraper._is_quiet_title(low):
            return False
        if GAPublicNoticeScraper._is_post_sale(low):
            return False
        # A redemption-right foreclosure recites the old tax sale too —
        # never let that read as an upcoming purchasable tax sale.
        if is_right_to_redeem(text):
            return False
        # Deed-of-trust / power-of-sale language sinks the notice to the Mtg
        # tab (GA-aware) unless it carries STRONG tax-sale language (a real
        # tax sale conducted under a power of sale).
        if _ga_has_mortgage(low) and not _ga_has_strong_tax(low):
            return False
        return any(re.search(p, low) for p in TAX_FC_PATTERNS)

    @staticmethod
    def _is_mortgage_foreclosure(text: str) -> bool:
        """GA-aware mortgage check: also recognises security-deed / power-of-sale.

        Overrides the shared base so Georgia bank foreclosures (advertised
        under a "Security Deed" / "Power of Sale", not a "deed of trust")
        are classified as mortgage sales for the Mtg tab instead of being
        dropped as non-foreclosure.
        """
        if not text:
            return False
        low = normalize_notice_text(text).lower()
        has_mortgage = _ga_has_mortgage(low)
        if not has_mortgage:
            return False
        # A weak tax aside does not veto the Mtg tab; only STRONG tax-sale
        # language does (that notice belongs on the Tax tab instead).
        return not _ga_has_strong_tax(low)

    @staticmethod
    def _extract_address(text: str) -> Optional[str]:
        return extract_street_address(text)

    @staticmethod
    def _extract_ga_address(text: str, county: str = "") -> Optional[str]:
        """Extract the first *parcel* address from a GA sheriff's-sale notice.

        The notice preamble lists the Tax Commissioner's office / counsel
        addresses (the sale *location*), so we anchor on the ``known as`` /
        ``located on`` phrasing that precedes each parcel's street address.
        When only a parcel number is given (Towns County style), fall back to it.
        """
        from .courthouses import is_courthouse_address
        if not text:
            return None
        body = text.split("File #:", 1)[1] if "File #:" in text else text
        m = _GA_PARCEL_ADDR_RE.search(body)
        if m:
            addr = m.group(1).strip()[:120]
            if not is_courthouse_address(addr, county, "GA"):
                return addr
            return None
        m2 = _GA_PARCEL_NO_RE.search(text)
        if m2:
            # Never "Parcel <PIN>" into the ADDRESS column: a parcel number
            # is not a street address (no geocoding, no map link, and the
            # dashboard pretends it is location the user can verify). The
            # PIN lives in parcel_number; qPublic enrichment supplies the
            # real situs address.
            return None
        return None

    @staticmethod
    def _extract_sale_date(text: str) -> Optional[str]:
        """Extract the GA tax-sale date (ISO `YYYY-MM-DD`).

        GA tax sales are held on the **first Tuesday of the month**; the notice
        phrases this as "first Tuesday in <Month> <Year>". We compute that
        calendar date directly rather than trusting the "the same being <date>"
        gloss, which is sometimes wrong or missing.
        """
        if not text:
            return None
        months = {
            "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
            "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
            "november": 11, "december": 12,
        }
        ft = _FIRST_TUESDAY_RE.search(text)
        if ft:
            try:
                y, mo = int(ft.group(2)), months[ft.group(1).lower()]
                first = date(y, mo, 1)
                offset = (1 - first.weekday()) % 7
                return (first + timedelta(days=offset)).isoformat()
            except (ValueError, KeyError):
                pass
        # Otherwise anchor on sale language. A bare month-name date anywhere
        # in the notice is usually the security-deed / plat / recording date
        # (live 2026-10-27: 9423045 reported 1998-05-19, its deed date, and
        # 9424505/9424527 reported the 2018 plat date) -- never use it.
        for before in (False, True):
            for anchor in _SALE_ANCHOR_RE.finditer(text):
                if before:
                    window = text[max(0, anchor.start() - 90):anchor.start()]
                else:
                    window = text[anchor.end():anchor.end() + 260]
                m = _SALE_DATE_RE.search(window)
                if m:
                    try:
                        return date(int(m.group(3)),
                                    months[m.group(1).lower()],
                                    int(m.group(2))).isoformat()
                    except (ValueError, KeyError):
                        pass
                m = _NUMERIC_SALE_DATE_RE.search(window)
                if m:
                    try:
                        return date(int(m.group(3)), int(m.group(1)),
                                    int(m.group(2))).isoformat()
                    except ValueError:
                        pass
        return None

    @staticmethod
    def _parse_acres(block: str) -> Optional[float]:
        """Parse acreage from a single GA parcel block, handling thousands.

        Prefers the authoritative legal-body "containing X acres" phrase, then
        the parcel-line shorthand ("<n> AC"/"<n> Acs"). Commas are stripped so
        "1,236.7 acres" resolves to 1236.7 rather than a partial 236.7.
        """
        for pat in (_CONTAINING_ACRES_RE, _LINE_ACRES_RE):
            m = pat.search(block)
            if m:
                try:
                    val = float(m.group(1).replace(",", ""))
                except ValueError:
                    continue
                if 0.1 < val < 10000:
                    return val
        return None

    @staticmethod
    def _county_from_notice_text(text: str) -> Optional[str]:
        """County named by a GA sheriff's-sale notice / parcel block itself.

        A bundled notice may be returned by every county's checkbox search, so
        the property's true county must come from the notice body (e.g. "lying
        and being in ... Lumpkin County, Georgia") rather than the search box.
        """
        if not text:
            return None
        for pat in _COUNTY_IN_TEXT_PATTERNS:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                return m.group(1).strip()
        return None

    @staticmethod
    def _make_property(*, county: str, parcel_no: Optional[str], street: Optional[str],
                       address: Optional[str], acres: Optional[float], desc: str,
                       kind: str, auction_date: Optional[str],
                       detail_url: Optional[str], listing_id: str,
                       source: str = "ga_publicnotice") -> PropertyData:
        """Build one PropertyData row (shared by bundled and single notices).

        ``source`` names the producing scraper so a subclass (the rentals
        scraper) writes its own rows through the same parser.
        Map links are built at extraction time (pure URL builders, no network)
        so the Telegram alert sent at insert time already carries Maps + GIS.
        GIS is parcel-deep via qPublic; Maps only for real street addresses
        (not "Parcel <no>" placeholders).
        """
        from .gis_urls import get_ga_gis_url
        from .nc_gis_lookup import build_google_maps_url
        return {
            "source": source,
            "source_listing_id": listing_id,
            "url": detail_url,
            "address": address[:120] if address else None,
            "city": None,
            "county": county,
            "state": "GA",
            "zip_code": None,
            "latitude": None,
            "longitude": None,
            "price": None,
            "acres": acres,
            "description": desc,
            "property_type": kind,
            "image_url": None,
            "court_case": None,
            "auction_date": auction_date,
            "parcel_number": parcel_no,
            "raw_source_text": desc,
            "raw_paragraph": desc,
            "gis_url": get_ga_gis_url(county, parcel_no or ""),
            "google_maps_url": (
                build_google_maps_url(None, None, street, None, county, state="GA")
                if street else None
            ),
        }

    @staticmethod
    def _parse_single_parcel(text: str, county: str,
                             auction_date: Optional[str],
                             detail_url: Optional[str],
                             kind: str = "mortgage_foreclosure",
                             fallback_key: Optional[str] = None,
                             source: str = "ga_publicnotice"
                             ) -> List[PropertyData]:
        """One row for a notice that is NOT the bundled tax-sale block format.

        GA mortgage / security-deed "Notice of Sale Under Power" notices name a
        single property and never carry the
        "File #: N Map/Parcel Number: X ... Defendant" shape that
        ``_PARCEL_SPLIT_RE`` requires, so they used to fall through and be
        dropped silently as "No parcels parsed" (verified live 2026-10-27: 11
        of 12 GA mountain-county candidates per run).

        Keyed on the labeled parcel number when present (duplicate postings of
        the same property then collapse), else the street address, else the
        listing id (SP case / pk id) so address-less notices still get a row.
        """
        parcel_no = None
        m = _GA_LABELED_PARCEL_RE.search(text)
        if m:
            parcel_no = m.group(1).strip()

        street = None
        addr_m = _GA_PARCEL_ADDR_RE.search(text)
        if addr_m:
            candidate = _clean_street(addr_m.group(1).strip())
            from .courthouses import is_courthouse_address
            if candidate and not is_courthouse_address(candidate, county, "GA"):
                street = candidate

        if not parcel_no and not street and not fallback_key:
            return []
        if parcel_no:
            listing_id = f"{county}:{parcel_no}"
        elif street:
            slug = re.sub(r"[^a-z0-9]+", "-", street.lower()).strip("-")
            listing_id = f"{county}:addr:{slug}"
        else:
            listing_id = f"{county}:notice:{fallback_key}"
        # No street in the notice: address stays EMPTY (the PIN is not an
        # address — see _extract_ga_address); qPublic enrichment backfills
        # the verified situs address later.
        address = street

        return [GAPublicNoticeScraper._make_property(
            county=county, parcel_no=parcel_no, street=street, address=address,
            acres=GAPublicNoticeScraper._parse_acres(text),
            desc=text.strip(), kind=kind, auction_date=auction_date,
            detail_url=detail_url, listing_id=listing_id, source=source)]

    @staticmethod
    def _parse_parcels(text: str, county: str, auction_date: Optional[str],
                       detail_url: Optional[str],
                       kind: str = "tax_foreclosure",
                       fallback_key: Optional[str] = None,
                       source: str = "ga_publicnotice") -> List[PropertyData]:
        """Split a bundled GA foreclosure notice into one record per parcel.

        Each block is its own listing, keyed on ``<county>:<parcel_number>`` so
        the same parcel across duplicate postings collapses but distinct
        parcels do not. The county is the one the notice body itself names
        (falling back to the grid-derived county) -- never the search box.
        ``kind`` tags the rows (``tax_foreclosure`` or ``mortgage_foreclosure``).

        Notices that aren't the bundled tax-sale shape (single-property
        mortgage / power-of-sale sales) fall back to
        :meth:`_parse_single_parcel`.
        """
        fallback_county = (county or "").lower().strip()
        matches = list(_PARCEL_SPLIT_RE.finditer(text))
        if not matches:
            return GAPublicNoticeScraper._parse_single_parcel(
                text, fallback_county, auction_date, detail_url, kind=kind,
                fallback_key=fallback_key, source=source)
        parcels: List[PropertyData] = []
        for i, m in enumerate(matches):
            start = m.start()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            block = text[start:end]
            parcel_no = m.group(1).strip()
            block_county = (GAPublicNoticeScraper._county_from_notice_text(block)
                            or fallback_county).lower().strip()

            addr_m = _GA_PARCEL_ADDR_RE.search(block)
            street = _clean_street(addr_m.group(1).strip()) if addr_m else None
            if street:
                from .courthouses import is_courthouse_address
                if is_courthouse_address(street, block_county, "GA"):
                    street = None
            address = street  # never "Parcel <PIN>": a PIN is not an address
            parcels.append(GAPublicNoticeScraper._make_property(
                county=block_county, parcel_no=parcel_no, street=street,
                address=address,
                acres=GAPublicNoticeScraper._parse_acres(block),
                desc=block.strip(), kind=kind, auction_date=auction_date,
                detail_url=detail_url, source=source,
                listing_id=f"{block_county}:{parcel_no}"))
        return parcels

    def _get_categories(self) -> str:
        """Comma-separated popular-search categories to sweep.

        Subclasses narrow the scope (the rentals scraper keeps tax sales
        only). Category selection posts back, so each entry re-filters the
        county list before the per-county search loop.
        """
        return GAFORECLOSURES_CATEGORIES

    def scrape(self) -> List[PropertyData]:
        """Run the scraper: search georgiapublicnotice.com and extract qualifying cases."""
        target = self._get_target_counties()
        print(f"\n  {self.RUN_TITLE} - {len(target)} target counties")
        print(f"  Search type: {self.search_type}")
        print(f"  Proxy: {'enabled' if self.use_proxy else 'disabled'}")
        print(f"  Captcha solving: {'enabled' if self.solve_captcha else 'disabled (search only)'}")
        print()

        properties = []

        proxy_cfg = {"server": config.PROXY_URL} if self.use_proxy and config.PROXY_URL else None

        from .base import camoufox_context
        with camoufox_context(proxy=proxy_cfg) as page:
            page.set_viewport_size({"width": 1920, "height": 1080})
            page.set_extra_http_headers({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            })

            try:
                print("  [1/4] Connecting to georgiapublicnotice.com ...", end=" ", flush=True)
                page.goto(self.BASE_URL + "/", wait_until="domcontentloaded", timeout=30000)
                session_id = self._extract_session(page.url)
                if not session_id:
                    logger.error("Could not extract session ID")
                    return []
                print(f"session={session_id}")

                categories = [c.strip() for c in self._get_categories().split(",") if c.strip()]
                print(f"  [2/4] Searching GA mountain-county sales across {len(categories)} categories: {categories}")
                print(f"  Keep only notices published in the last {self._window_days()} days")
                all_records = []
                global_seen_pk = set()
                for category in categories:
                    self._select_category(page, category)
                    for county in sorted(target):
                        old_pks = self._grid_pks(page)
                        self._select_county(page, county)
                        self._submit_search(page)
                        self._wait_grid_refresh(page, old_pks)

                        recs = self._parse_grid_records(page)

                        seen_pk = set(r["pk_id"] for r in recs)
                        info = self._page_info(page)
                        if info:
                            cur, total = info["cur"], info["total"]
                            while cur < total:
                                if not self._goto_next_page(page, cur + 1):
                                    break
                                more = self._parse_grid_records(page)
                                for r in more:
                                    if r["pk_id"] in seen_pk:
                                        continue
                                    seen_pk.add(r["pk_id"])
                                    recs.append(r)
                                # Grid sorts newest-first; stop once the first
                                # row on a page is past the lookback window.
                                if more and not _is_recent_publication(
                                        more[0].get("full_text") or "",
                                        days=self._window_days()):
                                    break
                                nxt = self._page_info(page)
                                if not nxt:
                                    break
                                cur, total = nxt["cur"], nxt["total"]
                        # Drop records published before the lookback window.
                        recs = [r for r in recs
                                if _is_recent_publication(r.get("full_text") or "",
                                                          days=self._window_days())]
                        # Collapse notices seen under an earlier county's
                        # (unreliable) checkbox selection; the grid-text county
                        # is authoritative, so the true county governs the
                        # record's *source_listing_id* and dedup.
                        fresh = [r for r in recs
                                 if r["pk_id"] not in global_seen_pk]
                        global_seen_pk.update(r["pk_id"] for r in fresh)
                        all_records.extend(fresh)
                        print(f"    [{category}] {county}: {len(recs)} recent notices, "
                              f"{len(fresh)} new")

                records = all_records
                print("  [3/4] Parsing results ...")
                print(f"  Found {len(records)} total notices")

                target_records = [r for r in records if (r.get("county") or "").lower() in target]
                print(f"  {len(target_records)} in target counties")

                pre_filtered = []
                quiet_skipped = 0
                postsale_skipped = 0
                for r in target_records:
                    full = r.get("full_text") or ""
                    if self._is_quiet_title(full):
                        quiet_skipped += 1
                    elif self._is_post_sale(full):
                        postsale_skipped += 1
                    else:
                        pre_filtered.append(r)
                target_records = pre_filtered
                print(f"  {quiet_skipped} quiet-title; {postsale_skipped} post-sale dropped; "
                      f"{len(target_records)} foreclosure-sale candidates remain")

                print(f"  [4/4] Extracting details ({len(target_records)} cases) ...")
                for i, rec in enumerate(target_records):
                    print(f"    [{i+1}/{len(target_records)}] {rec['sp_case'] or rec['pk_id']} - {rec.get('county', '?')}",
                          end=" ", flush=True)
                    try:
                        props = self._extract_detail(page, session_id, rec)
                    except Exception as e:
                        logger.warning("Detail extraction crashed for %s: %s", rec.get("pk_id"), e)
                        props = []
                    if props:
                        print(f"-> {len(props)} qualifying parcel(s)")
                        properties.extend(props)
                    else:
                        print("(skipped)")

            finally:
                pass

        return properties

    # ---- browser interactions ---------------------------------------------

    def _select_category(self, page, category: str) -> None:
        """Select a popular-search category (triggers an auto-postback)."""
        page.select_option('select[id*="ddlPopularSearches"]', category)
        page.wait_for_timeout(5000)
        for _ in range(10):
            try:
                page.wait_for_selector('input[id*="lstCounty"]', state="attached", timeout=3000)
                break
            except Exception:
                page.wait_for_timeout(1000)

    def _select_county(self, page, county: str) -> None:
        """Check a single county checkbox (ASP.NET auto-postbacks per check)."""
        page.evaluate(
            """(c) => {
                const boxes = Array.from(document.querySelectorAll('input[id*="lstCounty"]'));
                for (const b of boxes) {
                    const lbl = b.closest('label') || b.parentElement;
                    const t = (lbl ? lbl.innerText : '').trim().toLowerCase();
                    if (t === c) { b.click(); return; }
                }
            }""",
            county.lower(),
        )
        page.wait_for_timeout(3000)

    def _submit_search(self, page) -> None:
        """Click the search ("Go") button to run the filtered query."""
        page.evaluate(
            "() => { const b = document.getElementById("
            "'ctl00_ContentPlaceHolder1_as1_btnGo1'); if (b) b.click(); }"
        )
        try:
            page.wait_for_load_state("domcontentloaded", timeout=30000)
        except Exception:
            pass
        try:
            page.wait_for_selector('input[id*="hdnPKValue"]', state="attached", timeout=20000)
        except Exception:
            pass
        page.wait_for_timeout(2000)

    # ---- detail extraction --------------------------------------------------

    def _extract_detail(self, page, session_id: str, record: dict) -> List[PropertyData]:
        """Navigate to detail, pass the Turnstile gate, extract per-parcel records.

        Returns a LIST of PropertyData (a single GA notice may bundle many
        parcels), or an empty list if the notice is rejected (too short,
        quiet-title / post-sale, non-foreclosure, or no parseable parcels).
        """
        pk_id = record["pk_id"]
        raw_text = self._extract_notice_text(page, session_id, pk_id)
        if not raw_text:
            return []

        # Authoritative classification on the full notice text: tax sales go
        # to the Tax tab, mortgage/deed-of-trust sales to the Mtg tab.
        if self._is_quiet_title(raw_text):
            log_raw(
                self.SOURCE_NAME, listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="GA",
                decision="dropped_quiet_title",
                reason="quiet-title / tax-redemption title action",
                raw_text=raw_text,
                url=f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}",
            )
            logger.info("Dropping quiet-title/tax-redemption %s", pk_id)
            return []
        if self._is_post_sale(raw_text):
            log_raw(
                self.SOURCE_NAME, listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="GA",
                decision="dropped_post_sale",
                reason="post-sale proceeding (excess funds / redemption)",
                raw_text=raw_text,
                url=f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}",
            )
            logger.info("Dropping post-sale proceeding %s", pk_id)
            return []
        if is_right_to_redeem(raw_text):
            log_raw(
                self.SOURCE_NAME, listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="GA",
                decision="dropped_right_to_redeem",
                reason="foreclosure of a post-tax-sale redemption right — "
                       "the property already sold; nothing to buy",
                raw_text=raw_text,
                url=f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}",
            )
            logger.info("Dropping right-to-redeem notice %s", pk_id)
            return []
        is_tax = self._is_tax_foreclosure(raw_text)
        is_mtg = self._is_mortgage_foreclosure(raw_text)
        if not (is_tax or is_mtg):
            log_raw(
                self.SOURCE_NAME, listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="GA",
                decision="dropped_non_foreclosure",
                reason="neither tax-sale nor mortgage-foreclosure signal",
                raw_text=raw_text,
                url=f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}",
            )
            logger.info("Dropping non-foreclosure %s", pk_id)
            return []
        kind = "tax_foreclosure" if is_tax else "mortgage_foreclosure"

        auction_date = self._extract_sale_date(raw_text)
        county = (record.get("county") or "").lower().strip()
        detail_url = f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}"
        parcels = self._parse_parcels(raw_text, county, auction_date, detail_url,
                                      kind=kind,
                                      fallback_key=record.get("sp_case") or pk_id,
                                      source=self.SOURCE_NAME)
        if not parcels:
            logger.warning("No parcels parsed for %s (county=%s)", pk_id, county)
            log_raw(
                self.SOURCE_NAME, listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="GA",
                decision="dropped_no_key",
                reason="no parcel number, street address, or listing key",
                raw_text=raw_text, url=detail_url,
            )
        else:
            log_raw(
                self.SOURCE_NAME, listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="GA",
                decision="kept_tax" if kind == "tax_foreclosure" else "kept_mortgage",
                reason=f"{len(parcels)} parcel(s) split from bundled notice",
                raw_text=raw_text, url=detail_url,
            )
        return parcels


def scrape_with_enrichment(
    solve_captcha: bool = True,
    enrich: bool = True,
) -> List[PropertyData]:
    """Run the GA tax-foreclosure scraper.

    GA has no statewide parcel/GIS enrichment source, so ``enrich`` is accepted
    for API parity but no map enrichment is performed.
    """
    scraper = GAPublicNoticeScraper(solve_captcha=solve_captcha)
    properties = scraper.run()
    return properties
