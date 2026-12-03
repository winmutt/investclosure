"""SQLite database for foreclosure properties.

All paths configurable via env vars or passed explicitly:
  INVESTCLOSURE_DB_PATH   — SQLite DB path (default: ./data/investclosure.db)
  INVESTCLOSURE_DATA_DIR  — Base data directory (default: ./data/)
"""
from __future__ import annotations
import sqlite3
import hashlib
import logging
import re
from datetime import date
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

from .config import config

from werkzeug.security import check_password_hash, generate_password_hash

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS properties (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source            TEXT,
    source_listing_id TEXT,
    url               TEXT,
    address           TEXT,
    city              TEXT,
    county            TEXT,
    state             TEXT,
    zip_code          TEXT,
    latitude          REAL,
    longitude         REAL,
    price_cents       INTEGER,
    acres             REAL,
    bedrooms          INTEGER,
    bathrooms         REAL,
    description       TEXT,
    property_type     TEXT DEFAULT 'foreclosure',
    listing_date      TEXT,
    auction_date      TEXT,
    close_date        TEXT,
    upset_bid         TEXT,
    foreclosure_key   TEXT,
    parcel_number     TEXT,
    deed_book         TEXT,
    court_case        TEXT,
    first_seen        TEXT,
    last_seen         TEXT,
    last_updated      TEXT,
    seen_count        INTEGER DEFAULT 1,
    dedup_hash        TEXT,
    status            TEXT DEFAULT 'active',
    tags              TEXT,
    notes             TEXT,
    scraped_at        TEXT,
    google_maps_url   TEXT,
    google_maps_topo_url TEXT,
    gis_url           TEXT,
    elevation_ft      REAL,
    market_rent_monthly REAL,
    has_building      INTEGER,
    verify_attempts   INTEGER,
    parcel_screenshot TEXT,
    manual_acres_set TEXT,
    manual_acres_override REAL,
    initial_auction_date TEXT,
    upset_bid_end TEXT,
    raw_source_text TEXT,
    raw_parcel_text TEXT,
    raw_deed_text TEXT,
    raw_paragraph TEXT,
    extracted_deed_plat TEXT,
    extracted_pin TEXT,
    archived_by       TEXT,
    archived_at       TEXT,
    archive_reason    TEXT,
    acres_source      TEXT,
    gis_county        TEXT,
    land_use          TEXT
);

CREATE INDEX IF NOT EXISTS idx_properties_source ON properties(source);
CREATE INDEX IF NOT EXISTS idx_properties_county_state ON properties(county, state);
CREATE INDEX IF NOT EXISTS idx_properties_status ON properties(status);
CREATE INDEX IF NOT EXISTS idx_properties_dedup_hash ON properties(dedup_hash);
CREATE INDEX IF NOT EXISTS idx_properties_first_seen ON properties(first_seen);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    source             TEXT NOT NULL,
    started_at         TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at        TEXT,
    properties_found   INTEGER DEFAULT 0,
    properties_new     INTEGER DEFAULT 0,
    properties_duplicate INTEGER DEFAULT 0,
    properties_updated INTEGER DEFAULT 0,
    status             TEXT DEFAULT 'running',
    error_message      TEXT
);

CREATE TABLE IF NOT EXISTS property_links (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id     INTEGER NOT NULL,
    to_id       INTEGER NOT NULL,
    reason      TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(from_id, to_id)
);
CREATE INDEX IF NOT EXISTS idx_property_links_from ON property_links(from_id);
CREATE INDEX IF NOT EXISTS idx_property_links_to ON property_links(to_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    property_id  INTEGER NOT NULL,
    reason       TEXT,
    prev_status  TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_log_property ON audit_log(property_id);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

def _ensure_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Open (or create) the SQLite DB and apply schema."""
    path = db_path or config.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)

    # Incremental schema migrations
    _apply_migrations(conn)

    conn.row_factory = sqlite3.Row
    return conn


_SCHEMAS_VERSION = 4


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Add new columns to properties table if missing."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(properties)").fetchall()}

    col_migrations = [
        ("deed_book", "ALTER TABLE properties ADD COLUMN deed_book TEXT"),
        ("court_case", "ALTER TABLE properties ADD COLUMN court_case TEXT"),
        ("last_updated", "ALTER TABLE properties ADD COLUMN last_updated TEXT"),
        ("manual_acres_set", "ALTER TABLE properties ADD COLUMN manual_acres_set TEXT"),
        ("manual_acres_override", "ALTER TABLE properties ADD COLUMN manual_acres_override REAL"),
        ("initial_auction_date", "ALTER TABLE properties ADD COLUMN initial_auction_date TEXT"),
        ("upset_bid_end", "ALTER TABLE properties ADD COLUMN upset_bid_end TEXT"),
    ("raw_source_text", "ALTER TABLE properties ADD COLUMN raw_source_text TEXT"),
    ("raw_parcel_text", "ALTER TABLE properties ADD COLUMN raw_parcel_text TEXT"),
    ("raw_deed_text", "ALTER TABLE properties ADD COLUMN raw_deed_text TEXT"),
    ("raw_paragraph", "ALTER TABLE properties ADD COLUMN raw_paragraph TEXT"),
        ("extracted_deed_plat", "ALTER TABLE properties ADD COLUMN extracted_deed_plat TEXT"),
        ("extracted_pin", "ALTER TABLE properties ADD COLUMN extracted_pin TEXT"),
        ("owner_name", "ALTER TABLE properties ADD COLUMN owner_name TEXT"),
        ("tnmap_data", "ALTER TABLE properties ADD COLUMN tnmap_data TEXT"),
        ("archived_by", "ALTER TABLE properties ADD COLUMN archived_by TEXT"),
        ("archived_at", "ALTER TABLE properties ADD COLUMN archived_at TEXT"),
        ("archive_reason", "ALTER TABLE properties ADD COLUMN archive_reason TEXT"),
        ("acres_source", "ALTER TABLE properties ADD COLUMN acres_source TEXT"),
        ("gis_county", "ALTER TABLE properties ADD COLUMN gis_county TEXT"),
        ("land_use", "ALTER TABLE properties ADD COLUMN land_use TEXT"),
        ("bedrooms", "ALTER TABLE properties ADD COLUMN bedrooms INTEGER"),
        ("bathrooms", "ALTER TABLE properties ADD COLUMN bathrooms REAL"),
        # One listing can span several tax parcels (26.02ac tract = 23.0 +
        # 3.02 PINs, Jackson #2739). ``parcel_number`` keeps the primary PIN
        # every existing consumer expects; this holds the full comma list.
        ("parcel_numbers",
         "ALTER TABLE properties ADD COLUMN parcel_numbers TEXT"),
        # Rentals vertical: area market rent ($/mo) for the row's zip/county
        # from the RentCast screen (scraper/rent_scope.py), stamped at insert.
        ("market_rent_monthly",
         "ALTER TABLE properties ADD COLUMN market_rent_monthly REAL"),
        ("has_building",
         "ALTER TABLE properties ADD COLUMN has_building INTEGER"),
        ("verify_attempts",
         "ALTER TABLE properties ADD COLUMN verify_attempts INTEGER"),
    ]
    for col, sql in col_migrations:
        if col not in existing:
            try:
                conn.execute(sql)
                conn.commit()
                logger.info("Migration: added column %s to properties", col)
            except Exception as e:
                logger.warning("Migration failed (column may exist): %s", e)

    # Data migrations: copy existing auction_date → initial_auction_date
    has_initial = "initial_auction_date" in existing
    auction_col_exists = "auction_date" in existing
    if not has_initial and auction_col_exists:
        try:
            conn.execute(
                "UPDATE properties SET initial_auction_date = auction_date "
                "WHERE initial_auction_date IS NULL AND auction_date IS NOT NULL "
                "AND auction_date != '' AND auction_date != 'not yet set' AND 'not yet set' NOT LIKE auction_date"
            )
            conn.commit()
            logger.info("Migration: copied auction_date → initial_auction_date")
        except Exception as e:
            logger.warning("Migration _migrate_initial_auction failed: %s", e)

    has_upset = "upset_bid_end" in existing
    close_col_exists = "close_date" in existing
    if not has_upset and close_col_exists:
        try:
            conn.execute(
                "UPDATE properties SET upset_bid_end = close_date "
                "WHERE upset_bid_end IS NULL AND close_date IS NOT NULL AND close_date != ''"
            )
            conn.commit()
            logger.info("Migration: copied close_date → upset_bid_end")
        except Exception as e:
            logger.warning("Migration _migrate_upset_end failed: %s", e)

    # Data migration: rename legacy "Public Notice" scraper source strings to the
    # consistent *_publicnotice names after the module refactor
    # (ncforeclosures -> nc_publicnotice, tnforeclosures -> tn_publicnotice,
    #  ganotices -> ga_publicnotice). Idempotent.
    _migrate_source_names(conn)


def _migrate_source_names(conn: sqlite3.Connection) -> None:
    """Rewrite legacy scraper `source` values to the consistent *_publicnotice names."""
    renames = {
        "ncforeclosures": "nc_publicnotice",
        "tnforeclosures": "tn_publicnotice",
        "ganotices": "ga_publicnotice",
    }
    try:
        for old, new in renames.items():
            conn.execute("UPDATE properties SET source=? WHERE source=?", (new, old))
            conn.execute("UPDATE scrape_runs SET source=? WHERE source=?", (new, old))
        conn.commit()
    except Exception as e:
        logger.warning("Migration _migrate_source_names failed: %s", e)


# ---------------------------------------------------------------------------
# Dedup hash
# ---------------------------------------------------------------------------

def compute_dedup_hash(
    address: str,
    city: str,
    county: str,
    state: str,
    zip_code: str,
    latitude: Optional[float],
    longitude: Optional[float],
) -> str:
    key = "|".join([
        (address or "").strip().lower(),
        (city or "").strip().lower(),
        (county or "").strip().lower(),
        (state or "").strip().lower(),
        (zip_code or "").strip(),
    ])
    if latitude is not None and longitude is not None:
        key += f"|{float(latitude):.6f},{float(longitude):.6f}"
    return hashlib.sha256(key.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Insert / Update / Query helpers
# ---------------------------------------------------------------------------

def _upsert_property(
    conn: sqlite3.Connection,
    source: Optional[str],
    source_listing_id: Optional[str],
    url: Optional[str],
    address: Optional[str],
    city: Optional[str],
    county: Optional[str],
    state: Optional[str],
    zip_code: Optional[str],
    latitude: Optional[float],
    longitude: Optional[float],
    price_cents: Optional[int],
    acres: Optional[float] = None,
    bedrooms: Optional[int] = None,
    bathrooms: Optional[float] = None,
    description: Optional[str] = None,
    property_type: Optional[str] = "foreclosure",
    listing_date: Optional[str] = None,
    auction_date: Optional[str] = None,
    close_date: Optional[str] = None,
    upset_bid: Optional[str] = None,
    foreclosure_key: Optional[str] = None,
    parcel_number: Optional[str] = None,
    deed_book: Optional[str] = None,
    court_case: Optional[str] = None,
    initial_auction_date: Optional[str] = None,
    upset_bid_end: Optional[str] = None,
    first_seen: Optional[str] = None,
    last_seen: Optional[str] = None,
    google_maps_url: Optional[str] = None,
    google_maps_topo_url: Optional[str] = None,
    gis_url: Optional[str] = None,
    elevation_ft: Optional[float] = None,
    parcel_screenshot: Optional[str] = None,
    raw_source_text: Optional[str] = None,
    raw_parcel_text: Optional[str] = None,
    raw_deed_text: Optional[str] = None,
    raw_paragraph: Optional[str] = None,
    extracted_deed_plat: Optional[str] = None,
    extracted_pin: Optional[str] = None,
    market_rent_monthly: Optional[float] = None,

) -> Tuple[str, sqlite3.Row]:
    """Insert or update a property row.

    If the existing row has ``manual_acres_set`` populated, the acres
    column is NOT overwritten — it is considered manually locked.

    ``last_updated`` is only set when the sale/auction details change
    (auction date or price), so the UI can surface genuinely-updated
    properties without bumping on every scrape.
    """
    dedup_hash = compute_dedup_hash(
        address or "", city or "", county or "", state or "",
        zip_code or "", latitude, longitude
    )

    today = date.today().isoformat()
    first_seen_val = first_seen or today
    last_seen_val = last_seen or today

    # Check for exact source + listing_id match first
    existing = None
    if source and source_listing_id:
        existing = conn.execute(
            "SELECT * FROM properties WHERE source=? AND source_listing_id=? LIMIT 1",
            (source, source_listing_id),
        ).fetchone()

    # Court-case match — collapses the same legal case that the source lists
    # under multiple grid row ids (e.g. GA public notices re-published per
    # defendant but sharing one civil/file action number).
    if not existing and source and court_case:
        existing = conn.execute(
            "SELECT * FROM properties WHERE source=? AND court_case=? LIMIT 1",
            (source, court_case),
        ).fetchone()

    # Physical-parcel match — collapses the same parcel when the source issues
    # a NEW listing id per publication (NC notice re-postings) or the listing-id
    # key format changes (GA). Prefer an active copy so a re-posted sale updates
    # the live row instead of resurrecting an archived one.
    if not existing and source and county and parcel_number:
        existing = conn.execute(
            """SELECT * FROM properties
               WHERE source=? AND county=? AND parcel_number=?
               ORDER BY status='active' DESC, id DESC LIMIT 1""",
            (source, county, parcel_number),
        ).fetchone()

    # Dedup hash fallback — only used when no unique source_listing_id exists.
    # NOTE: when address/city/zip are absent the hash degenerates to
    # (county, state) and is NOT unique, so it must not be applied to
    # listings that already carry a distinct source_listing_id — doing so
    # would wrongly merge unrelated same-county notices.
    if not existing and not source_listing_id:
        existing = conn.execute(
            "SELECT * FROM properties WHERE dedup_hash=? LIMIT 1", (dedup_hash,)
        ).fetchone()

    if existing:
        updates = [
            "last_seen = ?",
            "seen_count = seen_count + 1",
        ]
        values: list[Any] = [
            last_seen_val,
        ]
        # Acres: fresh scraper data wins, but an empty re-sighting must
        # never clobber GIS-enriched acreage back to NULL (manual lock
        # already bypasses entirely).
        manual_set = existing["manual_acres_set"]
        if not (manual_set or "").strip():
            if acres is not None or existing["acres"] is None:
                updates.append("acres = ?")
                values.append(acres)
                # A cleared acreage invalidates its provenance tag too.
                if acres is None:
                    updates.append("acres_source = ?")
                    values.append(None)
        updates.append("price_cents = ?")
        values.append(price_cents)
        # A harvested description must survive the next sweep: the county
        # search payload carries none, so an absent value never overwrites one
        # (the detail harvest would otherwise be undone every run).
        if description:
            updates.append("description = ?")
            values.append(description)
        # Bed/bath counts come from the source; never clobber a known value
        # with an absent one (land listings carry none).
        if bedrooms is not None:
            updates.append("bedrooms = ?")
            values.append(bedrooms)
        if bathrooms is not None:
            updates.append("bathrooms = ?")
            values.append(bathrooms)
        # Repair degraded raw text: a first sighting that fell back to the
        # 1,000-char on-page HTML (PDF missing/scanned at scrape time) must
        # not pin that truncation forever. Upgrade it once a full-text
        # source becomes available (e.g. an OCR pass over a scanned PDF).
        _truncated_marker = "Web display limited to 1,000 characters"
        old_raw = (existing["raw_source_text"] or "")
        new_raw = raw_source_text or ""
        if _truncated_marker in old_raw and len(new_raw) > len(old_raw):
            updates.append("raw_source_text = ?")
            values.append(new_raw)
        # Only update parcel_number if existing record doesn't already have one
        if not existing["parcel_number"] and parcel_number:
            updates.append("parcel_number = ?")
            values.append(parcel_number)
        # Backfill extracted IDs only when the record has none yet
        if not existing["extracted_pin"] and extracted_pin:
            updates.append("extracted_pin = ?")
            values.append(extracted_pin)
        if not existing["extracted_deed_plat"] and extracted_deed_plat:
            updates.append("extracted_deed_plat = ?")
            values.append(extracted_deed_plat)
        # Foreclosure-specific fields — always update
        updates.extend([
            "auction_date = ?",
            "close_date = ?",
            "upset_bid = ?",
            "foreclosure_key = ?",
            "deed_book = ?",
        ])
        values.extend([
            auction_date, close_date, upset_bid, foreclosure_key, deed_book,
        ])
        # Only update Google Maps / GIS URLs if the scraper actually provided them
        if google_maps_url:
            updates.append("google_maps_url = ?")
            values.append(google_maps_url)
        if google_maps_topo_url:
            updates.append("google_maps_topo_url = ?")
            values.append(google_maps_topo_url)
        if gis_url:
            updates.append("gis_url = ?")
            values.append(gis_url)
        if elevation_ft is not None:
            updates.append("elevation_ft = ?")
            values.append(elevation_ft)
        # Area market rent (rentals vertical): a refreshed screen value wins,
        # an absent one never clobbers a known value.
        if market_rent_monthly is not None:
            updates.append("market_rent_monthly = ?")
            values.append(market_rent_monthly)
        if parcel_screenshot:
            updates.append("parcel_screenshot = ?")
            values.append(parcel_screenshot)

        # Backfill court_case when the incoming record carries one
        if not existing["court_case"] and court_case:
            updates.append("court_case = ?")
            values.append(court_case)

        # Backfill location fields when the incoming record carries them
        # (a truncated first sighting — e.g. HTML fallback before the PDF
        # was grabbed — must not pin a NULL address forever).
        for _field, _val in (("address", address), ("city", city),
                             ("zip_code", zip_code)):
            if not (existing[_field] or "").strip() and (_val or "").strip():
                updates.append(f"{_field} = ?")
                values.append(_val.strip())

        # Detect sale/auction detail changes — auction date or price.
        # last_updated is ONLY set here, never on routine re-sightings.
        auction_date_new = str(auction_date or "").strip()
        auction_date_old = str(existing["auction_date"] or "").strip()
        price_new = int(price_cents or 0)
        price_old = int(existing["price_cents"] or 0)
        upset_new = str(upset_bid or "").strip()
        upset_old = str(existing["upset_bid"] or "").strip()
        sale_details_changed = (
            auction_date_new != auction_date_old
            or price_new != price_old
            or upset_new != upset_old
        )
        if sale_details_changed:
            updates.append("last_updated = ?")
            values.append(today)

        # The auction_passed reap is TEMPORAL, not geographic: when a
        # re-sighting arrives with a still-future sale date, the county
        # re-published the sale (GA tax sales adjourn to the following
        # month and re-post) — the row is product again, and revival must
        # not wait for a human. Archives of any OTHER reason (screen
        # verdict, thresholds, elevation) stay archived: a re-sighting
        # does not change what a county's screen said.
        reactivated = (
            (existing["status"] or "") == "archived"
            and (existing["archive_reason"] or "").startswith(
                "auction_passed")
            and auction_date_new >= today
        )
        if reactivated:
            updates.extend(["status = 'active'", "archived_at = NULL",
                            "archived_by = NULL", "archive_reason = NULL"])

        # Detect initial_auction_date changes
        if initial_auction_date is not None:
            existing_initial = (existing["initial_auction_date"] or "").strip()
            new_initial = str(initial_auction_date).strip()
            if not existing_initial:
                updates.append("initial_auction_date = ?")
                values.append(initial_auction_date)
            elif existing_initial != new_initial:
                updates.append("initial_auction_date = ?")
                values.append(initial_auction_date)

        # Detect upset_bid_end changes
        if upset_bid_end is not None:
            existing_end = (existing["upset_bid_end"] or "").strip()
            new_end = str(upset_bid_end).strip()
            if not existing_end:
                updates.append("upset_bid_end = ?")
                values.append(upset_bid_end)
            elif existing_end != new_end:
                updates.append("upset_bid_end = ?")
                values.append(upset_bid_end)

        if "last_seen = ?" not in updates:
            updates.insert(0, "last_seen = ?")

        values.append(existing["id"])
        conn.execute(
            f"UPDATE properties SET {', '.join(updates)} WHERE id=?",
            values,
        )
        conn.commit()
        if reactivated:
            log_audit(conn, actor="system", action="unarchive",
                      property_id=existing["id"],
                      reason=f"re-published with live auction date "
                             f"{auction_date_new} after an auction_passed "
                             f"reap ({existing['archive_reason']})",
                      prev_status="archived")
        updated = conn.execute(
            "SELECT * FROM properties WHERE id=?", (existing["id"],)
        ).fetchone()
        return "duplicate", updated

    # New property
    cur = conn.execute(
        """INSERT INTO properties
           (source, source_listing_id, url, address, city, county, state, zip_code,
            latitude, longitude, price_cents, acres, bedrooms, bathrooms, description, property_type,
            listing_date, auction_date, close_date, upset_bid, foreclosure_key,
            parcel_number, deed_book, court_case, google_maps_url, google_maps_topo_url, gis_url, elevation_ft, market_rent_monthly, parcel_screenshot,
            initial_auction_date, upset_bid_end, raw_source_text, raw_parcel_text, raw_deed_text, raw_paragraph,
             extracted_deed_plat, extracted_pin,
             first_seen, last_seen, seen_count, dedup_hash, status)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            source, source_listing_id, url, address, city, county, state, zip_code,
            latitude, longitude, price_cents, acres, bedrooms, bathrooms, description, property_type,
            listing_date, auction_date, close_date, upset_bid, foreclosure_key,
            parcel_number, deed_book, court_case, google_maps_url, google_maps_topo_url, gis_url, elevation_ft, market_rent_monthly, parcel_screenshot,
            initial_auction_date, upset_bid_end, raw_source_text, raw_parcel_text, raw_deed_text, raw_paragraph,
             extracted_deed_plat, extracted_pin,
             first_seen_val, last_seen_val, 1, dedup_hash, "active",
        ),
    )
    conn.commit()
    new_row = conn.execute(
        "SELECT * FROM properties WHERE id=?", (cur.lastrowid,)
    ).fetchone()
    return "new", new_row


def update_tnmap_enrichment(
    conn: sqlite3.Connection,
    property_id: int,
    owner_name: Optional[str] = None,
    acres: Optional[float] = None,
    gis_url: Optional[str] = None,
    tnmap_data: Optional[str] = None,
    google_maps_url: Optional[str] = None,
    google_maps_topo_url: Optional[str] = None,
    acres_source: Optional[str] = None,
) -> None:
    """Persist TNMap assessment enrichment onto a property row.

    Only touches the TNMap-derived columns so it never clobbers scraper-supplied
    fields. ``acres``/``gis_url``/``google_maps_url`` are only written when the
    caller actually provides a value (TNMap enrichment only sets them on a verified
    match). ``acres_source`` records the provenance of the acreage value
    (tnmap_deeded / tnmap_calculated / tnmap_polygon).
    """
    updates = []
    values = []
    if owner_name:
        updates.append("owner_name = ?")
        values.append(owner_name)
    if acres is not None:
        updates.append("acres = ?")
        values.append(acres)
        if acres_source:
            updates.append("acres_source = ?")
            values.append(acres_source)
    if gis_url:
        updates.append("gis_url = ?")
        values.append(gis_url)
    if google_maps_url:
        updates.append("google_maps_url = ?")
        values.append(google_maps_url)
    if google_maps_topo_url:
        updates.append("google_maps_topo_url = ?")
        values.append(google_maps_topo_url)
    if tnmap_data:
        updates.append("tnmap_data = ?")
        values.append(tnmap_data)
    if not updates:
        return
    values.append(property_id)
    conn.execute(
        f"UPDATE properties SET {', '.join(updates)} WHERE id=?",
        values,
    )
    conn.commit()


def insert_property(
    conn: sqlite3.Connection,
    source: Optional[str],
    source_listing_id: Optional[str],
    url: Optional[str],
    address: Optional[str],
    city: Optional[str],
    county: Optional[str],
    state: Optional[str],
    zip_code: Optional[str],
    latitude: Optional[float],
    longitude: Optional[float],
    price_cents: Optional[int],
    acres: Optional[float] = None,
    bedrooms: Optional[int] = None,
    bathrooms: Optional[float] = None,
    description: Optional[str] = None,
    property_type: Optional[str] = "foreclosure",
    listing_date: Optional[str] = None,
    auction_date: Optional[str] = None,
    close_date: Optional[str] = None,
    upset_bid: Optional[str] = None,
    foreclosure_key: Optional[str] = None,
    parcel_number: Optional[str] = None,
    deed_book: Optional[str] = None,
    court_case: Optional[str] = None,
    initial_auction_date: Optional[str] = None,
    upset_bid_end: Optional[str] = None,
    first_seen: Optional[str] = None,
    last_seen: Optional[str] = None,
    google_maps_url: Optional[str] = None,
    google_maps_topo_url: Optional[str] = None,
    gis_url: Optional[str] = None,
    elevation_ft: Optional[float] = None,
    parcel_screenshot: Optional[str] = None,
    raw_source_text: Optional[str] = None,
    raw_parcel_text: Optional[str] = None,
    raw_deed_text: Optional[str] = None,
    raw_paragraph: Optional[str] = None,
    extracted_deed_plat: Optional[str] = None,
    extracted_pin: Optional[str] = None,
    market_rent_monthly: Optional[float] = None,

) -> Tuple[str, sqlite3.Row]:
    """Insert or update a property record."""
    return _upsert_property(
        conn, source, source_listing_id, url, address, city, county, state,
        zip_code, latitude, longitude, price_cents, acres,
        bedrooms=bedrooms, bathrooms=bathrooms,
        extracted_deed_plat=extracted_deed_plat,
        extracted_pin=extracted_pin,
        description=description, property_type=property_type,
        listing_date=listing_date, auction_date=auction_date,
        close_date=close_date, upset_bid=upset_bid,
        foreclosure_key=foreclosure_key, parcel_number=parcel_number,
        deed_book=deed_book,
        court_case=court_case,
        initial_auction_date=initial_auction_date,
        upset_bid_end=upset_bid_end,
        first_seen=first_seen, last_seen=last_seen,
        google_maps_url=google_maps_url, google_maps_topo_url=google_maps_topo_url,
        gis_url=gis_url, elevation_ft=elevation_ft, parcel_screenshot=parcel_screenshot,
        raw_source_text=raw_source_text,
        raw_parcel_text=raw_parcel_text,
        raw_deed_text=raw_deed_text,
        raw_paragraph=raw_paragraph,
        market_rent_monthly=market_rent_monthly,
    )


def start_scrape_run(conn: sqlite3.Connection, source: str) -> int:
    """Start a scrape run record. Returns run id."""
    cur = conn.execute(
        "INSERT INTO scrape_runs (source) VALUES (?)", (source,)
    )
    conn.commit()
    return cur.lastrowid


def update_scrape_run(
    conn: sqlite3.Connection,
    run_id: int,
    found: int,
    new_count: int,
    duplicate_count: int,
    updated_count: int,
    status: str = "completed",
    error_message: Optional[str] = None,
) -> None:
    """Update scrape run record with final stats."""
    conn.execute(
        """UPDATE scrape_runs
           SET finished_at = datetime('now'),
               properties_found = ?,
               properties_new = ?,
               properties_duplicate = ?,
               properties_updated = ?,
               status = ?,
               error_message = ?
           WHERE id = ?""",
        (found, new_count, duplicate_count, updated_count, status, error_message, run_id),
    )
    conn.commit()


def get_new_since(
    conn: sqlite3.Connection,
    since_date: str,
    source: Optional[str] = None,
    limit: int = 100,
) -> List[sqlite3.Row]:
    """Return properties first_seen on or after since_date."""
    if source:
        return conn.execute(
            "SELECT * FROM properties WHERE first_seen >= ? AND source = ? AND status = 'active' ORDER BY COALESCE(initial_auction_date, last_seen) DESC, first_seen DESC LIMIT ?",
            (since_date, source, limit),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM properties WHERE first_seen >= ? AND status = 'active' ORDER BY COALESCE(initial_auction_date, last_seen) DESC, first_seen DESC LIMIT ?",
        (since_date, limit),
    ).fetchall()


def get_all_active(
    conn: sqlite3.Connection,
    limit: int = 100,
    source: Optional[str] = None,
) -> List[sqlite3.Row]:
    """Return active properties."""
    if source:
        return conn.execute(
            "SELECT * FROM properties WHERE status = 'active' AND source = ? ORDER BY COALESCE(initial_auction_date, last_seen) DESC, first_seen DESC LIMIT ?",
            (source, limit),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM properties WHERE status = 'active' ORDER BY COALESCE(initial_auction_date, last_seen) DESC, first_seen DESC LIMIT ?",
        (limit,),
    ).fetchall()


def get_by_court_case(
    conn: sqlite3.Connection,
    court_case: str,
    exclude_id: Optional[int] = None,
) -> List[sqlite3.Row]:
    """Return active properties sharing a court case (for cross-source matching)."""
    if exclude_id is not None:
        return conn.execute(
            "SELECT * FROM properties WHERE status = 'active' AND court_case = ? AND id != ?",
            (court_case, exclude_id),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM properties WHERE status = 'active' AND court_case = ?",
        (court_case,),
    ).fetchall()


def _norm_key(value: Optional[str]) -> str:
    """Normalize a string for loose matching (lowercase, alnum only)."""
    return re.sub(r"[^0-9a-z]", "", (value or "").lower())


def link_cross_source(
    conn: sqlite3.Connection,
    source_a: str = "kania_law",
    source_b: str = "nc_publicnotice",
) -> Dict[str, Any]:
    """Link properties that appear in BOTH ``source_a`` and ``source_b``.

    Matches on parcel_number (exact), court_case (exact), or a normalized
    address found in the other record's description. For each match a
    bidirectional ``property_links`` row is created (idempotent via the
    UNIQUE(from_id, to_id) constraint) and a human-readable cross-listing
    note is appended to each property's ``notes`` field.

    Returns a summary dict with the number of links and notes created.
    """
    conn.row_factory = sqlite3.Row
    a_rows = conn.execute(
        "SELECT id, source, parcel_number, court_case, address, county, description "
        "FROM properties WHERE source = ?", (source_a,)
    ).fetchall()
    b_rows = conn.execute(
        "SELECT id, source, parcel_number, court_case, address, county, description "
        "FROM properties WHERE source = ?", (source_b,)
    ).fetchall()

    links_made = 0
    notes_added = 0

    for a in a_rows:
        a_parcel = (a["parcel_number"] or "").strip()
        a_case = (a["court_case"] or "").strip()
        a_addr = _norm_key(a["address"])
        a_county = (a["county"] or "").strip().lower()
        a_desc = _norm_key(a["description"])
        for b in b_rows:
            b_parcel = (b["parcel_number"] or "").strip()
            b_case = (b["court_case"] or "").strip()
            b_addr = _norm_key(b["address"])
            b_county = (b["county"] or "").strip().lower()
            b_desc = _norm_key(b["description"])

            # Never link across counties — a single property can't span counties.
            if a_county and b_county and a_county != b_county:
                continue

            reason = None
            key = None
            if a_parcel and a_parcel == b_parcel:
                reason, key = "same parcel", a_parcel
            elif a_case and a_case == b_case:
                reason, key = "same court case", a_case
            elif a_addr and len(a_addr) >= 8 and a_addr in b_desc:
                reason, key = "same address", a["address"]
            if not reason:
                continue
            if a["id"] == b["id"]:
                continue  # same row (same-source pairing) — never self-link

            lo, hi = sorted((a["id"], b["id"]))
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO property_links (from_id, to_id, reason) "
                    "VALUES (?, ?, ?)", (lo, hi, reason)
                )
                if conn.execute("SELECT changes()").fetchone()[0]:
                    links_made += 1
            except Exception as e:  # pragma: no cover
                logger.warning("link_cross_source insert failed: %s", e)
                continue

            notes_added += _append_cross_note(
                conn, a["id"], b["source"], b["id"], reason, key
            ) + _append_cross_note(
                conn, b["id"], a["source"], a["id"], reason, key
            )
            break  # one link per property_a row

    conn.commit()
    return {"links": links_made, "notes": notes_added}


def _append_cross_note(
    conn: sqlite3.Connection,
    prop_id: int,
    other_source: str,
    other_id: int,
    reason: str,
    key: str,
) -> int:
    """Append a cross-listing note to a property (idempotent). Returns 1 if added."""
    row = conn.execute(
        "SELECT notes FROM properties WHERE id = ?", (prop_id,)
    ).fetchone()
    existing = row["notes"] if row else None
    marker = f"property #{other_id}"
    if existing and marker in existing:
        return 0
    note = f"Cross-listed by {other_source} as {marker} ({reason}: {key})."
    new_notes = f"{existing}\n{note}" if existing else note
    conn.execute(
        "UPDATE properties SET notes = ? WHERE id = ?", (new_notes, prop_id)
    )
    return 1


def get_property_links(
    conn: sqlite3.Connection,
    property_id: int,
) -> List[Dict[str, Any]]:
    """Return properties linked to ``property_id`` via ``property_links``."""
    rows = conn.execute(
        """
        SELECT pl.reason,
               CASE WHEN pl.from_id = ? THEN pl.to_id ELSE pl.from_id END AS other_id
        FROM property_links pl
        WHERE pl.from_id = ? OR pl.to_id = ?
        """,
        (property_id, property_id, property_id),
    ).fetchall()
    out = []
    for r in rows:
        other = conn.execute(
            "SELECT id, source, address, county, parcel_number, status, court_case "
            "FROM properties WHERE id = ?",
            (r["other_id"],),
        ).fetchone()
        if not other:
            continue
        out.append({
            "id": other["id"],
            "source": other["source"],
            "address": other["address"],
            "county": other["county"],
            "parcel_number": other["parcel_number"],
            "status": other["status"],
            "court_case": other["court_case"],
            "reason": r["reason"],
        })
    return out


def log_audit(
    conn: sqlite3.Connection,
    *,
    actor: str,
    action: str,
    property_id: int,
    reason: Optional[str] = None,
    prev_status: Optional[str] = None,
) -> None:
    """Append one immutable audit event. The caller owns the commit."""
    conn.execute(
        "INSERT INTO audit_log (actor, action, property_id, reason, prev_status)"
        " VALUES (?, ?, ?, ?, ?)",
        (actor, action, property_id, reason, prev_status),
    )


def get_audit_log(
    conn: sqlite3.Connection, property_id: int, limit: int = 50
) -> List[Dict[str, Any]]:
    """Newest-first audit events for one property (for the detail page)."""
    rows = conn.execute(
        "SELECT * FROM audit_log WHERE property_id = ? ORDER BY id DESC LIMIT ?",
        (property_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def count_users(conn: sqlite3.Connection) -> int:
    """Number of login users."""
    return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def list_users(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """All login users (never includes password hashes)."""
    return [dict(r) for r in conn.execute(
        "SELECT id, username, created_at FROM users ORDER BY username").fetchall()]


def create_user(conn: sqlite3.Connection, username: str, password: str) -> int:
    """Create a login user; returns the new id. Raises ValueError on bad input."""
    username = (username or "").strip()
    if not username:
        raise ValueError("username is required")
    if not password or len(password) < 4:
        raise ValueError("password must be at least 4 characters")
    if conn.execute("SELECT 1 FROM users WHERE username = ?",
                    (username,)).fetchone():
        raise ValueError(f"user {username!r} already exists")
    cur = conn.execute(
        "INSERT INTO users (username, password_hash) VALUES (?, ?)",
        (username, generate_password_hash(password)),
    )
    conn.commit()
    return cur.lastrowid


def verify_user(conn: sqlite3.Connection, username: str, password: str) -> bool:
    """True when username exists and the password matches."""
    if not username or not password:
        return False
    row = conn.execute(
        "SELECT password_hash FROM users WHERE username = ?",
        (username.strip(),)).fetchone()
    if not row:
        return False
    try:
        return check_password_hash(row["password_hash"], password)
    except (ValueError, TypeError):
        return False


def set_password(conn: sqlite3.Connection, username: str,
                 new_password: str) -> bool:
    """Replace a user's password. False when the user does not exist."""
    username = (username or "").strip()
    if not username or not new_password or len(new_password) < 4:
        raise ValueError("valid username and a 4+ character password required")
    if not conn.execute("SELECT 1 FROM users WHERE username = ?",
                        (username,)).fetchone():
        return False
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE username = ?",
        (generate_password_hash(new_password), username),
    )
    conn.commit()
    return True


# Sources publishing a COMPLETE current inventory: a listing absent from a
# successful run means redeemed/sold/withdrawn. Windowed feeds
# (nc/tn/ga_publicnotice, newspaper_notices) are excluded — absence there
# only means the notice aged off the search grid.
REAP_SOURCES = frozenset({
    "hutchens_law", "kania_law", "zls_nc",
    "rlselaw", "brockandscott", "foreclosuretennessee",
    "bellcarrington", "logs_nc", "auction_com",
    "buncombe_tax", "haywood_county", "macon_county",
    "mcdowell_county", "ashe_county", "swain_county",
    "govease", "blount_tax",
})

# Full-inventory sources whose upstream page STAYS UP with stale content
# after a sale completes (blount publishes the past list until the next
# sale): an empty sighting set on a successful scrape therefore means
# "sale realized — archive everything", not "outage". Never add windowed
# feed sources here.
EMPTY_REAP_ALLOWED = frozenset({
    "blount_tax",
})


def reap_missing_listings(
    conn: sqlite3.Connection,
    source: str,
    seen_ids: set[int],
    actor: str = "system",
    observed_listing_ids: Optional[set[str]] = None,
) -> int:
    """Archive active ``source`` rows not seen in the latest run.

    Removal from a full-inventory listing means redeemed/sold/withdrawn.
    Only call after a SUCCESSFUL run (callers must skip empty/failed runs
    so an outage never mass-archives). Returns the archived count.

    ``observed_listing_ids`` (source-side listing ids the scraper observed
    this run, including postings later dropped by the pre-insert MIN_ACRES
    gate) is authoritative when provided — pre-insert-dropped runs must
    still reap zombies that the old-format rows can't self-heal from
    (e.g. legacy listing ids in haywood for the same bid posting). When
    None, membership falls back to the DB-row ids ``seen_ids``.
    """
    if source not in REAP_SOURCES:
        return 0
    if not seen_ids and observed_listing_ids is None:
        return 0  # never reap on an empty sighting set (outage safety)
    if observed_listing_ids is not None and not observed_listing_ids:
        # blount-style sources whose published list survives a completed
        # sale: a successful scrape observing nothing = everything sold.
        if source not in EMPTY_REAP_ALLOWED:
            return 0
    rows = conn.execute(
        "SELECT id, source_listing_id FROM properties"
        " WHERE source = ? AND status = 'active'",
        (source,),
    ).fetchall()
    reaped = 0
    for pid, lid in rows:
        if observed_listing_ids is not None:
            if lid in observed_listing_ids:
                continue
        elif pid in seen_ids:
            continue
        if archive_property(
            conn, pid,
            reason=f"removed from {source} listings (redeemed/sold/withdrawn)",
            archived_by=actor,
        ):
            reaped += 1
    return reaped


def archive_below_acres(    conn: sqlite3.Connection,
    min_acres: float,
    source: Optional[str] = None,
    include_sources: Optional[list[str]] = None,
    exclude_sources: Optional[set] = None,
) -> int:
    """Archive properties where acres < min_acres.
    
    Args:
        source: Single source to filter by (legacy)
        include_sources: List of sources to archive (new, takes precedence)
        exclude_sources: Sources the acreage rule must never touch — the
            mountains MIN_ACRES rule does not qualify the rentals vertical
            (a 0.4 ac town lot is the product there), and those sources are
            also exempt from the elevation / office-radius reaps.
    """
    source_filter = ""
    source_params: list[Any] = []

    if include_sources:
        placeholders = ",".join(["?"] * len(include_sources))
        source_filter = f" AND source IN ({placeholders})"
        source_params.extend(include_sources)
    elif source:
        source_filter = f" AND source = ?"
        source_params.append(source)
    if exclude_sources:
        placeholders = ",".join(["?"] * len(exclude_sources))
        source_filter += f" AND COALESCE(source, '') NOT IN ({placeholders})"
        source_params.extend(sorted(exclude_sources))

    where = f"status = 'active' AND acres > 0 AND acres < ?{source_filter}"
    ids = [
        r[0]
        for r in conn.execute(
            f"SELECT id FROM properties WHERE {where}", [min_acres] + source_params
        ).fetchall()
    ]

    # Audit tracking: mark as system-archived
    from datetime import datetime
    archived_at = datetime.now().isoformat()

    cur = conn.execute(
        f"""\
        UPDATE properties
        SET status = ?, last_seen = ?, archived_by = 'system', archived_at = ?, archive_reason = 'below_min_acres'
        WHERE {where}\
        """,
        ["archived", date.today().isoformat(), archived_at, min_acres] + source_params,
    )
    # Capture the UPDATE count first: SELECT changes() afterwards would see
    # the audit INSERTs below instead.
    archived = cur.rowcount
    for pid in ids:
        log_audit(
            conn, actor="system", action="archive", property_id=pid,
            reason="below_min_acres", prev_status="active",
        )
    conn.commit()
    return archived


def archive_below_elevation(conn: sqlite3.Connection,
                            min_elevation_ft: float,
                            source: Optional[str] = None,
                            max_elevation_ft: Optional[float] = None) -> int:
    """Archive active properties whose measured elevation is below the rule.

    Mirrors :func:`archive_below_acres`: one bulk UPDATE plus one audit row
    per property, so the reap shows up in each property's History and in the
    dashboard's archived-by-system stats. Rows with NULL elevation are left
    alone (unknown is not disqualifying — the enricher fills them first).
    """
    params: list[Any] = [min_elevation_ft]
    source_filter = ""
    if source:
        source_filter = " AND source = ?"
        params.append(source)
    upper_filter = ""
    if max_elevation_ft is not None:
        upper_filter = " AND elevation_ft > ?"
        params.append(max_elevation_ft)
    where = (f"status = 'active' AND elevation_ft IS NOT NULL "
             f"AND elevation_ft < ?{source_filter}{upper_filter}")
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM properties WHERE {where}", params).fetchall()]

    from datetime import datetime
    archived_at = datetime.now().isoformat()
    reason = f"below_min_elevation ({int(min_elevation_ft)} ft)"
    cur = conn.execute(
        f"""UPDATE properties
            SET status = 'archived', last_seen = ?, archived_by = 'system',
                archived_at = ?, archive_reason = ?
            WHERE {where}""",
        [date.today().isoformat(), archived_at, reason] + params)
    archived = cur.rowcount
    for pid in ids:
        log_audit(conn, actor="system", action="archive", property_id=pid,
                  reason=reason, prev_status="active")
    conn.commit()
    return archived


def fail_stale_runs(conn: sqlite3.Connection,
                    max_age_hours: float = 3.0,
                    source: Optional[str] = None) -> int:
    """Mark long-'running' scrape runs as failed.

    A run killed mid-flight never reaches :func:`update_scrape_run`, so its
    row stays ``status='running'`` forever — and the detail-page sweepers
    (``zillow_hoa_sweep``, ``nc_building_harvest``) pause while a run is
    running, so one stale row wedges them permanently (live 2026-11-08: a
    Zillow run left 'running' froze the HOA rejudge for two days).
    Any legitimate run finishes well inside ``max_age_hours`` (the longest,
    a full Zillow sweep, is ~75 minutes).
    """
    params: list[Any] = [f"-{float(max_age_hours)} hours"]
    source_filter = ""
    if source:
        source_filter = " AND source = ?"
        params.append(source)
    rows = conn.execute(
        f"SELECT id, source FROM scrape_runs "
        f"WHERE status = 'running' AND started_at < datetime('now', ?)"
        f"{source_filter}", params).fetchall()
    if not rows:
        return 0
    conn.execute(
        f"""UPDATE scrape_runs
            SET status = 'failed', finished_at = datetime('now'),
                error_message = 'stale: process ended without finishing'
            WHERE status = 'running' AND started_at < datetime('now', ?)
            {source_filter}""", params)
    conn.commit()
    for run_id, src in rows:
        logger.warning("Marked stale scrape run %d (%s) as failed", run_id, src)
    return len(rows)


def archive_property(
    conn: sqlite3.Connection,
    property_id: int,
    reason: str,
    archived_by: str = "user",
) -> bool:
    """Archive a single property with audit tracking.
    
    Args:
        property_id: ID of the property to archive
        reason: Reason for archiving
        archived_by: Who archived it ('user', 'admin', 'system')
    
    Returns:
        True if property was archived, False if not found or already archived
    """
    from datetime import datetime
    
    # Check if property exists and is active
    row = conn.execute(
        "SELECT id, status FROM properties WHERE id = ?", (property_id,)
    ).fetchone()
    
    if not row:
        logger.warning("Property %d not found", property_id)
        return False
    
    if row[1] != "active":
        logger.info("Property %d already %s", property_id, row[1])
        return False
    
    archived_at = datetime.now().isoformat()
    
    conn.execute(
        """UPDATE properties
           SET status = 'archived',
               archived_by = ?,
               archived_at = ?,
               archive_reason = ?,
               last_seen = ?
           WHERE id = ?""",
        (archived_by, archived_at, reason, date.today().isoformat(), property_id),
    )
    log_audit(
        conn, actor=archived_by, action="archive", property_id=property_id,
        reason=reason, prev_status="active",
    )
    conn.commit()
    logger.info("Archived property %d by %s: %s", property_id, archived_by, reason)
    return True


def unarchive_property(
    conn: sqlite3.Connection,
    property_id: int,
    reason: str,
    restored_by: str = "user",
) -> bool:
    """Unarchive a property with audit tracking.
    
    Args:
        property_id: ID of the property to unarchive
        reason: Reason for unarchiving
        restored_by: Who unarchived it ('user', 'admin', 'system')
    
    Returns:
        True if property was unarchived, False if not found or not archived
    """
    from datetime import datetime
    
    # Check if property exists and is archived
    row = conn.execute(
        "SELECT id, status FROM properties WHERE id = ?", (property_id,)
    ).fetchone()
    
    if not row:
        logger.warning("Property %d not found", property_id)
        return False
    
    if row[1] != "archived":
        logger.info("Property %d is %s, not archived", property_id, row[1])
        return False
    
    archived_at = datetime.now().isoformat()
    
    conn.execute(
        """UPDATE properties
           SET status = 'active',
               archived_by = NULL,
               archived_at = NULL,
               archive_reason = ?,
               last_seen = ?
           WHERE id = ?""",
        (f"Restored by {restored_by}: {reason}", date.today().isoformat(), property_id),
    )
    log_audit(
        conn, actor=restored_by, action="unarchive", property_id=property_id,
        reason=reason, prev_status="archived",
    )
    conn.commit()
    logger.info("Unarchived property %d by %s: %s", property_id, restored_by, reason)
    return True


def get_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Return aggregate DB stats."""
    today = date.today().isoformat()
    stats: Dict[str, Any] = {}
    stats["total_active"] = conn.execute(
        "SELECT COUNT(*) FROM properties WHERE status='active'"
    ).fetchone()[0]
    stats["total_seen"] = conn.execute(
        "SELECT COUNT(*) FROM properties"
    ).fetchone()[0]
    stats["today_new"] = conn.execute(
        "SELECT COUNT(*) FROM properties WHERE first_seen = ?", (today,)
    ).fetchone()[0]
    stats["total_duplicates_seen"] = conn.execute(
        "SELECT COALESCE(SUM(seen_count - 1), 0) FROM properties"
    ).fetchone()[0]
    stats["total_archived"] = conn.execute(
        "SELECT COUNT(*) FROM properties WHERE status='archived'"
    ).fetchone()[0]
    stats["scrape_runs"] = conn.execute(
        "SELECT COUNT(*) FROM scrape_runs"
    ).fetchone()[0]

    by_source = conn.execute(
        "SELECT source, COUNT(*) as cnt FROM properties WHERE status='active' GROUP BY source ORDER BY cnt DESC"
    ).fetchall()
    stats["by_source"] = [(dict(r)["source"], dict(r)["cnt"]) for r in by_source]

    by_county = conn.execute(
        "SELECT county, state, COUNT(*) as cnt FROM properties WHERE status='active' AND county IS NOT NULL GROUP BY county, state ORDER BY cnt DESC LIMIT 10"
    ).fetchall()
    stats["by_county"] = [
        (f'{dict(r)["county"]}, {dict(r)["state"]}', dict(r)["cnt"]) for r in by_county
    ]
    return stats


def get_archive_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Return archive audit statistics."""
    stats: Dict[str, Any] = {}
    
    # Count by archived_by
    by_archiver = conn.execute(
        "SELECT archived_by, COUNT(*) as cnt FROM properties WHERE status='archived' GROUP BY archived_by"
    ).fetchall()
    stats["by_archiver"] = [(dict(r)["archived_by"] or "unknown", dict(r)["cnt"]) for r in by_archiver]
    
    # Count by archive_reason
    by_reason = conn.execute(
        "SELECT archive_reason, COUNT(*) as cnt FROM properties WHERE status='archived' GROUP BY archive_reason"
    ).fetchall()
    stats["by_reason"] = [(dict(r)["archive_reason"] or "unknown", dict(r)["cnt"]) for r in by_reason]
    
    # Recent archiving activity (last 7 days)
    recent = conn.execute(
        """SELECT DATE(archived_at) as day, archived_by, COUNT(*) as cnt
           FROM properties 
           WHERE status='archived' 
           AND archived_at >= DATE('now', '-7 days')
           GROUP BY day, archived_by
           ORDER BY day DESC"""
    ).fetchall()
    stats["recent_activity"] = [
        (dict(r)["day"], dict(r)["archived_by"] or "unknown", dict(r)["cnt"]) 
        for r in recent
    ]
    
    return stats
