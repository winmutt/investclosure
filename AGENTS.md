# AGENTS.md

For full project context, available commands, and architecture, read **[README.md](./README.md)** first.

## Guiding Rules

### Top Priority
- **Never write to `/tmp` or use heredocs (`<<EOF`/`<< 'EOF'`).** The host `/tmp` is not visible in the container and heredocs can be escaped unpredictably. For temporary files, use `scraper/tmp/` (volume-mounted under `./scraper`) or `/tmp/opencode/` for workspace-external scratch files. Always run shell commands in the container via `podman exec investclosure`.
- **Always run shell commands inside the container.** Use `podman exec investclosure python3 ...` — never `python3` bare on the host for scraper/db work. For file edits, edit the host path (`scraper/`, `templates/`, etc.) which sync via volume mount.
- **Always `rm -rf /app/scraper/__pycache__` after editing `.py` files in the container.** Stale bytecode will cause old code to run silently.
- **Always run the scraper in the container after editing.** The local `tmp` dir is `scraper/tmp/` (volume-mounted via `./scraper:/app/scraper`).

### Operational Safety
- **Rate limit all HTTP calls to 2 requests per second.** Space out requests with `time.sleep(0.5)` or random delay `(0.25, 0.75)`. Never burst-request external APIs.
- **Always use camoufox to fetch external web content — without exception.** Plain `curl`, `wget`, and Python `urllib`/`requests` (including `curl_cffi`) must NEVER be used for investigative/test/link-validation fetches against external sites. Even endpoints that are not Cloudflare-protected (ArcGIS REST services, nconemap.gov, DNS-style HTTP checks, etc.) must be fetched through the scraper's camoufox (stealth Firefox) machinery — `from scraper.base import camoufox_context` — so fetches behave exactly like a real browser (correct Origin/CORS, JS-rendered pages, WebGL, etc.). The only place `curl_cffi` is permitted is inside the scraper's own code paths (e.g. `scraper/nc_gis_lookup.py`'s server-side NC OneMap queries), which is a deliberate implementation choice, not an interactive fetch. For connectivity/DNS-only checks, use `podman exec investclosure python3 -c "import socket; socket.gethostbyname(...)"`, not `curl`. When you need to inspect HTTP status, CORS headers, or whether a page actually renders, drive a camoufox page (`page.goto`, `page.request.get`, `page.evaluate(fetch...)`) and read the result from there.
- **Never make assumptions about infrastructure status.** Always verify podman/docker is running before attempting container operations. Prompt the user for help if container commands fail.
- **Check DNS connectivity explicitly.** If DNS resolution fails (especially for external sites like `nc1map.gov`, `zls-nc.com`, `zillow.com`, or ArcGIS services), inform the user and ask for network troubleshooting help — do not retry indefinitely or assume the network will recover.
- **Report errors immediately.** When a scraper, GIS lookup, or database query fails, log the error and alert the user with context (what was failing, what was attempted, what succeeded).
- **Verify before acting.** After any database modification, scraper run, or container rebuild, verify the result before declaring success.
- **Use existing code patterns.** Always read the source before editing. Match indentation (4 spaces), use type hints, follow existing logging patterns (`logger.info`, `logger.warning`, `logger.error`).
- **Read before editing.** Always `read` a file at least once before using `edit`. Use `grep` or `glob` for targeted searches.
- **Never modify production data without explicit user consent.** Database archiving, schema changes, or data deletions require user confirmation.

### Debugging: Error Detection Without Full Output Capture
When running long commands (scraper runs, tests) that may produce errors mid-stream, **never rely solely on `tail -20`** — critical failures can be silently missed. Use this pattern instead:

```bash
# 1. Write both stdout and stderr to a log file, then check for errors
podman exec investclosure python3 -m scraper --scraper kania_law > scraper/tmp/debug.log 2>&1
# 2. Check exit code and grep for error patterns
grep -c "ERROR\|Exception\|Traceback\|Error.*HTTP\|400\|500" scraper/tmp/debug.log
# 3. Show only lines containing errors + context (1 line before/after)
grep -B1 -A1 -i "error\|exception\|traceback" scraper/tmp/debug.log | tail -30
# 4. Check DB state to confirm impact
podman exec investclosure python3 -c "import sqlite3; conn=sqlite3.connect('/app/data/investclosure.db'); print(conn.execute('SELECT COUNT(*) FROM properties WHERE status=\"active\"').fetchone())"
```

For scraper runs specifically, always check the `scrape_runs` table for `status` and `error_message` columns:
```bash
podman exec investclosure python3 -c "
import sqlite3; conn=sqlite3.connect('/app/data/investclosure.db')
runs = conn.execute('SELECT id, source, status, properties_found, error_message FROM scrape_runs ORDER BY id DESC LIMIT 3').fetchall()
for r in runs: print(r)
"
```

If errors are found but unclear, capture the last 50 lines as a diagnostic:
```bash
sed -n '1000,$p' scraper/tmp/debug.log 2>/dev/null || tail -50 scraper/tmp/debug.log
```

## Quick Reference

| File | Purpose |
|---|---|
| `scraper/base.py` | BaseScraper — in-browser Turnstile solving first, 2captcha fallback (key-gated), acreage parsing, chromium detection |
| `scraper/trustee_base.py` | TrusteeSaleScraper — shared mortgage-sale parsing/links for the 5 trustee-sale scrapers |
| `scraper/courthouses.py` | County-courthouse address registry (61 across NC/TN/GA) + matcher — rejects sale-venue addresses |
| `scraper/kania_law.py` | Kania Law scraper — NC tax foreclosure auctions, NC OneMap enrichment |
| `scraper/buncombe_tax.py` | Buncombe County tax foreclosure scraper — Trumba iCal feed (`tax-foreclosures-all.ics`), NC OneMap enrichment |
| `scraper/haywood_county.py` | Haywood County CivicPlus bid-module monitor — detail pages (`bids.aspx?bidID=N`) + DocumentCenter notice PDFs (scanned → OCR via pdftoppm+tesseract), full notice text as raw source |
| `scraper/hutchens_law.py` | Hutchens Law Firm NC foreclosure sales (`sales.hutchenslawfirm.com` RadGrid) — `mortgage_foreclosure`, 20 NC mountain, REAP source, cross-linked to nc_publicnotice; post-run OneMap enrichment (address → parcel) fills acres |

| `scraper/zls_nc.py` | ZLS-NC scraper — Zacchaeus Legal foreclosure listings, filtered to NC mountain counties |
| `scraper/nc_publicnotice.py` | NC "Public Notice" foreclosure scraper — ncnotices.com (ASP.NET WebForms), PDF text as raw source, NC OneMap enrichment |
| `scraper/tn_publicnotice.py` | TN "Public Notice" foreclosure scraper — tnpublicnotice.com (same WebForms backend), PDF text as raw source, TNMap enrichment |
| `scraper/ga_publicnotice.py` | GA "Public Notice" foreclosure scraper — georgiapublicnotice.com (same WebForms backend), 7 N GA mountain counties |
| `scraper/publicnotice_base.py` | Shared base for the three `*_publicnotice` scrapers (GridView parse, Turnstile gate, PDF extract, tax/mortgage classifier) |
| `scraper/newspaper_notices.py` | Newspaper legal-notice scraper — full notice text as raw source |
| `scraper/backfill_newspaper.py` | Re-derives newspaper row type/address/city/zip/auction-date from `raw_source_text` |
| `scraper/al_publicnotice.py` | AL public-notice foreclosure scraper — alabamapublicnotices.com (IPA WebForms: per-category select + per-county checkbox), full notice text as raw source; no statewide parcel service → Maps links only |
| `scraper/ky_publicnotice.py` | **RETIRED 2026-11-17** (all 5 KY counties outside the radius) — kypublicnotice.com (Newz Group CodeIgniter app, NOT WebForms: POST search + hidden `page` pagination), full newspaper-page PDF text as raw source, Master-Commissioner anchor-window extraction; Maps links only. Module kept, unregistered in `run.py` |
| `scraper/nc_gis_lookup.py` | NC OneMap parcel lookup — statewide service for all 100 NC counties; `street_only`/`has_house_number` address prep, `search_owner_parcels_in_nc1map` multi-parcel tracts, `_like_patterns` (case-folded + padded-spacing LIKE ladder), `enrich_properties(backlog=N)` retries the older NC backlog |
| `scraper/ga_gis_enrich.py` | GA parcel enrichment — drives each county's own qPublic parcel/address SEARCH through camoufox (no guessed `KeyValue`), verifies the record it returns, settles "county publishes no acreage" as `acres_source='qpublic_none'`, and backfills **situs address + land use + `has_building` verdict + Census-geocoded coords (reads both response shapes — the live ESRI-style camelCase and the documented snake_case — and vetoes any match whose zip/city maps to a different county) + working Google Maps link** (rentals verifiability queue, 2 attempts via `verify_attempts`); discovers and caches search pages in `scraper/ga_qpublic_apps.json` |
| `scraper/ga_qpublic_apps.json` | Runtime registry: each GA county's discovered qPublic search page (`AppID`/`LayerID`/`PageID`), `found: false` for counties with none |
| `scraper/street_canon.py` | Shared street-word canonicalization (MTN/MOUNTAIN, DRIVE/DR …) used by the NC, TN, Knox and GA enrichers |
| `scraper/elevation.py` | Per-parcel ground elevation from USGS 3DEP (key-free) — fills `elevation_ft`, archives below `MIN_ELEVATION` |
| `scraper/forest_adjacency.py` | Forest adjacency — description screening + client-side polygon gap to NC OneMap public parcels >200 ac (strict Intersects is unusable here, see below) |
| `scraper/forest_report.py` | Forest-adjacency report CLI — Zillow NC sweep (≥2 ac, ≤$300k), 3DEP elevation, adjacency verdicts, `reports/forest_adjacency.md` |
| `scraper/backfill_elevation.py` | CLI: measure existing rows, report distribution, apply the 1,700 ft parcel rule (`--dry-run`, `--no-archive`, `--source`, `--refresh`) |
| `scraper/radius.py` | Distance half of the parcel rule — haversine from the origin, USGS county table for pin-less rows, audited `outside_radius` reap (`apply_radius_rule`) |
| `scraper/county_radius.json` | Committed USGS table: nearest boundary + centroid distance to the origin for all 587 counties of the six states. The runtime never hits the network |
| `scraper/fetch_county_radius.py` | Rebuilds that table from USGS Governmental Unit Boundaries (govunits layer 23 polygons). Stores distances, not verdicts |
| `scraper/backfill_radius.py` | CLI: report/apply the distance rule to existing rows (`--dry-run`, `--source`, `--radius`) |
| `scraper/rentcast.py` | RentCast API client (`/markets` zip screen data, `/avm/rent` AVM) — curl_cffi code path, `RENTCAST_API_KEY`, 2 req/s, **monthly budget guard** (`data/rentcast_usage.json` ledger, `RENTCAST_MONTHLY_BUDGET`) |
| `scraper/rent_market_scan.py` | CLI: screen GA zips near Atlanta for ~$1,000/mo small-home rents → `rent_markets.json` + `reports/rent_markets.md` (`--refresh`, `--county`, `--report-only`); walks the ACS-ranked queue and hard-stops at the monthly cap |
| `scraper/rent_scope.py` | Rentals scrape-scope: **every GA county inside the Atlanta radius** (screen no longer gates scope, 2026-12-04); `county_rent()` stamps `market_rent_monthly`; `inventory_counties()` = the supply signal that boosts RentCast-call ranking (active + passed-sale rows, minus screen-failed counties — ranking only) |
| `scraper/backfill_rentals.py` | CLI: reap rentals rows that stopped being product — `auction_passed` (temporal, self-reviving) + `right_to_redeem` (GA notices for already-sold properties, all GA rows); `rent_screen_fail` **retired 2026-12-04** (its archives are revived — the scope is the whole radius); `--dry-run`, audited, reversible |
| `scraper/fetch_ga_zips.py` | Rebuilds `ga_zips.json` (GA zips + Census gazetteer centroids inside `RENT_RADIUS_MILES`) |
| `scraper/fetch_acs_ranks.py` | Rebuilds `acs_zips.json` (free Census ACS median rent/income/units per ZCTA) — ranks the capped RentCast queue; api.census.gov needs a key now, so it uses the key-free data.census.gov backend with a garbage guard |
| `scraper/county_radius_atlanta.json` / `scraper/ga_zips.json` / `scraper/acs_zips.json` / `scraper/rent_markets.json` | Committed rentals runtime data (county distances / zip universe / ACS ranks / market verdicts) |
| `scraper/config.py` | Central config — counties, thresholds, env-overridable |
| `scraper/db.py` | SQLite CRUD — `insert_property()`, `get_stats()`, `archive_below_acres()` |
| `scraper/run.py` | CLI runner — `python3 -m scraper --list` for commands |
| `scraper/server.py` | Flask dashboard (branded **Mountains**) — port 5001, HTTP Basic Auth, Admin page, mountains|rentals|beach verticals (`?vt=`) |
| `scraper/gis_urls.py` | GIS viewer URL builder — county registry for 20 NC mountain counties + GA qPublic apps |
| `scraper/zillow_hoa_sweep.py` | One-off Zillow detail-page HOA sweep — resumable JSONL checkpoint; `--rejudge` re-runs pre-HOA-presence verdicts; `--archive` replays fee AND fee-less-"HOA-yes" verdicts |
| `scraper/geo_lookup.py` + `town_county.json` | town/ZIP→county cross-reference (4,917 ZIPs / 3,625 USPS towns, 6 states, from Census ZIP→county) — resolves town-only listings |
| `nc_county_summary.md` | Per-county NC property/tax/GIS lookup systems + verified portal URLs |
| `ga_county_summary.md` | Per-county GA qPublic (Schneider Corp) app IDs, pages, KeyValue spacing |
| `tn_county_summary.md` | Per-county TN property/tax/GIS systems + tax-foreclosure handling |
| `.env.example` | Template for environment variables |

## Scrapers

| Scraper | Source | Target | Captcha | GIS Enrichment |
|---|---|---|---|---|
| `kania_law` | kaniabailbond.com | NC (filtered) | None | NC OneMap statewide |
| `buncombe_tax` | trumba.com/calendars/tax-foreclosures-all.ics | Buncombe | None | NC OneMap statewide |
| `zls_nc` | zls-nc.com/listings | NC mountain only | None | NC OneMap statewide |
| `nc_publicnotice` | ncnotices.com | NC (PDF notices) | Turnstile | NC OneMap statewide |
| `tn_publicnotice` | tnpublicnotice.com | TN (PDF notices) | Turnstile | TNMap enrichment |
| `ga_publicnotice` | georgiapublicnotice.com | GA (7 N mountain counties) | Turnstile | qPublic acreage (`ga_gis_enrich.py`) |
| `ga_tax_rentals` | georgiapublicnotice.com ("Tax Sales" only) | GA tax sales in RentCast-screened counties ≤100mi of Atlanta | Turnstile | qPublic acres + `market_rent_monthly` stamp (RentCast) |
| `rlselaw` | rlselaw.com GA listings (static table) | 7 GA mountain | None | qPublic links |
| `brockandscott` | brockandscott.com search (URL params + pager) | NC/GA/TN mountain | None | state map links |
| `foreclosuretennessee` | foreclosuretennessee.com grid + details | 38 TN mountain | None | TNMap links |
| `bellcarrington` | bellcarrington.com (Google Sheet CSV) | GA/NC/SC/AL/TN mountain | None | state map links |
| `logs_nc` | logs.com NC report (PowerBI table visual) | 20 NC mountain | None | NC OneMap links |
| `auction_com` | auction.com county pages + details | NC/GA/TN/SC/AL mountain | None | state map links |
| `zillow` | zillow.com county pages (modern `/<county>-county-<state>/` + `?searchQueryState=`, `N_p/` pages, `__NEXT_DATA__`) | 6 states (88 counties) | PerimeterX (fresh profile per page) | centroid guard + post-insert enrichers |

The five trustee-sale scrapers (`rlselaw`, `brockandscott`,
`foreclosuretennessee`, `bellcarrington`, `logs_nc`) share
`scraper/trustee_base.py` (HTML cleaning, price/date/address parsing,
county filtering, `mortgage_foreclosure` record builder with map/GIS
links). All rows are mortgage/deed-of-trust sales for the Mtg tab.
`auction_com` (same base + county detail pages) adds bank-owned (REO)
inventory as `bank_owned`, also Mtg-tabbed.

All three `*_publicnotice` scrapers share the same ASP.NET WebForms "Public Notice" backend (see `scraper/publicnotice_base.py`). They download each notice PDF and store the **full PDF text** as `raw_source_text` (the on-page HTML is truncated). When PDF text is available and exceeds 300 chars (nc_publicnotice) or when PDF exists (tn_publicnotice), it is used as the canonical source; otherwise the on-page notice text falls back. `ga_publicnotice` scrapes Georgia Press Association tax-sale **and** mortgage/power-of-sale notices for the 7 N GA mountain counties and stores the full notice text as `raw_source_text` (extracted from the notice page, not PDF). Mortgage notices name a single property, so they are parsed by `_parse_single_parcel()` rather than the bundled per-parcel splitter (see the 2026-11-05 GA entry under Recent Updates).

## Product Verticals (branding)

The dashboard is **multi-category**. A *vertical* is a top-level product line
with its own county scope and qualification rules, sitting **above** the
per-state Tax/Mtg/Re category tabs (`property_category()`).

| Vertical | Status | Scope | Qualification |
|---|---|---|---|
| **Mountains** | active | mountain counties (elevation ≥1700ft, within 250mi of Atlanta — the whole current product) | `MIN_ACRES` / `MAX_ACRES` / `MAX_PRICE` + elevation + office radius |
| **Rentals** | active | GA tax sales in **every county within `RENT_RADIUS_MILES` (100mi) of downtown Atlanta** (83 since 2026-12-04; the RentCast screen informs rent stamps + paid-call ranking, not scope) | small-home market rent ≈$800–1,200/mo + inexpensive sale market — **no elevation/acreage rules** |
| **Beach** | **stub (UI only)** | ocean-front + lake-front counties (water-county map upcoming) | **minimum distance-to-water** — *no* acreage/elevation |

- **Branding is UI-only.** The dashboard is branded **Mountains** (titles, sidebar brand, footer, auth realm, GIS viewer). Internal identifiers are **unchanged**: container/service `investclosure`, DB `data/investclosure.db`, `INVESTCLOSURE_*` env vars, `templates/investclosure/` + `static/investclosure/` dirs.
- Verticals are a `config.py` registry (`VERTICALS` + `DEFAULT_VERTICAL`). The vertical bar in `templates/investclosure/landing.html` is a **server-side link** (`/?vt=rentals`), not a client-side pane swap — each vertical is its own board query (its states, panes and counts carry a source claim from `_vertical_clause()`). A vertical is claimed per producing source by `property_vertical()` in `scraper/server.py` (rentals via `config.RENTAL_SOURCES`, beach via `BEACH_SOURCES`); the mountains board keeps every unclaimed source.
- **Rentals rows are exempt from the mountains parcel rules**: the elevation + office-radius hooks in `run_scraper` skip `RENTAL_SOURCES`, and `archive_below_acres(exclude_sources=RENTAL_SOURCES)` never reaps a 0.4 ac town lot — that lot IS the product.
- **Beach is a stub**: `status='stub'`, no water-county map, no distance-to-water data source, and no `properties` schema change yet. When it goes live it will add `water_type` + `distance_to_water_m` (+ a `MIN_DISTANCE_TO_WATER` threshold and a water GIS source: coastline + lake polygons).

### Rentals pipeline (RentCast)

What "rentable" means, measured rather than assumed — four committed
runtime files + a **budget-capped** monthly screen:

1. `scraper/fetch_ga_zips.py` → **`scraper/ga_zips.json`** — GA zips (universe
   = `town_county.json`) whose Census gazetteer centroid sits within
   `RENT_RADIUS_MILES` of `RENT_ORIGIN` (427 zips today).
2. GA county distances to downtown Atlanta → **`scraper/county_radius_atlanta.json`**:
   `python3 -m scraper.fetch_county_radius --states GA --radius 120 --origin 33.7540,-84.3905 --origin-label "Downtown Atlanta (Five Points)" --out scraper/county_radius_atlanta.json` (83 counties inside 100 mi).
3. `scraper/fetch_acs_ranks.py` → **`scraper/acs_zips.json`** (FREE): Census
   ACS 5-year median gross rent (B25064), household income (B19013) and
   housing units (B25002) for every GA ZCTA. The plan caps RentCast at
   `RENTCAST_MONTHLY_BUDGET` (50) calls/month while the universe is 427
   zips, so ACS decides **where the paid calls go**. api.census.gov now
   requires a key for every request (measured 2026-11-27), so the fetcher
   uses the key-free `data.census.gov/api/access` backend — undocumented,
   therefore **validated**: columns located by name, estimates outside
   $100–5,000 abort the fetch (an accidental B25062 query answered rent
   columns with 6-figure garbage; the guard refuses that). Verified equal
   to the rendered site (ZCTA 30517 = 1,810).
4. `python3 -m scraper.rent_market_scan` (`scraper/rentcast.py` client) →
   **`scraper/rent_markets.json`** + `reports/rent_markets.md` — walks the
   ACS-ranked queue (in-band rent first, thin stock demoted within band,
   no-ACS last) and **hard-stops at the budget**: `get_json` counts every
   attempt in `data/rentcast_usage.json` before the request (attempts, not
   successes — a 429 still reached the meter), raises `BudgetExhausted` at
   the cap, and the window rolls monthly from first use. Fresh verdicts
   skip refetching, so each window spends its calls on the next best
   un-screened zips. `judge()`: **pass** = 3bd/2bd median rent in
   [`RENT_TARGET_MIN_RENT`, `RENT_TARGET_MAX_RENT`] off ≥ `RENT_MIN_RENT_LISTINGS`
   listings, median sale ≤ `RENT_MAX_MEDIAN_PRICE`; **borderline** = ±20% band,
   thin evidence, or price under 1.4× cap; rural zips with no rental aggregates
   are **no_data** (honest — never a fake "fail").
5. `scraper/rent_scope.py` answers `target_counties()`: **every GA county
   whose measured ground sits inside `RENT_RADIUS_MILES`** (83 today) —
   since 2026-12-04 the screen does NOT gate the scope, only the radius
   does; **empty** (the scraper refuses to walk GA) when the radius table
   is missing. `county_rent()` stamps each inserted row's
   `market_rent_monthly` (median of the county's qualifying zips, blank
   while unscreened) — shown on tiles and the detail page.
6. `scraper/backfill_rentals.py` keeps the board honest — audited,
   reversible reaps: **`auction_passed`** (the sale date is past —
   history, not inventory; TEMPORAL, so `db._upsert_property`
   **re-activates the row itself** when the county re-posts the adjourned
   sale with a live date; archives of any other reason never revive on a
   re-sighting) and **`right_to_redeem`** (GA notices foreclosing a
   post-tax-sale redemption right — the property already sold).
   **`rent_screen_fail` is RETIRED 2026-12-04**: the scope became the
   whole radius, so a county's verdict measures rent, it no longer
   condemns rows; `revive_screen_fail_rows()` released the 9 archives
   and `run_pipeline` re-judges them in the right ORDER (revive → reap:
   re-checking them showed all 9 were themselves right-to-redeem
   notices — their "auction" dates were redemption deadlines the old
   parser misread, so the board gained nothing but the doctrine gained
   an ordering test). First pass 2026-12-03: 238 → 7 active (snapshot
   `data/backups/investclosure-pre-rentals-reap-20261203.db`).
7. The next window's calls are ranked by ACS band **and supply**:
   `rent_scope.inventory_counties()` (active + `auction_passed` rows,
   screen-failed counties excluded — their answer is already paid for)
   re-orders each band tier so zips touching counties that demonstrably
   post the product screen first. Supply says WHERE to look; ACS still
   says WHAT it rents for — the boost never crosses a band.

**First screen (2026-11-27, 45 calls):** 4 pass / 6 borderline / 35 fail →
9 counties in scope — **Bibb (Macon)** $1,195 rent vs $97k median sale
(14.8% gross yield) and **Muscogee (Columbus)** $1,050–1,093 vs $97k–175k
are the thesis in numbers; Carroll, Henry/Spalding/Butts, Heard/Troup and
Houston are borderline ($1,350–1,425 rents). 382 zips wait for later
windows; ACS proved a good but imperfect guess (35 in-band ACS zips came
back `fail` — median gross rent ≠ small-home median rent).

The scraper `ga_tax_rentals` (below) subclasses `GAPublicNoticeScraper`:
"Tax Sales" category only, `_is_mortgage_foreclosure` pinned False, and the
MIN_ACRES floor removed from its post-scrape county filter.

## Qualified Counties

Scope spans **6 states** — **GA, AL, NC, SC, TN** plus **KY, retired 2026-11-17** (every Kentucky county is outside the radius). Full county lists live in `scraper/config.py` (`QUALIFYING_COUNTIES`, 72 counties); the investclosure target sets are `NC_MOUNTAIN_COUNTIES` (15) and `GA_MOUNTAIN_COUNTIES` (7).

**Qualification is three-part: acreage, ground elevation, and distance.**
The county lists were built from each county's **peak** elevation, which says
nothing about a parcel sitting in a valley inside that county — a USGS sample
of active rows measured **70% below 1,700 ft** (all SC/AL, most GA/TN
foothills). `scraper/elevation.py` measures each parcel from USGS 3DEP
(`elevation_ft`), the scrapers archive anything below `config.MIN_ELEVATION`
(`INVESTCLOSURE_MIN_ELEVATION`, default 1,700 ft, `0` disables), and
`python3 -m scraper.backfill_elevation` backfills existing rows. Unknown
elevation (no coordinates) is never disqualifying.

**The distance rule (2026-11-17): within `config.RADIUS_MILES` (180) of
1690 Little Willeo Rd, Marietta GA 30068** (`config.ORIGIN_LAT`/`ORIGIN_LON`,
Census geocode). `scraper/radius.py` judges a row by **its own coordinates**
when it has them, and otherwise by its county's **closest point** to the
origin from `scraper/county_radius.json` (USGS boundary polygons) — a county
entirely outside takes its pin-less rows with it, a county whose edge reaches
inside keeps them. Boundary, never centroid: Cleveland NC is 170.9 mi at its
nearest ground and 186.5 mi at its centre, so a centre test would drop land
that is genuinely in scope. Counties recorded `measured: false` carry only a
bounding-box lower bound — enough to prove *out*, never *in*; above the radius
the table was built for they report `unknown` and the row is kept, with
`python3 -m scraper.fetch_county_radius --radius <new>` to re-measure. A
missing table degrades to `unknown` (keep), never to "out".

13 of the 79 scraper target counties were **removed from scrape scope on
2026-11-17** — NC `alleghany 237.9, ashe 216.3, avery 186.8, burke 182.8,
watauga 203.1`; TN `carter 186.8, johnson 205.4, sullivan 191.8`; **all 5 KY**
`whitley 180.1, bell 180.9, knox 187.2, harlan 191.6, perry 212.9` (miles =
nearest county ground to the origin). GA/AL/SC target sets are entirely inside.
Two scrapers produced only those counties and are **retired** (registration
commented out in `run.py`, modules kept): `ky_publicnotice` (87 rows, 0 active)
and `ashe_county`. `tests/test_scraper.py::TestCountyLists::test_every_target_county_is_in_radius`
fails if a removed county is pasted back without checking the distance.

### NC — 15 mountain counties (investclosure target set)
`buncombe, cherokee, clay, graham, haywood, henderson, jackson, madison, mcdowell, mitchell, polk, macon, swain, transylvania, yancey`

**Excluded from NC**: Rowan, Rutherford, Cleveland, Catawba, Gaston (foothills, <1700ft), Stokes, Davie, Harnett (outside the radius); and since 2026-11-17 alleghany, ashe, avery, burke, watauga, wilkes (distance rule — see above).

### GA — 7 mountain counties (ga_publicnotice target set)
`fannin, gilmer, lumpkin, rabun, towns, union, white`

A broader reference set `GA_FORECLOSURE_COUNTIES` (11) is also defined: `dawson, fannin, gilmer, habersham, lumpkin, murray, pickens, rabun, towns, union, white`.

### Other states (defined in `config.py`)
- **AL** (5): `blount, cherokee, cleburne, dekalb, talladega`
- **KY** (0 — retired 2026-11-17): every county outside the radius; former set `bell, harlan, knox, perry, whitley` with revival notes in `config.py`
- **SC** (4): `anderson, greenville, oconee, pickens`
- **TN** (35): mountain counties only (see `TN_FORECLOSURE_COUNTIES`)

**GA note**: Georgia has no statewide parcel data hub (data-hub.gio.georgia.gov returns 0 sources). Acreage for both GA sources is enriched from **each county's own qPublic search** in the camoufox browser (`scraper/ga_gis_enrich.py`, auto-run after each GA scrape); plain HTTP gets Cloudflare-403, so this is browser-only. The county's form returns the record **and** its own `KeyValue`, so no deep-link spelling is guessed (the old guessed `KeyValue` silently matched nothing — see 2026-11-22 under Recent Updates). Counties whose record publishes `Acres 0` (Rabun Sky Valley lots, Barrow platted lots) keep `acres=NULL` and are marked `acres_source='qpublic_none'` so the queue stops re-running them. See **`ga_county_summary.md`** for the form contract and per-county search pages.

## Dashboard Boards, Tabs and Filters

`/` renders **one state board at a time** (`?st=NC`), with the three category
tabs (Tax | Mtg | Re) inside it. Each (state, category) pane is **its own
query** with its own filters, sort and row budget
(`DASHBOARD_PANE_LIMIT = 1000`), and its tab count is the count of what that
query matched.

- **Why it works this way:** the original ran ONE `LIMIT 1000` query for every
  state and sliced the rows into buckets. Tennessee's ~1,733 `re` rows filled
  the window, so NC — 975 active properties — was left showing 3 tax / 14 mtg /
  4 re tiles (1/1/4 once an acreage filter was added). Per-pane queries make a
  big board in one state unable to hide another state's inventory.
- **Params:** `st` (board), `cat` (visible pane), and per-tab
  `county_<cat>` / `min_acres_<cat>` / `max_acres_<cat>` / `sort_<cat>`. Bare
  `county` / `min_acres` / `max_acres` / `sort` are still read as a fallback for
  every tab, so older links keep working; a legacy `STATE|county` value applies
  only to the board it names. `/properties` (search) keeps its own shared bar.
- **`_category_clause()` is the SQL mirror of `property_category()`** and must
  stay in step with it — `tests/test_dashboard_panes.py::TestPaneQueries`
  asserts the two agree row by row.
- **Tab JS** (`static/investclosure/js/app.js`): a group with
  `data-tab-persist="off"` keeps the pane the server rendered instead of
  restoring a stored choice (the category/vertical bars use this — a stale
  stored tab used to hide the pane the filters actually matched).
  `data-tab-url="on"` mirrors the choice into `?cat=` so a refresh keeps it.

## GIS Integration

Link-depth policy: every GIS button must take you to the property (parcel-deep
or coordinate-centered). Rows with no parcel/coords get **no** GIS button
(Google Maps still covers address rows); states with no parcel service
(SC/AL) never get **third-party** viewer links. `scraper/backfill_links.py`
rebuilds all links; `scraper/tn_gis_enrich.py` fills TN TPAD links + acres/owner.

- **Card GIS button** (`_gis_button_url` in `server.py`, exposed as `gis_link`
  on every dashboard row): a stored `gis_url` wins (GA qPublic / TN TPAD are
  parcel-deep), otherwise the hosted viewer — NC rows get the OneMap parcel
  layer, and any row with coordinates gets a coordinate-centred hosted viewer
  link. That extends the policy deliberately: the hosted viewer is our own
  page, so a Zillow row with no parcel still reaches a map.
- **Hosted viewer** (`static/gis_viewer.html`, built with `get_hosted_viewer_url`
  in `scraper/gis_urls.py`) — five basemaps (`&base=`): `lidar_nc` (**default
  for NC rows**: NC OneMap `Elevation/DEM03_hillshade`, a 3.125 US-survey-foot
  ≈0.95 m LiDAR grid, re-tiled same-origin at `/gis/lidar/{z}/{x}/{y}.png`),
  `lidar` (USGS 3DEP shaded relief over Esri World Hillshade, relief cache
  stops at z16 — the fallback for every other state and for NC when the state
  service is unreachable), `imagery` (NC: OneMap
  `Imagery/Orthoimagery_Latest_cached` tile cache through `/gis/proxy`, probed
  once and falling back to Esri World Imagery; elsewhere Esri), `topo`,
  `street`. Plus a **Water** overlay (USGS NHD
  `hydro.nationalmap.gov/.../nhd/MapServer` layers 10/4 small-scale, 12/6
  large-scale — CORS-open, all six states, drawn under the parcel layer).
  Basemap and overlay choices persist in localStorage (`mountains-basemap-v2`,
  `mountains-water`; v1 is ignored so a stale "lidar" pick doesn't pin users
  to 3DEP).
- **NC LiDAR tiles are re-tiled, not drawn by `ImageryLayer`.** DEM03 is a
  dynamic ImageServer (`exportImage`, no tile cache; 0.2–2 s per tile).
  Rendering it with the SDK's `ImageryLayer` produced one stretched image with
  no-data wedges even though a full-viewport `exportImage` of the same bbox is
  clean — the flaw is in client-side stitching at these zooms. `server.py`'s
  `gis_lidar_tile()` computes the XYZ bbox in Web Mercator, requests one
  256 px export per tile, and caches it in `_GIS_IMAGE_CACHE` (process-local
  LRU, 400 entries / 48 MB) with `Cache-Control: max-age=86400`. Warm tiles
  return in ~90 ms, cold ~0.3–0.4 s. `probeNcLidar()` checks one tile before
  trusting the basemap and falls back to 3DEP **without persisting** the
  fallback.
- **NC OneMap TLS is currently expired upstream** (2026-11-05 →): the host
  serves a DigiCert cert for `CN=services.gis.nc.gov` with
  `notAfter=Nov 5 23:59:59 2026 GMT`, and **both** `services.nconemap.gov` and
  `services.gis.nc.gov` serve it, so the rename does not help. `scraper/
  nconemap_net.py` is the single HTTP path for NC OneMap (`server.gis_proxy`,
  `gis_lidar_tile`, `nc_gis_lookup._nc1map_query`): a certificate error retries
  once unverified, the verdict is cached for `REPROBE_SECONDS = 600`, and a
  later verified response drops the fallback automatically. Set
  `NCONEMAP_TLS_STRICT=1` to disable the fallback (an outage then surfaces as
  errors). Remove the workaround once NC renews.
- **`WebTileLayer.urlTemplate` must be absolute.** A root-relative template is
  re-parsed by the SDK into `https://null/oxy/…` and every tile dies on CORS —
  the basemap renders blank with no visible error. Build proxied templates from
  `location.origin` (see `NC_ORTHO_TEMPLATE`, `NC_LIDAR_TEMPLATE`).
- **NHD field case varies per layer** (`GNIS_NAME` on the area layers,
  `gnis_name` on the flowlines), so the water popup uses a content function
  rather than `{field}` substitution.

- **NC OneMap statewide service**: `https://services.nconemap.gov/secure/rest/services/NC1Map_Parcels/MapServer/1` — single query for all 100 NC counties
- Primary acreage field: `gisacres` (Double type)
- Key fields: `parno` (parcel number), `ownname` (owner), `siteadd` (situs address — the column is **`siteadd`**, not `siteaddr`), `parusecd2`/`parusedsc2` (land use). `UPPER(siteadd) LIKE '%…%'` returns 0 rows on this service — query the column bare (`siteadd LIKE 'LEON%BARRON%'`).
- GIS lookup via `scraper/nc_gis_lookup.py` with `NC1MapService.by_parcel(parcel_clean)` method
- Falls back to Google Maps parcel search: `https://www.google.com/maps/search/parcel+{parcel}+in+{county}+NC`

### Forest-adjacency report (`forest_report.py`, `forest_adjacency.py`)

A standalone report, **not** an inventory import (it never writes the
`properties` table): sweep the 15 in-scope NC counties on Zillow at **≥ 2
acres, ≤ $300,000**, measure ground at each listing's **resolved parcel
centroid** (USGS 3DEP), and keep listings adjacent to public land over **200
acres** — listing-description evidence first, GIS neighbour test second.

- **A subject polygon must be privately held, in the listing's own county, at
  a plausible acreage or it is not used.** The address and pin paths happily
  return a neighbour's lot (live QA: a 10.66 ac listing bound to a 4.53 ac
  parcel; a 2.0 ac listing to the 214,157 ac Great Smoky polygon; a 3.02 ac
  new lot to the 813 ac parent parcel it was carved from).
  `resolve_subject_parcel()` accepts a polygon only when
  - its acreage is within **40%** of the listing's — read from `gisacres`,
    then `recareano` (Buncombe prints `0.0` on **every** parcel), then the
    polygon's own measured area, so a county that publishes no acreage cannot
    switch the guard off;
  - its `ownname` is **not a government holding** — a 24.69 ac listing whose
    pin fell in the 25.47 ac **USFS** parcel next door was "adjacent to USFS"
    by measuring forest against forest;
  - its `cntyname` is the county being asked: PINs are unique only **within**
    a county and `by_pin` queries the statewide service.
  It tries the ownership group first when a tract spans several tax parcels
  (`search_owner_parcels_in_nc1map`, **±12%** on the group total, geometry
  required for every parcel or the merge is abandoned), prefers a **private**
  polygon among overlapping records at the pin, and otherwise falls back to
  **`point-only`**: the Zillow pin's distance is recorded, the rejected
  polygons are recorded in `acreage_mismatch` with the reason, and **no GIS
  adjacency is claimed** — the row appears under “Pin-only proximity”, never
  in the count. So neither a wrong polygon nor a pin (a geocode, not a
  boundary) can create a claim.
- **Owner strings measured in NC OneMap** (`ownname`, layer 1): `USDA FOREST
  SERVICE`, `US FOREST SERVICE`, `USFS`, `UNITED STATES OF AMERICA` / `THE
  UNITED STATES OF AMERICA` / `UNITED STATES OF AMERICIA` (typo in the rolls),
  `STATE OF NORTH CAROLINA`, `N.C. STATE PARK-MEDOC MOUNTAIN`, `GREAT SMOKY
  MTN NATI`. Eastern Band trust land and private businesses whose names merely
  contain "NATIONAL"/"COUNTY" are rejected by `classify_public_owner()`.
- **Use strict `esriSpatialRelIntersects` only, or no relation at all.**
  `IndexIntersects` / `EnvelopeIntersects` test **bounding boxes**, so a
  214,157-acre Great Smoky polygon "intersects" most parcels in Jackson
  County; strict Intersects is topologically honest but misses forest edges
  where the county roll leaves slivers.  The report therefore computes the
  polygon-to-polygon gap itself: each county's public holdings are fetched once
  with geometry (cached in `scraper/tmp/forest_index/`, `INDEX_VERSION` keys
  the cache format — bump it when the fetch contract changes), boundary points
  are bucketed into 0.003° cells, and the subject-vs-public gap is measured in
  feet and refined to a 10 ft sample on the winning parcel.  Calibration:
  **64/64 topological neighbours measured 0–5 ft**, random private parcels
  **median 1,195 ft** (min 506), so the 150 ft tolerance sits far inside both
  distributions.
- **The ">200 acres" screen cannot be `WHERE gisacres > 200`.** The printed
  acreage lies in **both** directions, measured 2026-12-01: Buncombe publishes
  `gisacres = 0.0` on its Forest Service polygons — including 22,113-acre
  tracts of Pisgah — so the predicate answered *nothing* for the county and the
  report claimed Buncombe held no public land over 200 acres; Cherokee copies
  one **130,388-acre tract total** onto 93 polygons, several only a few hundred
  feet across. `fetch_county_public_parcels()` now pages through every
  public-owned record (`resultOffset`, `maxRecordCount` 5,000) and keeps a
  holding on `max(printed acreage, polygon area)`; `PublicParcel.fragment`
  marks the copied-tract records and the report prints
  `130,389 ac tract (0.0 ac polygon here)` rather than a number no survey
  would confirm. Index after the fix: **321 holdings** (was 257), Buncombe 0 →
  18.
- **Coverage is not uniform, and the reason differs by county — the report
  says which.** `coverage_note()` splits the empty counties: **Clay** publishes
  no parcel over 200 acres at all (named or unnamed), while **Transylvania**
  publishes 28 of them with **`ownname` blank** (21,600- and 20,923-acre
  tracts sitting exactly where the Pisgah and state land is) — those cannot be
  identified as public from the roll, so a GIS "no" there is *no owner name*,
  not *no forest*. `unnamed_large_tracts()` supplies that distinction with one
  cheap count query per empty county.
- **Cherokee publishes 104 public records under only 8 distinct `parno`
  values** (one USFS tract split into many blocks), so dedupe keys include
  geometry — keying on `parno` collapsed the county's entire national forest
  into a single polygon.  Swain's public parcels carry **no `parno` at all**.
  It also means a PIN lookup cannot re-identify a public polygon:
  `scraper/tmp/verify_adjacency.py` matches the cached polygons by geometry
  instead, and re-measures the gap with a plain vertex double loop (no grid,
  no refinement) to confirm what the report prints.
- **Description screening is sentence-scoped**: a forest name must share its
  sentence with adjacency wording ("borders", "adjoins", "abuts", "inholding",
  "bounded by"); distance marketing ("10 minutes from Pisgah"), denials and
  bare mentions are recorded as *mentions*, never adjacency.  `U.S.`/`N.C.`
  are protected from the sentence splitter (splitting on the abbreviation's
  full stop threw away "bordered … by U.S. Forest Service"), strong boundary
  verbs count alone while marketing forms ("direct access to", "surrounded
  by", "gateway to") must be followed by the forest within ~70 chars, and
  scenery whose subject is the lake / region / subdivision ("much of it
  surrounded by national forest", "a small gated community surrounded by
  national forest") is vetoed — that copy says nothing about the parcel.
- **Scope is the resolved county, not the searched one.** Zillow's county
  search leaks neighbours and `geo_lookup` re-hangs some rows on Rutherford or
  Cleveland (both outside the pruned 15), so `_in_scope()` drops anything whose
  **resolved** county is not one of `config.NC_MOUNTAIN_COUNTIES` — the usable
  set is 923 of 1,067 swept results. The report states the dropped count.
- **Near misses are listed, not promoted**: qualified listings whose nearest
  public land is 150–500 ft away appear in a separate table, because the roll
  sometimes leaves a sliver between polygons and Zillow pins drift. They never
  enter the adjacency count.
- **The GIS stage aborts on an empty index** (a public-parcel outage must not
  mark the whole inventory non-adjacent), and `--refresh-index` re-fetches.
- **CLI**: `python3 -m scraper.forest_report [--stage sweep|details|adjacency|
  elevation|report] [--county jackson] [--limit-details N] [--refresh-index]
  [--resweep]`; checkpoints live in `scraper/tmp/forest_report/` and the output
  is `reports/forest_adjacency.md` (+ `.json`).  The sweep checkpoints **per
  county** — a crashed Camoufox profile once cost a whole Buncombe walk — and
  a challenged/empty county is left unrecorded so a rerun retries it.

### Address → parcel resolution (placeholder numbers, multi-parcel tracts)

Zillow land listings arrive with **no assessor situs number** — the house slot
is filled with `0` (65 active rows), `TBD` (27), `LOT n` (6), `00`/`000`/`000A`,
`NULLD`, or Zillow's nine-fillers (`9999`, `99999`, `999999`) — and the whole
line carries city/state/ZIP ("`0 Leon Barron Rd, Sylva, NC 28779`"). Three
rules in `scraper/nc_gis_lookup.py` fix the resolution that used to fail:

- **`street_only()` cuts the city/state/ZIP and unit tails.** `_normalize_address`
  keeps the **last three words**, so a full listing line searched OneMap for
  `SYLVA, NC 28779` and matched nothing — 232 of the 241 active NC addresses
  were in that form, which is why 436 of 447 had a NULL `parcel_number`.
- **`has_house_number()` recognises a real number only** (`123`, `123A`,
  `123-125`). Zero/nine fill-ins, `TBD`, `LOT 6`, `NULLD` and street-name-first
  addresses return False, so they never anchor the house guard.
  `strip_placeholder_house()` removes the token (and its lot number) from the
  LIKE copy.
- **`search_owner_parcels_in_nc1map()` resolves a number-less tract to its
  ownership group**: every parcel found on the street is grouped by `ownname`
  and the group whose **total acreage** matches the listing (±12%) wins —
  which is also how a listing that spans **several tax parcels** is captured.
  No group matches → None (no parcel beats a wrong parcel). Live 2026-11-09:
  sample of 22 unresolvable NC rows went **1 hit → 11 hits**; the rest are
  counties whose rolls hold no situs address for that street.
- `_gap_variant()` adds a `%`-joined LIKE copy: OneMap pads its situs fields
  (`"2820   LAUREL PARK  HWY"`, `"210   MOUNTAIN VISTA   RD"`), which an exact
  single-space LIKE never matches.
- **Multi-parcel rows store every PIN.** `properties.parcel_numbers` is a
  comma list, primary-first (`7528-56-9321,7528-56-9996` = 23.0 ac + 3.02 ac =
  the 26.02 ac listing #2739); `parcel_number` keeps the single primary PIN
  every existing consumer expects. The hosted viewer takes a comma-separated
  `parcel` param, draws every match and zooms to their union (card: "N Parcels
  (≈ X ac total)"); the detail page renders "Parcel Numbers (N)".
  `enrich_properties(ids=[...])` re-enriches a named set of rows.

### County knowledge base (markdown summaries)

State/county-specific lookup systems, verified portal URLs, qPublic app IDs,
and tax-foreclosure handling are maintained in standalone markdown files (not
in code) so they can be updated as we learn new details without touching the
scrapers:

- **`nc_county_summary.md`** — NC property/tax/GIS portals (Buncombe, Transylvania, Henderson, Watauga, Burke, …).
- **`ga_county_summary.md`** — GA qPublic (Schneider Corp) `AppID`/`LayerID`/`PageID` and `KeyValue` spacing per county; includes the `Q`-token 403 caveat and which counties are still on the generic fallback.
- **`tn_county_summary.md`** — TN property/tax/GIS systems and tax-foreclosure cadence for all 38 east-TN mountain counties.

When you discover a new portal URL, qPublic app ID, parcel-key format, or
tax-sale nuance, **update the relevant summary file** (and, for GA, the
`GA_QPUBLIC_APPS` registry in `scraper/gis_urls.py` + re-run
`python3 -m scraper.backfill_ga_gis`).

## CLI Commands

```bash
python3 -m scraper --add-user alice  # Create dashboard login (prompts, hashed)
python3 -m scraper --set-password winmutt  # Reset a dashboard password
python3 -m scraper --list            # List available scrapers
python3 -m scraper                   # Run all scrapers
python3 -m scraper --scraper kania_law  # Run Kania Law only
python3 -m scraper --scraper buncombe_tax  # Run Buncombe Tax only
python3 -m scraper --scraper zls_nc     # Run ZLS-NC only
python3 -m scraper --status              # DB stats
python3 -m scraper --new                 # New properties since last run
python3 -m scraper --archive             # Archive below MIN_ACRES
python3 -m scraper.rent_market_scan       # Rentals: RentCast zip screen (monthly; --refresh/--county/--report-only)
python3 -m scraper.fetch_acs_ranks        # Rentals: rebuild free ACS ranks (where the capped calls go)
python3 -m scraper.fetch_ga_zips          # Rentals: rebuild the GA zip universe (Census gazetteer)
python3 -m scraper.backfill_elevation --dry-run   # Report ground elevation vs MIN_ELEVATION
python3 -m scraper.backfill_radius --dry-run      # Report rows outside RADIUS_MILES
python3 -m scraper.fetch_county_radius    # Rebuild county_radius.json from USGS boundaries
python3 -m scraper --cron                # Scheduled mode (default 4a & 4p, --cron-hours to override)
python3 -m scraper --help                # Show all options
```

## Docker / Podman

```bash
# Rebuild and run (source volume-mounted — no rebuild needed for code changes)
podman compose up --build
podman compose up -d          # Run in background
docker compose up --build      # Docker alternative
# NOTE: `restart` preserves creation-time env — `.env` changes (thresholds,
# keys) require recreate: podman stop investclosure && podman rm investclosure
# && podman-compose up -d. (2026-09-11: MIN_ACRES change needed exactly this;
# also fixed unparseable `environment: KEY=${VAR}` lines to quoted mapping.)

# Inspect running container
podman ps          # Check container status
podman logs investclosure  # View logs
podman exec investclosure python3 -m scraper --status  # Run inside container
```

## Directory Structure

**Volume mounts** — host paths sync to container paths via `docker-compose.yml`:

| Host Path | Container Path | Purpose |
|---|---|---|
| `./data/` | `/app/data/` | SQLite DB, backups, logs |
| `./reports/` | `/app/reports/` | Generated reports |
| `./scraper/` | `/app/scraper/` | Scraper source code (volume-mounted, live edits) |
| `./templates/` | `/app/templates/` | Flask HTML templates |
| `./static/` | `/app/static/` | Flask static assets (CSS, JS) |

**Container layout** (`/app/` inside `investclosure`):

```
/app/
├── data/                  ← host ./data/
│   ├── investclosure.db   ← main SQLite database
│   ├── backups/           ← DB backups
│   └── logs/              ← application logs
├── reports/               ← host ./reports/
├── scraper/               ← host ./scraper/ (live volume mount)
│   ├── __pycache__/       ← remove after editing .py files
│   ├── base.py
│   ├── kania_law.py
│   ├── zillow.py
│   ├── zls_nc.py
│   ├── nc_gis_lookup.py
│   ├── config.py
│   ├── db.py
│   ├── run.py
│   ├── server.py
│   ├── gis_urls.py
│   └── tmp/               ← temporary files (debug.log, etc.)
├── templates/             ← host ./templates/
└── static/                ← host ./static/
```

**Key notes**:
- `scraper/` volume-mounted — edits take effect immediately, no rebuild needed
- **Restart the container after code edits** (`podman restart investclosure`):
  the `--cron` scheduler imports all scrapers once at startup and runs them
  in-process, so scheduled runs silently keep using pre-edit code until the
  container restarts (2026-09-30: a week of cron runs used pre-fix code).
- `data/` volume-mounted — persists across container restarts/rebuilds
- Always `rm -rf /app/scraper/__pycache__` after editing `.py` files inside the container
- Temporary files go in `scraper/tmp/` (not host `/tmp`)
- **Long runs go in with `podman exec -d`, not a foreground `podman exec` the
  harness may time out.** Killing the host-side `podman exec` client (a shell
  timeout) does **not** stop the process inside the container — a timed-out
  stage looked dead while it kept appending to its checkpoint, and re-launching
  put two of the same stage on the same JSONL (2026-12-01). Check with
  `pgrep -af "forest_report --stage"` before re-launching, and stop a duplicate
  by PID. To be notified when a detached job ends, wait on its PID in a
  background shell: `while kill -0 <pid> 2>/dev/null; do sleep 20; done`.
- **All code updates must be followed by a commit and push.** This includes
  dependency changes — any `pip install` performed inside the container (e.g.
  `pdfplumber`, `pdfminer`, `pillow`) must also be added to `requirements.txt`
  and committed, otherwise a `podman compose up --build` rebuilds from the
  committed `requirements.txt` and silently loses the package. A live
  `pip install` only patches the running container and does not survive rebuilds.

## Configuration

All paths configurable via env vars — **no hardcoded paths**:

| Variable | Default | Purpose |
|---|---|---|
| `INVESTCLOSURE_DATA_DIR` | `./data` | Base data directory |
| `INVESTCLOSURE_DB_PATH` | `./data/investclosure.db` | SQLite database path |
| `INVESTCLOSURE_BACKUPS_DIR` | `./data/backups` | DB backups directory |
| `INVESTCLOSURE_LOGS_DIR` | `./data/logs` | Log files directory |
| `INVESTCLOSURE_MIN_ACRES` | `1.1` | Minimum acreage filter |
| `INVESTCLOSURE_MAX_ACRES` | `1000.0` | Maximum acreage filter |
| `INVESTCLOSURE_MIN_ELEVATION` | `1700.0` | Per-parcel ground-elevation filter (USGS 3DEP), feet; `0` disables |
| `INVESTCLOSURE_RADIUS_MILES` | `180.0` | Distance filter from the origin address, statute miles; `0` disables |
| `INVESTCLOSURE_IP_BACKOFF_HOURS` | `72.0` | Public-notice sources: pause after the site's IP block page before the next probe |
| `INVESTCLOSURE_ORIGIN_LAT` | `33.989302009439` | Origin latitude — 1690 Little Willeo Rd, Marietta GA 30068 |
| `INVESTCLOSURE_ORIGIN_LON` | `-84.401895017854` | Origin longitude (same address) |
| `INVESTCLOSURE_NC_ENRICH_BACKLOG` | `25` | Older active NC rows (no acres/links) the post-run OneMap pass retries, oldest first; `0` disables |
| `INVESTCLOSURE_GA_ENRICH_LIMIT` | `15` | GA rows one qPublic enrichment pass attempts (~20-30 s per row in camoufox) |
| `INVESTCLOSURE_RENT_RADIUS_MILES` | `100.0` | Rentals vertical: distance from downtown Atlanta, statute miles; `0` disables |
| `INVESTCLOSURE_RENT_ORIGIN_LAT` / `_LON` | `33.7540` / `-84.3905` | Rentals origin — downtown Atlanta (Five Points) |
| `INVESTCLOSURE_RENT_TARGET_MIN_RENT` / `_MAX_RENT` | `800` / `1200` | Zip screen: small-home market rent band, $/month |
| `INVESTCLOSURE_RENT_MIN_RENT_LISTINGS` | `4` | Minimum rental listings before a zip's rent stats are trusted |
| `INVESTCLOSURE_RENT_MAX_MEDIAN_PRICE` | `250000` | Zip screen: median sale-price ceiling (inexpensive homes) |
| `RENTCAST_API_KEY` | *(unset)* | RentCast API key (`X-Api-Key`) — `rent_market_scan` + per-property rent AVM |
| `RENTCAST_MONTHLY_BUDGET` | `50` | Hard cap on RentCast calls per monthly billing window (`data/rentcast_usage.json` ledger; `0` disables) — the free plan bills overage |
| `INVESTCLOSURE_PROXY` | *(unset — proxy OFF 2026-12-14)* | Proxy `host:port`, opt-in only — the old built-in `winmutt.com:8088` is the IP IPA block-flagged |
| `NCONEMAP_TLS_STRICT` | *(unset)* | Set `1` to refuse the unverified NC OneMap fallback while their cert is expired |

## Recent Updates

- **2026-12-15 (camoufox rebuilt: 0.5.9→0.5.11, browser 158→159-beta.48 —
  upstream renamed itself "Camoucat")**: `requirements.txt` now pins
  `camoufox[geoip]==0.5.11` deliberately (was `>=0.4.11`, so the effective
  version drifted with whenever the image was last built). Image rebuilt
  (`podman-compose up --build` + recreate — plain `up` kept the old
  container; `podman compose` itself fails in this environment, it
  delegates to docker-compose against a socket that does not exist).
  Smoke-verified through `scraper.base.camoufox_context`: launches, loads
  the IPA network's ncnotices.com with a live session URL. **Rename
  watch**: the project is now **Camoucat** — the browser cache moved to
  `/root/.cache/camoucat/`, env names are `CAMOUCAT_*` (the old
  `CAMOUFOX_*` are read as aliases via `camoucore.Product.getenv`), and
  `import camoufox` emits a FutureWarning; `camoufox_context` now sets
  BOTH env spellings of `VIRTUAL_DISPLAY_SIZE` so the 1x1x24
  bot-signal guard (2026-09-22) survives the alias removal. Refresh
  cadence: upstream ships several browser builds a week — treat bumps as a
  deliberate ~monthly maintenance task, not drift.


- **2026-12-14 (proxy OFF everywhere — "dont use the proxy")**: the
  winmutt.com:8088 egress is the IP IPA block-flagged, so the proxy is now
  opt-in only: `config.PROXY_URL` defaults to **unset** (the env
  `INVESTCLOSURE_PROXY` can name a deliberately fresh IP), `PROXY_ENABLED`
  False, `BaseForeclosureScraper(use_proxy=...)` defaults False, and
  `tn_publicnotice` (the last user) ships `use_proxy=False`. `.env` /
  `.env.example` updated. Live re-probe on direct egress: TN details are
  **still block-flagged** (host IP blocked since ~2026-10-06 — the
  probe itself hit the new `IpBlockedError` path, confirming it works end
  to end). Net effect: `tn_publicnotice` stays honest-on-direct — each
  scheduled run either reads notices or fails loudly and re-arms the 72 h
  backoff; unblocking now means resting this egress IP (backoff probes
  every window) or asking IPA. TN Mtg inventory keeps flowing meanwhile
  from `foreclosuretennessee` / `bellcarrington` / `brockandscott`.


- **2026-12-13 (TN's 54-day silence was an IP block the grid couldn't see;
  block pages now fail loudly + back off)**: "all of the public notice
  scrapers are broken" — measured: they aren't. GA/NC/AL ran healthy today
  (GA rentals even stocked **92 active rows** for the Jan-5-2027 tax sales:
  86 Bibb + 6 Newton). The one real casualty is `tn_publicnotice`: IPA
  block-flagged our proxy egress IP on **2026-10-20 13:14 UTC** (mid-run,
  after a high-volume day) and direct egress was already blocked — every
  Details.aspx answers "You are not permitted to view public notices from
  this computer", while Search.aspx keeps working. The walk kept collecting
  ~125 candidates/run and every detail died quietly: 125→0, twice a day,
  **54 days** (`found=0` looked like a quiet feed; the JSONL showed only
  grid-level publication drops). Live probes: the grid is full of real
  trustee sales right now (Hamblen published a 12/15 sale), and the block
  is IP-reputation, not navigation-style — a real user's grid-click gets
  blocked too.
  - **Detection** (`publicnotice_base.py`): `IpBlockedError` +
    `IP_BLOCK_MARKER`; `_extract_notice_text` raises on the block page in
    the gate-failure branch (other gate failures still return None), for
    every publicnotice source.
  - **Runner policy** (`run.py`): blocked runs FAIL with the block page in
    `error_message` + Telegram alert, arm a **backoff**
    (`config.IP_BACKOFF_HOURS`, env `INVESTCLOSURE_IP_BACKOFF_HOURS`,
    default 72 h, state in `data/logs/scraper_failures/blocks/`); while
    the window is active the run is marked `skipped`/`ip_blocked_backoff`
    without touching the site — hammering a flagged IP is what renewed the
    flag. Blocks never feed the 3-strike auto-disable (site-side, must
    stay retryable); any completed run clears the backoff. Also closed a
    stale-row leak: the auto-disable skip left its `scrape_runs` row
    `running` forever — now recorded `skipped`.
  - TN backoff armed on measurement (expires 2026-12-16 15:51 UTC); cron
    re-probes one detail per window. **Recovery needs a fresh proxy egress
    IP or an IPA unblock** — inventory exists and we are blind to it
    (`tn_county_summary.md` §tnpublicnotice updated).
  - **Homepage goto hardened**: TN used `networkidle`/30 s (the whole
    publicnotice family failed together at 21:34 Dec-12 on site slowdowns);
    now `domcontentloaded` + 60 s on TN/GA/AL.
  - **Repo bug found on the way — tests wrote into the runtime JSONL
    logs**: a month of fixture rows (`listing_id=1`, "John Doe",
    `SID=SID`) sat in `scraper/tmp/tn_publicnotice_raw_*.jsonl` and the
    haywood files, actively misguiding this audit. `rawlog_path` now
    honors `INVESTCLOSURE_RAWLOG_DIR` and a new `tests/conftest.py` points
    it at a throwaway dir; **1,026 fixture lines purged** from the runtime
    logs. Same doctrine as the 2026-11-22 `ga_qpublic_apps.json` fix: a
    test that writes repo runtime data is a defect.
  - 9 new tests (`tests/test_ip_block.py`: block page raises / other gate
    failures stay None / backoff window + expiry + corrupt state / skip
    without touching the site / block never feeds auto-disable / success
    clears); full suite **1,180 pass, 8 skipped**.


- **2026-12-04 (rentals scope = the whole Atlanta radius; the screen no
  longer gates scraping)**: "lets add all counties within the radius for
  scraping." The screen had been answering 45 of 427 zips while deciding
  which counties could post at all — 9 counties in scope, and the board
  starved. Now `rent_scope.target_counties()` is **every GA county with
  measured ground inside `RENT_RADIUS_MILES`** (83; the radius table
  alone decides, missing table → refuse-to-run as before). The screen
  keeps its paid jobs: ranking where the capped RentCast calls go
  (`rent_market_scan` + `inventory_counties` supply boost — unchanged)
  and the per-row `market_rent_monthly` stamp (blank while a county is
  unscreened — unknown is never rendered as a verdict).
  - **`rent_screen_fail` RETIRED**: a county's fail verdict measures
    rent, it does not condemn rows. `find_stale` dropped that branch
    (only `auction_passed` remains, plus the `right_to_redeem` reap);
    `revive_screen_fail_rows()` releases the rule's archives (audited
    `system unarchive`, idempotent). `run_pipeline()` runs the CLI
    steps in the one correct order — reparse → REVIVE → re-judge: the
    first live run revived 9 rows that the revive-last order had never
    re-checked, and all 9 were themselves right-to-redeem notices
    (their "auction" dates were redemption deadlines the pre-fix
    parser misread) — re-archived honestly: 8 RTR + 1 same-parcel
    duplicate the recovered full keys exposed. A pipeline-order test
    pins it. The revival hook in `db._upsert_property` stays scoped to
    `auction_passed` (no new screen-fail archives can exist).
  - `describe_scope()` / the `_get_target_counties` error text updated
    to the radius-only doctrine; the RentCast scan's monthly queue is
    untouched (its fail-county exclusion is about not re-paying a
    question already answered).
  - **83-county first run 2026-12-04: harvested 0 new, correctly.** The
    whole radius's GA grid carried 49 detail candidates, every one a
    right-to-redeem, quiet-title, or tax-deed-redemption notice — the
    redemption-foreclosure sweep counties run after selling at the last
    tax sale. They are now dropped at the gate (their dates are
    redemption deadlines, not buyable sales), so the board honestly
    shows nothing rather than unsellable houses. Cron walks the whole
    radius twice daily; first-Tuesday sale notices publish a few weeks
    ahead, so the December/January cycles should bring real inventory.
    Scope + hygiene tests rewritten for the new doctrine (whole-radius
    scope incl. fail counties; revive-then-re-judge pipeline order;
    right_to_redeem never revives); full suite **1,171 pass, 8
    skipped**.


- **2026-12-03 (right-to-redeem notices removed — the board sells nothing
  it cannot buy)**: "remove right to redeem since we cant buy them."
  A GA **"NOTICE OF FORECLOSURE OF RIGHT TO REDEEM PROPERTY AFTER TAX
  SALE"** (O.C.G.A. §§ 48-4-45/46) is a post-sale court action foreclosing
  the former owner's 12-month redemption right — the property ALREADY
  sold at a prior sheriff sale. It was every active rentals row (6 Troup)
  and 3 active Rabun rows.
  - `ga_publicnotice.is_right_to_redeem()` recognizes the type over
    whitespace-collapsed OCR text (its title breaks lines: `FORECLOSURE |
    OF RIGHT TO REDEEM | PROPERTY`). Both `_extract_detail` (own
    `dropped_right_to_redeem` JSONL verdict) and `_is_tax_foreclosure`
    refuse it, so `ga_publicnotice` AND `ga_tax_rentals` (which inherits
    `_extract_detail`) stop ingesting it. False-positive guards measured
    over all 292 GA rows: a real sale sells *the property*, never "the
    right to redeem" it, and the surviving-lien aside "the right of
    redemption of any taxing authority" (in every security-deed notice)
    does not match.
  - `backfill_rentals.reap_right_to_redeem()` archives existing matches —
    scoped to ALL GA notice rows, not just rentals — reason
    `right_to_redeem (property already sold at tax sale)`, audited,
    reversible via that prefix. Applied: 9 archived, board → 0 active
    rentals rows (honest: nothing purchasable remains), Rabun's 3 dropped
    from the mountains Tax tab, re-run finds nothing.
  - The enrichment work below still stands — it is what *revealed* the
    type (the Troup tax cards all showed the Aug-2025 Sheriff's Tax Sale
    that had already conveyed these parcels). 4 new tests; the 6 enriched
    rows remain archived-and-verifiable for when the owners' redemption
    windows end.


- **2026-12-03 (rentals parcels became verifiable: situs address, building
  verdict, working map link)**: "These are just parcel listings — the
  Google map link doesn't work; confirm there is a BUILDING, not raw
  land." Every complaint measured true, and all three are fixed at the
  same source: the county's own qPublic property card.
  - **Why the links were dead**: 6 of 7 active troup rows carried their
    PIN in the address column (`address='Parcel 0503C 014'` — a
    `f"Parcel {…}"` placeholder the GA parser wrote when no street was
    found), zero coordinates, and only the generic qPublic search page as
    a gis_url. A PIN is not an address: nothing geocodes, nothing maps.
  - **Parser fixes** (`ga_publicnotice.py`): the address placeholder is
    gone (address stays EMPTY; qPublic fills the truth), and
    `_GA_LABELED_PARCEL_RE` now matches Troup's **"Map and Parcel:"**
    label and captures the THREE-group key — `0503C 014 003`, the county's
    full map-parcel-lot. Two-group keys are only prefixes: Troup's search
    answers 9–79 lots for them and the enricher (rightly) refuses — that
    is why these rows sat unanswerable.
  - **Reparse + dedupe** (`backfill_rentals.py`): full keys recovered from
    each notice's own raw text (7 rows, e.g. `0503C 014` → `0503C 014
    003`); same-parcel duplicates then become visible — #6348 was the same
    Copeland property as #6324 posted under a notice-id key, archived
    audited. `scraper/tmp/probe_troup*.log` keep the live contract.
  - **Enricher extension** (`ga_gis_enrich.py`, all through the verified
    record it already reaches): situs backfill (`Location Address` +
    record/notice city + zip — never the MAILING address), `land_use` from
    the tax `Class`, **`has_building`** verdict (1 = card lists
    improvements, 0 = card says vacant/agricultural, NULL = silent — a
    false 1 buys dirt, and a "Vacant" style row outvotes an R-code class),
    coordinates from the key-free Census geocoder fetched **inside the
    camoufox context** (GA-only matches count; the live service answers
    ESRI-style **`coordinates.x/y` + `addressComponents`**, the docs
    promise `geocode.x/y` + `address_components` — the parser reads both,
    trusting either shape alone silently geocoded 0/7), city/zip
    backfilled from the geocode's own components, and a working
    `google_maps_url` — pin link when geocoded, full-address search
    otherwise, a **county-scoped street search** when the notice names no
    city, never a PIN search. **A state guard alone drifts**: measured
    the same day, city-less "395 PINE HILL RD, GA" resolved to
    Bainbridge — 60 mi from Troup — and poisoned that row's city/zip/pin;
    every match is now vetoed unless the Census match's own zip/city maps
    to the row's county via `geo_lookup`'s town/county index (unknown
    place = unknown, never a contradiction).
  - **Queue**: the needs predicate gained a rentals verifiability branch
    (address usable + verdict present + map link present), gated on the
    acreage already being settled and **capped at 2 attempts per row**
    (`verify_attempts`) — settle-once doctrine holds: a record genuinely
    silent about its situs stops re-paying browser sessions.
  - **UI**: tiles show `🏠 Building` / `🚧 Raw land` beside the market-rent
    stamp (detail page spells out the evidence + tax-card land use);
    the detail page's Google Maps link now resolves for these rows.
  - Troup's contract written up in `ga_county_summary.md` §8 (AppID=633,
    three-group keys, card fields incl. the Sheriff's-Tax-Sale history).
  - 14 new tests (pin-address shapes, situs/mailing separation, verdict
    evidence order, notice-city parsing, map-link pin/search/county/never-
    bare, census payload shapes + county-drift veto, queue eligibility +
    mountains non-eligibility, attempt cap, reparse + duplicate collapse,
    prose never a parcel); full suite **1,165 pass, 8 skipped**.

- **2026-12-03 (rentals board hygiene + the test that billed us)**: Three
  shipped pieces (reap, revival, supply-aware ranking) and one hard lesson
  about free-plan meters.
  - **The window is MONTHLY, not annual** — Nov 22 → Dec 22. The provider
    reported 100% used while my ledger said 49/50: **the provider's meter
    is authoritative** (it may count a retry my client saw as a failure).
    `data/rentcast_usage.json` was pinned to 50 so the guard agrees, and
    every call now refuses cleanly until Dec 22 (`remaining: 0` →
    `BudgetExhausted` before key or network). No further calls this window.
  - **The leak found**: `TestRentCastBudget::test_zero_budget_disables_the_
    guard` turns the budget guard OFF and stopped before HTTP only because
    the test environment had **no API key**. The day the key landed in
    `/app/.env`, that test began firing a **real, billable**
    `/markets?zipCode=30517` request every suite run. Fixed twice over:
    the test now patches the key empty ON PURPOSE (the missing-key gate IS
    what it asserts), and a module-`autouse` **network wall** replaces
    `curl_cffi.requests.get` with an `AssertionError` — any rentals test
    that slips past every guard dies loudly instead of billing us. Doctrine:
    a unit test must be incapable of spending money.
  - **Rentals hygiene reap** (`python3 -m scraper.backfill_rentals`,
    `--dry-run` first): 238 active → **7**. 222 `auction_passed` (every
    November sale date is past; bibb/barrow/gwinnett/hart/crawford/rabun/
    washington all sold) + 9 `rent_screen_fail` (walker 6, gwinnett 2,
    one no-date — counties where every screened zip said fail). The 7
    troup borderline rows stay. Every archive went through
    `db.archive_property` (231 audit rows, dashboard History), reversible
    via the `archive_reason LIKE` pair; snapshot
    `data/backups/investclosure-pre-rentals-reap-20261203.db`. Re-run
    reports "nothing stale".
  - **Revival hook** (`db._upsert_property`): GA tax sales adjourn and
    re-post, so the `auction_passed` reap is temporal — a re-sighting
    with `auction_date >= today` re-activates the row and logs a
    `system unarchive` audit entry. The reason **prefix** is the scope:
    `rent_screen_fail`, `threshold_reap`, HOA/elevation/radius archives
    can never revive on a re-sighting (verified by test).
  - **Supply-aware ranking**: `rent_scope.inventory_counties()` = counties
    with active **or `auction_passed`-archived** rentals rows, minus
    screen-condemned counties (their answer is already paid for).
    `rank_key`/`rank_queue`/`screen` take it as a second tuple element —
    first WITHIN an ACS band tier, never across one. Dec 22's queue now
    leads `31008, 31030, 31217, 31211, 30635 …` (crawford/bibb/hart —
    counties that demonstrably post the product) out of 378 unscreened
    zips. DB unreadable → empty set, ranking degrades, never fatal.
  - 15 new tests (hygiene scope + idempotence, revival reason-scope,
    boost within/across bands + no-ACS tier, inventory board semantics +
    condemned exclusion + graceful degradation); full suite
    **1,151 pass, 8 skipped**.

- **2026-11-27 (RentCast budget guard + first zip screen — 9 counties in
  scope)**: The plan is free-tier: **50 requests per monthly billing
  window** (billing started 2026-11-22) while the screen universe is 427
  zips. Spending it blind was not an option, so ranking became free and
  the cap became enforced-in-code.
  - **Budget ledger** (`scraper/rentcast.py`): `data/rentcast_usage.json`
    counts every ATTEMPT before the request goes out (a 429 still reached
    the meter — an undercount on a capped plan is the expensive failure);
    `get_json` raises `BudgetExhausted` at `RENTCAST_MONTHLY_BUDGET`
    (default 50, `0` disables) before key or network handling; the window
    anchors at first use and rolls monthly. The ledger was seeded at
    2026-11-22, the actual billing anchor — anchoring at first call would
    have over-reported the quota after Dec 22. `rent_market_scan` catches
    the exhaustion and stops the walk cleanly, keeping every verdict won.
  - **Free pre-rank** (`scraper/fetch_acs_ranks.py` → `acs_zips.json`,
    752 GA ZCTAs, 632 with rents): Census ACS5 B25064 median gross rent /
    B19013 income / B25002 units decide which zips earn paid calls —
    `rank_key` tiers by ACS band proximity (thin stock demotes only WITHIN
    a band: a small in-band zip can still earn borderline, a far one can
    only fail). **api.census.gov now demands a key for every request**
    (measured — even single-ZCTA); the fetcher uses the key-free
    `data.census.gov/api/access` backend with hard validation (columns by
    name, sane estimate bands, ≥300 ZCTAs) after a B25062 probe answered
    rent columns with 6-figure garbage and the guard's band caught its own
    false positive (`units=0` is real for empty ZCTAs). Backend values
    verified against the rendered site (30517 → 1,810 both).
  - **First screen: 45/50 calls, 0 errors.** 4 pass / 6 borderline /
    35 fail → `rent_scope` now answers **9 counties** (was the 83-county
    radius fallback): pass **Bibb** (Macon — $1,195 rent, $97k median
    sale, 14.8% gross yield, 51 listings) and **Muscogee** (Columbus —
    $1,050–1,093, $97k–175k); borderline Carroll, Henry/Spalding/Butts,
    Heard/Troup, Houston. The thesis is measured, not assumed. 382 zips
    queue for later windows (fresh verdicts never refetch); 5 calls left
    in this window until Dec 22.
  - 14 new tests (`TestRentCastBudget` window/roll/cap/no-network-before-
    key, `TestRankQueue` tiering, `TestScanBudgetStop` halts mid-walk,
    `TestAcsFetch` column parsing + garbage refusal). Full suite **1,112
    pass, 8 skipped**.
  - **Open**: run `ga_tax_rentals` over the 9 counties (first real rows);
    next window (Dec 22) spends 50 more calls, continuing down the ACS
    queue; container recreate pending for `RENTCAST_API_KEY` to reach the
    cron/server env (scan runs pass it inline meanwhile).

- **2026-11-22 (both acreage enrichers were silently doing nothing)**: GA and NC
  rows kept `acres=NULL` for two different invisible failures. Both were
  measured live first, then fixed, then re-run against the real counties.
  - **GA — the enricher had never filled a single row.** `acres_source` was
    NULL on **all 673 GA rows**. `ga_gis_enrich` deep-linked each county's
    parcel report with a **guessed** `KeyValue` spelling (`space_at` /
    `space_count` in `gis_urls.GA_QPUBLIC_APPS`), and a wrong guess is not an
    error: qPublic answers its own app chrome ("No Global Search Results"),
    which carries no "Acres" label, so every county looked quietly empty.
    Lumpkin's `059-029` was being requested as `KeyValue=059++++-029` (the dash
    survived); the app's real key is `059++++029`.
  - **Rewritten to search through the county's own form**, which returns both
    the record and the key the app itself uses. Measured contract — every step
    was reproduced as a failure first (full recipe in `ga_county_summary.md`
    §Acreage enrichment): find the `PageTypeID=2` page whose form exposes
    `txtParcelID` (the link label varies — Barrow "Search", Gilmer "Real
    Property Search", Lumpkin "Property Search"); assign the value **from
    inside `page.evaluate`**, because `page.fill()` dispatches the input events
    the app's typeahead answers by *clearing the field* and the search then
    posts an empty value ("500 Results (Maximum)"); click that same pane's
    `btnSearch` with `el.click()` (`page.click()` times out on Playwright's
    actionability checks behind an overlay); a **unique** hit lands straight on
    the record (`PageTypeID=4`), a **non-unique** one on the list
    (`PageTypeID=3`) whose rows carry the app's own `KeyValue`.
  - **Verify before writing**: the record's `Parcel Number` (letters+digits
    only) or `Location Address` (house number + canonical street words) must
    equal the property asked for. Lumpkin's *map* page printed an "Acres" value
    belonging to no parcel, so acreage is read from two-cell label/value rows
    only — the improvement table under the record repeats "Acres" as a **column
    header**, and a body-wide regex found it.
  - **Discovery replaces the hand-verified registry.** Each county's search
    page is found from its landing page and cached in
    `scraper/ga_qpublic_apps.json` (`found: false` when a county publishes no
    parcel search at all). Counties cached `found: false` are excluded
    **before** the row budget is taken — 94 unanswerable rentals rows were
    filling the whole `LIMIT` window every run and starving the 7 that had
    answers.
  - **Discovery answers, it does not guess.** `discover_county` has THREE
    outcomes — found, ``{"found": false}`` (the county's pages rendered and
    none is a parcel/address search), and `None` (the landing failed, linked no
    app pages, or no candidate rendered) — and **only the first two are cached**.
    Caching a browser bad minute as "this county has no parcel search" would
    take a county off the queue silently forever. A county is asked at most once
    per pass, and `app_landing_url` keeps the app's own capitalisation
    (`App=DeKalbCountyGA`, `App=McIntoshCountyGA`; lowercase answers an error
    page). Live discovery: Barrow 635/11218/4614, Gilmer 672/11357/4736, White
    982/19945/8692, Fannin 714/11449/5402.
  - **`acres_source='qpublic_none'`** settles a record that publishes
    `Acres 0` (Barrow's platted subdivision lots, Rabun's Sky Valley lots):
    NULL acreage is the truth there, and the marker stops the queue re-paying a
    browser session for the same answer each run. A record with **no** Acres
    field at all is left open — a page that failed to render looks identical,
    and a wrong verdict is worse than a retry.
  - `street_canon` gained street **types** (DRIVE/DR, ROAD/RD, AVENUE/AVE, …).
    NC abbreviates suffixes in its own normalize step and the module assumed
    everyone did; GA does not, so the correct answer `37 LAFAYETTE DR` was
    being **refused** for a listing written "37 Lafayette Drive".
  - Live first passes: **10 filled** — White *32 Bear Ridge Rd* 5.0 ac and
    Gilmer *37 Lafayette Drive* 0.89 ac through the **address** search (the
    mountain notices print no PIN), plus Barrow rentals lots at 0.01–0.74 ac
    (verified against the records: `WN20 382` really does read `Acres 0.15`,
    `WN19E 066` really does read `0.01`) — **13 settled no-acres**, 99 rows left
    in the queue. #5994 was reaped `below_min_acres (qpublic)` while its 0.34 ac
    `ga_tax_rentals` twin stayed active: the rentals vertical is exempt, a small
    town lot IS that product. One pass costs `config.GA_ENRICH_LIMIT` rows
    (default 15, ~20-30 s each), so the post-run hook stays inside the scrape
    window and the queue drains over runs.
  - **NC — five separate reasons a OneMap hit was being lost:**
    - `LIKE` is **case-sensitive** on the statewide service and the rolls store
      situs addresses UPPER CASE, while `street_canon` hands back lowercase
      abbreviations — so the last-resort tier had never matched anything. New
      `_like_patterns()` upper-cases every pattern, builds a `%`-gap copy per
      spelling variant (the rolls pad *and* abbreviate: `177   PIGEON CREEK
      TRL`), and adds a house-anchored tier (`177%PIGEON%CREEK`) as the loosest
      reachable form. #5658 Swain *177 Pigeon Creek Trail* → 3.06 ac.
    - **Buncombe publishes `gisacres = 0.0` on every parcel** and keeps acreage
      in `recareano`, which the address query never requested — a correct hit
      was discarded by `_clean_features` (#6050, *81 Eastview Cir*, 0.46 ac).
      Every `outFields` list now asks for it.
    - `_parcel_variants()` re-spells a bare digit PIN with the dashes the
      county keeps (10-digit → 4-2-4, 15-digit → 4-2-4-5): #6052 held
      `7564515920` while Jackson stores `7564-51-5920`.
    - `_nc1map_query()` **retries a failed request once at `max(timeout, 10)`**.
      The service p50 is ~2.3 s but intermittently answers past the 5 s
      timeout, and a transport error looked exactly like "no match" — it lost
      the most specific pattern in the ladder. A service `error` payload is
      still not retried, and an empty result is empty.
    - **`enrich_properties(backlog=N)`**: the post-run pass is scoped to
      `id > min_id`, so a lookup that failed before a fix landed stayed NULL
      forever. `config.NC_ENRICH_BACKLOG` (env
      `INVESTCLOSURE_NC_ENRICH_BACKLOG`, default 25 ≈ 10 s per lookup) drains
      the oldest active NC rows without acres or links; `run.py` prints
      "backlog retried". Scoped to NC-state rows — OneMap answers no other
      state, and a TN row must not eat the budget.
  - Live: six NC rows OneMap had held all along resolved — #5658 Swain 3.06 ac,
    #6050 Buncombe 0.46 ac (`recareano`), #5531 Buncombe 0.46 ac (same parcel,
    Zillow-spelled address), #6052 Jackson 0.88 ac, #6084 Macon 0.67 ac, #5657
    Jackson 0.27 ac — four of them then reaped `below_min_acres`, which is the
    same behaviour NC has always had. **What is left is honest**: 13 active
    NULL-acre NC rows, 8 of which have neither an address nor a parcel (no GIS
    answer exists) and two are the same *1384 Lake Emory Road* tract whose
    Macon roll entry carries no situs address — the address search returned the
    whole road and the house-number guard **rejected** every neighbour. A wrong
    parcel's acreage would archive a good listing.
  - **Repo bug found on the way:** `enrich_db` writes its discovered-app cache
    to the volume-mounted `scraper/ga_qpublic_apps.json`, so the new unit
    tests' canned `https://q/<county>` search URLs landed in the committed
    registry. The fixtures now stub `save_apps`/`load_apps` and the poisoned
    entries were removed — a test that writes repo runtime data is a defect
    regardless of what it asserts.
  - 55 new tests: `tests/test_ga_gis_enrich.py` (record field/acre parsing,
    `KeyValue`-based row identity, address matching, the no-acres marker, the
    LIMIT-starvation rule, rentals exemption, and that discovery only blacklists
    a county on evidence) and `tests/test_nc_enrich_patterns.py` (LIKE casing /
    gap / anchored tiers, `recareano` acceptance, retry-vs-service-error,
    backlog scope, order and bound), plus suffix matching in
    `test_tax_mtg_tabs.py`. Full suite **1,098 pass, 8 skipped**.
  - **Open**: the GA queue still holds 99 active NULL-acre rows (Bibb 33,
    Barrow 33, Gwinnett 16 — those counties publish acreage, the enricher simply
    has not reached them) and drains 15 per pass; `ga_publicnotice` writes a PIN
    into the `address` column for some Fannin rows
    (`address='Parcel 0016 012C'`), so those rows search by address with a PIN
    string — a parser defect, not an enrichment one.

- **2026-11-21 (Rentals vertical — GA tax sales near Atlanta, RentCast-screened)**:
  The second active product line: **inexpensive small homes bought at Georgia
  delinquent-tax sheriff sales in lower-middle-income towns within 100 mi of
  downtown Atlanta, where the RentCast market data says a small house rents
  near $1,000/mo**. Rentability is measured, not assumed.
  - **Pipeline** (see "Rentals pipeline" under Product Verticals):
    `fetch_ga_zips` (Census gazetteer centroids × `town_county.json` →
    **427 GA zips** in the circle; the gazetteer's zip column is `ZCTA5CE*`
    on old vintages and bare `GEOID` on new ones — prefix-matched; the 2025
    file is even pipe-delimited, hence the per-year fallback chain),
    `fetch_county_radius --origin` (now origin-parameterized) →
    `county_radius_atlanta.json` (**83 counties** with measured ground ≤100
    mi), and `rent_market_scan` → `rent_markets.json` + `reports/rent_markets.md`
    (RentCast `/v1/markets`, verdicts cached monthly, crash-resumable).
  - **Scope** (`rent_scope.target_counties()`): screened pass/borderline
    counties ∩ radius; while the scan hasn't run (needs `RENTCAST_API_KEY` —
    added to `.env.example`, **not yet configured**) it falls back to all
    in-radius counties; empty scope (missing files, or screen answered
    "nothing qualifies") makes the scraper refuse to walk GA rather than
    pretend. `describe_scope()` says which mode it's in.
  - **Scraper `ga_tax_rentals`**: `GAPublicNoticeScraper` subclass — "Tax
    Sales" category only, `_is_mortgage_foreclosure` pinned False (bank
    power-of-sale notices log as dropped), MIN_ACRES floor removed from its
    county filter. Each row is stamped `market_rent_monthly` (new column;
    median of the county's qualifying zips) and shown as "≈$1,050/mo" on
    tiles + a "Area market rent" line on the detail page.
  - **Rentals ⊄ mountains rules**: the run's elevation + office-radius reaps
    skip `config.RENTAL_SOURCES`, and `archive_below_acres()` gained
    `exclude_sources` (all three call sites pass `RENTAL_SOURCES`) — a 0.4 ac
    town lot at 600 ft elevation is the rentals product, so the parcel rules
    must never touch it. The GA qPublic acreage enricher now runs for both
    GA sources.
  - **Dashboard**: the vertical bar became a **server-side link** (`/?vt=`) —
    each vertical its own board/states/panes/counts via `_vertical_clause()`
    (mountains = every unclaimed source; rentals = `RENTAL_SOURCES`; stubs
    select nothing). `landing()` builds only the active vertical's board;
    state links, pane-filter forms and Clear carry `vt`.
  - `ga_publicnotice.py` was refactored subclass-friendly (categories /
    target counties / `SOURCE_NAME` / `RUN_TITLE` / row source overridable)
    with the 7-mountain behavior unchanged — its tests pass untouched.
  - 25 tests in `tests/test_rentals.py` (judge bands, scope precedence +
    refusals, tax-only policy, small-lot survival, insert/upsert of the rent
    stamp, reap exemption, dashboard isolation both directions); two existing
    tests updated for the now-three-vertical registry and the `vt`-carrying
    state links. Full suite **996 pass, 8 skipped**.
  - **Open**: add `RENTCAST_API_KEY` and run `python3 -m scraper.rent_market_scan`
    (a few hundred calls, once) to narrow the scope from the radius fallback
    to genuinely rentable towns; per-property `/avm/rent` enrichment for rows
    with a full street address is wired (`rentcast.rent_estimate`) but not
    yet run; "improved parcel" detection from the notice text (vs raw land)
    is a follow-up once real rows land.

- **2026-11-17 (scrape scope pruned to the radius; KY and Ashe retired)**: The
  distance rule made 13 of 79 target counties unable to qualify, so scraping
  them was pure waste — every row archived downstream.
  - **Pruned from `config.py`:** NC 20 → 15 (alleghany, ashe, avery, burke,
    watauga) and NC_FORECLOSURE_COUNTIES 25 → 17 (also catawba, wilkes);
    TN 38 → 35 (carter, johnson, sullivan); **KY 5 → 0**.
    `QUALIFYING_COUNTIES` (which drives the Zillow county sweep) is 88 → **72**,
    so Zillow stops walking pages in 16 counties whose inventory always dies at
    the rule — Franklin NC alone is 355 mi out.
  - **Retired scrapers** (registration commented out in `run.py` with a revival
    recipe; modules and tests kept): **`ky_publicnotice`** — 87 KY rows in the
    DB, 0 active, each run costing a browser session plus a Turnstile solve per
    detail for a state that cannot qualify — and **`ashe_county`**, a
    single-county scraper for Ashe NC (216.3 mi). `govease` stays live: its
    county filter reads `TN_FORECLOSURE_COUNTIES`, so it now skips Sullivan
    rows on its own.
  - **Three hand copies of the NC list removed.** `kania_law`, `newspaper_notices`
    and `zls_nc` each carried a literal of the mountain set — and
    `newspaper_notices`' literal *shadowed* its own `NC_FORECLOSURE_COUNTIES`
    import, a different list. All three now derive from
    `config.NC_MOUNTAIN_COUNTIES`, so a scope change happens in one place.
  - **KY's edge case is recorded, not hidden**: Whitley (180.1) and Bell
    (180.9) miss 180 mi by less than a mile, so `RADIUS_MILES=181` would bring
    two KY counties back — `config.py` says exactly that next to the empty list.
  - Pins: `test_every_target_county_is_in_radius` fails if a pruned county is
    re-added without checking its USGS distance;
    `test_distance_prune_removed_the_far_counties` pins the removed set and its
    mileages; `test_ashe_county_retired` keeps the retirement honest. Fixtures
    that used out-of-scope counties (integration's Ashe rows, GovEase's and
    Foreclosure Tennessee's Sullivan rows) moved to in-scope ones, with the
    excluded case asserted too. Full suite **897 pass, 8 skipped**.

- **2026-11-17 (distance rule: within 180 mi of the office)**: The product rule
  is now **ground ≥ `MIN_ELEVATION` *and* ≤ 180 mi from 1690 Little Willeo Rd,
  Marietta GA 30068**. The county lists came from a loose "mountains within
  reach" notion that was never enforced, so parcels 250 miles away — Alleghany
  NC, Johnson TN — were sitting in the inventory.
  - **Measured from federal boundary geometry, not centroids.**
    `scraper/fetch_county_radius.py` pulls USGS The National Map Governmental
    Unit Boundaries (`carto.nationalmap.gov` govunits **layer 23**, county
    polygons) and writes `scraper/county_radius.json`: for all **587 counties**
    of the six states, the **nearest boundary point** and the centroid distance
    to the origin — **271 counties inside 180 mi**. It stores *distances, not
    verdicts*, so changing `RADIUS_MILES` re-evaluates everything without
    refetching. shapely/pyproj are not in the image, so containment is
    hand-rolled ray casting and the boundary minimum runs over segments
    densified to ~0.7 mi (polygons arrive simplified at 0.002 deg ≈ 0.14 mi).
  - **Boundary, never centre:** Cleveland NC's nearest ground is **170.9 mi**
    while its centre is **186.5** — a centre test would drop a county that
    holds land inside the circle. A county recorded `measured: false` had only
    its bounding box measured (the box was already past the search radius), so
    it can prove *out* but never *in*: above the radius the table was built for
    it returns `unknown` and the row is **kept**. A missing/unreadable table
    degrades to `unknown` too — an outage must never mass-archive.
  - `scraper/radius.py` judges a row by **its own coordinates** first
    (`parcel`); only pin-less rows fall back to the county (`county`). Wired
    into `run.run_scraper` after the elevation pass (a fresh GIS match is what
    supplies most coordinates), scoped to the run's new rows like the elevation
    hook. Env: `INVESTCLOSURE_RADIUS_MILES` (0 disables), `..._ORIGIN_LAT`,
    `..._ORIGIN_LON`.
  - **Live reap** (snapshot `data/backups/investclosure-pre-radius-20261117-114812.db`):
    **679 → 561 active**, **118 archived** — 97 by their own pin, 21 by "no pin
    and the county is entirely out", 0 undecidable. One audit row each
    (`archived_by='system'`), and a re-run finds 0 left. Reversal:
    `UPDATE properties SET status='active', archived_at=NULL, archive_reason=NULL
    WHERE archive_reason LIKE 'outside_radius%'`. Heaviest: Carter TN 23,
    Johnson TN 23, Sullivan TN 16, Washington TN 13 (a mixed county — every one
    of those 13 failed on its own pin). 39 of them also carried an earlier
    `below_min_elevation` archive that a re-sighting had resurrected — the
    `reconcile_archive` defect, still open.
  - **Repo bug found on the way:** `.gitignore` has a blanket `*.json`, so
    `county_radius.json` would never have been committed *and*
    `scraper/county_centroids.json` — Zillow's centroid guard, since 2026-10-20
    — **was already untracked**. Added `!scraper/*.json`: JSON under `scraper/`
    is runtime product data, and losing it to an ignore rule is the same class
    of failure as a missing `requirements.txt` line.
  - **DNS correction** (an earlier claim was wrong): `geonames.usgs.gov`
    resolves fine — it is the *service* that is gone; every path now redirects
    to `usgs.gov/us-board-on-geographic-names`, so it publishes no data.
    `services.nationalmap.gov` / `edc.usgs.gov` / `coams.usgs.gov` do have a
    DNS name but **zero A/AAAA records** (NOERROR/NODATA, Firefox `ENOTFOUND`),
    identically on host and container. The working USGS hosts are
    `carto.`/`elevation.`/`hydro.`/`epqs.nationalmap.gov`.
  - 35 tests in `tests/test_radius.py` (USGS figures pinned, boundary-vs-centre,
    unmeasured-county semantics, audited + reversible reap, missing table).
    `tests/test_integration.py`'s offline harness disables `RADIUS_MILES`: its
    fixtures carry no coordinates, so the rule would judge them by county, and
    that harness exists to prove ingestion. Full suite **892 pass, 8 skipped**.

- **2026-11-09 (multi-parcel tracts + NC address resolution fixed)**: "#2739's
  map points at the wrong parcel, and sometimes there is more than one."
  - **Root cause 1 — the address searches were querying the city.** Zillow
    stores the whole line ("0 Leon Barron Rd, Sylva, NC 28779") and
    `_normalize_address` keeps the **last three words**, so OneMap was searched
    for `SYLVA, NC 28779`: 232 of 241 active NC addresses were in that form and
    **436 of 447 had a NULL `parcel_number`**. New `street_only()` cuts
    city/state/ZIP + unit tails ("64 Riverview Rd #64" → "64 Riverview Rd");
    `_gap_variant()` adds a `%`-joined copy because the rolls pad their situs
    fields ("2820   LAUREL PARK  HWY").
  - **Root cause 2 — placeholder house numbers anchored the guard.** `0`, `00`,
    `000A`, `TBD`, `LOT 6`, `NULLD` and Zillow's nine-fillers (`9999`, `99999`,
    `999999`) are not situs numbers; 170 active NC rows carry them.
    `has_house_number()` now returns False for all of them (and for
    street-name-first addresses), and `strip_placeholder_house()` keeps the
    token out of the LIKE pattern.
  - **Multi-parcel tracts**: `search_owner_parcels_in_nc1map()` groups the
    parcels on a street by `ownname` and requires the **group total** to match
    the listing acreage (±12%) — #2739's 26.02 ac resolves to
    **7528-56-9321 (23.0 ac) + 7528-56-9996 (3.02 ac)**, both GUFFEY. Zillow's
    coordinates had landed in the neighbour 7528-46-9510 (ELDERS, 5.5 ac),
    which is why the map looked wrong. New `properties.parcel_numbers`
    (comma list, primary-first) holds every PIN while `parcel_number` keeps the
    primary; `gis_viewer.html` splits the `parcel` param, highlights the union
    and shows "N Parcels (≈ X ac total)"; the detail page shows
    "Parcel Numbers (N)". `backfill_links` preserves and rebuilds them (and no
    longer writes a comma list into `parcel_number`). `enrich_properties`
    gained `ids=[...]` to re-enrich named rows.
  - Measured on 22 previously-unresolvable NC rows: **1 → 11 hits**, each
    acreage-checked (no neighbour bindings). 27 tests in
    `tests/test_multi_parcel.py`; full suite 799 pass, 8 skipped. Verified live
    through camoufox: `/property/2739` lists both PINs and its embedded map
    draws both polygons ("2 Parcels (≈ 26.02 ac total)").
  - **Also today**: an unattended `python3 -m scraper.backfill_elevation`
    (writes + archives, no `--dry-run`) measured the active inventory and
    archived **1,759 rows below 1,700 ft** at 12:11:40 — active went 2,667 →
    901 (AL 68 · GA 73 · KY 4 · NC 257 · SC 27 · TN 472). The reap is a soft
    delete tagged `archive_reason='below_min_elevation (1700 ft)'` (plus one
    audit row each), so `UPDATE properties SET status='active', archived_at=NULL,
    archive_reason=NULL WHERE archive_reason LIKE 'below_min_elevation%'`
    reverses it. Snapshot: `data/backups/investclosure-pre-elevation-*.db`
    (taken seconds after the reap).

- **2026-11-08 (HOA yes, no fee listed)**: the detail page's **"Community &
  HOA" card** prints `Has HOA: Yes` even when no fee figure exists — what a
  browser user sees as "HOA yes". It is fed by GraphQL POSTs that answer
  **403 on every automated call** (measured: `ForSaleNonPriorityQuery` + 11
  other ops, 24/24 on a listing whose card renders for humans), and the SSR
  HTML carries zero HOA keys when the amount is missing — the card is
  unreadable from the scraper. Implemented instead:
  - `zillow.hoa_affirmed_in_description()` — the agent's description (which
    rides the SSR payload) must ASSERT an HOA/POA exists ("active HOA",
    "HOA Website", "There is a HOA", "part of an HOA", "community POA",
    "extremely low HOA"); denials (`no`/`NOo HOA`, "no covenants … or HOA
    fees"), dissolved/waived HOAs, "Ditch the HOA rules" marketing and
    "Buyer to verify … HOA" hedges are vetoed — uncertain presence KEEPS
    the row. Verified 16/16 against live descriptions (7 affirm / 9 keep).
  - `extract_hoa(html, rendered)` also parses the card **when it happens to
    render** (`Has HOA: Yes/No`, `HOA fee: $X annually`; card No beats an
    affirming description); `fetch_hoa` scrolls briefly to try.
  - `zillow.hoa_declared()` extends the search-payload skip guard to a
    `hoaFee: "Yes"` flag (no search payload carries one today —
    future-proofing so a declared HOA is skipped the moment one appears).
  - Sweep `--rejudge` re-fetches every active row whose verdict predates
    the `hoa_present` checkpoint field; `--archive` removes both fee and
    presence rows (`verdict_reason()`, reason
    `hoa_fee: HOA yes — no fee amount listed (zillow detail, description)`).
    Archived rows are never revived by `_upsert_property` re-sightings, and
    a home re-listed under a fresh zpid re-enters the sweep queue. First
    full re-judge (2,523 rows) runs detached via
    `scraper/tmp/hoa_finish3.sh` (waits for the cron zillow run; pauses are
    automatic via `wait_for_sweep`).
  - 17 new tests (`TestHoaAffirmedInDescription`, `TestExtractHoaPresence`,
    `TestHoaDeclaredGuard`, `TestVerdictReason`); full suite 751 pass,
    8 skipped.
- **2026-11-07 (zillow: ignore HOA properties)**: Zillow's **county search
  page does not publish HOA data** (verified: zero HOA keys across 205
  listings in 5 counties), so an HOA filter has to be applied by Zillow
  itself or by fetching every detail page (where the fee *does* exist as
  `monthlyHoaFee` / `$301/mo HOA` — ~30 s per row, unworkable for the whole
  inventory).
  - `build_paged_county_url()` now uses the **modern county page** —
    `/<county>-county-<state>/[N_p/]?searchQueryState=…` — with
    `"hoa": {"min": 0, "max": 0}` and
    `"includeHomesWithNoHoaData": {"value": true}`. That drops listings that
    *declare* a fee while keeping the many mountain parcels whose HOA data
    is simply unknown.
  - **Do not use the friendly `/no-hoa-fees/` path**: it sets
    `includeHomesWithNoHoaData: false`, which discards unknown-HOA listings
    too (Buncombe ≤$250k: 91 rows vs 303 with them kept). Inserting
    `no-hoa-fees` into the legacy `/homes/for_sale/…` path is worse — Zillow
    reads the segment as a location (live: `buncombe-county-nc/no-hoa-fees`
    served **Marietta, GA**).
  - The modern page **does** honour `?searchQueryState=` and `N_p/`
    pagination (contrary to the 2026-11-03 note, which was measured on the
    `/homes/…` form): price + HOA filters and pages return disjoint results.
    `exclude_hoa=False` builds the old unfiltered URL for diagnostics.
  - Live: Macon NC ≤$250k returns **211** raw listings instead of 485
    (24 qualifying, 6 pages, no bot page); Buncombe goes 552 → 303. Sample
    qualifying detail pages carry no HOA fee. `hoa_fee()` also skips a row
    if the search payload ever starts carrying a positive fee.
  - **Existing DB rows are untouched by the filter itself**: only detail pages
    expose a fee, so the pre-filter inventory is handled by
    `scraper/zillow_hoa_sweep.py` (see below).
  - 33 tests in `tests/test_zillow.py` (URL state shape, pagination state,
    `hoa_fee` parsing, payload-level skip); full suite 708 pass, 8 skipped.
  - **Backfill sweep** (`scraper/zillow_hoa_sweep.py`): opens all 3,230 active
    Zillow detail pages once (~6 s each, ~5-6 h; the sweep pauses while a cron
    zillow run holds a `scrape_runs` row open) and reads the fee from three
    signals — `property.monthlyHoaFee` (USD/month), `resoFacts.hoaFeeTotal`
    (`"$250 annually"`, `"$450 monthly"`), else an explicit fee sentence in
    the description (`HOA Fee is $330 per year`). The rendered fact card is
    **not** usable: its "HOA fees" accordion prints `$0` on every listing.
    Verdicts checkpoint to `scraper/tmp/zillow_hoa_sweep.jsonl`; `--archive`
    replays them through `db.archive_property()` (`archived_by='system'`,
    `archive_reason='hoa_fee: $37.5/yr ($450 annually) …'`) so the sweep and
    the data change can be reviewed separately. Calibration on 13 known rows
    (9 with a fee, 4 clean) was 13/13.
  - **Description parsing gotchas** (live, 2026-11-07): a bare integer is not
    a fee — "HOA fees but if divided into 3" and "less than 10 minutes to the
    lake" matched before the amount was required to carry a `$`; the amount
    must also be read from the captured figure onward, not the whole match
    span. `/year`, `/yr`, `a year`, `annual` count as annual periods, and an
    unstated figure ≥ $100 in prose is read as annual ("HOA dues are $425" =
    $35/mo, matching the payload). `monthlyHoaFee` is never re-interpreted.
  - 17 tests in `tests/test_zillow_hoa.py` (`parse_hoa_total` units/zeros,
    description forms and vetoes, payload precedence); full suite 725 pass,
    8 skipped.


- **2026-11-07 (NC building-detection pass)**: Answered "which NULL-bed/bath
  NC Zillow rows actually have a house" (898 of 903 active NC rows harvested;
  per-property tiers + evidence live in `reports/nc_building_review.md`,
  regenerated by `python3 scraper/tmp/make_report.py`).
  - **`scraper/building_detect.py`** — sentence-aware presence/vacancy
    classifier over listing descriptions + SSR facts. Presence collectors
    (gap/with-anchor, sits, inclusion "included in the sale…", interior-room,
    manufactured-home, as-is, spatial, remains) each veto future/marketing
    wording (`_future_veto` = dream verbs BEFORE the anchor only), amenity
    context (clubhouse/resort "fireplace"), cross-listing/MLS# copy, road
    names ("Goat House **Way**"), septic-sizing sentences ("4-bedroom
    permit"), and removal wording ("demolished", "move them off"). Vacant
    vocabulary (building site/pad, "ready to build", perk) forces
    no_building. Calibrated against 5 GA ground-truth rows + 40 hand-audited
    NC TPs/46 FPs; 66 tests in `tests/test_building_detect.py`.
  - **`scraper/nc_building_harvest.py`** — one-off Zillow detail-page
    harvester (fresh Camoufox profile per listing, resume via
    `scraper/tmp/nc_building_harvest.jsonl`, description backfill to SQLite,
    ≤6 photos/listing to `scraper/tmp/nc_building_photos/` for the vision
    pass). Ambiguous rows were photo-adjudicated by vision agents writing
    `scraper/tmp/nc_building_vision/{id}.json`; photo "building" verdicts
    override text verdicts in the report; "unsure" rows corroborated against
    OneMap land use (`scraper/tmp/nc_unsure_useland.py`).
  - **`nc_gis_lookup.py`**: every `outFields` list now requests
    `parusecd2,parusedsc2` (with `parusecode/parusedesc` fallback) —
    `land_use` was silently never populated before because the queries never
    asked for the fields. County land use is still empty for some counties
    (e.g. McDowell): "?" in the report is missing county data, not a failed
    lookup.
  - **Finding (non-Zillow NC notice rows)**: "residence/improvements" hits
    in foreclosure-notice text are boilerplate (FinCEN RRE clause,
    G.S. 45-21.17C, HUD language) and assert nothing about a dwelling —
    notice rows must be judged by OneMap land use, not notice wording.

- **2026-11-06 (NC LiDAR basemap + NC OneMap TLS outage)**: Two connected
  changes.
  - **The viewer now opens NC rows on the state's own LiDAR hillshade.**
    NC OneMap publishes `Elevation/DEM03` (3.125 US-survey-ft ≈ 0.95 m
    statewide LiDAR DEM) with `_hillshade`, `_shaded_relief`, `_slope`,
    `_aspect`, `_visual` siblings and 1/2/4/20/100-ft contour rasters. The
    grayscale `DEM03_hillshade` reads far better under parcel lines and the
    water overlay than the tinted `_shaded_relief`, so it is the default for
    NC (`DEFAULT_BASE = service ? "lidar_nc" : "lidar"`); a fifth
    "LiDAR NC" button switches back and other states keep 3DEP.
  - **It is re-tiled, not drawn by `ImageryLayer`.** DEM03 is dynamic-only
    (no tile cache). The SDK stitched it as one stretched image with no-data
    wedges even though a full-viewport `exportImage` of the same bbox is
    clean, so `server.gis_lidar_tile()` (`/gis/lidar/<z>/<x>/<y>.png`) turns
    XYZ coordinates into a Web-Mercator bbox, exports one 256 px PNG per tile
    and caches it (in-process LRU + `max-age=86400`). Verified live on
    Haywood parcel 8711-00-6993: crisp relief across the viewport, polygon
    located and highlighted, water overlay drawn, buttons/persistence work.
  - **Why the outage surfaced**: `services.nconemap.gov` presents a DigiCert
    cert for `CN=services.gis.nc.gov` that expired **2026-11-05 23:59:59Z**;
    both hostnames serve it, so the newer name is no escape. This broke the
    dashboard parcel layer, the NC ortho basemap and all NC acreage/parcel
    enrichment at once. New `scraper/nconemap_net.py` is now the single HTTP
    path for NC OneMap (`server.gis_proxy`, `server.gis_lidar_tile`,
    `nc_gis_lookup._nc1map_query`): a certificate error retries once
    unverified, that verdict is cached for `REPROBE_SECONDS = 600` (a doomed
    handshake per tile otherwise doubled every map request), and a later
    verified response drops the fallback by itself. `NCONEMAP_TLS_STRICT=1`
    disables the fallback. Live: layer metadata 200, `by_parcel` returns
    1.0 ac / owner / address, sample tiles 0.3–1.9 s cold and 93 ms cached.
  - The loader changed shape: `gis_proxy` now accepts GET/POST/HEAD/OPTIONS
    and serves `Cache-Control: public, max-age=3600` for images.
  - 26 tests in `tests/test_gis_links.py` (XYZ bbox math validated against an
    independent slippy-map computation, out-of-range 404s, non-image 502,
    tile caching, viewer markup, TLS fallback/strict/renewal); full suite 701
    pass, 8 skipped.

- **2026-11-05 (dashboard: per-board, per-tab filters and sorting)**: County /
  acreage / sort controls moved **inside** each (state, category) tab and the
  query restructured to match. The old dashboard ran ONE `LIMIT 1000` query for
  every state and tab and bucketed the rows in Python, so a big `re` tab in one
  state ate the window: Tennessee's 1,733 zillow rows left NC — **975 active
  properties** — showing 3 tax / 14 mtg / 4 re tiles, and 1/1/4 with an acreage
  filter. Now `landing()` runs one query per pane (`_pane_where` +
  `DASHBOARD_PANE_LIMIT`), each with its own county/acreage/sort params
  (`county_mtg`, `min_acres_re`, `sort_re`, …), its own tab count, and its own
  county list (`_counties_for`); a state switch navigates (`?st=TN`, carrying
  the sort choices), a category switch stays client-side.
  - Bare `county`/`min_acres`/`max_acres`/`sort` still filter every tab (older
    links work); a legacy `STATE|county` value applies only to the board it names.
  - `_category_clause()` is the SQL mirror of `property_category()`, asserted
    row-by-row in `tests/test_dashboard_panes.py` (9 pane tests).
  - **Tab JS gotcha**: `[data-tab-group]` restored the last choice from
    localStorage, overriding the server's pane — a stale stored "Tax" hid the
    900-row Re tab. Category/vertical bars now set `data-tab-persist="off"`
    (keep the server's pane) and the category bar `data-tab-url="on"` (mirror
    the choice into `?cat=` so a refresh keeps it).
  - **Template cache gotcha** (cost an hour of debugging): Flask caches Jinja
    templates when debug is off, so template edits do not appear until
    `podman restart investclosure` — the same reason as the `--cron` note below.
- **2026-11-05 (Zillow: descriptions harvested, parcels are unobtainable)**: The
  detail-page harvest now reads only the SSR `__NEXT_DATA__` blob and skips
  rows whose DB record already has text (`run.py` skip-set is description OR
  parcel); `ZILLOW_DETAIL_LIMIT` (default 150) caps each run. Live probe:
  **6/6 descriptions** harvested. Parcel numbers, though, are a dead end —
  Zillow renders them from a client-side GraphQL POST that answers **403 on
  every call** for an automated session (measured 31/31 and 24/24 across NC/TN
  listings) and the rendered Facts card shows no Tax ID row, so
  `_fetch_detail` no longer scrolls waiting for it (~9s per listing saved) and
  the `DETAIL_SCROLL_*` constants are gone. NC rows get parcel + acreage from
  the OneMap **address** lookup in the post-run enrichment instead.
  - **Real bug fixed on the way**: `_upsert_property` wrote
    `description = ?` unconditionally, so every re-sighting (the county search
    payload carries no description) would have wiped the harvested text. It now
    follows the bed/bath rule — an absent value never clobbers a known one.
- **2026-11-05 (detail view: map and listing side by side on desktop)**: When a
  row has both a map and a source, `.prop-details` gains `prop-map-source` and
  the map pane spans 7/12 columns with the source in a bordered
  `.prop-source-frame` beside it, both at `min(66vh, 660px)`; long notices
  scroll inside the frame. Zillow sends `X-Frame-Options: DENY` + CSP
  `frame-ancestors none`, so the listing **cannot** be embedded — the tile says
  so and opens the listing in a new tab while the map stays on screen.
- **2026-11-05 (GIS viewer: LiDAR basemaps, water overlay, card GIS buttons)**:
  See "GIS Integration" above — four basemaps with LiDAR relief as the default,
  a USGS NHD water overlay, and every dashboard card's GIS button now wired to
  `gis_link`. The NC ortho rendered blank until the tile template was made
  absolute (`location.origin`): `WebTileLayer` turns a root-relative template
  into `https://null/oxy/…`, so the bug was invisible except as an empty map.
  Verified live in Camoufox by observing DOM state and tile responses
  (`page.evaluate` runs in an isolated world there, so page globals such as
  `require` are not readable from tests).
- **2026-11-05 (GA mortgage notices no longer dropped)**: `ga_publicnotice`'s
  per-parcel splitter only understood the bundled tax-sale shape
  (`File #: N Map/Parcel Number: X ... Defendant`). GA mortgage /
  security-deed "Notice of Sale Under Power" notices name one property and
  never use that shape, so they fell through `_PARCEL_SPLIT_RE` and were
  discarded as "No parcels parsed" — live 2026-10-27 that was **11 of 12 GA
  mountain-county candidates per run**, making the scraper look quiet while
  real sales were being thrown away. Fix:
  - **New `_parse_single_parcel()` fallback** (called from `_parse_parcels()`
    when no bundled blocks match). Row key is the labeled parcel number
    (`Tax Parcel ID`, `APN`, `PIN`, `Tax Map & Parcel`, `Parcel No.`, …) →
    else a street-address slug → else the notice key:
    `<county>:<parcel>`, `<county>:addr:<slug>`, `<county>:notice:<sp_case|pk>`.
    Duplicate postings of one property collapse; address-less notices still
    get a row instead of being dropped.
  - **Shared `_make_property()` row builder** for bundled and single notices,
    so GIS/Maps links are built at extraction time in one place (Telegram
    alerts carry them).
  - **Sale-date correctness**: the auction date is now taken only from a
    window around sale language (`hours of sale`, `public outcry`,
    `will sell`, `tax sale`, …) and accepts numeric `12/1/2026`; the old bare
    month-date search reported the security-deed / plat / recording date
    (live: 1998-05-19 and 2018 plat dates). `first Tuesday in November, 2026`
    now tolerates the comma.
  - **Address parsing**: suffix list widened for mortgage-notice street types
    (`Overlook`, `Ridge`, `Cove`, `Hollow`, `Gap`, `Creek`, …) and alias
    chains (`nka/aka/fka`) trimmed. Acreage accepts the `being X acres`
    phrasing. A `dropped_no_key` raw-log decision was added.
  - Live verified from the raw JSONL logs (2026-11-03 → 11-05, ~9 unique
    mortgage notices/run, all `kept_mortgage`) and DB rows keyed
    `lumpkin:addr:2768-damascus-church-rd`, `union:notice:9439537`,
    `white:addr:62-eli-knobb-road`, `lumpkin:059-029`; all auction dates are
    now plausible. 11 new tests in
    `TestGAPublicNoticeSinglePropertyNotices` (`tests/test_scraper.py`).
  - **Known gap (not fixed here)**: `_CONTAINING_ACRES_RE` still misses
    `contains 1.07 Acres` and leading-dot decimals (`containing .878 acre`),
    so a few live rows keep `acres=NULL` (2768 Damascus Church Rd, 62 Eli
    Knobb Road). Single-property notices also collapse to one row when the
    notice bundles several properties without the `File #... Defendant`
    shape, and the single path trusts the grid county instead of the county
    named in the notice body.

- **2026-11-05 (desktop detail view: details + map + source at once)**: The
  property detail page hid the map and source behind tabs, so a desktop user
  had to click through panes to see one property. The page now keeps the tabs
  for narrow screens but at `@media (min-width: 1100px)` hides the tab bar and
  lays every pane out in a `repeat(auto-fit, minmax(320px, 1fr))` grid, so
  details, map and source are visible together. Each pane gained a visible
  `<h2 class="prop-pane-title">` on desktop (tabs supply the label below the
  breakpoint) and a `has-content` class so empty panes (no source, no related)
  are not rendered as blank columns; the Overview "Maps & Links" list is
  dropped on desktop because the Maps pane duplicates it.
  - **Inline map** is an `<iframe>` of the hosted same-origin viewer only
    (`static/gis_viewer.html`), with "Open full map" underneath and the
    existing Maps & GIS link list below it. New
    `server._detail_map_embed_url(prop)` returns the stored
    `/static/gis_viewer.html` link, or builds one from coordinates/parcel for
    NC rows whose enrichment never produced a `gis_url` (most Zillow rows), so
    they get a map too. GA qPublic / TN TPAD links are third-party pages that
    block framing, so those rows keep the link list with no iframe.
  - `static/gis_viewer.html` now always drops the center marker: previously a
    coordinate-only link (no parcel) rendered no marker at all, leaving the
    embedded map empty of the property; the marker popup reads "Property
    location" when no PIN is supplied.
  - Live verified: `/property/1027` (Zillow, no `gis_url` → on-the-fly viewer
    from coords) and `/property/596` (stored viewer link) embed the map;
    `/property/476` (TNMap) renders no iframe and keeps its TNMap link. The
    `/gis/proxy` layer metadata endpoint still resolves through the embedded
    viewer. Tests: 2 in `tests/test_scraper.py::TestServerFlask`
    (embedded NC map + desktop pane markup, TN no-iframe); full suite 581 pass.

- **2026-11-05 (beds/baths on property cards)**: Zillow search payloads carry
  `hdpData.homeInfo.bedrooms` / `bathrooms` for improved properties (land
  listings omit them), but the scraper discarded both. Added `bedrooms`
  INTEGER + `bathrooms` REAL columns (`properties` schema + incremental
  migration), parsed via `zillow.bed_bath_counts()` (non-positive/nonsense
  values become NULL), persisted through `insert_property()` /
  `_upsert_property()` (a later land-style re-sighting never clobbers a known
  value), and rendered conditionally as `3 bd / 2.5 ba` on landing tiles,
  search list rows, and the property detail Overview. A new `fmt_num` Jinja
  filter drops trailing `.0` (2.0 → 2, 2.5 → 2.5). Rows with no bed/bath
  payload render nothing — no "N/A"/"0 bd" placeholders. Existing rows stay
  NULL until the next zillow sweep refreshes them (156 of 3,362 active rows
  are improved types; the rest are land). Tests: parse/absence + upsert
  no-clobber + dashboard render (572 pass).

- **2026-11-03 (zillow pagination — 26x more inventory + acreage-required
  policy)**: Zillow's county search renders only **41 listings per page**, and
  the scraper read page 1 only. Macon NC alone has 20 pages, so qualifying
  inventory ordered onto later pages was invisible — e.g. **491 Otter
  Mountain Rd** ($235k / 20.75ac) sits on filtered page 12 and was never
  harvested. Fixes:
  - **Legacy `for_sale` URL form is the only one that filters *and*
    paginates**: `/homes/for_sale/<county>-county-<state>/0-<maxprice>_price/<n>_p/`
    (`build_paged_county_url()`). **Superseded 2026-11-07** — the modern
    `/<county>-county-<state>/` page does honour `?searchQueryState=`
    (price + HOA + `N_p/` pages); the legacy form cannot express an HOA
    filter. Verified by probe: the modern
    `/homes/<county>-county-<state>/` page always renders 41 listings with
    `filterState: null` and honours neither `?searchQueryState=` nor the
    price path segments; the legacy form applies the price cap server-side
    (price range 17,000–250,000) and `/N_p/` pages *that* filtered set. No
    URL **acreage** token works (`5-1000_acres` / `5-_acres` both ignored),
    so acreage bounds stay local in `parse_listings()`.
  - **Fresh Camoufox profile per page.** Zillow walls a session's second
    same-origin navigation ("Access to this page has been denied"), and
    clicking "Next page" does not paginate (SPA intercept, list unchanged).
    A `goto` to `/N_p/` in a new profile works every time.
  - **Stop rules** (`_scrape_county()`): empty/absent payload, a page with
    no new zpids (offset ignored → repeat), a **short page (<41 = last
    page)**, or `MAX_PAGES_PER_COUNTY = 20`. The pager markup is
    client-rendered, so "Last page" links can't be trusted from SSR HTML
    (page 1 has no pager at all, page 2 claims `last_page=2`).
  - **Acreage is now required** (`parse_listings()` skips `acres is None`):
    a 5-acre minimum can't be verified without a lot size, and pagination
    surfaced 1,244 unverifiable NULL-acre rows in one run.
    `enforce_thresholds()` reaps `acres IS NULL` too and now writes
    `archived_at` / `archived_by='system'` / `archive_reason='threshold_reap'`
    so the reap shows in dashboard History. Live: **1,243 NULL-acre actives
    archived → 3,275 active zillow rows**, all with known acreage in
    5–1000ac and ≤$250k.
  - **Enrichment scoped to this run's new rows.**
    `enrich_properties(source, status, min_id)` adds `AND id > ?`; `run.py`
    captures `before_max_id` before the insert loop and passes it. Each NC
    OneMap lookup costs ~10s, so a 4,208-row run under the old unscoped call
    finished the scrape in 96 min then stalled for 2h having linked 12 rows
    (4,240 still unlinked). `--enrich` still does the full backlog.
  - Live run #1107 (full 88-county sweep): **found=4,604, new=4,208,
    dups=396** (vs 177 found pre-pagination — ~26x), one Macon NC county
    walking 12 pages / 488 raw / 63 qualifying. 491 Otter Mountain Rd is
    row **#2801**, active. 21 tests in `tests/test_zillow.py`; full suite
    568 pass.

- **2026-10-27 (UI density pass + zls_nc grid fix)**: Two follow-ups from the
  scraper health audit.
  - **zls_nc page-size regression fixed.** The DevExpress Blazor grid's
    page-size choices now render as plain `<li>` elements (no
    `role="option"`), so `get_by_role("option", name="All")` matched nothing
    and the scraper silently parsed only page 1 (11 rows, was 241). New
    `_set_page_size()` matches the visible `<li>` by exact text
    (All → 100 → 50) and a next-page walk was added as a fallback
    (`button[aria-label="Next page"]`, max 50 pages, no-op detection), plus
    an explicit `wait_for` on the grid table instead of a fixed sleep
    (consent → grid hydration raced the old 5s sleep and intermittently
    read as "no data grid found"). Verified live: 202 rows parsed in one
    page. **Note**: ZLS currently posts no mountain-county inventory at all
    (all 202 listings are piedmont/eastern NC — Guilford, Scotland,
    Cabarrus, Forsyth, …), so `found=0` for zls_nc is legitimate until they
    list a mountain county again; the pager fix means those rows will now be
    seen when they appear.
  - **Dashboard density pass** ("too much white space — this is a data
    app"): global tightening of `style.css` (body line-height 1.6 → 1.45,
    content/topbar/sidebar/tab/table/card paddings, 300px → 225px tile
    min-width, 0.45rem tile gaps, list rows 1rem → 0.28rem padding, smaller
    action buttons). Tiles are now flex columns so action rows bottom-align
    (ragged card bottoms gone) and `Map` no longer wraps. The property
    detail page switched from a single 800px column to a
    `repeat(auto-fill, minmax(300px, 1fr))` grid on the active tab pane —
    all Overview data (Location/Maps/IDs/Info/Sale/Timeline) fits in four
    columns with no scrolling. Sidebar "By Source" now renders as one
    compact row per source instead of a joined tuple repr.
- **2026-10-23 (rebrand to "Mountains" + beach vertical scaffold)**: The
  dashboard is now **multi-vertical** and branded **Mountains**.
  - **Branding-only rename** InvestClosure → **Mountains**: page `<title>`s
    (base/landing/properties/new/admin), sidebar brand (icon ⛰️ + word),
    footer, the GIS viewer title/header (`static/gis_viewer.html`), and the
    HTTP Basic Auth realm (`Basic realm="Mountains"`). **Nothing internal
    changed** — container/service `investclosure`, DB `investclosure.db`,
    `INVESTCLOSURE_*` env, and the `templates/investclosure/` +
    `static/investclosure/` dirs all stay (zero prod/data risk).
  - **New `VERTICALS` registry** in `config.py` (`mountains`=active,
    `beach`=stub) + `DEFAULT_VERTICAL`. `property_vertical()` in `server.py`
    derives a row's vertical (mirrors `property_category()`; source-based via
    `BEACH_SOURCES`, empty for now, so every current row is `mountains`).
    `landing()` now groups vertical→state→category and passes ordered vertical
    metadata; `landing.html` gained a **mountains|beach tab bar** above the
    state tabs (reuses the existing nested `[data-tab-group]` tab JS — no JS
    change) with beach rendering a "coming soon" stub. CSS: `.tabs-vertical` /
    `.tab-soon` / `.muted` in `style.css`.
  - **Deferred (next pass, not built):** the beach/lake-front **water-county
    map**, the **minimum-distance-to-water** rule (+ `MIN_DISTANCE_TO_WATER`
    and a water GIS source: coastline + lake polygons), and any `properties`
    schema additions (`water_type`, `distance_to_water_m`). Beach scrapers
    register in `BEACH_SOURCES` when they land. 4 tests in
    `TestVerticals` (`tests/test_tax_mtg_tabs.py`); full suite 531 pass.

- **2026-10-22 (newspaper HOA-lien fix + cross-scraper type/address audit)**:
  Property **#827** (Sylva Herald, source `newspaper_notices`) was on the Tax
  tab, had no address, and no enrichment. Root causes + fixes:
  - **Surviving-lien boilerplate was a tax signal**: every NC power-of-sale
    notice recites "subject to all prior sales and releases and to all deeds
    of trust, liens, unpaid taxes...matters of record, if any" — the
    "unpaid taxes" there lists liens that SURVIVE the sale. The HOA
    assessment-lien notice (#827 River Run II Townhouse Association) had no
    other signal, and that aside alone flipped it to tax. Fix in
    `newspaper_notices.py` + `publicnotice_base.py` (`SURVIVING_LIEN_BOILERPLATE_RE`)
    + `nc_publicnotice.py` strong-tax tiebreak.
  - **HOA/condo/POA assessment-lien foreclosures** (`_HOA_ENTITY_RE` +
    `_HOA_LIEN_RE`, entity signal AND dues/lien signal) are private lien
    sales: routed to the **Mtg** tab, never Tax (strong tax language still
    wins the other way). `45-21` added to `_MORTGAGE_SALE_RE` (NC
    power-of-sale statute cited in the notice).
  - **Dual-signal notices no longer silently dropped** in NC/TN/GA shared
    classifiers: mortgage-machinery + weak tax aside → mortgage (Mtg),
    mortgage+STRONG_TAX → tax; the previously dead `STRONG_TAX_FC_PATTERNS`
    is now the tiebreaker (bare `tax sale` removed from the strong list —
    too weak as a tiebreaker). NC got a matching `_STRONG_TAX_RE`
    (`_classify_nc_notice` policy tests updated).
  - **Address extraction wired into all five BLOX/AdPerfect newspaper
    sub-scrapers** (previously hardcoded `address=None`; Gannett API path was
    the only one extracting). New `extract_newspaper_address()` returns
    (street, city, zip), supports "Property address: 232 River Run, Unit
    1903, Sapphire, NC 28774" (one-line BLOX bodies capture to the state
    token; road words can't become city), splits city/zip, and
    `_extract_auction_date` now supplies the real sale date instead of the
    publication date. `scraper/backfill_newspaper.py` re-derives type,
    address/city/zip and auction date from `raw_source_text` for existing
    rows (live: 2 reclassified #57/#827 → Mtg, #827 address Sapphire/28774,
    sale date 2026-10-29), then enrichment picks rows up (OneMap address
    path). GA: `_GA_PARCEL_ADDR_RE` also accepts "Property address:".
  - **kgis_enrich wired into `run.py`** post-run (Knox TN rows — TNMap
    statewide layer has zero Knox parcels; KGIS was manual-only).
  - Cross-scraper audit findings NOT changed (open, by design or larger
    effort): trustee scrapers assert type from source identity (no per-notice
    classifier — a firm posting a tax sale would Mtg-tab silently); rlselaw
    rows never enrich acres (no parcel; GA enrichment is parcel-only);
    SC/AL rows have no parcel service so never acres/viewer links; GA
    fannin/union lack qPublic app IDs (generic qPublic link only);
    haywood embeds the bid title in the description (a "deed of trust"
    title could flip its tab); kania/zls price code OK (verified dollars).
    Full suite 526 pass (container tests/ is image-copied, not volume —
    `podman cp tests investclosure:/app/` before running).

- **2026-10-22 (AL + KY public-notice scrapers went live)**: Two new
  foreclosure sources over the two *other* state legal-notice platforms:
  - **`al_publicnotice`** (alabamapublicnotices.com — same IPA/ASP.NET
    WebForms backend as NC/TN/GA): 5 target counties
    (`AL_FORECLOSURE_COUNTIES`: blount, cherokee, cleburne, dekalb,
    talladega), categories looped fresh per iteration
    (**a category pivot needs a FRESH page load** — the 2nd
    `ddlPopularSearches` category searched empty without it), per-county
    checkbox search shares `_set_county_filter`/`_submit_county_search` with
    the publicnotice base. Turnstile detail gate solves in-browser (live
    verified; 2captcha fallback configured). On-page OCR hyphen-splits words
    (`MORT-GAGE FORECLOS-URE`), so classification runs on both raw and
    hyphen-stripped copies — but the **hyphen-stripper fuses statutory cites
    ("40-10-180" → "4010180")**, so patterns must also run on the raw copy.
    **Site-footer trap**: every detail page ends "...in accordance with the
    Code of Alabama..." → the bare "code of alabama" tax template would
    flip EVERY notice to tax_foreclosure; tax signals are strictly the
    AL statutory set (`tax collecting official / delinquent tax / section
    40-10 / tax sale / tax lien / tax redemption`), and the shared
    TN/GA `TAX_FC_PATTERNS` are NOT used. "Delinquent Taxes" category is
    **seasonal** (empty grid verified 2026-10-22; AL tax-foreclosure
    notices publish in the spring window) — empty is not an error.
  - **`ky_publicnotice`** (kypublicnotice.com — **NOT** WebForms: Newz
    Group CodeIgniter app): plain POST search
    (`select[name="counties"]`, hidden `page` offset), 5 target counties
    (`KY_FORECLOSURE_COUNTIES`: bell, harlan, knox, perry, whitley), each
    notice = a full newspaper-page PDF (`/KYLegals/<year>/<file>`, text
    layer) whose columns interleave unrelated blocks. Classification is
    therefore **anchored to the strongest sale marker** (Master
    Commissioner's sale / judgment+order of sale...) with a ±700-char
    window; addresses/parcels/dates extract only inside the window.
    **Trap**: the Master Commissioner's own page cites "right of
    redemption ... pursuant to KRS 426.530" and a "Commonwealth of
    Kentucky" caption even on plain mortgage sales — bare those patterns
    flip mortgage → tax; KY tax signals are limited to `delinquent tax(es)
    / department of revenue / revenue cabinet / KRS 134 / ...`.
  - Both scrapers store full notice text as `raw_source_text` and attach
    **Google-Maps links only** (no parcel service in either state — AL/SC
    link policy). Both register in `run.py` `SCRAPER_MODULES` and the
    `run_scraper` per-name branch list; delay ranges (1.5–3.0s) set in
    `config.DELAY_RANGES`.
  - **Shared-regex fix flowing to TN/GA too**: `publicnotice_base.ADDRESS_RE`
    needed **word-boundary-hardened suffix alternation** — the old pattern
    matched suffixes mid-word ("order of sale" captured "00 and an ord"),
    which live proved on interleaved KY newspaper columns; directionals and
    a trailing house number were also added ("Highway 421 South", "Old
    Highway 5"). AL additionally extracts addresses from labeled clauses
    ONLY (`commonly known as` etc.) — metes-and-bounds notices yield NULL
    addresses instead of junk ("1 and 2 of Blackstone Estates", "1944 and
    which plat is record" were live captures); NC's CKA flow is the model.
  - 25 new tests in `tests/test_al_ky_publicnotice.py` (classification
    hyphen/footer/KRS traps, grid skips for bid/Domestic-Relations ads,
    anchor-window address/parcel/date extraction, county sets); full suite
    488 pass. Live runs: AL 34 found (24 mortgage + grid-skipped:: 8) then
    re-verified; KY 8 pages → 1 qualifying Master-Commissioner page.

- **2026-10-20 (Zillow imported from the legacy realestate app)**: Audited
  `~/src/realestate` (the pre-investclosure app) to find the best-performing
  source: **zillow** (76 runs, 5,506 found, 57 qualifying listings/run —
  vs townandmountain 24, landhub 2, and 0 for landwatch/morocks/arg/
  brrealty/wardandward/mls; the old DB itself was empty because its
  `run.py` passed an unsupported `taxnet_url` kwarg to `insert_property`,
  788 TypeErrors in the log). Ported as `scraper/zillow.py`: same
  `__NEXT_DATA__` parsing, but fetching via `camoufox_context` instead of
  curl_cffi (project policy). Zillow's PerimeterX flags a shared browser
  session after ~3 navigations (84/88 counties bot-walled on the first
  port), so **each county gets a fresh Camoufox profile** — replicating the
  legacy per-request-session recipe — with a bot-page cooldown+retry and
  a 12-consecutive-bot-pages circuit breaker. New `scraper/county_centroids.json`
  (89 target counties from realestate's `target_counties_coords.json` +
  Unicoi) adds a centroid guard Zillow's payload demands: searches serve
  same-name *cities* the state guard can't catch (macon-nc served Warren
  County listings 5° from Macon County; dawson-ga returned Dawson GA the
  city, 39842). Filters live in `config.SCRAPER_OVERRIDES["zillow"]`
  (min_acres 5.0, max_price $250k, max_acres 1000 — env-overridable
  via `ZILLOW_MIN_ACRES`/`ZILLOW_MAX_PRICE`/`ZILLOW_MAX_ACRES`);
  DELAY_RANGES zillow (2.5, 4.5). Zillow rows are non-foreclosure market
  listings: `server.property_category()` buckets `source='zillow'` into a
  per-state **Re** tab (Tax | Mtg | Re), and rows carry the Zillow URL —
  per-state **Re** tab (Tax | Mtg | Re), and rows carry the Zillow URL —
  linked from the tile's external-link button and the detail page's
  Source tab ("View Zillow listing" + source/listing ID).
  **Town/ZIP cross-reference**: `scraper/geo_lookup.py` + `town_county.json`
  (from realestate's `target_counties_zips.csv`, Census ZIP→county:
  4,917 ZIPs / 3,625 USPS cities, 6 states) resolves town/ZIP→county when
  coordinates can't; the zillow parser uses it to reject city-name
  collisions with no coordinates (Macon NC 27551 = Warren County, not
  Macon) and to re-hang listings whose town lies outside the searched
  county (Copperhill listings under an unicoi search → Polk; Johnson City
  37604 → Carter). When the town/ZIP maps to several target counties the
  first (alphabetically) is used — the searched county is excluded by the
  cross-reference, so keeping it would knowingly keep a wrong county.
  Also discovered: TNMap's statewide parcel layer currently has ZERO
  parcels for 9 counties flagged `disabled` upstream (Chester, Davidson,
  Hamilton, Hickman, **Knox**, Montgomery, Rutherford, Shelby, Williamson)
  — TNMap enrichment can never match rows there; Knox rows go through
  `kgis_enrich.py` instead.
  `zillow.enforce_thresholds()` runs after every zillow run (post-
  enrichment) and archives active rows outside the CURRENT thresholds —
  tightened defaults and GIS-corrected acreage can't leave strays; the
  initial pass archived 121 of 212 (119 over-$200k/under-5ac + 2 over-cap).
  Note: enrich_properties' below-MIN_ACRES auto-archive can fire on a
  wrong-parcel GIS match — 3 qualifying rows it archived were restored.
  The old curl_cffi zillow's failure counter
  (`data/logs/scraper_failures/zillow.json`, dated 2026-07-27) had to be
  removed to un-disable the name. 9 parser tests in `tests/test_zillow.py`.

- **2026-10-10 (hutchens_law RE-ADDED — the 8/28 removal note below is
  outdated)**: commit `055ed15` restored `scraper/hutchens_law.py`
  (`sales.hutchenslawfirm.com` RadGrid, static single-page table) as a
  `mortgage_foreclosure` source filtered to the 20 NC mountain counties,
  registered in `SCRAPER_MODULES` (runs on the cron/pass schedule as
  before). It is a REAP source (a listing absent from a successful run
  auto-archives as redeemed/sold/withdrawn) and is cross-linked to
  `nc_publicnotice` every run (`db.link_cross_source` hutchens↔nc
  pairing on parcel/court-case/address). The hutchens page publishes no
  parcel/acreage; rows are enriched in the post-run
  `enrich_properties(source='hutchens_law')` pass —
  `search_address_in_nc1map` resolves the street address to a OneMap
  parcel (house-number-guarded), fills acres + parcel_number + deep GIS
  links, and the below-MIN_ACRES auto-archive applies. Known data gap:
  addresses OneMap has no parcel for stay NULL-acres (e.g. #771
  "10 Ross Road", Transylvania — url-only link, no acreage match at the
  source; row since manually archived).

- **2026-10-20 (Haywood bid-module went live — detail-aware rewrite + OCR)**:
  The CivicPlus bid module ("no open postings" since 2026-09-25) now carries
  its first tax foreclosure: `bids.aspx?bidID=267` ("Tax Foreclosure sale
  November 19th @10:00 a.m.", published 10/13). The old scraper only parsed
  list-page link text (no closing date even — the title has no year). Rewrite:
  opens each `bids.aspx?bidID=N` detail, extracts the bid-fields tables
  (single-td label rows followed by separate single-td value rows — one td
  label/value per row, NOT 2-td rows), downloads the Description's
  DocumentCenter PDF, and OCRs it (scanned image, zero text layer) via
  `pdftoppm` 300dpi + `tesseract` (added to Dockerfile + live container;
  `pytesseract` pip-included but the scraper shells out to the CLI instead).
  Parsed from bidID=267: case 26CV000653-430, PIN 8711-00-6993 (new
  `county_static.PARCEL_RE` clause tolerates `Number ("PIN") 8711-00-6993`
  quote/paren separators for Haywood's 3-segment 4-2-4 PINs — the bare dash
  form stays 4-segment only), address "597 Laurel Branch Road" via a
  clause-anchored `described ... as` regex (attorney-footer-safe), notice
  acreage 1.21ac ("containing", fallback-only when OneMap lookup fails), sale
  date 11/19/2026 from Closing Date/Time, full notice text as
  raw_source_text. OneMap resolves the PIN via the McDowell middle-padded
  variant (871100006993) → GIS acres 1.00 **< MIN_ACRES 1.1 → row dropped
  pre-insert** per policy (plat says 1.21ac; GLS/recompute discrepancy —
  flag if you want these kept). Live verified: posting found → detail+PDF +
  OCR in ~26s → correct parse → gate drop logged as
  `dropped_below_min_acres`. 4 new tests in test_county_static.py (parsers,
  label fallback, acreage policy, bidID extraction); full suite 427 pass.

- **2026-10-18 (TN detail-view IP block — proxy back on)**: `tn_publicnotice`
  reported `found=0` on 26 of 27 runs since 2026-10-06. The grid still parsed
  (243 notices/run) but every detail returned the IPA app-level block
  "You are not permitted to view public notices from this computer. Please
  contact IPA." — no Turnstile, so the gate silently returned False and all
  239 details logged a contentless "detail content unavailable". Live probe:
  direct egress = blocked page (350 chars); via the configured proxy the page
  instead shows the normal Turnstile gate and the retried-click in-browser
  solver passes it in one shot (full trustee notice + PDF link). Fix: TN
  `use_proxy` default flipped back to `True` (supersedes the 2026-09-25
  proxy-off note — the failure_retry concern is moot since the click-retry
  fix; proxy details solve in-browser). Also: `_extract_notice_text` now logs
  a text snippet of the page when the gate fails, so block pages are visible
  in logs instead of a bare "content unavailable". NC/GA verified healthy the
  same day (NC 27 details/20 kept with full PDF text; GA 15 candidates all
  seen-or-non-foreclosure). Separate open item: `zls_nc` lost its "All"
  page-size option upstream — only 11 first-page rows are seen (was 241),
  so mountain listings on later pages are missed.
- **2026-10-06 (GIS viewer parcel location + McDowell PIN format)**:
  `/property/976` opened its GIS map at statewide zoom 7 with no parcel —
  (1) `static/gis_viewer.html` never queried the layer by parcel, only dropped
  a marker when a `center` param existed, so parcel-only NC links never located
  the parcel; and (2) McDowell notices print tax parcels `NNNN-NN-NNNN`
  (`0668-15-3806`) while OneMap stores 4-4-4 12-digit PINs (`066800153806`), so
  every lookup variant (raw/de-dashed) missed and the row kept NULL coords.
  Fix: `gis_viewer.html` now queries the parcel through `/gis/proxy` (parno OR
  altparno over raw/dash-stripped/middle-segment-zero-padded variants), zooms
  (`view.goTo`) and highlights the polygon, falling back to the old center pin
  or a not-found message; `_parcel_variants()` gained the padded variant and
  `NC1MapService.by_parcel()` now iterates `_parcel_variants` (was raw-only).
  Re-ran `backfill_links`: #976 resolved to `066800153806` (454 Woodsong Dr,
  4.39ac) + coords; #1286/#1288/#1289 coords/links filled. Verified live via
  camoufox (both new and legacy link forms show "Parcel 066800153806 — SUTTON
  AUSTIN VANCE"). McDowell key-format caveat documented in
  `nc_county_summary.md` §16.
- **2026-10-01 (NC "commonly known as" addresses)**: NC notices publish the
  street address only in a "commonly/also known as <addr>" clause after the
  metes-and-bounds legal description — the NC parser ignored it (address
  stayed NULL, no Maps link). Fix: `_KNOWN_AS_RE` +
  `extract_known_as_address()` in `scraper/nc_publicnotice.py`
  (`_extract_address` now tries the CKA clause before the generic
  "Address:" line); requires house number + NC state token so road aliases
  ("also known as Bristol Avenue") and person aliases ("formerly known as")
  stay rejected; colon form "COMMONLY KNOWN AS:" supported. Backfilled
  existing rows via `python3 -m scraper.backfill_cka` (re-extracts from
  `raw_source_text`; OneMap `siteadd` fallback for parcel-only rows;
  house-number-verified street query `siteadd LIKE '<num> <street>%'` —
  abbreviated street type — so CKA rows get parcel-deep GIS links without
  the wrong-parcel risk of generic address search): 36 addresses, 11 GIS
  links filled; live run then completed clean (13 found / 0 new, dupes
  kept their backfilled addresses). Remaining no-address actives: 968
  (metes-only tax notice, no CKA/PIN) and 975 (OneMap siteadd empty).
- **2026-09-28 (pre-insert MIN_ACRES gate)**: County pages publish no acreage, so county/trustee rows were inserted + Telegram-alerted with NULL acres and only deduped/archived after a later `--all` pass (the #953 case: 0.88ac filled post-insert, below threshold, active until manually archived). Fix: `nc_gis_lookup.fill_acres_in_memory()` runs the NC OneMap lookup BEFORE insert (raw + de-dashed parcel variants — OneMap stores McDowell-style parcels without separators); `county_static.enrich_and_filter_acres()` (4 county scrapers) and `TrusteeSaleScraper.run()` (all trustee scrapers) drop known-below-MIN_ACRES rows pre-insert; unknown acres still kept for the post-insert enricher. TN/GA enrichment stays DB-side (browser-based, too heavy pre-insert).
- **2026-09-25 (per-county search for NC/TN, like GA)**:
  `nc_publicnotice`/`tn_publicnotice` ran one statewide popular search and
  client-filtered, capping coverage (NC 2–3 candidates/run). Both now loop
  per-county checkbox searches like `ga_publicnotice`, via shared
  `_set_county_filter`/`_submit_county_search`/`_widen_grid` helpers in
  `publicnotice_base.py` (NC/TN Go button is `btnGo`, GA's is `btnGo1`).
  Grid-text county stays authoritative (the server filter leaks); TN
  attributes unparseable rows to the searched county only when the search
  ran clean, else drops them as before. Verified live: NC 20/20 counties →
  34 candidates → 13 found/9 new; TN 38 counties → 320 records → 95
  found/87 new, all details in-browser. Drive-by fixes: TN `unico`→`unicoi`
  typo (was silently dropping Unicoi rows everywhere), two-word county
  regex ("Van Buren" parsed as "Buren"), underscore/space normalization in
  the shared county filter, TN count comment 37→38.

- **2026-09-25 (in-browser Turnstile fixed — click ONCE was the bug)**:
  In-browser solving had failed 534/534 times (every detail fell through to
  paid 2captcha). Live probes showed the click machinery works fine — the bug
  was that `_solve_turnstile_in_browser` clicked **once at t+0**, before the
  widget iframe renders (~10-20s: api.js 302 + bundle + challenge HTML), then
  waited passively 90s for a token that needs interaction. Fix: retry the
  click while polling (shared NC/GA/TN base), timeout 90s→60s. Verified live
  with 2captcha rigged to explode: NC 2 details @9s each, GA gilmer @39s, TN
  direct-egress @32s. Supersedes the 2026-09-22 note that "2captcha is the
  only path" — it is now the fallback, not the primary.
  Companion find: TN routed via the IONOS datacenter proxy gets Cloudflare's
  `failure_retry` widget (clicks never yield a token), so `tn_publicnotice`
  default flipped to `use_proxy=False` (same rationale as the GA proxy-off
  commit); direct-egress TN solves in-browser. Keep 2captcha key configured.
- **2026-09-22 (GA/NC public-notice under-harvest audit)**: Investigated why
  `ga_publicnotice`/`nc_publicnotice` pull almost no new actives. Verified they
  **run clean** (no errors) but net-new is ~0 (NC 20 notices→1 new, GA 52→0 over
  14 runs). Root causes + fixes:
  1. **Broken pagination** (the big one): when the ASP.NET JS bundle is absent
     (daytime/datacenter challenge pages), `__doPostBack` is undefined and
     `_goto_next_page` returned `False` → grids capped at **page 1** only. Live
     probe: GA counties report 2–3 pages, `__doPostBack=undefined`; NC log
     `Page 1: 2 kept` then stuck. Fix: `_native_postback` native `__EVENTTARGET`
     form-submit fallback in `_goto_next_page` (shared NC/GA/TN). Verified live:
     NC went 2→**8** notices (reached page 2).
  2. **GA mortgage over-rejection**: GA bank sales advertise under a **"Security
     Deed" / "Power of Sale"** (GA's deed-of-trust equivalent), not NC/TN's
     "deed of trust"/"substitute trustee". `MORTGAGE_FC_PATTERNS` missed GA terms
     so every bank power-of-sale sale was dropped as "non-foreclosure". Added
     `GA_MORTGAGE_FC_PATTERNS` + `_is_mortgage_foreclosure` override. Verified
     from raw JSONL: 7 unique notices recover to the Mtg tab; grand-jury /
     unclaimed / court-order / sheriff-execution stay dropped.
  3. **Turnstile in Docker is unsolvable in-browser**: camoufox ships
     `DEFAULT_SCREEN='1x1x24'` (a bot signal, daijro/camoufox#574/#311). Forcing
     `CAMOUFOX_VIRTUAL_DISPLAY_SIZE=1920x1080x24` (set in `camoufox_context`)
     removes the signal but a datacenter-IP hard challenge still issues **no
     token** (widget renders, never solves). **The 2captcha fallback is the only
     path that actually passes GA/NC detail pages — 2captcha code was NOT deleted
     (earlier doc note was wrong); key is live and being used.** Cost/latency
     ~2 min + a solve per detail. NC sometimes passes in-browser, GA never does.
- **2026-08-29**: Fixed dashboard duplicates — same parcel re-posted under different notice listing IDs (NC republications, GA listing-key format change) created duplicate active rows. `_upsert_property` now also matches `(source, county, parcel_number)` (preferring active rows); 11 stale duplicate rows archived (143 active remain). Regression tests added.
- **2026-08-28**: Removed `hutchens_law` scraper (mortgage-only) and Caldwell County from all scrapers; stale DB rows archived. Cron schedule set to **4a & 4p America/New_York** (`--cron-hours 4,16`, env `CRON_HOURS`). All publicnotice scrapers now limit the search grid to notices **published in the last 7 days** (`LOOKBACK_DAYS` in `scraper/publicnotice_base.py`); newspaper Citizen-Times already used a 7-day rolling window.
- **2026-07-29**: ZLS NC scraper — filtered to NC mountain counties (21 counties), NC OneMap GIS enrichment
- **2026-07-29**: Kania Law scraper — county filtering to 21 NC mountain counties added
- **2026-07-29**: DB cleaned — archived 62 properties from non-qualifying counties (Rowan, Burke, etc.)
- **2026-07-29**: NC OneMap statewide parcel service replaces per-county portal lookups
- **2026-07-26**: Dashboard overhaul — parcel + address on tiles, topo/GIS links, last_seen ordering
- **2026-07-26**: GIS county portal registry for 21 NC mountain counties
- **2026-07-26**: ZLS-NC scraper — all-page size (241 rows), no pagination
- **2026-07-26**: Kania Law — ArcGIS LAND_UNITS acreage, 5-acre filter, GIS enrichment
- **GA in scope**: 7 N GA mountain counties (fannin, gilmer, lumpkin, rabun, towns, union, white) via `ga_publicnotice`; AGENTS.md scope updated to 6 states. `ga_publicnotice` drops non-sale proceedings (quiet-title / tax-redemption, excess-fund interpleaders, foreclosure of equity of redemption) and keeps only upcoming tax-sale foreclosures. **GA tax sales are held on the first Tuesday of every month** (computed from the notice's "first Tuesday in <Month> <Year>"), and **GA has no upset-bid period**. Bundled notices (e.g. White County lists many parcels per notice "by deed/page"; Towns County lists each tax-map parcel in its own block) are split into **separate per-parcel listings** keyed on `<county>:<parcel_number>`; duplicate postings of the same parcel collapse while distinct parcels stay separate. Single-property mortgage/power-of-sale notices (see 2026-11-05) are keyed on parcel, else `<county>:addr:<slug>`, else `<county>:notice:<listing>`.
- **2026-08-25**: `ga_county_summary.md` created — GA qPublic (Schneider Corp) app IDs / pages / KeyValue spacing per county; Lumpkin (`AppID=991`) and White (`AppID=982`) verified and added to `GA_QPUBLIC_APPS` in `scraper/gis_urls.py`. County knowledge bases now tracked in `nc_county_summary.md`, `ga_county_summary.md`, and `tn_county_summary.md` (see "County knowledge base" under GIS Integration).
- **2026-09-10/11**: Dashboard collapsed to per-state **Tax + Mtg tabs** (`property_category()`); TN/NC/newspaper scrapers retain mortgage/deed-of-trust sales as `mortgage_foreclosure` instead of dropping them; per-notice JSONL raw-text logs in `scraper/tmp/<source>_raw_<date>.jsonl`. Five trustee-sale scrapers added sharing `scraper/trustee_base.py` (`rlselaw`, `brockandscott`, `foreclosuretennessee`, `bellcarrington`, `logs_nc` — 49 Mtg rows on trial runs).
- **2026-09-11**: Turnstile solving moved in-browser (camoufox passive wait + checkbox click); 2captcha code deleted after `ERROR_ZERO_BALANCE` (passes off-peak, e.g. 4am cron: 51 classified notices). `pdfplumber` post-mortem: stale image predated the requirement so all PDFs silently fell back to truncated HTML — live-installed, `extract_pdf_text` now ERRORs when missing.
- **2026-09-11**: Append-only `audit_log` table (dashboard archive/unarchive now logged; detail pages show History); search matches parcel/case/listing-id. GA acreage from qPublic reports (`scraper/ga_gis_enrich.py`), TN TPAD/owner/acres (`scraper/tn_gis_enrich.py`); link-depth policy (parcel-deep or nothing; SC/AL get no viewer links). Camp Wahsega #341 + Fern Forest #42 unarchived. **MIN_ACRES 2.0 → 1.1** (55 archived rows sit in [1.1, 2.0)). Rabun Sky Valley lots report Acres 0 at source (kept NULL, not a bug).
- **County-count corrections**: NC mountain set is **15** (was 20 until the 2026-11-17 radius prune; Caldwell removed 8/28, docs once said 21); TN mountain set is **35** (was 38; docs once said 37); KY set is **0** (state retired 2026-11-17).
- **Dashboard auth**: HTTP Basic Auth on all routes except `/health` (+ static); `users` table with werkzeug hashes, auto-seeded `winmutt` on first request; Admin page (list/add/change-password) and `--add-user` / `--set-password` CLI.

## Tests

Integration tests cover DB operations, archive filtering, county filtering, and GIS enrichment:

```bash
python3 -m pytest tests/ -q                      # Full suite
python3 -m pytest tests/test_scraper.py::TestArchiveBelowAcres -v  # Archive tests only
```

### Test Coverage
- **DB CRUD**: insert, dedup, get stats, scrape run tracking
- **Archive**: parameter ordering fix (critical bug), source filtering, acres threshold
- **ZLS NC**: county filtering (mountain vs coastal), GIS enrichment
- **Kania Law**: scraper initialization, county count verification
- **Dedup hash**: case-insensitive, with/without coordinates
- **Tax/Mtg tabs** (`test_tax_mtg_tabs.py`): category mapping, NC/GA/TN kind tagging, newspaper mortgage classifier, JSONL rawlog, in-browser Turnstile solver, GIS link routing, NC cross-state guard
- **Trustee sales** (`test_trustee_sales.py`): shared clean/price/date/address helpers, per-scraper row parsers with recon fixtures
- **Audit + search** (`test_audit_search.py`): audit_log history, parcel/case/listing-id search, status filter, detail History section
- **Dashboard panes** (`test_dashboard_panes.py`): `_category_clause()` agrees with `property_category()` row by row, per-tab filter parsing (namespaced params, shared-bar fallback, reversed bounds, junk sort), per-state boards, per-pane row budgets and tab counts, tab-scoped county lists, `?cat=` pane selection, legacy `STATE|county` scoping
- **GIS links** (`test_gis_links.py`): hosted-viewer URL params, card GIS-button routing (stored link vs. viewer vs. none), viewer layer markup (LiDAR default, four basemaps, absolute NC ortho template, USGS NHD water layers, persisted preferences)
