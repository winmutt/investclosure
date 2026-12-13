"""CLI runner for investclosure — property scrapers.

Run a single scraper, all, or run in continuous/cron mode.

Usage:
    python3 -m scraper --list            # List available scrapers
    python3 -m scraper --scraper kania_law      # Run Kania Law only
    python3 -m scraper --scraper zls_nc         # Run ZLS-NC only
    python3 -m scraper --scraper newspaper_notices  # Run newspaper notices only
    python3 -m scraper --all             # Run all active scrapers
    python3 -m scraper --cron            # Run on schedule (every SCRAPE_INTERVAL minutes)
    python3 -m scraper --status          # Show DB stats
    python3 -m scraper --new             # Show new properties since last run
    python3 -m scraper --archive         # Archive below threshold
    python3 -m scraper --enrich          # Enrich DB properties with NC OneMap GIS data
"""
from __future__ import annotations
import logging
import os
import sys
import sqlite3
import json
import argparse
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

# Ensure scraper package is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scraper.db import _ensure_db, update_scrape_run, get_stats, get_new_since, archive_below_acres, insert_property, get_all_active, update_tnmap_enrichment
from scraper.config import config, RENTAL_SOURCES
from scraper.publicnotice_base import IpBlockedError
try:
    from scraper.telegrams import TelegramNotifier
    _telegram = TelegramNotifier()
except Exception as e:
    # fallback dummy if telegrams not importable (e.g. requests missing)
    import logging as _log
    _log.getLogger(__name__).warning("TelegramNotifier not available: %s", e)
    class _DummyTelegram:
        enabled = False
        def send_new_properties(self, *a, **kw): return False
        def send_new_property_single(self, *a, **kw): return False
        def send_scrape_summary(self, *a, **kw): return False
        def send_health_alert(self, *a, **kw): return False
        def test_connection(self): return False
        def _send(self, *a, **kw): return False
    _telegram = _DummyTelegram()

logger = logging.getLogger(__name__)

# Map scraper names to classes
SCRAPER_MODULES: dict = {}

try:
    from scraper.kania_law import KaniaLawScraper
    SCRAPER_MODULES["kania_law"] = KaniaLawScraper
except ImportError as e:
    logger.warning("kania_law not available: %s", e)

try:
    from scraper.zls_nc import ZLSNCScraper
    SCRAPER_MODULES["zls_nc"] = ZLSNCScraper
except ImportError as e:
    logger.warning("zls_nc not available: %s", e)

try:
    from scraper.newspaper_notices import NewspaperNoticesScraper
    SCRAPER_MODULES["newspaper_notices"] = NewspaperNoticesScraper
except ImportError as e:
    logger.warning("newspaper_notices not available: %s", e)

try:
    from scraper.buncombe_tax import BuncombeTaxScraper
    SCRAPER_MODULES["buncombe_tax"] = BuncombeTaxScraper
except ImportError as e:
    logger.warning("buncombe_tax not available: %s", e)

try:
    from scraper.nc_publicnotice import NCPublicNoticeScraper
    SCRAPER_MODULES["nc_publicnotice"] = NCPublicNoticeScraper
except ImportError as e:
    logger.warning("nc_publicnotice not available: %s", e)

try:
    from scraper.tn_publicnotice import scrape_with_enrichment
    SCRAPER_MODULES["tn_publicnotice"] = "tn_publicnotice"
except ImportError as e:
    logger.warning("tn_publicnotice not available: %s", e)

try:
    from scraper.ga_publicnotice import GAPublicNoticeScraper
    SCRAPER_MODULES["ga_publicnotice"] = GAPublicNoticeScraper
except ImportError as e:
    logger.warning("ga_publicnotice not available: %s", e)

try:
    from scraper.ga_tax_rentals import GATaxRentalsScraper
    SCRAPER_MODULES["ga_tax_rentals"] = GATaxRentalsScraper
except ImportError as e:
    logger.warning("ga_tax_rentals not available: %s", e)

try:
    from scraper.al_publicnotice import ALPublicNoticeScraper
    SCRAPER_MODULES["al_publicnotice"] = ALPublicNoticeScraper
except ImportError as e:
    logger.warning("al_publicnotice not available: %s", e)

# ky_publicnotice RETIRED 2026-11-17 by the distance rule: all five Kentucky
# counties sit outside config.RADIUS_MILES (whitley 180.1, bell 180.9, knox
# 187.2, harlan 191.6, perry 212.9 mi from the origin), so every notice it
# harvested was archived after the fact — 87 rows, 0 of them active. Running it
# cost a browser session plus Turnstile solves per detail for a state that
# cannot qualify. The module stays in the tree; to revive it, restore
# KY_FORECLOSURE_COUNTIES in config.py (or raise RADIUS_MILES past 181 for
# Whitley and Bell) and uncomment this registration.
# try:
#     from scraper.ky_publicnotice import KYPublicNoticeScraper
#     SCRAPER_MODULES["ky_publicnotice"] = KYPublicNoticeScraper
# except ImportError as e:
#     logger.warning("ky_publicnotice not available: %s", e)

try:
    from scraper.rlselaw import RLSelawScraper
    SCRAPER_MODULES["rlselaw"] = RLSelawScraper
except ImportError as e:
    logger.warning("rlselaw not available: %s", e)

try:
    from scraper.hutchens_law import HutchensLawScraper
    SCRAPER_MODULES["hutchens_law"] = HutchensLawScraper
except ImportError as e:
    logger.warning("hutchens_law not available: %s", e)

try:
    from scraper.brockandscott import BrockScottScraper
    SCRAPER_MODULES["brockandscott"] = BrockScottScraper
except ImportError as e:
    logger.warning("brockandscott not available: %s", e)

try:
    from scraper.foreclosuretennessee import ForeclosureTennesseeScraper
    SCRAPER_MODULES["foreclosuretennessee"] = ForeclosureTennesseeScraper
except ImportError as e:
    logger.warning("foreclosuretennessee not available: %s", e)

try:
    from scraper.bellcarrington import BellCarringtonScraper
    SCRAPER_MODULES["bellcarrington"] = BellCarringtonScraper
except ImportError as e:
    logger.warning("bellcarrington not available: %s", e)

try:
    from scraper.logs_nc import LogsNCScraper
    SCRAPER_MODULES["logs_nc"] = LogsNCScraper
except ImportError as e:
    logger.warning("logs_nc not available: %s", e)

try:
    from scraper.auction_com import AuctionComScraper
    SCRAPER_MODULES["auction_com"] = AuctionComScraper
except ImportError as e:
    logger.warning("auction_com not available: %s", e)

try:
    from scraper.zillow import ZillowScraper
    SCRAPER_MODULES["zillow"] = ZillowScraper
except ImportError as e:
    logger.warning("zillow not available: %s", e)

try:
    from scraper.swain_county import SwainCountyScraper
    SCRAPER_MODULES["swain_county"] = SwainCountyScraper
except ImportError as e:
    logger.warning("swain_county not available: %s", e)

# ashe_county RETIRED 2026-11-17 by the distance rule: it monitors one county,
# Ashe NC, whose nearest ground is 216.3 mi from the origin — every row it
# produced was archived downstream. Module kept in the tree; re-add
# "ashe" to NC_MOUNTAIN_COUNTIES (and raise RADIUS_MILES past 216.3) and
# uncomment this registration to revive it.
# try:
#     from scraper.ashe_county import AsheCountyScraper
#     SCRAPER_MODULES["ashe_county"] = AsheCountyScraper
# except ImportError as e:
#     logger.warning("ashe_county not available: %s", e)

try:
    from scraper.haywood_county import HaywoodCountyScraper
    SCRAPER_MODULES["haywood_county"] = HaywoodCountyScraper
except ImportError as e:
    logger.warning("haywood_county not available: %s", e)

try:
    from scraper.macon_county import MaconCountyScraper
    SCRAPER_MODULES["macon_county"] = MaconCountyScraper
except ImportError as e:
    logger.warning("macon_county not available: %s", e)

try:
    from scraper.mcdowell_county import McDowellCountyScraper
    SCRAPER_MODULES["mcdowell_county"] = McDowellCountyScraper
except ImportError as e:
    logger.warning("mcdowell_county not available: %s", e)

try:
    from scraper.govease import GovEaseScraper
    SCRAPER_MODULES["govease"] = GovEaseScraper
except ImportError as e:
    logger.warning("govease not available: %s", e)

try:
    from scraper.tn_county_tax import BlountTaxScraper
    SCRAPER_MODULES["tn_county_tax"] = BlountTaxScraper
except ImportError as e:
    logger.warning("tn_county_tax not available: %s", e)


# ---------------------------------------------------------------------------
# Core run logic
# ---------------------------------------------------------------------------

def run_scraper(conn: sqlite3.Connection, scraper_name: str, scraper_class,
                lookback_days: int = 7) -> dict:
    """Run a single scraper, save results to DB, return stats."""
    logger.info("%s SCRAPER", scraper_name.upper())
    run_id = _start_logging(conn, scraper_name)

    try:
        # Check if scraper is disabled due to failures
        if _is_scraper_disabled(scraper_name):
            logger.warning("%s DISABLED: Failed %d consecutive runs", scraper_name.upper(), _get_failure_count(scraper_name))
            _end_logging(conn, run_id, 0, 0, 0, "skipped", "disabled_after_failures")
            return {"scraper": scraper_name, "found": 0, "new": 0, "error": "SCRAPER_DISABLED"}

        # Notice-site IP block: pause the source instead of hammering a
        # blocked egress IP — behind the block page every detail fails while
        # the grid stays readable, so the run used to "complete" with
        # found=0 (TN: 54 days of that). The window re-probes on its own.
        blocked_until = _ip_block_until(scraper_name)
        if blocked_until and time.time() < blocked_until:
            logger.warning("%s SKIPPED: site IP block recorded, retrying in %.1f h",
                           scraper_name.upper(), (blocked_until - time.time()) / 3600)
            _end_logging(conn, run_id, 0, 0, 0, "skipped", "ip_blocked_backoff")
            return {"scraper": scraper_name, "found": 0, "new": 0,
                    "skipped": "ip_blocked"}

        if scraper_name == "tn_publicnotice":
            properties = scrape_with_enrichment(solve_captcha=True, enrich=True,
                                               lookback_days=lookback_days)
        elif scraper_name == "zillow":
            # Zillow's listing description exists only on the detail page (one
            # rendered page per listing), so the harvest skips ids whose row
            # already carries text or a parcel and is capped per run
            # (ZILLOW_DETAIL_LIMIT): coverage converges across runs instead of
            # re-rendering the whole inventory on every sweep.
            resolved = {r[0] for r in conn.execute(
                "SELECT source_listing_id FROM properties "
                "WHERE source = 'zillow' AND ("
                "  (description IS NOT NULL AND TRIM(description) <> '')"
                "  OR (parcel_number IS NOT NULL AND TRIM(parcel_number) <> ''))")}
            scraper = scraper_class(fetch_details=True, detail_skip=resolved)
            properties = scraper.run()
        elif scraper_name in ("ga_publicnotice", "ga_tax_rentals"):
            scraper = scraper_class(lookback_days=lookback_days)
            properties = scraper.run()
        elif scraper_name == "al_publicnotice":
            scraper = scraper_class(lookback_days=lookback_days)
            properties = scraper.run()
        elif scraper_name == "ky_publicnotice":
            scraper = scraper_class(lookback_days=lookback_days)
            properties = scraper.run()
        elif scraper_name == "nc_publicnotice":
            scraper = scraper_class(lookback_days=lookback_days)
            properties = scraper.run()
        elif scraper_name == "newspaper_notices":
            try:
                scraper = scraper_class(lookback_days=lookback_days)
            except TypeError:
                scraper = scraper_class()
            properties = scraper.run() if hasattr(scraper, 'run') else []
        else:
            scraper = scraper_class()
            properties = scraper.run() if hasattr(scraper, 'run') else []
    except IpBlockedError as e:
        # The site blocked our egress IP. That is the site's decision, not a
        # scraper defect: fail loudly (alert + failed run) and arm the
        # backoff, but never feed the consecutive-failure auto-disable — a
        # blocked source must stay retryable without manual intervention.
        logger.error("%s IP BLOCKED: %s", scraper_name, e)
        _note_ip_block(scraper_name)
        _end_logging(conn, run_id, 0, 0, 0, "failed", str(e))
        try:
            _telegram.send_health_alert(
                f"🚫 {scraper_name.upper()} IP BLOCKED",
                f"{e}\nBacking off {config.IP_BACKOFF_HOURS:.0f} h before the next attempt.")
        except Exception:
            pass
        return {"scraper": scraper_name, "found": 0, "new": 0,
                "error": str(e), "ip_blocked": True}
    except Exception as e:
        logger.error("%s FAILED: %s", scraper_name, e, exc_info=True)
        _inc_failure_counter(scraper_name)
        _end_logging(conn, run_id, 0, 0, 0, "failed", str(e))
        try:
            _telegram.send_health_alert(f"❌ {scraper_name.upper()} FAILED", f"Error: {e}\nCheck logs at /app/data/logs/investclosure.log")
        except Exception:
            pass
        return {"scraper": scraper_name, "found": 0, "new": 0, "error": str(e)}

    new_count = 0
    dup_count = 0
    seen_ids: set[int] = set()
    # Highest row id before this insert batch, so the post-run enricher can
    # scope itself to THIS run's rows. Each GIS lookup costs ~10s; without
    # the bound a source that inserts thousands of rows (zillow after
    # pagination landed) makes every run a multi-hour backlog replay.
    try:
        before_max_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM properties").fetchone()[0]
    except sqlite3.Error:
        before_max_id = 0

    for prop in properties:
        try:
            price = prop.get("price")
            price_cents = int(price * 100) if price else 0

            action, row = insert_property(
                conn,
                source=scraper_name,
                source_listing_id=prop.get("source_listing_id"),
                url=prop.get("url"),
                address=prop.get("address"),
                city=prop.get("city"),
                county=prop.get("county"),
                state=prop.get("state"),
                zip_code=prop.get("zip_code"),
                latitude=prop.get("latitude"),
                longitude=prop.get("longitude"),
                price_cents=price_cents,
                acres=prop.get("acres"),
                bedrooms=prop.get("bedrooms"),
                bathrooms=prop.get("bathrooms"),
                description=prop.get("description"),
                property_type=prop.get("property_type"),
                auction_date=prop.get("auction_date"),
                close_date=prop.get("close_date"),
                upset_bid=prop.get("upset_bid"),
                foreclosure_key=prop.get("foreclosure_key"),
                parcel_number=prop.get("parcel_number"),
                deed_book=prop.get("deed_book"),
                court_case=prop.get("court_case"),
                initial_auction_date=prop.get("initial_auction_date"),
                upset_bid_end=prop.get("upset_bid_end"),
                google_maps_url=prop.get("google_maps_url"),
                google_maps_topo_url=prop.get("google_maps_topo_url"),
                gis_url=prop.get("gis_url"),
                elevation_ft=prop.get("elevation_ft"),
                market_rent_monthly=prop.get("market_rent_monthly"),
                parcel_screenshot=prop.get("parcel_screenshot"),
                raw_source_text=prop.get("raw_source_text"),
                raw_parcel_text=prop.get("raw_parcel_text"),
                raw_deed_text=prop.get("raw_deed_text"),
                raw_paragraph=prop.get("raw_paragraph"),
                extracted_deed_plat=prop.get("extracted_deed_plat"),
                extracted_pin=prop.get("extracted_pin"),
            )

            if action == "duplicate":
                dup_count += 1
            else:
                new_count += 1
                logger.info(
                    "[NEW] %s | %.1fac | %s, %s",
                    prop.get("county") or "?", prop.get("acres") or 0,
                    prop.get("county") or "?", prop.get("state") or "?",
                )
            try:
                seen_ids.add(row["id"])
            except (TypeError, KeyError, IndexError):
                pass
                # Send Telegram per new property (like realestate/scraper/run.py:189)
                try:
                    # Merge scraper prop + DB row so formatter sees both raw and enriched fields
                    row_dict = dict(row) if hasattr(row, "keys") else {}
                    telegram_prop = {**prop, **row_dict}
                    telegram_prop["price_cents"] = price_cents
                    # ensure essential keys
                    telegram_prop.setdefault("parcel_number", prop.get("parcel_number") or row_dict.get("parcel_number"))
                    telegram_prop.setdefault("google_maps_url", prop.get("google_maps_url") or row_dict.get("google_maps_url"))
                    telegram_prop.setdefault("gis_url", prop.get("gis_url") or row_dict.get("gis_url"))
                    _telegram.send_new_property_single(telegram_prop, source=scraper_name)
                except Exception as e:
                    logger.warning("Telegram per-property send failed: %s", e)

            # Persist TNMap enrichment (owner, acres, gis_url, raw payload)
            # when the scraper produced it. These fields aren't part of the
            # base insert, so write them once we have the row id.
            if prop.get("tnmap_data"):
                try:
                    update_tnmap_enrichment(
                        conn, row["id"],
                        owner_name=prop.get("owner_name"),
                        acres=prop.get("acres"),
                        acres_source=prop.get("acres_source"),
                        gis_url=prop.get("gis_url"),
                        google_maps_url=prop.get("google_maps_url"),
                        google_maps_topo_url=prop.get("google_maps_topo_url"),
                        tnmap_data=prop.get("tnmap_data"),
                    )
                except Exception as e:
                    logger.warning("TNMap persistence failed for #%s: %s", row["id"], e)

        except Exception as e:
            logger.error("Failed to save property: %s", e, exc_info=True)

    # Log scrape run completion
    _clear_ip_block(scraper_name)  # reached the site normally — backoff over
    _end_logging(conn, run_id, len(properties), new_count, dup_count, "completed")

    # Auto-enrich newly-found properties with NC OneMap GIS data, plus a
    # bounded slice of the older NC backlog (a row whose lookup failed before
    # a fix landed would otherwise stay NULL forever).
    try:
        from scraper.nc_gis_lookup import enrich_properties
        enrich_result = enrich_properties(source=scraper_name,
                                          min_id=before_max_id,
                                          backlog=config.NC_ENRICH_BACKLOG)
        if isinstance(enrich_result, dict):
            print(f"  Enriched: {enrich_result.get('enriched', 0)}, "
                  f"skipped(no parcel): {enrich_result.get('skipped_no_parcel', 0)}, "
                  f"failed: {enrich_result.get('failed', 0)}, "
                  f"backlog retried: {enrich_result.get('backlog', 0)}")
    except Exception as e:
        logger.error("Auto-enrich failed: %s", e, exc_info=True)
        try:
            _telegram.send_health_alert(
                "❌ AUTO-ENRICH FAILED",
                f"enrich_properties({scraper_name}) crashed: {e}\n"
                "Rows may keep NULL acres/links until fixed.")
        except Exception:
            pass

    # Auto-enrich TN rows lacking a TPAD link via TNMap assessment search
    # (address-geocoded; road-only rows can't match and are skipped).
    try:
        from scraper.tn_gis_enrich import enrich_db as enrich_tnmap
        tn_result = enrich_tnmap()
        if tn_result.get("enriched"):
            print(f"  TN TNMap: {tn_result['enriched']} enriched, "
                  f"{tn_result.get('unmatched', 0)} unmatched")
    except Exception as e:
        logger.warning("TN enrich failed: %s", e)

    # Auto-enrich Knox County (TN) rows: TNMap's statewide layer has ZERO
    # Knox parcels (flagged disabled upstream), so TNMap can never match
    # them there — KGIS is the parcel source there. No-op when no active
    # Knox rows lack links.
    try:
        from scraper.kgis_enrich import enrich_db as enrich_kgis
        kx_result = enrich_kgis()
        if kx_result.get("enriched"):
            print(f"  Knox KGIS: {kx_result['enriched']} enriched, "
                  f"{kx_result.get('unmatched', 0)} unmatched")
    except Exception as e:
        logger.warning("Knox KGIS enrich failed: %s", e)

    # Auto-enrich GA rows lacking acreage from county qPublic reports
    # (camoufox page loads; plain HTTP is Cloudflare-403). Covers both GA
    # sources; the rentals product shares the qPublic parcel reports.
    if scraper_name in ("ga_publicnotice", "ga_tax_rentals"):
        try:
            from scraper.ga_gis_enrich import enrich_db as enrich_ga_acres
            ga_result = enrich_ga_acres(limit=config.GA_ENRICH_LIMIT)
            print(f"  GA qPublic acres: {ga_result.get('updated', 0)} filled, "
                  f"{ga_result.get('no_acres_published', 0)} publish no acreage, "
                  f"{ga_result.get('unmatched', 0)} unmatched, "
                  f"{ga_result.get('skipped_no_app', 0)} no-app, "
                  f"{ga_result.get('failed', 0)} failed")
        except Exception as e:
            logger.warning("GA acreage enrich failed: %s", e)

    # Reap active zillow rows that no longer fit the threshold set
    # (post-enrichment, so GIS-corrected acreage is judged too).
    if scraper_name == "zillow":
        try:
            from scraper.zillow import enforce_thresholds
            reap = enforce_thresholds()
            if reap.get("archived"):
                print(f"  Below/over zillow thresholds: "
                      f"{reap['archived']} archived")
        except Exception as e:
            logger.warning("Zillow threshold reap failed: %s", e)

    # Measure per-parcel ground elevation (USGS 3DEP) for this run's new
    # rows and archive anything below the parcel rule. The qualifying county
    # lists only encode each county's PEAK elevation, so a valley parcel
    # inside a qualifying county must be measured rather than assumed (live
    # sample: 70% of rows sat below 1,700 ft). Unknown elevation is kept.
    # Rentals sources are exempt: elevation qualifies the MOUNTAINS product;
    # a rentable $60k house in Macon GA sits at 600 ft and is the point.
    if scraper_name in RENTAL_SOURCES:
        logger.info("elevation rule skipped for %s (rentals vertical)",
                    scraper_name)
    else:
        try:
            from scraper.elevation import enrich_elevations
            elev = enrich_elevations(source=scraper_name,
                                     min_id=before_max_id, archive=True)
            if elev.get("target"):
                print(f"  Elevation: {elev['measured']} measured, "
                      f"{elev['unknown']} unknown, {elev['archived']} below "
                      f"{int(elev['min_elevation'])} ft")
        except Exception as e:
            logger.warning("Elevation enrich failed: %s", e)

    # Distance half of the parcel rule: the row must also sit within
    # config.RADIUS_MILES of the origin address. Judged from its own pin when
    # it has one, otherwise from its county's nearest point to the origin
    # (USGS boundary table), so a pin-less notice row in a county that is
    # entirely out of range does not survive. Runs after elevation because a
    # fresh GIS match is what supplies most coordinates. Rentals rows carry
    # their own scope (every GA county inside the Atlanta radius — see
    # rent_scope), so the office-radius reap must not touch them.
    if scraper_name in RENTAL_SOURCES:
        logger.info("office-radius rule skipped for %s (rentals vertical)",
                    scraper_name)
    else:
        try:
            from scraper.radius import apply_radius_rule
            rad = apply_radius_rule(conn, archive=True, min_id=before_max_id)
            if rad.get("checked") and (rad["outside"] or rad["unknown"]):
                print(f"  Distance: {rad['outside']} outside "
                      f"{int(rad['radius_mi'])} mi, {rad['unknown']} "
                      f"undecidable")
        except Exception as e:
            logger.warning("Distance rule failed: %s", e)

    # Track success
    _reset_failure_counter(scraper_name)

    # Reap listings that vanished from full-inventory sources (redeemed /
    # sold / withdrawn). Only after a successful run: an empty pull or
    # total insert failure must never mass-archive. County scrapers whose
    # candidates can ALL be dropped by the pre-insert MIN_ACRES gate report
    # observed_listing_ids (source-side) so a run that saw postings but
    # inserted none still reaps stale rows it would otherwise never touch
    # (legacy listing ids can never re-match).
    observed: Optional[set[str]] = None
    try:
        observed = getattr(scraper, "observed_listing_ids", None)
    except NameError:
        observed = None
    if observed and not isinstance(observed, set):
        observed = set(observed)
    if seen_ids or observed:
        try:
            from scraper.db import reap_missing_listings
            reaped = reap_missing_listings(
                conn, scraper_name, seen_ids,
                observed_listing_ids=observed,
            )
            if reaped:
                print(f"  Redeemed/withdrawn: {reaped} archived "
                      f"(gone from {scraper_name} listings)")
        except Exception as e:
            logger.warning("Redeem-reap failed: %s", e)

    return {
        "scraper": scraper_name,
        "found": len(properties),
        "new": new_count,
        "duplicates": dup_count,
        "disabled": _is_scraper_disabled(scraper_name),
    }


def _get_failure_count(scraper_name: str) -> int:
    """Get consecutive failure count for a scraper."""
    logs_dir = config.logs_dir / "scraper_failures"
    logs_dir.mkdir(parents=True, exist_ok=True)
    fpath = logs_dir / f"{scraper_name}.json"
    if fpath.exists():
        with open(fpath) as f:
            return json.load(f).get("count", 0)
    return 0


def _reset_failure_counter(scraper_name: str) -> None:
    """Reset failure counter for a scraper."""
    logs_dir = config.logs_dir / "scraper_failures"
    logs_dir.mkdir(parents=True, exist_ok=True)
    fpath = logs_dir / f"{scraper_name}.json"
    if fpath.exists():
        fpath.unlink()


def _inc_failure_counter(scraper_name: str) -> None:
    """Increment consecutive failure count for a scraper."""
    logs_dir = config.logs_dir / "scraper_failures"
    logs_dir.mkdir(parents=True, exist_ok=True)
    fpath = logs_dir / f"{scraper_name}.json"
    count = 0
    if fpath.exists():
        try:
            with open(fpath) as f:
                count = json.load(f).get("count", 0)
        except (ValueError, OSError):
            count = 0
    count += 1
    with open(fpath, "w") as f:
        json.dump({"count": count}, f)
    if count >= 3:
        logger.warning("%s failed %d consecutive runs — will be disabled", scraper_name, count)


def _is_scraper_disabled(scraper_name: str, max_failures: int = 3) -> bool:
    """Check if scraper is disabled due to too many failures."""
    count = _get_failure_count(scraper_name)
    return count >= max_failures


# ---------------------------------------------------------------------------
# Notice-site IP-block backoff
# ---------------------------------------------------------------------------
# The IPA public-notice sites answer Details.aspx with an app-level block
# page once they rate-flag an egress IP, while leaving the search grid
# readable. Details raise IpBlockedError (publicnotice_base); the runner
# windows retries so a blocked IP is probed at most once per window instead
# of hundreds of times per day (which is what renewed TN's block for 54 days).

def _block_state_path(scraper_name: str) -> Path:
    d = config.logs_dir / "scraper_failures" / "blocks"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{scraper_name}.json"


def _note_ip_block(scraper_name: str) -> None:
    """Record a block sighting; retries window off config.IP_BACKOFF_HOURS."""
    _block_state_path(scraper_name).write_text(
        json.dumps({"blocked_at": time.time()}))


def _ip_block_until(scraper_name: str) -> Optional[float]:
    """Epoch seconds the backoff ends at, or None when never blocked."""
    fpath = _block_state_path(scraper_name)
    if not fpath.exists():
        return None
    try:
        blocked_at = float(json.loads(fpath.read_text()).get("blocked_at", 0))
    except (ValueError, OSError):
        return None
    return blocked_at + config.IP_BACKOFF_HOURS * 3600


def _clear_ip_block(scraper_name: str) -> None:
    """A run that reached the site normally ends the backoff."""
    fpath = _block_state_path(scraper_name)
    if fpath.exists():
        fpath.unlink()

def _start_logging(
    conn: sqlite3.Connection,
    source: str,
) -> int:
    """Start a scrape run. Returns run id."""
    cur = conn.execute(
        "INSERT INTO scrape_runs (source) VALUES (?)", (source,)
    )
    conn.commit()
    return cur.lastrowid


def _end_logging(
    conn: sqlite3.Connection,
    run_id: int,
    found: int,
    new_count: int,
    dup_count: int,
    status: str,
    error_message: str | None = None,
) -> None:
    """End a scrape run."""
    conn.execute(
        """UPDATE scrape_runs
           SET finished_at = datetime('now'),
               properties_found = ?,
               properties_new = ?,
               properties_duplicate = ?,
               status = ?,
               error_message = ?
           WHERE id = ?""",
        (found, new_count, dup_count, status, error_message, run_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

def cmd_list() -> None:
    """List available scrapers."""
    print("Available scrapers:")
    for name in sorted(SCRAPER_MODULES):
        print(f"  - {name}")
    print(f"\nTotal: {len(SCRAPER_MODULES)} scrapers")


def cmd_run(scraper_name: str, lookback_days: int = 7) -> dict:
    """Run a single scraper."""
    scraper_class = SCRAPER_MODULES.get(scraper_name)
    if not scraper_class:
        print(f"Unknown scraper: {scraper_name}")
        print(f"Available: {', '.join(sorted(SCRAPER_MODULES))}")
        return {}

    conn = _ensure_db()
    try:
        result = run_scraper(conn, scraper_name, scraper_class,
                             lookback_days=lookback_days)
        print(f"\n  {scraper_name}: found={result['found']}, new={result['new']}, dups={result.get('duplicates', 0)}")
    finally:
        conn.close()

    # Reconcile after every scraper run: the post-insert GIS enricher can
    # fill an unknown-acres row to BELOW MIN_ACRES (the #1107 case) and
    # previously only cmd_run_all archived, so those rows stayed active
    # until a full suite run.
    try:
        conn = _ensure_db()
        archived = archive_below_acres(conn, min_acres=config.MIN_ACRES,
                                       include_sources=list(SCRAPER_MODULES.keys()),
                                       exclude_sources=RENTAL_SOURCES)
        conn.close()
        if archived:
            print(f"  Auto-archived: {archived} properties "
                  f"(< {config.MIN_ACRES:g}ac)")
    except Exception as e:
        logger.warning("Auto-archive failed: %s", e)

    return result


def cmd_run_all(lookback_days: int = 7) -> list[dict]:
    """Run all scrapers and auto-archive small-acreage properties."""
    results = []
    total_found = 0
    total_new = 0

    for name, cls in SCRAPER_MODULES.items():
        print(f"\n{'='*60}")
        result = cmd_run(name, lookback_days=lookback_days)
        if result:
            results.append(result)
            total_found += result.get("found", 0)
            total_new += result.get("new", 0)

     # Auto-archive properties with 0 < acres < MIN_ACRES
    print(f"\n{'='*60}")
    print(f"  Auto-archiving properties with 0 < acres < {config.MIN_ACRES:g} ...")
    conn = _ensure_db()
    try:
        archived = archive_below_acres(conn, min_acres=config.MIN_ACRES, include_sources=list(SCRAPER_MODULES.keys()), exclude_sources=RENTAL_SOURCES)
        conn.close()
        if archived:
            print(f"  Auto-archived: {archived} properties")
        else:
            print(f"  No properties to auto-archive")
    except Exception as e:
        conn.close()
        logger.warning("Auto-archive failed: %s", e)

    # Auto-link properties appearing in both kania_law and nc_publicnotice,
    # plus newspaper_notices and nc_publicnotice (same sale published twice,
    # e.g. foreclosure + Gannett legal notice sharing parcel/court case).
    try:
        conn = _ensure_db()
        try:
            from scraper import db as scraper_db
            link_result = scraper_db.link_cross_source(conn)
            news_result = scraper_db.link_cross_source(
                conn, "newspaper_notices", "nc_publicnotice")
            hut_result = scraper_db.link_cross_source(
                conn, "hutchens_law", "nc_publicnotice")
            total_links = (link_result.get("links", 0)
                           + news_result.get("links", 0)
                           + hut_result.get("links", 0))
            total_notes = (link_result.get("notes", 0)
                           + news_result.get("notes", 0)
                           + hut_result.get("notes", 0))
            if total_links:
                print(f"  Cross-linked: {total_links} pairs "
                      f"({total_notes} notes)")
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Cross-link failed: %s", e)

    print(f"\n  TOTAL: found={total_found}, new={total_new}")
    print(f"{'='*60}\n")

    # Send Telegram summary (like realestate/scraper/run.py:236 send_scrape_summary)
    try:
        _telegram.send_scrape_summary(results)
    except Exception as e:
        logger.warning("Telegram summary send failed: %s", e)
    # Health-alert on failures
    for r in results:
        if r.get("error"):
            try:
                _telegram.send_health_alert(f"❌ {r['scraper'].upper()} FAILED", f"Error: {r['error']}\nCheck logs at /app/data/logs/investclosure.log")
            except Exception:
                pass

    return results


def cmd_status() -> None:
    """Show DB stats."""
    conn = _ensure_db()
    try:
        stats = get_stats(conn)
        print("\n  DB Stats:")
        print(f"    Active properties:    {stats.get('total_active', 0)}")
        print(f"    Total seen:           {stats.get('total_seen', 0)}")
        print(f"    New today:            {stats.get('today_new', 0)}")
        print(f"    Archived:             {stats.get('total_archived', 0)}")
        print(f"    Scrape runs:          {stats.get('scrape_runs', 0)}")

        by_source = stats.get("by_source", [])
        if by_source:
            print(f"\n    By source:")
            for name, cnt in by_source:
                print(f"      {name:<20} {cnt}")

        by_county = stats.get("by_county", [])
        if by_county:
            print(f"\n    Top counties:")
            for name, cnt in by_county[:10]:
                print(f"      {name:<35} {cnt}")
        print()
    finally:
        conn.close()


def cmd_new() -> None:
    """Show new properties since last run."""
    conn = _ensure_db()
    try:
        # Get the last completed run per source
        last_runs = {}
        for source in SCRAPER_MODULES:
            row = conn.execute(
                "SELECT finished_at FROM scrape_runs WHERE source=? AND status='completed' ORDER BY finished_at DESC LIMIT 1",
                (source,),
            ).fetchone()
            if row:
                last_runs[source] = row["finished_at"]

        for source, last_at in last_runs.items():
            props = get_new_since(conn, since_date=last_at, source=source)
            if props:
                print(f"\n  [{source}] {len(props)} new since {last_at}:")
                for p in props:
                    ac = p.get('acres')
                    ac_str = f"{ac:.1f}" if ac is not None else "?"
                    print(f"    {p['county']}, {p['state']}  {ac_str}ac  {p.get('description', '')[:80]}")
            else:
                print(f"\n  [{source}] No new properties since {last_at}")
    finally:
        conn.close()


def cmd_enrich(source: Optional[str] = None) -> dict:
    """Enrich properties in DB with NC OneMap GIS parcel data."""
    from scraper.nc_gis_lookup import enrich_properties
    
    result = enrich_properties(source=source)
    return result


def cmd_archive(min_acres: float | None = None) -> int:
    """Archive properties below MIN_ACRES threshold."""
    conn = _ensure_db()
    try:
        threshold = min_acres or config.MIN_ACRES
        archived = archive_below_acres(conn, threshold, include_sources=list(SCRAPER_MODULES.keys()), exclude_sources=RENTAL_SOURCES)
        print(f"\n  Archived: {archived} properties (threshold={threshold}ac)")
        return archived
    finally:
        conn.close()


def _next_run_time(hours: tuple[int, ...] = (4, 16)) -> datetime:
    """Return the next scheduled run datetime (local America/New_York)."""
    now = datetime.now()
    candidates = []
    for h in hours:
        t = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if t <= now:
            t = t + timedelta(days=1)
        candidates.append(t)
    return min(candidates)


def cmd_cron(minutes: int = 720, hours: tuple[int, ...] = (4, 16)) -> None:
    """Run on a fixed daily schedule (default 4:00 AM & 4:00 PM America/New_York).

    `minutes` is kept for CLI compatibility but the schedule is driven by `hours`
    so scrapes land on exact wall-clock times regardless of start time.
    """
    os.environ.setdefault("TZ", "America/New_York")
    try:
        time.tzset()
    except Exception:
        pass
    schedule = ", ".join(f"{h:02d}:00" for h in hours)
    print(f"\n  CRON MODE: scheduled daily at {schedule} America/New_York (Ctrl+C to stop)")
    print(f"  Scrapers: {', '.join(sorted(SCRAPER_MODULES))}")
    print()

    while True:
        try:
            nxt = _next_run_time(hours)
            sleep_secs = (nxt - datetime.now()).total_seconds()
            print(f"  Next run scheduled for {nxt.strftime('%Y-%m-%d %H:%M:%S %Z')} "
                  f"(in {sleep_secs / 3600:.1f}h)")
            time.sleep(max(sleep_secs, 1))
            print(f"\n  --- Starting scheduled scrape at "
                  f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S %Z')} ---")
            try:
                from scraper.backups import backup_if_needed
                res = backup_if_needed()
                if res.get("backed_up"):
                    print(f"  Daily backup: {res['backed_up']} "
                          f"({res.get('rows')} rows, pruned {res.get('pruned', 0)})")
            except Exception as e:
                logger.warning("Scheduled backup failed: %s", e)
            cmd_run_all()
        except KeyboardInterrupt:
            print("\n  Stopped.")
            break
        except Exception as e:
            logger.error("Cron loop error: %s", e, exc_info=True)
            time.sleep(60)  # Wait 1 min before retry


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        prog="investclosure",
        description="Foreclosure property scraper for NC and TN",
    )
    parser.add_argument(
        "--scraper", "-s",
        choices=list(SCRAPER_MODULES.keys()),
        help="Run a specific scraper",
    )
    parser.add_argument(
        "--all", "-a",
        action="store_true",
        help="Run all scrapers",
    )
    parser.add_argument(
        "--list", "-l",
        action="store_true",
        help="List available scrapers",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show DB stats",
    )
    parser.add_argument(
        "--new",
        action="store_true",
        help="Show new properties since last run",
    )
    parser.add_argument(
        "--archive",
        action="store_true",
        help="Archive properties below MIN_ACRES threshold",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        help="Override MIN_ACRES for archive",
    )
    parser.add_argument(
        "--cron",
        action="store_true",
        help="Run on a fixed daily schedule (4:00 AM & 4:00 PM America/New_York)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=360,
        help="Cron interval in minutes (default 360, kept for CLI compatibility)",
    )
    parser.add_argument(
        "--cron-hours",
        default="4,16",
        metavar="HH,HH",
        help="Cron schedule hours (comma-separated, 24h clock). Default '4,16' = 4 AM & 4 PM America/New_York",
    )
    parser.add_argument(
        "--enrich",
        action="store_true",
        help="Enrich properties in DB with NC OneMap GIS parcel data",
    )
    parser.add_argument(
        "--enrich-source",
        help="Enrich only properties from a specific source (e.g., 'kania_law')",
    )
    parser.add_argument(
        "--repair-links",
        action="store_true",
        help="Rebuild map/GIS links for all properties (fast: reuses stored coords)",
    )
    parser.add_argument(
        "--re-enrich",
        action="store_true",
        help="Re-enrich the entire list with corrected GIS logic (Cherokee via "
             "authoritative county GIS, others via NC OneMap)",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Make archive status consistent with current acreage "
             "(archive active < MIN_ACRES, unarchive archived >= MIN_ACRES)",
    )
    parser.add_argument(
        "--link-cross",
        action="store_true",
        help="Link properties that appear in both kania_law and nc_publicnotice "
             "(adds cross-source notes + links for the dashboard)",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=7,
        help="Publication window in days for notice scrapers "
             "(nc/tn/ga_publicnotice, newspaper Gannett feeds). Default 7; "
             "use a larger value to recover older notices after an outage.",
    )
    parser.add_argument(
        "--backup",
        action="store_true",
        help="Snapshot the SQLite DB to ./data/backups (prunes snapshots "
             "older than 7 days)",
    )
    parser.add_argument(
        "--add-user",
        metavar="USERNAME",
        help="Create a dashboard login user (prompts for password)",
    )
    parser.add_argument(
        "--set-password",
        metavar="USERNAME",
        help="Set a dashboard user's password (prompts for password)",
    )

    args = parser.parse_args()

    # Set up logging
    log_file = config.logs_dir / "investclosure.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(str(log_file)),
            logging.StreamHandler(),
        ],
    )

    if args.list:
        cmd_list()
    elif args.backup:
        from scraper.backups import backup_database
        res = backup_database()
        print(f"\n  Backup: {res.get('backed_up') or res.get('error')} "
              f"({res.get('rows')} rows, pruned {res.get('pruned', 0)})")
    elif args.add_user:
        import getpass
        from scraper import db as scraper_db
        password = getpass.getpass(f"Password for {args.add_user}: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match")
            return
        conn = _ensure_db()
        try:
            scraper_db.create_user(conn, args.add_user, password)
            print(f"User {args.add_user!r} created")
        except ValueError as e:
            print(f"Add user failed: {e}")
        finally:
            conn.close()
    elif args.set_password:
        import getpass
        from scraper import db as scraper_db
        password = getpass.getpass(f"New password for {args.set_password}: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match")
            return
        conn = _ensure_db()
        try:
            if scraper_db.set_password(conn, args.set_password, password):
                print(f"Password updated for {args.set_password!r}")
            else:
                print(f"No such user: {args.set_password!r}")
        except ValueError as e:
            print(f"Set password failed: {e}")
        finally:
            conn.close()
    elif args.repair_links:
        from scraper.backfill_links import backfill_links
        result = backfill_links()
        print(f"\n  Link repair complete: {result.get('updated', 0)} updated, "
              f"{result.get('api_calls', 0)} API calls")
    elif args.enrich:
        result = cmd_enrich(args.enrich_source)
        if isinstance(result, dict):
            print(f"\n  Enrichment complete: {result.get('enriched', 0)} enriched, "
                  f"{result.get('skipped_no_parcel', 0)} skipped(no parcel), "
                  f"{result.get('failed', 0)} failed")
        else:
            print(f"\n  Enrichment complete: {result} updated")
    elif args.re_enrich:
        conn = _ensure_db()
        try:
            from scraper.nc_gis_lookup import re_enrich_all
            result = re_enrich_all(conn)
            print(f"\n  Re-enrich complete:")
            print(f"    Cherokee (county GIS): {result.get('cherokee')}")
            print(f"    NC OneMap fallback:    {result.get('nc_onemap_updated')}")
            print(f"    Skipped (manual lock): {result.get('skipped_locked')}")
            print(f"    Failed (no match):     {result.get('failed')}")
        finally:
            conn.close()
    elif args.reconcile:
        conn = _ensure_db()
        try:
            from scraper.nc_gis_lookup import reconcile_archive
            result = reconcile_archive(conn, args.threshold)
            print(f"\n  Reconcile complete: archived={result.get('archived')}, "
                  f"unarchived={result.get('unarchived')}")
        finally:
            conn.close()
    elif args.link_cross:
        conn = _ensure_db()
        try:
            from scraper import db as scraper_db
            result = scraper_db.link_cross_source(conn)
            print(f"\n  Cross-link complete: links={result.get('links')}, "
                  f"notes={result.get('notes')}")
        finally:
            conn.close()
    elif args.status:
        cmd_status()
    elif args.new:
        cmd_new()
    elif args.archive:
        cmd_archive(args.threshold)
    elif args.cron:
        hours = tuple(
            int(h) for h in args.cron_hours.split(",") if h.strip().isdigit()
        ) or (4, 16)
        cmd_cron(args.interval, hours=hours)
    elif args.scraper:
        cmd_run(args.scraper, lookback_days=args.lookback_days)
    elif args.all or not any([args.list, args.status, args.new, args.archive, args.cron, args.scraper]):
        cmd_run_all(lookback_days=args.lookback_days)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
