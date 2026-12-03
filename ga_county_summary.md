# GA County Property Record Card / Tax Lookup Systems

> Scope: the 7 N GA mountain counties tracked by the `ga_publicnotice` scraper
> (`fannin, gilmer, lumpkin, rabun, towns, union, white`) plus the rentals
> counties `ga_tax_rentals` walks (Barrow, Bibb, Gwinnett, …). GA has **no
> statewide parcel/GIS hub** (data-hub.gio.georgia.gov returns 0 sources), so
> acreage comes from **each county's own qPublic search** —
> `scraper/ga_gis_enrich.py` (2026-11-22, see "Acreage enrichment" below).
>
> GA tax sales are statutorily held on the **first Tuesday** of the month, and
> GA has **no upset-bid period**.

## General notes

- **Vendor for most counties:** Schneider Corp **qPublic** Beacon —
  `https://qpublic.schneidercorp.com/`. A per-county `AppID`/`LayerID` builds a
  direct parcel-detail deep link:
  `https://qpublic.schneidercorp.com/Application.aspx?AppID=<app>&LayerID=<layer>&PageTypeID=<pt>&PageID=<pid>&KeyValue=<parcel>`
- **`Q` token caveat:** a browser-clicked qPublic link also carries a
  per-parcel `&Q=<id>` session token. A mismatched `Q` returns **HTTP 403**, so
  we intentionally **omit `Q`** and use the `KeyValue`-only link (returns 200).
- **Fallback for unknown counties:** `App=<County>CountyGA&Layer=Parcels&PageType=Search`
  (generic parcel search landing — no direct parcel deep link).
- Registry for the **static** deep links lives in `scraper/gis_urls.py` →
  `GA_QPUBLIC_APPS`; the **discovered** search pages live in
  `scraper/ga_qpublic_apps.json` (runtime data, written by the enricher).

## Acreage enrichment (2026-11-22 — how a parcel is actually answered)

The enricher used to deep-link a report page with a **guessed** `KeyValue`
spelling per county (`space_at` / `space_count`). A wrong guess is invisible —
the app answers its own chrome ("No Global Search Results"), which contains no
"Acres" label, so the row was simply reported as unanswered. Measured before
the fix: `acres_source` was NULL on **all 673 GA rows** — zero had ever been
filled. Lumpkin `059-029` had been requested as `KeyValue=059++++-029`
(the dash survived); the app's real key is `059++++029`.

So acreage is now obtained **through the county's own search form**, which
returns the key the app itself uses. Verified live recipe (all four steps
needed — each failure mode was reproduced):

1. **Find the search page:** `Application.aspx?App=<County>CountyGA` links its
   `PageTypeID=2` pages; the one whose form contains
   `ctlBodyPane_ctlNN_ctl01_txtParcelID` is the parcel search (the link label
   varies: Barrow "Search", Gilmer "Real Property Search", Lumpkin "Property
   Search"). Discovered and cached in `scraper/ga_qpublic_apps.json`.
2. **Fill it silently:** `page.fill()` dispatches the input events that the
   app's typeahead answers by **clearing the field** — the search then posts an
   empty value and returns "500 Results (Maximum)". Assign `el.value` from
   inside `page.evaluate` and submit.
3. **Click the SAME pane's button** (`ctlBodyPane_ctlNN_ctl01_btnSearch`) with
   `el.click()`; `page.click()` times out on Playwright's actionability checks
   because an overlay covers it. A **unique** hit lands straight on the record
   (`PageTypeID=4`); a **non-unique** one lands on the list (`PageTypeID=3`)
   whose rows carry the app's own `KeyValue` — follow that link.
4. **Verify before writing:** the record's `Parcel Number` (or
   `Location Address`) must equal the property asked for. Lumpkin's *map* page
   (PageID 8779) printed an "Acres" value that belonged to no parcel — read the
   two-cell label/value rows, never a body-wide regex (the improvement table
   below the record repeats "Acres" as a column header).

| County | AppID | LayerID | Parcel-search PageID | Verified |
|---|---|---|---|---|
| Barrow | 635 | 11218 | 4614 | 2026-11-22 (record `AU02B++006`) |
| Bibb | 702 | 11410 | 4866 | 2026-11-22 (form contract) |
| Fannin | 714 | 11449 | 5402 | 2026-11-22 (discovered by the enricher) |
| Gilmer | 672 | 11357 | 4736 | 2026-11-22 (record `3051K++001`) |
| Lumpkin | 991 | 20168 | 8780 | 2026-11-22 (record `059++++029`, Acres 0.7) |
| Union | 773 | 11809 | 5644 | 2026-11-22 (record `056C+++074+A`, Acres 1.22) |
| White | 982 | 19945 | 8692 | 2026-11-22 (address search, Acres 5.0 → #5844) |

- **Discovery has three outcomes and only two are cached:** the search page was
  found; the county's pages rendered and none is a parcel/address search
  (`found: false`, cached, and its rows stop occupying the queue); or discovery
  **could not answer** (landing failed, linked no app pages, or no candidate
  rendered) — never cached, because a browser bad minute must not blacklist a
  county forever. A county is discovered at most once per pass.
- **The `App=` slug keeps the county's own capitalisation:** `App=DeKalbCountyGA`
  and `App=McIntoshCountyGA` (`app_landing_url`); lowercase answers an error page.

- **Platted lots publish no acreage:** Barrow returns `Acres 0` for its
  subdivision lots (as Rabun does for Sky Valley). That is the truth, so the
  row is settled with `acres_source='qpublic_none'` and stops occupying the
  queue; a record with **no** Acres field at all is left open (a page that
  failed to render looks identical, and a wrong verdict is worse than a retry).
- **Address search exists on the same form** (`..._txtAddress`), which matters
  because the mountain notices print no PIN: 32 Bear Ridge Rd (White) and
  37 Lafayette Drive (Gilmer) were answered that way on the first live run.


---

## 1. Gilmer County (Verified — qPublic app, corrected 2026-09-10)
- **qPublic AppID:** 672
- **LayerID:** 11357
- **Parcel report page:** PageTypeID=4, **PageID=4738** (the old 4736 is the
  search landing page and returns "No Global Search Results" for every
  KeyValue — do not use it in deep links)
- **KeyValue format:** parcel as-is with its **single internal space**
  (e.g. `3052AR 010` → `KeyValue=3052AR+010`; autocomplete in the app
  confirms keys like `3052AR 010`, `3052 001D`)
- **Q token:** browser-clicked links carry a per-parcel `&Q=<id>`; omitting Q
  works fine (full report returns: Parcel Number, Class, Class, Acres, Owner).
- **Direct link example:**
  `https://qpublic.schneidercorp.com/Application.aspx?AppID=672&LayerID=11357&PageTypeID=4&PageID=4738&KeyValue=3052AR+010`
- **Regional System:** Schneider Corp qPublic

## 2. Lumpkin County (Verified — qPublic app, 2026-08-25)
- **qPublic AppID:** 991
- **LayerID:** 20168
- **Parcel page:** PageTypeID=1, PageID=8779
- **KeyValue format:** stored as `"035 278"` (district, single space, parcel)
  but qPublic wants **FOUR spaces** → `"035    278"`
  (verified canonical: `...&KeyValue=047++++363`)
- **Direct link example:**
  `https://qpublic.schneidercorp.com/Application.aspx?AppID=991&LayerID=20168&PageTypeID=1&PageID=8779&KeyValue=<parcel-4-spaces>`
- **Regional System:** Schneider Corp qPublic

## 3. Towns County (Verified — qPublic app, TWO pages)
- **qPublic AppID:** 846
- **LayerID:** 15440
- **Numeric / alphanumeric parcels** (e.g. `0009A041`):
  - PageTypeID=1, PageID=7007, **no internal space**
- **`YH`-prefixed parcels** (e.g. `YH02078`):
  - PageTypeID=4, PageID=7010, **internal space** → `"YH02 078"`
- **Direct link examples:**
  - `...?AppID=846&LayerID=15440&PageTypeID=1&PageID=7007&KeyValue=0009A041`
  - `...?AppID=846&LayerID=15440&PageTypeID=4&PageID=7010&KeyValue=YH02+078`
- **Regional System:** Schneider Corp qPublic

## 4. White County (Verified — qPublic app, 2026-08-25; caveats 2026-09-10)
- **qPublic AppID:** 982
- **LayerID:** 19945
- **Parcel page:** PageTypeID=1, PageID=8773 (map + popup)
- **Report page:** PageTypeID=4, **PageID=8694** (linked from the popup's
  "Report" link)
- **KeyValue format:** parcel as-is, **single internal space**
  (e.g. `"018D 019"` → `KeyValue=018D%20019`)
- **NO search-page link:** `PageTypeID=2&PageID=8773` returns **HTTP 403** to
  every visitor (Cloudflare WAF) — never link to it. For rows without a
  parcel number, `get_ga_gis_url` returns the bare
  `Application.aspx?AppID=982&LayerID=19945` (loads the app map + global
  search box fine).
- **Parcel lookup without a parcel number:** the app's global search box
  (`#topSearchControl`) resolves addresses → e.g. `1008 RIVER ESTATES RD`
  → parcel `088 047` (owner GRAY BRANDON). Use this to fill missing
  parcel_numbers from an address.
- **CAVEAT (2026-09-10 re-test):** the parcel RECORD exists and is found by
  the app's global search (e.g. `018D 019` → 109 DANIEL DR, Woods Elnora),
  but qPublic's map shows **"Parcel Feature Not Found … in map data"** for
  the parcel polygon and the PageID=8694 report returns **"No data available
  for the following modules"** even when navigated from within the app. This
  is a county-side data publication gap, not a link-format problem. The
  deep link still resolves the record ID; do not expect map polygon/report
  data until the county publishes to qPublic.
- **Direct link example:**
  `https://qpublic.schneidercorp.com/Application.aspx?AppID=982&LayerID=19945&PageTypeID=1&PageID=8773&KeyValue=<parcel-1-space>`
- **Regional System:** Schneider Corp qPublic

## 5. Fannin County (NOT yet verified)
- **qPublic app:** unknown — falls back to generic search landing
  `https://qpublic.schneidercorp.com/Application.aspx?App=FanninCountyGA&Layer=Parcels&PageType=Search`
- **To do:** discover AppID/LayerID/PageID and KeyValue spacing.

## 6. Rabun County (Verified — qPublic app)
- **qPublic AppID:** 674
- **LayerID:** 11359
- **Parcel/Report page:** PageTypeID=4, PageID=4744
- **KeyValue format:** map + **TWO internal spaces** + parcel
  (e.g. `"047B  048"` → `KeyValue=047B++048`). Verified 2026-09-10 via
  camoufox: qPublic's own parcel search for 047B048 resolves to
  `PageTypeID=4&PageID=4744&Q=<token>&KeyValue=047B++048`, and the
  no-`Q` double-space link loads the full parcel report (owner, legal,
  acres) via camoufox (plain HTTP gets 403 — reports are browser-only).
  **Acreage caveat (2026-09-10):** the assessor reports **Acres 0** for Sky
  Valley subdivision lots (verified via camoufox for all 4 active Rabun
  parcels: 047B048, 058A265, 058A375, 058A487 — the only acreage string on
  each report). The tax-sale notice text carries no acreage either (lots
  described by lot/plat/deed-book refs only), so these rows keep
  `acres=NULL` (correctly bypassing the <2.0ac archive filter and showing
  "N/A ac"). This is a source-data gap, not a parser or lookup bug.
  A single-space key (`047B+048`) renders only the report frame
  with "No results match your search criteria" — the earlier title-only
  check (`Report: MC06 037`) was insufficient, and the two-`+` hrefs
  qPublic's grid emits are NOT a display artifact. Three-segment parcels
  (e.g. `"014C 701 101"`) take double spaces between each segment.
- **Legal notices (newspaper source):** The Clayton Tribune
  (`https://www.theclaytontribune.com/classified/legals`) is the Rabun legal
  paper. Drupal `node--type-classified-ad` taxonomy view, 10 per page, full
  notice body inline (no per-notice URL). The **free listing only keeps the
  latest ~30 notices** (as of 2026-08-29: Aug 6–27 editions; pager `?page=N`,
  3 pages). Older editions are only in the **NewsBank archive**
  (`https://theclaytontribune.newsbank.com/`, ToS "I agree" gate, searchable via
  GET `/search?text=...&date_from=MM/DD/YYYY&date_to=MM/DD/YYYY&pub[0]=CTC9`;
  results are **newspaper-page granularity**, full page text behind
  subscription). The newspaper's own `/search/node` does **not** index
  classified-ad nodes. **2026-08-29 review (Jun 29–Aug 29 window): zero
  tax-sale (tax foreclosure) notices published** — the only foreclosure-sale
  notices were 3 security-deed power-of-sale (mortgage) notices in the
  Aug 6/7 edition, all sold at the Rabun County Courthouse on the first
  Tuesday in September 2026 (142 Connector Rd Lakemont; 372 W Langston Ave
  Clayton; 2386 Ridgepole Dr Sky Valley). Corroborates that the DB rows once
  tagged `county='Rabun'` from georgiapublicnotice.com were actually Lumpkin
  parcels (the site's checkbox search mis-attribution).

## 7. Union County (NOT yet verified)
- **qPublic app:** unknown — falls back to generic search landing
  `https://qpublic.schneidercorp.com/Application.aspx?App=UnionCountyGA&Layer=Parcels&PageType=Search`
- **To do:** discover AppID/LayerID/PageID and KeyValue spacing.
- **Legal notices (newspaper source):** The North Georgia News **website IS
  `https://www.nganews.com`** (confirmed 2026-08-30) — a weekly PDF archive.
  **PDF URL patterns** (weekly, no zero-padding on M/D):
  - General legals: `https://www.nganews.com/pdf/NGN-{M}-{D}-{Y}Legals.pdf`
  - Tax-delinquent sale insert (only in the ~4 weeks before a sale):
    `https://www.nganews.com/pdf/NGN-{M}-{D}-{Y}TaxDel.pdf`
  - Ed-Page/Sports/Front: `pdf/ngn {MM}-{DD}-{YY} Front|OpEd|Sports.pdf`
  - Issues are indexed on `https://www.nganews.com/archives.html` →
    `archives{YYYY}.html` (each issue lists "Public Legal Notices" + links —
    the TaxDel-only weeks carry a "Tax Delinquents Sale" line). The PDFs are
    1 tall page each, laid out in ~4 text columns (extractable with
    pdfminer `boxes_flow=0.5`; avoid pdfplumber default interleave).
  - The general **Legals PDFs contain NO tax-sale notices** — they carry
    estates (Notice to Debtors & Creditors), name changes, corporate/business
    filings, seizure notices, and **~26-30 mortgage power-of-sale
    foreclosures per week** (e.g. 8-26: 28; those are NOT tax sales). Tax
    foreclosures appear **only** in the separate **`TaxDel` PDFs**.
  **2026-08-29/30 review (Jun 17–Aug 26 window): ONE delinquent-property-tax
  sale** — "DELINQUENT PROPERTY TAX SALE" (tax Fi.Fa.'s issued by the Union
  County Tax Commissioner), sold **Aug 4, 2026** (first Tuesday; continuing
  Aug 5 if needed), 10a–4p at the Blairsville courthouse door. TaxDel PDFs
  exist for **Jul 8, 15, 22, 29** ONLY (matching gpn pks 9298982/9307572/
  9315412/9322353); the sale list **shrinks weekly** as owners redeem
  (7/15: 17 parcels, 7/22: 13, 7/29: 10). Final 7/29 list = 10 parcels, tax
  years 2023–2025, amounts $722.53–$6,611.97: 002023A10, 030022, 035188,
  055063 (2.32ac), 056003A37, 072A010, 072A011, 072A012, 072A013 — Kohuth
  Estate x4 — 082001A13 (4.033ac). Only 055063 & 082001A13 pass
  MIN_ACRES=2.0. Sale already held; **no Sep 1, 2026 TaxDel PDF and no
  TaxDel in Aug editions** (8/5/12/19/26 all Legals-only) → no Sep sale
  advertised as of Aug 30.

---

## 8. Troup County (Verified 2026-12-03 — rentals board enrichment)

- qPublic: `App=TroupCountyGA`, **AppID=633, LayerID=18434**; parcel/address
  search page **PageID=8220**
  (`Application.aspx?AppID=633&LayerID=18434&PageTypeID=2&PageID=8220`);
  the verified record prints on PageID=8224 (`PageTypeID=4`).
- **Parcel key = THREE groups: map parcel lot** — space separated
  (`0503C 014 003`). A two-group key (`0503C 014`) is only a county
  PREFIX: the search answers every lot under the map block (9, 34, 79 rows
  measured) and the enricher rightly refuses to guess. Troup notices
  publish the full triple under **"Map and Parcel:"** — the old
  scraper regex captured two groups, which is why every troup row sat
  unanswerable until 2026-12-03.
- Record fields (measured on 0503C 014 003 = 106 DIX ST, LaGrange):
  `Parcel Number`, **`Location Address`** (the situs — what the map link
  and geocoding need), `Legal Description` (repeats the situs when one
  exists), **`Class`** ("R3-Residential"), `Zoning`, `Acres`, `Style`
  ("One Family"), **`Heated Square Feet`** (1400), `Year Built`, bed/bath
  rows, `Value`, `House Address`. No clean city or zip cell — the sale
  notice's "in the City of LaGrange, Troup County" supplies the city.
- The record's **Sale table** is gold for this product: it carries the
  Sheriff's Tax Sale history (8/5/2025, $14,600) — the chain the tax-sale
  row is actually selling into.

---

## Verification log
- **2026-08-25** — Lumpkin (`AppID=991`) and White (`AppID=982`) qPublic app
  IDs / pages verified directly from working deep links; `gis_urls.py`
  `GA_QPUBLIC_APPS` updated and all GA records re-backed via
  `scraper/backfill_ga_gis.py`.
- Gilmer and Towns app IDs carried over from earlier discovery; direct-link
  format confirmed by `get_ga_gis_url` output.
- **2026-09-10** — Rabun KeyValue corrected to **double internal space**
  (`space_count=2` in `gis_urls.py`): single-space links render an empty
  report; double-space no-`Q` links load full parcel data (verified via
  camoufox for all 4 active Rabun parcels). All GA records re-backed via
  `python3 -m scraper.backfill_ga_gis`.
- **2026-08-29** — Rabun qPublic deep link verified: `AppID=674&LayerID=11359&
  PageTypeID=4&PageID=4744` with a single-space `KeyValue` (parcel number as
  mapped on the tax notice). Added to `GA_QPUBLIC_APPS` in `gis_urls.py`.
  (Also fixed the GA scraper to trust the notice/grid county instead of the
  unreliable site county checkbox, and fixed comma-in-thousands acreage
  parsing for GA parcels.)
- **2026-08-29** — Clayton Tribune legals reviewed for the Jun 29–Aug 29
  window (free 30-notice listing + NewsBank archive keyword sweep): no
  Rabun tax-sale notices published; 3 mortgage power-of-sale notices in the
  Aug 6/7 edition (first Tuesday in September 2026 sales).
- **2026-08-29** — Union County legals reviewed via georgiapublicnotice.com:
  legal organ is The North Georgia News (Blairsville). One delinquent-property
  tax sale in the window (Aug 4, 2026, 10 parcels, published Jul 8/15/22/29);
  no Sep 1, 2026 sale noticed yet.
- Fannin / Union still on the generic qPublic search fallback.
