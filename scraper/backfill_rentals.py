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
import re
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


def _norm_parcel(value: Optional[str]) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def reparse_parcels(conn, archive: bool = True,
                    today: Optional[str] = None) -> Dict[str, object]:
    """Recover the FULL map/parcel/lot key from each notice's own text.

    The scraper used to capture two groups ("0503C 014"); Troup publishes
    three ("0503C 014 003"), and a two-group key is only a county prefix —
    qPublic answers it with every lot under the map block and the enricher
    refuses to guess. The notice itself is the authority for the full key.

    With full keys restored, same-parcel duplicates (one property posted
    under two notice keys) become visible; the earlier row is kept and the
    extra archived, audited, reversible.
    """
    from .ga_publicnotice import _GA_LABELED_PARCEL_RE

    stats: Dict[str, object] = {"recovered": [], "duplicates": []}
    placeholders = ",".join(["?"] * len(RENTAL_SOURCES))
    rows = conn.execute(
        f"SELECT id, county, parcel_number, raw_source_text FROM properties"
        f" WHERE status = 'active' AND source IN ({placeholders})"
        f"   AND raw_source_text IS NOT NULL",
        sorted(RENTAL_SOURCES)).fetchall()
    for row in rows:
        m = _GA_LABELED_PARCEL_RE.search(row["raw_source_text"] or "")
        if not m:
            continue
        full = m.group(1).strip()
        if len(_norm_parcel(full)) < 6:      # prose, not a parcel id
            continue
        if full != (row["parcel_number"] or "").strip():
            stats["recovered"].append((row["id"], row["parcel_number"], full))
            if archive:
                conn.execute(
                    "UPDATE properties SET parcel_number = ? WHERE id = ?",
                    (full, row["id"]))
    if archive:
        conn.commit()

    # Duplicates on the county's key (any spacing/case).
    rows = conn.execute(
        f"SELECT id, county, parcel_number FROM properties"
        f" WHERE status = 'active' AND source IN ({placeholders})"
        f"   AND parcel_number IS NOT NULL AND TRIM(parcel_number) != ''"
        f" ORDER BY id", sorted(RENTAL_SOURCES)).fetchall()
    seen: Dict[tuple, int] = {}
    for row in rows:
        key = (_norm_parcel(row["county"]), _norm_parcel(row["parcel_number"]))
        first = seen.get(key)
        if first is None:
            seen[key] = row["id"]
            continue
        stats["duplicates"].append((row["id"], first))
        if archive:
            from .db import archive_property
            archive_property(
                conn, row["id"],
                f"duplicate (same parcel as #{first})",
                archived_by="system")
    if archive:
        conn.commit()
    return stats


def reap_right_to_redeem(conn, archive: bool = True) -> List[tuple]:
    """Archive active GA rows whose notice forecloses a post-tax-sale
    redemption right — the property was already sold at a prior sheriff
    sale, so there is nothing to buy (user rule, 2026-12-03).

    Scoped to every GA notice row, not just rentals: the same
    right-to-redeem notices poisoned the mountains Tax tab too (3 active
    Rabun rows measured). Never touches rows without stored notice text.
    """
    from .db import archive_property
    from .ga_publicnotice import is_right_to_redeem

    hits = []
    rows = conn.execute(
        "SELECT id, source, county, raw_source_text FROM properties"
        " WHERE state='GA' AND status='active'"
        " AND raw_source_text IS NOT NULL").fetchall()
    for r in rows:
        if is_right_to_redeem(r["raw_source_text"]):
            hits.append((r["id"], r["source"], r["county"]))
            if archive:
                archive_property(
                    conn, r["id"],
                    reason="right_to_redeem (property already sold "
                           "at tax sale)", archived_by="system")
    return hits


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
    reparse = reparse_parcels(conn, archive=not args.dry_run)
    if reparse["recovered"] or reparse["duplicates"]:
        print(f"parcel reparse: {len(reparse['recovered'])} full key(s) "
              f"recovered, {len(reparse['duplicates'])} duplicate(s)")
        for pid, old, new in reparse["recovered"]:
            print(f"  #{pid}: {old!r} -> {new!r}")
        for pid, first in reparse["duplicates"]:
            print(f"  #{pid} duplicate of #{first}")
    rtr = reap_right_to_redeem(conn, archive=not args.dry_run)
    if rtr:
        verb = "would archive" if args.dry_run else "archived"
        print(f"right-to-redeem: {verb} {len(rtr)} GA row(s) — already-sold "
              "properties, nothing to buy")
        for pid, source, county in rtr:
            print(f"  #{pid} {source} {county}")
        print("reversible: UPDATE properties SET status='active', "
              "archived_at=NULL, archive_reason=NULL WHERE "
              "archive_reason LIKE 'right_to_redeem%'")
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
