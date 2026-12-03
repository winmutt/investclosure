"""Rentals inventory hygiene — reap rows that stopped being product.

The rentals board answers "what can I BUY at a tax sale that RENTS for
~$1,000/mo?". Two ways a row stops qualifying, both measured, not
assumed:

* **auction_passed** — the sale date is in the past: the auction
  happened, the row is history, not inventory. This reap is TEMPORAL and
  self-reversing: Georgia tax sales adjourn and re-post, and the next
  re-sighting with a live auction date re-activates the row by itself
  (see the reactivation hook in ``db._upsert_property``).
* **rent_screen_fail** — the RentCast screen judged the row's county
  ``fail`` (every screened zip touching it said so). A county with no
  screened zip is UNKNOWN, and unknown never archives — same doctrine as
  the missing radius table. A county with one pass/borderline zip is
  endorsed and untouched.

Every archive goes through :func:`db.archive_property` (audit entry,
dashboard History), reversible like the radius/elevation reaps::

    UPDATE properties SET status='active', archived_at=NULL,
                          archive_reason=NULL
    WHERE archive_reason LIKE 'auction_passed%'
       OR archive_reason LIKE 'rent_screen_fail%'

Usage (container)::

    python3 -m scraper.backfill_rentals --dry-run   # report only
    python3 -m scraper.backfill_rentals             # apply

Fresh verdicts are cached by ``rent_market_scan``; screening more zips
can only turn UNKNOWN counties into verdicts, never resurrect this reap
without the un-archive above.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from typing import Dict, List, Optional, Tuple

from .config import RENTAL_SOURCES
from .rent_scope import county_key, load_markets

logger = logging.getLogger(__name__)

# A county's scope is its BEST screened zip: one pass/borderline endorses
# it; only all-fail condemns it. no_data is neither.
_VERDICT_RANK = {"pass": 3, "borderline": 2, "no_data": 1, "fail": 0}


def fail_counties(markets: Dict[str, dict]) -> Dict[str, dict]:
    """county -> the fail evidence, for counties where every screened zip failed."""
    best: Dict[str, Tuple[str, str, dict]] = {}
    for zip_code, entry in markets.items():
        verdict = entry.get("verdict")
        if verdict not in _VERDICT_RANK:
            continue
        for county in entry.get("counties") or []:
            key = county_key(county)
            if (key not in best
                    or _VERDICT_RANK[verdict] > _VERDICT_RANK[best[key][0]]):
                best[key] = (verdict, zip_code, entry)
    return {key: {"verdict": v, "zip": z, "entry": e}
            for key, (v, z, e) in best.items() if v == "fail"}


def find_stale(conn, today: Optional[str] = None,
               markets: Optional[Dict[str, dict]] = None,
               ) -> List[Tuple[int, str]]:
    """(id, reason) for active rentals rows that are no longer product.

    A passed sale is the stronger fact, so it wins the reason when both
    apply — the archive reads as the plain truth for the row.
    """
    today = today or date.today().isoformat()
    if markets is None:
        markets = load_markets()
    fails = fail_counties(markets)
    placeholders = ",".join(["?"] * len(RENTAL_SOURCES))
    rows = conn.execute(
        f"SELECT id, county, auction_date FROM properties"
        f" WHERE status = 'active' AND source IN ({placeholders})",
        sorted(RENTAL_SOURCES)).fetchall()
    hits: List[Tuple[int, str]] = []
    for row in rows:
        auction = str(row["auction_date"] or "").strip()
        if auction and auction < today:
            hits.append((row["id"], f"auction_passed (sale {auction})"))
            continue
        evidence = fails.get(county_key(row["county"]))
        if evidence:
            entry = evidence["entry"]
            rent = entry.get("rent")
            if rent:
                reason = (f"rent_screen_fail (zip {evidence['zip']}: "
                          f"${rent:,.0f}/mo small-home rent)")
            else:
                reason = f"rent_screen_fail (zip {evidence['zip']} fail)"
            hits.append((row["id"], reason))
    return hits


def apply_rentals_hygiene(conn, archive: bool = True,
                          today: Optional[str] = None,
                          markets: Optional[Dict[str, dict]] = None) -> dict:
    """Reap (or report) the stale rentals rows. Returns counters."""
    hits = find_stale(conn, today=today, markets=markets)
    stats = {"checked": True, "stale": len(hits), "archived": 0,
             "by_reason": {}}
    for _, reason in hits:
        kind = reason.split(" ", 1)[0]
        stats["by_reason"][kind] = stats["by_reason"].get(kind, 0) + 1
    if not hits or not archive:
        if hits:
            logger.info("rentals hygiene: %d row(s) would archive "
                        "(dry run): %s", len(hits), stats["by_reason"])
        return stats

    from .db import archive_property
    for property_id, reason in hits:
        if archive_property(conn, property_id, reason, archived_by="system"):
            stats["archived"] += 1
    conn.commit()
    logger.info("rentals hygiene: archived %d row(s): %s",
                stats["archived"], stats["by_reason"])
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reap rentals rows that stopped being product "
                    "(passed auctions, screen-failed counties).")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be archived, change nothing")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: "
                               "%(message)s")
    from .db import _ensure_db
    conn = _ensure_db()
    stats = apply_rentals_hygiene(conn, archive=not args.dry_run)
    conn.close()

    if not stats["stale"]:
        print("rentals hygiene: nothing stale — the board is current.")
        return 0
    verb = "would archive" if args.dry_run else "archived"
    print(f"rentals hygiene: {verb} {stats['archived'] if not args.dry_run else stats['stale']}"
          f" row(s) — {stats['by_reason']}")
    if not args.dry_run:
        print("reversible: UPDATE properties SET status='active', "
              "archived_at=NULL, archive_reason=NULL WHERE "
              "archive_reason LIKE 'auction_passed%' OR "
              "archive_reason LIKE 'rent_screen_fail%'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
