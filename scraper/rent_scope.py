"""Rentals-vertical scope — where a cheap GA house can rent for ~$1,000/mo.

Three committed runtime files answer "which GA counties do we scrape?" and
"what does rent look like there?" (same policy as ``county_radius.json``:
distances and verdicts built by the fetch CLIs, evaluated at runtime):

  scraper/county_radius_atlanta.json — GA county -> nearest-boundary miles
      to downtown Atlanta. Built by
      ``python3 -m scraper.fetch_county_radius --states GA --radius 120
      --origin 33.7540,-84.3905 --origin-label "Downtown Atlanta (Five
      Points)" --out scraper/county_radius_atlanta.json``
  scraper/ga_zips.json  — GA zips whose ZCTA centroid sits within
      RENT_RADIUS_MILES of Atlanta (+ county mapping). Built by
      ``python3 -m scraper.fetch_ga_zips``
  scraper/rent_markets.json — per-zip RentCast market screen verdicts
      (pass/borderline/fail/no_data). Built by
      ``python3 -m scraper.rent_market_scan`` (monthly refresh)

Precedence for the scrape scope (``target_counties()``), since 2026-12-04:

  1. every GA county whose NEAREST ground is inside RENT_RADIUS_MILES
     (measured boundary only; an unmeasured county proves *out*, never
     *in* — same rule as the mountains radius table);
  2. no radius table → empty scope. The scraper refuses to run rather than
     silently walking all 159 GA counties.

The RentCast screen no longer gates the scope. It answers a slowly
unfolding, budget-capped sample (45 of 427 zips at first), and while it
answered only 9 counties "may post", the board starved — an unscreened
county is UNKNOWN, not unworthy. The screen still decides where the
capped paid calls go (``rent_market_scan`` ranking) and what each row's
market rent stamp says (``county_rent``).
"""
from __future__ import annotations

import json
import logging
import os
import re
from statistics import median
from typing import Any, Dict, List, Optional

from .config import RENTAL_SOURCES, config

logger = logging.getLogger(__name__)

_DIR = os.path.dirname(__file__)
ATL_TABLE_PATH = os.path.join(_DIR, "county_radius_atlanta.json")
ZIPS_PATH = os.path.join(_DIR, "ga_zips.json")
MARKETS_PATH = os.path.join(_DIR, "rent_markets.json")

# A zip counts toward a county's scope at these verdicts.
_SCOPING_VERDICTS = {"pass", "borderline"}


def county_key(name: str) -> str:
    """Match key tolerant of 'van_buren' / 'Van Buren' / 'St. Clair' forms."""
    return re.sub(r"[^a-z]", "", (name or "").lower())


def _load_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.error("cannot read %s: %s", path, e)
        return None


# ---------------------------------------------------------------------------
# Distance half — GA counties near downtown Atlanta
# ---------------------------------------------------------------------------

def in_radius_counties() -> List[str]:
    """GA counties with measured ground within RENT_RADIUS_MILES of Atlanta.

    Counties recorded ``measured: false`` carry only a bounding-box lower
    bound: a bound above the radius proves the county is entirely outside,
    a bound below proves nothing — such counties are excluded here because a
    scrape scope must be affirmatively in, not "maybe".
    """
    table = _load_json(ATL_TABLE_PATH)
    if not table:
        logger.warning("no Atlanta radius table at %s — run "
                       "python3 -m scraper.fetch_county_radius (see "
                       "rent_scope docstring)", ATL_TABLE_PATH)
        return []
    radius = config.RENT_RADIUS_MILES
    if not radius:
        # Rule disabled: no distance opinion, keep every GA county we know.
        return sorted(k.split("/", 1)[1] for k in table.get("counties", {}))
    out = []
    for key, rec in table.get("counties", {}).items():
        state, _, county = key.partition("/")
        if state.upper() != "GA":
            continue
        if rec.get("measured") and rec.get("boundary_mi") is not None \
                and rec["boundary_mi"] <= radius:
            out.append(county)
    return sorted(out)


# ---------------------------------------------------------------------------
# Rentability half — the RentCast zip screen
# ---------------------------------------------------------------------------

def load_markets() -> Dict[str, dict]:
    """zip -> screened market entry ({} when the scan has not run)."""
    data = _load_json(MARKETS_PATH)
    if not data:
        return {}
    return data.get("zips", {}) or {}


def target_counties() -> List[str]:
    """Counties the rentals scraper should walk this run (sorted).

    Every GA county with measured ground inside RENT_RADIUS_MILES of
    downtown Atlanta — the whole radius scrapes (policy decision
    2026-12-04: "add all counties within the radius"). The RentCast
    screen informs the rent stamp and the capped-call ranking, it does
    not gate the scope. Empty only when the radius table is missing (the
    caller must then refuse to scrape, see ``describe_scope``).
    """
    return in_radius_counties()


def describe_scope() -> str:
    """One-line human description for run output / logs."""
    counties = target_counties()
    if not counties:
        return ("NO SCOPE — run python3 -m scraper.fetch_county_radius "
                "(--states GA --origin 33.7540,-84.3905) first")
    how = ("rent screen on for stamps"
           if load_markets() else "no rent screen yet (stamps blank)")
    return (f"{len(counties)} GA counties — every county inside "
            f"{config.RENT_RADIUS_MILES:.0f} mi of downtown Atlanta"
            f" ({how})")


def inventory_counties() -> frozenset:
    """County keys that have produced rentals product — the demand-side
    signal for where the next capped RentCast calls should go.

    Active rows count; so do ``auction_passed`` archives — that reap is
    temporal (the sale simply happened), and a county that posted 73 sellable
    homes this cycle demonstrably posts the product every month. Rows
    archived for any other reason (a screen verdict, a threshold) count
    against nothing — and neither does any county the screen has already
    condemned (every screened zip ``fail``): its supply is real but so is
    its rent level, and re-screening it would spend the cap answering a
    question that is answered. Reads the DB directly and degrades to
    empty — the ranking works without it, the boost only sharpens it.
    """
    counties: set = set()
    try:
        import sqlite3

        from .config import config
        conn = sqlite3.connect(str(config.db_path))
        conn.row_factory = sqlite3.Row
        try:
            placeholders = ",".join(["?"] * len(RENTAL_SOURCES))
            rows = conn.execute(
                f"SELECT DISTINCT county FROM properties"
                f" WHERE source IN ({placeholders})"
                f"   AND (status = 'active'"
                f"        OR archive_reason LIKE 'auction_passed%')",
                sorted(RENTAL_SOURCES)).fetchall()
        finally:
            conn.close()
        counties = {county_key(r["county"]) for r in rows}
    except Exception as e:  # missing DB, locked, schema — never fatal
        logger.warning("inventory_counties unavailable (%s) — ranking "
                       "without the supply boost", e)
        return frozenset()
    if counties:
        # local import: backfill_rentals imports this module at top level
        from .backfill_rentals import fail_counties
        condemned = set(fail_counties(load_markets()))
        counties -= condemned
    return frozenset(counties)


def county_rent(county: str) -> Optional[float]:
    """Representative small-home market rent ($/mo) for a row's county.

    Median of the county's screened zips that carry a rent figure,
    qualifying zips preferred; None when nothing is known (the row then
    keeps no rent stamp — absence is never rendered as $0).
    """
    markets = load_markets()
    if not markets or not county:
        return None
    key = county_key(county)
    rents = []
    qualifying_rents = []
    for entry in markets.values():
        counties = {county_key(c) for c in entry.get("counties") or []}
        if key not in counties:
            continue
        rent = entry.get("rent")
        if not rent:
            continue
        rents.append(rent)
        if entry.get("verdict") in _SCOPING_VERDICTS:
            qualifying_rents.append(rent)
    pool = qualifying_rents or rents
    return round(median(pool)) if pool else None
