"""Enrich GA properties with acreage from the counties' own qPublic search.

Georgia has no statewide parcel hub, but every county's qPublic (Schneider
Corp) app exposes the same property search, and the record it resolves prints
the county's Acres figure. Plain HTTP gets Cloudflare-403, so this runs through
the scraper's camoufox browser (one shared session per batch, ~2s between
loads).

Why not the deep links ``gis_urls.get_ga_gis_url`` builds? Those guess the
app's internal ``KeyValue`` spelling per county (``space_at``/``space_count``),
and a wrong guess is invisible: Lumpkin's ``059-029`` became
``KeyValue=059++++-029``, and every load landed on app chrome reading "No
Global Search Results". Measured 2026-11-22: ``acres_source`` is NULL on **all
673 GA rows** — this enricher had never filled a single one. Searching through
the county's own form returns the record the app resolves itself, KeyValue
included, so the key is never guessed.

The measured form contract (2026-11-22; the same recipe is written up in
``ga_county_summary.md`` §Acreage enrichment):

* each county landing page (``Application.aspx?App=<County>CountyGA``) links
  its real-property SEARCH page (``PageTypeID=2``) — Barrow 635/11218/4614,
  Lumpkin 991/20168/8780, Gilmer 672/11357/4736, Union 773/11809/5644;
* that page always exposes ``ctlBodyPane_ctlNN_ctl01_txtParcelID`` and
  ``..._txtAddress`` with the SAME pane's ``..._btnSearch``. The pane index
  varies per county (Barrow 03, Lumpkin 02), so the field is found by
  placeholder and the button by pane;
* ``page.fill()`` is wiped before submit by the app's typeahead — the search
  then returns "500 Results (Maximum)" instead of the parcel — so the value is
  assigned by silent JS instead;
* the pane's button is clicked with ``el.click()``: an overlay makes
  Playwright's actionability checks time out on ``page.click()``;
* a unique hit lands straight on the record report (``PageTypeID=4``), a
  non-unique one on the result list (``PageTypeID=3``) whose rows carry the
  app's own ``KeyValue``.

A record whose Acres field is 0 or empty (Barrow's platted lots, Rabun's Sky
Valley subdivision lots) is settled as ``acres_source='qpublic_none'``: NULL
acreage on those rows is the truth, and the marker keeps the queue from
re-paying a browser session for the same answer every run.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from typing import Dict, List, Optional
from urllib.parse import unquote

from .base import camoufox_context
from .street_canon import tokens_match

logger = logging.getLogger(__name__)

QPUBLIC_BASE = "https://qpublic.schneidercorp.com"
APPS_PATH = os.path.join(os.path.dirname(__file__), "ga_qpublic_apps.json")

# qPublic's ``App=`` slug keeps each county's own capitalisation, and two GA
# counties are CamelCase: "dekalbcountyga" answers an error page, not the app.
APP_SLUGS = {"dekalb": "DeKalb", "mcintosh": "McIntosh"}

QPUBLIC_ACRES_RE = re.compile(r"Acres\s+([0-9][0-9,]*\.?\d*)", re.IGNORECASE)

# Record labels a county may use for the parcel's acreage. Only a two-cell
# label/value row counts: the improvement table below the record repeats
# "Acres" as a COLUMN header, and Lumpkin's map page printed a bogus "Acres"
# value to a body-wide regex.
ACRES_LABELS = ("acres", "total acres", "land acres", "calculated acres",
                "gross acres", "net acres")


# ---------------------------------------------------------------
# Pure parsing (unit-testable without a browser)
# ---------------------------------------------------------------

def normalize_key(value: Optional[str]) -> str:
    """Comparable form of a parcel key: upper-case letters and digits only."""
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def parse_qpublic_acres(body: str) -> Optional[float]:
    """Extract the Acres value from a qPublic report body, or None.

    Kept for the county report pages that are plain text; ``record_acres`` is
    preferred because it reads the labelled field rather than the first
    "Acres"-shaped thing on the page.
    """
    if not body:
        return None
    m = QPUBLIC_ACRES_RE.search(body)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    if not (0 <= value < 100000):
        return None
    return value


def record_fields(table_rows: List[List[str]]) -> Dict[str, str]:
    """Map the two-cell label/value rows of a qPublic record table.

    Rows with any other cell count are skipped: the record carries one-cell
    note rows ("(Note: Not to be used on legal documents)") and the wide
    improvement/sale tables underneath.
    """
    fields: Dict[str, str] = {}
    for row in table_rows or []:
        cells = [(c or "").strip() for c in row]
        if len(cells) != 2 or not cells[0] or not cells[1]:
            continue
        label = re.sub(r"\s+", " ", cells[0]).strip().lower()
        if label not in fields:
            fields[label] = re.sub(r"\s+", " ", cells[1]).strip()
    return fields


def record_acres(fields: Dict[str, str]) -> Optional[float]:
    """The record's acreage, or None when the county publishes none/zero."""
    for label in ACRES_LABELS:
        raw = (fields or {}).get(label)
        if not raw:
            continue
        m = re.search(r"\d[\d,]*\.?\d*", raw)
        if not m:
            continue
        try:
            value = float(m.group(0).replace(",", ""))
        except ValueError:
            continue
        if 0 < value < 100000:
            return value
        # A published 0 is an answer about that label, not about the parcel:
        # keep looking at the other acreage labels, and if none carries a
        # positive figure the caller settles the row via
        # ``record_publishes_no_acres``.
    return None


def record_publishes_no_acres(fields: Dict[str, str]) -> bool:
    """True when the record HAS an Acres field and its value is 0/blank."""
    raw = (fields or {}).get("acres")
    if raw is None:
        return False
    m = re.search(r"\d[\d,]*\.?\d*", raw)
    if m:
        try:
            return float(m.group(0).replace(",", "")) == 0.0
        except ValueError:
            return False
    return True


def _street_tokens(address: Optional[str]) -> List[str]:
    """Comparable street tokens: the part before the city, letters only."""
    head = re.split(r"[,;]", address or "")[0]
    return [t for t in re.sub(r"[^A-Za-z ]", " ", head).upper().split()
            if len(t) > 1]


def address_matches(ours: Optional[str], theirs: Optional[str]) -> bool:
    """Do two street addresses name the same place?

    The house number must agree when we have one (qPublic lists a whole road
    when the number is absent, and a neighbouring lot is a WRONG acreage), and
    the street words must agree on canonical spelling ("MTN"/"MOUNTAIN").
    """
    our_num = re.match(r"\s*(\d+)", ours or "")
    their_num = re.match(r"\s*(\d+)", theirs or "")
    if our_num:
        if not their_num or our_num.group(1) != their_num.group(1):
            return False
    elif not their_num:
        # Neither side has a number: only a road name. Never bind on that.
        return False
    return tokens_match(_street_tokens(ours), _street_tokens(theirs))


def row_key(row: dict) -> str:
    """The app's own parcel key for a result row, from its KeyValue link."""
    m = re.search(r"[?&]KeyValue=([^&]*)", unquote(row.get("href") or ""))
    return normalize_key(m.group(1)) if m else ""


def row_text(row: dict) -> str:
    """All cells of a result row, joined (the county's own spelling)."""
    return " ".join((c or "").strip() for c in row.get("cells") or [])


def _address_cell(row: dict, house_num: str) -> str:
    """The row cell that carries a situs address with our house number."""
    for cell in row.get("cells") or []:
        cell = (cell or "").strip()
        if re.match(rf"^0*{re.escape(house_num)}(?![0-9])\s", cell):
            return cell
    return ""


def result_rows(table_rows: List[dict]) -> List[dict]:
    """Parse a qPublic result list into rows that carry a KeyValue link.

    ``table_rows`` is the DOM dump: ``{"cells": [...], "href": ...}`` per row.
    Rows without a KeyValue link (headers, notes, pagination) are dropped. No
    column order is assumed: the county's own ``KeyValue`` is what identifies
    a row's parcel, and the address is found by the cell that carries the
    house number — Gilmer adds a "Select" column and renders "Parcel ID" and
    "Alternate ID" as two headers over one cell, so indexing by header breaks.
    """
    return [{"cells": [(c or "").strip() for c in row.get("cells") or []],
             "href": row.get("href")}
            for row in table_rows or [] if row.get("href")]


def pick_result_row(rows: List[dict], parcel: Optional[str] = None,
                    address: Optional[str] = None) -> Optional[dict]:
    """Choose the result row that IS our property, or None.

    The app's own KeyValue beats everything (it is the county's spelling of
    the parcel key, not ours). With an address, a single row is enough (the
    county's own form filtered it); several rows need the house number and the
    canonical street words to agree on one cell, and an ambiguous list is
    refused — an acreage from the wrong lot is worse than none.
    """
    rows = rows or []
    if not rows:
        return None
    want = normalize_key(parcel)
    if want:
        for row in rows:
            if row_key(row) == want:
                return row
        # No KeyValue equal to ours (some counties key differently): accept a
        # row whose text carries our key, and let the record's own "Parcel
        # Number" field be the final say.
        hits = [r for r in rows if want and want in normalize_key(row_text(r))]
        return hits[0] if len(hits) == 1 else None
    if len(rows) == 1:
        return rows[0]
    house = re.match(r"\s*(\d+)", address or "")
    if house:
        hits = [r for r in rows
                if address_matches(address, _address_cell(r, house.group(1)))]
        return hits[0] if len(hits) == 1 else None
    return None


def clean_detail_url(url: Optional[str]) -> str:
    """Drop qPublic's per-request ``&Q=`` nonce from a parcel-report link."""
    return re.sub(r"&Q=\d+", "", url or "")


# ---------------------------------------------------------------
# Situs address, land use and the building verdict (rentals product)
# ---------------------------------------------------------------

# An address cell that is really a parcel placeholder ("Parcel 0503C 014",
# or bare PIN-shaped text) — never a location, and it poisons geocoding,
# map links and the address-search anchor. Measured 2026-12-03: every
# active troup row carried its PIN in the address column.
_PIN_ADDRESS_RE = re.compile(
    r"^(?:parcel\b.*|[0-9]{2,8}[A-Z]?(?:[\s-]+[0-9]{1,6}[A-Z]?){0,2})$",
    re.IGNORECASE)


def is_pin_address(address: Optional[str]) -> bool:
    """True when the stored "address" is really a parcel number."""
    a = (address or "").strip()
    return bool(a) and bool(_PIN_ADDRESS_RE.match(a))


# Record labels counties use for the parcel's physical (situs) address.
# The MAILING address is deliberately not on this list — a tax-sale owner
# mails elsewhere; the map must show the LAND.
_SITUS_LABELS = ("location address", "situs address", "property location",
                 "property address", "street address", "house address")
_CITY_LABELS = ("city", "town", "locality", "municipality", "place")
_ZIP_LABELS = ("zip code", "zip", "zipcode", "postal code", "zip4")
# Square-footage labels that only exist when a structure exists.
_BUILDING_SF_LABELS = ("heated square feet", "heated sq ft", "living area",
                       "building square feet", "building area", "bldg sf",
                       "gross building area", "res bldg area",
                       "improved area", "area of building")
# Tax-class / land-use wording that says the parcel is raw.
_UNIMPROVED_WORDS_RE = re.compile(
    r"vacant|unimprov|agricultur|\bag\b|timber|forestry|forest|raw land|"
    r"empty|marsh|wetland|farm", re.IGNORECASE)
_RESIDENTIAL_WORDS_RE = re.compile(
    r"residential|res\s|one family|single family|dwelling|house|cabin|"
    r"mobile|manufactured|townhouse|condo", re.IGNORECASE)


def _clean_field(value: Optional[str]) -> str:
    v = re.sub(r"\s+", " ", value or "").strip()
    return "" if v.upper() in ("N/A", "NONE", "NULL", "-") else v


def record_situs(fields: Dict[str, str]) -> Dict[str, str]:
    """{'street','city','zip'} the record publishes (empty when missing).

    House-address labels count too (Troup repeats the situs under "House
    Address"), but never the owner's mailing address — that is where the
    tax bill goes, not where the land is.
    """
    out = {"street": "", "city": "", "zip": ""}
    for label in _SITUS_LABELS:
        v = _clean_field((fields or {}).get(label))
        if v:
            out["street"] = v
            break
    for label in _CITY_LABELS:
        v = _clean_field((fields or {}).get(label))
        if v:
            out["city"] = v
            break
    for label in _ZIP_LABELS:
        m = re.search(r"\b\d{5}(?:-\d{4})?\b", (fields or {}).get(label, ""))
        if m:
            out["zip"] = m.group(0)
            break
    return out


def city_from_notice(raw_text: Optional[str]) -> str:
    """The city a GA notice names for the parcel ("in the City of
    LaGrange, Troup County") — records do not always publish a clean city
    field, the sale notice always does."""
    m = re.search(r"(?:city|municipality)\s+of\s+([A-Z][A-Za-z'.\- ]{2,28}?)"
                  r"[,\s]+(?:[A-Z][A-Za-z'\- ]+)?\s*County",
                  raw_text or "", re.IGNORECASE)
    return m.group(1).strip() if m else ""


def building_verdict(fields: Dict[str, str]) -> Optional[int]:
    """1 = the tax card shows a structure, 0 = the card says raw, None =
    the card is silent (never guess: for rentals a false 1 buys dirt).

    Evidence order, strongest first:
    * a square-footage figure > 0 ("Heated Square Feet 1400") — a building;
    * class / land-use wording naming the parcel vacant, agricultural,
      timber etc. — raw land, even if a style row happens to linger;
    * residential class + a building style ("R3-Residential" + "One
      Family") — the tax card describes an improved residential parcel
      (raw ground in these cards classes as A/U, never R with a style);
    * otherwise silent.
    """
    for label in _BUILDING_SF_LABELS:
        raw = (fields or {}).get(label)
        m = re.search(r"\d[\d,]*", raw or "")
        if m and int(m.group(0).replace(",", "")) > 0:
            return 1
    classy = " ".join(_clean_field((fields or {}).get(k)) for k in
                      ("class", "land use", "land use description",
                       "property use", "property use description",
                       "use description", "use code description")
                      if (fields or {}).get(k))
    if classy and _UNIMPROVED_WORDS_RE.search(classy):
        return 0
    style = _clean_field((fields or {}).get("style"))
    if style and _UNIMPROVED_WORDS_RE.search(style):
        # a "Vacant" style row outvotes an R-code class: the class says
        # which zone the land sits in, the style says what is on it
        return 0
    if style and _RESIDENTIAL_WORDS_RE.search(classy + " " + style):
        return 1
    return None


def google_maps_link(street: str, city: str, zip_code: str = "",
                     lat: Optional[float] = None,
                     lon: Optional[float] = None,
                     county: str = "") -> str:
    """A WORKING Google Maps link for the parcel — pin first (a verified
    geocode), then the full situs string. A street with no city falls back
    to a county-scoped search ("395 Pine Hill Rd, Troup County, GA") —
    county is certain (the notice sold it), a road inside one county is
    findable on satellite. Never a search built from a PIN."""
    if lat is not None and lon is not None:
        return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
    parts = [p for p in (street, city, zip_code, "GA") if p]
    if len(parts) < 3:
        # no city/zip — a county-scoped street search still resolves
        if street and county and not is_pin_address(street):
            parts = [street, f"{county} County", "GA"]
        else:
            return ""
    from urllib.parse import quote
    return ("https://www.google.com/maps/search/"
            + quote(" ".join(parts)))


# ---------------------------------------------------------------
# Browser layer
# ---------------------------------------------------------------

_FIELD_JS = """(kind) => {
  const want = kind === 'address' ? /address/i : /parcel number|parcel bill/i;
  for (const el of document.querySelectorAll('input[type=text]')) {
      if (!(el.offsetWidth || el.offsetHeight)) continue;
      if (!want.test(el.placeholder || '')) continue;
      const m = /^(ctlBodyPane_ctl\\d+_ctl\\d+)_/.exec(el.id || '');
      if (m) return { id: el.id, pane: m[1] };
  }
  return null;
}"""

_ASSIGN_JS = """(a) => {
  const el = document.getElementById(a.id);
  if (!el) return false;
  // Silent assignment on purpose: page.fill() dispatches the input events
  // that the app's typeahead answers by clearing the field, and the search
  // then posts an empty value ("500 Results (Maximum)" instead of the parcel).
  el.value = a.v;
  return el.value === a.v;
}"""

_CLICK_JS = """(id) => {
  const el = document.getElementById(id);
  if (!el) return false;
  el.click();
  return true;
}"""

_ROWS_JS = """() => Array.from(document.querySelectorAll('table tr')).slice(0, 80)
  .map(tr => ({
      cells: Array.from(tr.querySelectorAll('th,td')).map(
          td => (td.textContent || '').trim().replace(/\\s+/g, ' ')),
      href: (tr.querySelector('a[href*="KeyValue"]') || {}).href || null
  }))"""

_TABLE_JS = """() => Array.from(document.querySelectorAll('table tr')).slice(0, 80)
  .map(tr => Array.from(tr.querySelectorAll('th,td')).map(
      td => (td.textContent || '').trim().replace(/\\s+/g, ' ')))"""

_LINKS_JS = """() => Array.from(document.querySelectorAll('a[href*="PageTypeID=2"]'))
  .map(a => a.getAttribute('href'))"""


def load_apps() -> Dict[str, dict]:
    """Discovered per-county qPublic apps (``scraper/ga_qpublic_apps.json``).

    A county recorded ``found: false`` has no parcel-search page at all, which
    is how the queue keeps an unanswerable county from eating the whole batch.
    """
    try:
        with open(APPS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("qPublic app registry unreadable (%s); rediscovering", exc)
        return {}


def save_apps(apps: Dict[str, dict]) -> None:
    tmp = APPS_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(apps, fh, indent=1, sort_keys=True)
        os.replace(tmp, APPS_PATH)
    except OSError as exc:
        logger.warning("qPublic app registry not saved: %s", exc)


def search_page_candidates(hrefs: List[str]) -> List[str]:
    """Absolute URLs of the ``PageTypeID=2`` pages a county app links.

    Takes the anchor hrefs (the DOM's ``getAttribute`` values, or raw HTML
    entities — both are decoded here). ``PageID=0`` entries are the app's own
    map landing, which has no search form, so they are dropped.
    """
    out: List[str] = []
    for href in hrefs or []:
        href = unquote((href or "").replace("&amp;", "&"))
        if "PageTypeID=2" not in href or "PageID=0" in href:
            continue
        url = href if href.startswith("http") else QPUBLIC_BASE + (
            href if href.startswith("/") else "/" + href)
        if url not in out:
            out.append(url)
    return out


def app_landing_url(county: str) -> str:
    """A county's qPublic landing URL, in the app's own capitalisation."""
    slug = APP_SLUGS.get((county or "").strip().lower(),
                         (county or "").title())
    return f"{QPUBLIC_BASE}/Application.aspx?App={slug}CountyGA"


def discover_county(page, county: str) -> Optional[dict]:
    """Find a county's parcel-search page from its landing page.

    Three outcomes, deliberately:

    * ``{"app_id", "layer_id", "search_page_id", "search_url", "found": True}``
      — the parcel/address search was located;
    * ``{"found": False}`` — the county's app rendered its pages and none of
      them is a parcel/address search;
    * ``None`` — discovery could not answer: the landing did not load, linked no
      app pages at all, or every candidate page failed to render.

    Only the first two are facts about the county, so only they are cached.
    Blacklisting a county because one browser session had a bad minute would
    take it off the queue silently and forever.

    The parcel/address FIELD decides, never the link label: Barrow labels its
    search "Search", Gilmer "Real Property Search", Lumpkin "Property Search".
    """
    url = app_landing_url(county)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(8000)
        candidates = search_page_candidates(page.evaluate(_LINKS_JS) or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("qPublic landing failed for %s: %s", county, exc)
        return None
    if not candidates:
        # A county with no app answers the same way a page that never rendered
        # does, so this is not an answer about the county.
        logger.warning("qPublic %s: landing linked no app pages", county)
        return None
    rendered = 0
    for candidate in candidates[:5]:
        try:
            page.goto(candidate, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(6000)
        except Exception as exc:  # noqa: BLE001
            logger.debug("qPublic %s candidate %s failed: %s",
                         county, candidate, exc)
            continue
        rendered += 1
        # A county that publishes only an address field is still usable for the
        # mountain rows, which carry no PIN.
        if (page.evaluate(_FIELD_JS, "pin")
                or page.evaluate(_FIELD_JS, "address")):
            ids = re.search(
                r"AppID=(\d+).*?LayerID=(\d+).*?PageID=(\d+)", candidate)
            found = {
                "app_id": ids.group(1) if ids else "",
                "layer_id": ids.group(2) if ids else "",
                "search_page_id": ids.group(3) if ids else "",
                "search_url": candidate,
                "found": True,
            }
            logger.info("qPublic %s: search page %s", county, candidate)
            return found
    if not rendered:
        logger.warning("qPublic %s: none of %d page(s) rendered", county,
                       len(candidates))
        return None
    logger.info("qPublic %s: %d page(s) rendered, none is a parcel search",
                county, rendered)
    return {"found": False, "reason": "no_search_page"}


def fetch_record(page, search_url: str, kind: str, value: str,
                 parcel: Optional[str] = None,
                 address: Optional[str] = None) -> Optional[dict]:
    """Run one search on a county's own form; return its verified record.

    ``{"fields": {...}, "acres": float|None, "url": str}`` — or None when no
    record was reached or the record reached is not the property asked for.
    """
    try:
        page.goto(search_url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(7000)
        field = page.evaluate(_FIELD_JS, kind)
        if not field:
            logger.warning("qPublic search page has no %s field: %s",
                           kind, search_url)
            return None
        if not page.evaluate(_ASSIGN_JS, {"id": field["id"], "v": value}):
            logger.warning("qPublic could not set %s=%r", field["id"], value)
            return None
        button = f"{field['pane']}_btnSearch"
        if not page.evaluate(_CLICK_JS, button):
            logger.warning("qPublic search button missing: %s", button)
            return None
        page.wait_for_timeout(10000)
    except Exception as exc:  # noqa: BLE001
        logger.warning("qPublic search failed (%s %s): %s", kind, value, exc)
        return None

    if "PageTypeID=4" not in page.url:
        rows = result_rows(page.evaluate(_ROWS_JS))
        row = pick_result_row(rows, parcel=parcel, address=address)
        if not row:
            logger.info("qPublic %s %r: %d result row(s), none matched",
                        kind, value, len(rows))
            return None
        try:
            page.goto(row["href"], wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(8000)
        except Exception as exc:  # noqa: BLE001
            logger.warning("qPublic record load failed (%s): %s",
                           row["href"][:120], exc)
            return None

    fields = record_fields(page.evaluate(_TABLE_JS))
    if not fields:
        return None
    if parcel and normalize_key(fields.get("parcel number")):
        if normalize_key(fields["parcel number"]) != normalize_key(parcel):
            logger.warning(
                "qPublic returned parcel %r for %r — refused",
                fields["parcel number"], parcel)
            return None
    elif address:
        if not address_matches(address, fields.get("location address")):
            logger.warning(
                "qPublic returned address %r for %r — refused",
                fields.get("location address"), address)
            return None
    return {"fields": fields, "acres": record_acres(fields),
            "url": clean_detail_url(page.url)}


_CENSUS_GEOCODE_URL = ("https://geocoding.geo.census.gov/geocoder/locations/"
                       "onelineaddress?format=json"
                       "&benchmark=Public_AR_Current&address={q}")


def parse_census_match(payload: dict, county: str = "",
                       index=None) -> Optional[Dict[str, object]]:
    """The Georgia match from a Census onelineaddress payload, or None.

    Response-shape history (measured): the docs describe ``geocode.x/y`` +
    ``address_components`` (with ``zin``); the live service answers with
    the ESRI-style **``coordinates.x/y`` + ``addressComponents``** (with
    ``zip``) — 2026-12-03, geocoding.geo.census.gov. Both are read;
    trusting either shape alone silently geocoded 0/7 on the first pass.

    Only Georgia matches return: a "106 Dix St" found in another state is
    a wrong pin, and a wrong pin on a map the buyer trusts is worse than
    an address-only link. **State is not enough**: a city-less query for
    Troup's "395 Pine Hill Rd" resolved 60 miles away in Bainbridge and
    poisoned that row's city/zip/pin (measured 2026-12-03). When a
    ``county`` and the town/ZIP index are given, the match's own zip/city
    must map to that county — an index that has heard of neither accepts
    (unknown ≠ contradiction).
    """
    for m in ((payload or {}).get("result") or {}).get("addressMatches") or []:
        geo = m.get("coordinates") or m.get("geocode") or {}
        lat, lon = geo.get("y"), geo.get("x")
        if not lat or not lon:
            continue
        comps = (m.get("addressComponents")
                 or m.get("address_components") or {})
        if (comps.get("state") or "").upper() != "GA":
            continue
        zip_m = re.match(r"(\d{5})", comps.get("zip") or comps.get("zin")
                         or "")
        zip5 = zip_m.group(1) if zip_m else ""
        city = (comps.get("city") or "").strip()
        if county and index is not None:
            known = (index.counties_for_zip(zip5, "GA")
                     or index.counties_for_city(city, "GA"))
            if known and county.strip().lower() not in known:
                continue          # the pin drifted to another county
        return {"lat": float(lat), "lon": float(lon),
                "city": city, "zip": zip5}
    return None


def geocode_in_browser(page, one_line: str, county: str = "",
                       index=None) -> Optional[Dict[str, object]]:
    """Geocode through the camoufox context (``page.request`` shares the
    browser's network path and answers outside the page's CORS sandbox).
    Returns ``{'lat','lon','city','zip'}`` for a Georgia match inside
    ``county`` (when the town/ZIP index is supplied)."""
    if not one_line or len(one_line.split()) < 2:
        return None
    from urllib.parse import quote
    try:
        resp = page.request.get(_CENSUS_GEOCODE_URL.format(q=quote(one_line)),
                                timeout=30000)
        payload = resp.json() if resp.status == 200 else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("geocode failed for %r: %s", one_line, exc)
        return None
    got = parse_census_match(payload, county=county, index=index)
    time.sleep(0.6)   # stay inside the 2 req/s courtesy limit
    return got


# ---------------------------------------------------------------
# Database pass
# ---------------------------------------------------------------

# Rows one enrichment pass may answer. Two queues in one predicate:
#
# * GA rows still missing acreage (the original pass, unchanged semantics);
# * RENTALS rows the acreage test let settle but that are still not
#   verifiable product — no usable address (or a PIN masquerading as one),
#   no building verdict, no working map link. Measured 2026-12-03: the
#   board's troup rows had acres settled but nothing a buyer can click.
#   A browser attempt is expensive, so this queue is capped at
#   ``verify_attempts`` < 2: a county record genuinely silent about its
#   situs stops re-paying sessions after two tries (settle-once doctrine,
#   same as ``qpublic_none`` for acreage).
_NEEDS_SQL = (
    "state='GA' AND status='active'"
    " AND ((parcel_number IS NOT NULL AND TRIM(parcel_number) != '')"
    "      OR (address IS NOT NULL AND TRIM(address) != ''))"
    " AND ("
    "   (acres IS NULL AND (acres_source IS NULL OR acres_source NOT IN"
    "     ('qpublic', 'qpublic_none')))"
    "   OR (source IN ({rentals_ph})"
    "        AND acres_source IN ('qpublic', 'qpublic_none')"
    "        AND COALESCE(verify_attempts, 0) < 2"
    "        AND (has_building IS NULL"
    "             OR address IS NULL OR TRIM(address) = ''"
    "             OR google_maps_url IS NULL OR TRIM(google_maps_url) = ''"
    "             OR latitude IS NULL))"
    " )"
)


def enrich_db(limit: Optional[int] = None) -> Dict[str, int]:
    """Fill NULL acreage on active GA rows from the counties' qPublic search.

    ``limit`` caps how many rows one pass attempts and defaults to
    ``config.GA_ENRICH_LIMIT``: a row costs a browser round trip of ~20-30 s,
    so the post-run hook has to stay inside the scrape window and the queue
    drains over several runs instead.

    Counties with no parcel search are excluded BEFORE the row budget is taken
    (an unanswerable county used to fill the whole ``LIMIT`` window every run,
    which is how 94 rentals rows starved the 7 rows that could be answered),
    and rows whose record publishes no acreage are settled once with
    ``acres_source='qpublic_none'`` instead of being retried forever.
    """
    from . import db as D
    from .config import RENTAL_SOURCES, config

    if limit is None:
        limit = config.GA_ENRICH_LIMIT
    conn = D._ensure_db(config.db_path)
    stats = {"processed": 0, "updated": 0, "no_acres_published": 0,
             "unmatched": 0, "failed": 0, "skipped_no_app": 0,
             "situs_filled": 0, "geocoded": 0}

    apps = load_apps()
    blocked = [c for c, meta in apps.items() if not meta.get("found")]
    # Town/ZIP -> county index: the Census geocoder answers 60-mile
    # look-alikes for city-less streets, so every pin is checked against
    # the county the notice actually sold in.
    from .geo_lookup import load_index
    geo_index = load_index()

    needs = _NEEDS_SQL.format(rentals_ph=",".join("?" * len(RENTAL_SOURCES)))
    county_counts = conn.execute(
        f"SELECT county, COUNT(*) AS n FROM properties WHERE {needs}"
        " GROUP BY county", sorted(RENTAL_SOURCES)).fetchall()
    allowed = [(r["county"] or "").strip().lower() for r in county_counts
               if (r["county"] or "").strip().lower() not in blocked]
    stats["skipped_no_app"] = sum(
        r["n"] for r in county_counts
        if (r["county"] or "").strip().lower() in blocked)
    if stats["skipped_no_app"]:
        logger.info("qPublic: %d row(s) in counties with no parcel search "
                    "skipped up front", stats["skipped_no_app"])
    if not allowed:
        conn.close()
        return stats

    placeholders = ",".join("?" * len(allowed))
    rows = conn.execute(
        "SELECT id, source, county, parcel_number, address, city, zip_code,"
        " latitude, longitude, google_maps_url, raw_source_text,"
        " acres_source "
        f"FROM properties WHERE {needs} AND lower(county) IN ({placeholders}) "
        "ORDER BY id LIMIT ?",
        sorted(RENTAL_SOURCES) + allowed + [limit],
    ).fetchall()
    todo = [dict(r) for r in rows]
    if not todo:
        conn.close()
        return stats

    with camoufox_context() as page:
        page.set_viewport_size({"width": 1600, "height": 1000})
        unknown: set = set()   # discovery could not answer — this pass only
        for prop in todo:
            pid = prop["id"]
            county = (prop["county"] or "").strip().lower()
            parcel = (prop["parcel_number"] or "").strip()
            address = (prop["address"] or "").strip()
            stats["processed"] += 1
            # Rows queued ONLY for verifiability (acreage already settled)
            # pay at most two browser attempts — settle-once doctrine.
            if (prop["source"] in RENTAL_SOURCES
                    and (prop["acres_source"] or "") in
                    ("qpublic", "qpublic_none")):
                conn.execute(
                    "UPDATE properties SET verify_attempts ="
                    " COALESCE(verify_attempts,0)+1 WHERE id=?", (pid,))
                conn.commit()

            meta = apps.get(county)
            if meta is None:
                if county in unknown:
                    # Already asked this pass; do not re-pay a landing load for
                    # every row of the same county.
                    stats["failed"] += 1
                    continue
                meta = discover_county(page, county)
                time.sleep(random.uniform(1.0, 2.0))
                if meta is None:
                    unknown.add(county)
                    stats["failed"] += 1
                    continue
                apps[county] = meta
                save_apps(apps)
            if not meta.get("found"):
                stats["skipped_no_app"] += 1
                continue

            # The notice's PIN wins; a row with only a street address (most
            # mountain-county notices print no PIN) goes through the county's
            # address search, which the same form provides. A PIN-shaped
            # "address" ("Parcel 0503C 014") is no address at all — it must
            # never anchor the address search.
            if is_pin_address(address):
                address = ""
            if parcel:
                kind, value = "pin", parcel
            else:
                kind, value = "address", re.split(r"[,;]", address)[0].strip()
                if not value:
                    stats["unmatched"] += 1
                    continue

            try:
                rec = fetch_record(page, meta["search_url"], kind, value,
                                   parcel=parcel or None,
                                   address=address or None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("qPublic enrich failed #%s %s %s: %s",
                               pid, county, value, exc)
                rec = None
                stats["failed"] += 1
                time.sleep(random.uniform(2.0, 3.5))
                continue
            time.sleep(random.uniform(2.0, 3.5))

            if not rec:
                stats["unmatched"] += 1
                continue

            updates: Dict[str, object] = {"gis_url": rec["url"],
                                          "acres_source": "qpublic"}
            acres = rec.get("acres")
            if not acres:
                if not record_publishes_no_acres(rec["fields"]):
                    # Reached a record but no Acres field at all: leave the
                    # row open — a page that failed to render looks the same,
                    # and a wrong verdict is worse than a retry.
                    stats["unmatched"] += 1
                    continue
                # The county says this parcel has no acreage (platted lots:
                # Barrow's subdivisions, Rabun's Sky Valley). Settled, not
                # skipped, so the queue stops re-paying a browser session for
                # the same answer every run.
                updates["acres_source"] = "qpublic_none"
                stats["no_acres_published"] += 1
            else:
                updates["acres"] = acres

            # ---- verifiability: situs address, land use, building verdict.
            # The record is already verified (fetch_record refused anything
            # whose Parcel Number does not equal ours), so its situs fields
            # are the county's own truth about THIS parcel.
            rec_fields = rec["fields"]
            canon = _clean_field(rec_fields.get("parcel number"))
            if canon and normalize_key(canon) != normalize_key(parcel):
                updates["parcel_number"] = canon   # the county's full key
            land_use = (_clean_field(rec_fields.get("class"))
                        or _clean_field(rec_fields.get("land use description"))
                        or _clean_field(rec_fields.get("land use")))
            if land_use:
                updates["land_use"] = land_use[:120]
            verdict = building_verdict(rec_fields)
            if verdict is not None:
                updates["has_building"] = verdict
            situs = record_situs(rec_fields)
            cur_addr = (prop["address"] or "").strip()
            if situs["street"] and (not cur_addr or is_pin_address(cur_addr)):
                updates["address"] = situs["street"][:120]
                stats["situs_filled"] = stats.get("situs_filled", 0) + 1
            if situs["city"] and not (prop["city"] or "").strip():
                updates["city"] = situs["city"][:60]
            elif "city" not in updates and not (prop["city"] or "").strip():
                # Troup's card has no city cell; its sale notice always
                # names one ("in the City of LaGrange, Troup County").
                notice_city = city_from_notice(prop["raw_source_text"])
                if notice_city:
                    updates["city"] = notice_city[:60]
            if situs["zip"] and not (prop["zip_code"] or "").strip():
                updates["zip_code"] = situs["zip"]

            # Rentals rows also get coordinates + a working Google Maps
            # link: the buyer verifies the house on satellite imagery, so
            # the link must resolve to THIS parcel, never a PIN search.
            if prop["source"] in RENTAL_SOURCES:
                best_addr = updates.get("address") or (
                    cur_addr if not is_pin_address(cur_addr) else "")
                best_city = (updates.get("city")
                             or (prop["city"] or "").strip()
                             or city_from_notice(prop["raw_source_text"]))
                best_zip = updates.get("zip_code") or (prop["zip_code"] or "")
                lat = prop["latitude"]
                lon = prop["longitude"]
                if (lat is None or lon is None) and best_addr:
                    got = geocode_in_browser(
                        page, f"{best_addr}, {best_city}, GA".replace(", ,", ","),
                        county=prop["county"] or "", index=geo_index)
                    if got:
                        lat, lon = got["lat"], got["lon"]
                        updates["latitude"], updates["longitude"] = lat, lon
                        if got.get("city") and not (prop["city"] or "").strip() \
                                and "city" not in updates:
                            updates["city"] = str(got["city"])[:60]
                        if got.get("zip") and not (prop["zip_code"] or "").strip():
                            updates["zip_code"] = got["zip"]
                        stats["geocoded"] = stats.get("geocoded", 0) + 1
                if not (prop["google_maps_url"] or "").strip():
                    link = google_maps_link(best_addr or "", best_city,
                                            best_zip, lat, lon,
                                            county=prop["county"] or "")
                    if link:
                        updates["google_maps_url"] = link

            set_parts = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE properties SET {set_parts} WHERE id=?",
                         list(updates.values()) + [pid])
            conn.commit()
            if acres:
                stats["updated"] += 1
                logger.info("qPublic acres #%s %s %s -> %s",
                            pid, county, value, acres)
                # A row inserted with unknown acreage can resolve BELOW the
                # threshold here, exactly like the NC and KGIS fills. Rentals
                # rows are exempt: a 0.4 ac town lot IS that product.
                if (acres < config.MIN_ACRES
                        and prop.get("source") not in RENTAL_SOURCES):
                    D.archive_property(conn, pid,
                                       reason="below_min_acres (qpublic)",
                                       archived_by="system")
                    logger.info("Archived #%s: %sac < MIN_ACRES %s",
                                pid, acres, config.MIN_ACRES)

    conn.close()
    logger.info("qPublic enrichment: %s filled, %s no-acres-published, "
                "%s situs addresses, %s geocoded, %s unmatched, %s no-app, "
                "%s failed",
                stats["updated"], stats["no_acres_published"],
                stats["situs_filled"], stats["geocoded"],
                stats["unmatched"],
                stats["skipped_no_app"], stats["failed"])
    return stats


def fetch_qpublic_acres(page, county: str, parcel: str) -> Optional[float]:
    """Load one county report page in an existing camoufox page; parse acres.

    Kept for callers that already hold a page and only need the number;
    ``enrich_db`` uses ``fetch_record`` (verified record, app-supplied key).
    """
    from .gis_urls import get_ga_gis_url

    try:
        page.goto(get_ga_gis_url(county, parcel),
                  wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(12000)
        body = page.inner_text("body") or ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("qPublic load failed for %s %s: %s", county, parcel, exc)
        return None
    return parse_qpublic_acres(body)


if __name__ == "__main__":
    import sys

    print(enrich_db(int(sys.argv[1]) if len(sys.argv) > 1 else None))
