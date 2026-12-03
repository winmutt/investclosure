"""Georgia qPublic acreage enrichment.

The old enricher deep-linked each county's parcel report with a GUESSED
``KeyValue`` spelling, and a wrong guess is invisible: Lumpkin's ``059-029``
became ``KeyValue=059++++-029`` and every load landed on app chrome reading
"No Global Search Results" — ``acres_source`` was NULL on all 673 GA rows, so
not one had ever been filled. It now searches through the county's own form
(``scraper/ga_gis_enrich.py``) and reads the record the app resolves.

These tests pin the parsing contract measured off the live sites (Barrow 635,
Lumpkin 991, Gilmer 672, Union 773), the queue rules that stopped an
unanswerable county from eating the whole batch, and the negative-cache
marker that stops re-paying a browser session for "this county publishes no
acreage".
"""
from contextlib import contextmanager

import pytest

from scraper import ga_gis_enrich as G
from scraper.db import _ensure_db, insert_property


# ---------------------------------------------------------------------------
# pure parsing
# ---------------------------------------------------------------------------

class TestNormalizeKey:
    def test_separators_and_case_are_ignored(self):
        assert G.normalize_key("059-029") == "059029"
        assert G.normalize_key("  au02b 006 ") == "AU02B006"
        assert G.normalize_key(None) == ""


class TestRecordFields:
    def test_only_two_cell_rows_are_fields(self):
        # Measured on Union 773 / Barrow 635 record reports: one-cell note
        # rows and the wide improvement/sale tables sit in the same <table>s.
        rows = [
            ["Parcel Number", "056C 074 A"],
            ["Account/Realkey", "6823"],
            ["(Note: Not to be used on legal documents)"],
            ["Zoning"],
            ["Tax District", "County (District 01)"],
            ["Type", "Description", "Calculation Method", "Acres"],
            ["RUR", "Small Parcel", "Rural", "1.22"],
        ]
        fields = G.record_fields(rows)
        assert fields["parcel number"] == "056C 074 A"
        assert fields["tax district"] == "County (District 01)"
        assert "zoning" not in fields          # label with no value
        assert "type" not in fields
        assert "rur" not in fields

    def test_first_value_wins(self):
        fields = G.record_fields([["Acres", "1.5"], ["Acres", "9.9"]])
        assert fields["acres"] == "1.5"


class TestRecordAcres:
    def test_positive_acres(self):
        assert G.record_acres({"acres": "0.7"}) == 0.7
        assert G.record_acres({"acres": "1,250.5"}) == 1250.5

    def test_zero_is_not_an_acreage(self):
        # Barrow platted lots and Rabun Sky Valley lots publish Acres 0.
        assert G.record_acres({"acres": "0"}) is None

    def test_alternate_label(self):
        assert G.record_acres({"acres": "0", "land acres": "3.2"}) == 3.2

    def test_absurd_value_rejected(self):
        assert G.record_acres({"acres": "100000"}) is None

    def test_publishes_no_acres(self):
        assert G.record_publishes_no_acres({"acres": "0"}) is True
        assert G.record_publishes_no_acres({"acres": "0.7"}) is False
        assert G.record_publishes_no_acres({}) is False


class TestAddressMatches:
    def test_abbreviated_street_type_matches(self):
        # Live: White/Gilmer records print "37 LAFAYETTE DR" for a listing
        # written "37 Lafayette Drive".
        assert G.address_matches("37 Lafayette Drive", "37 LAFAYETTE DR")

    def test_house_number_must_agree(self):
        assert G.address_matches("32 Bear Ridge Rd", "44 BEAR RIDGE RD") is False

    def test_road_name_alone_never_matches(self):
        # Neither side has a situs number: that is a road, not a parcel.
        assert G.address_matches("Wolf Pen Gap Rd", "WOLF PEN GAP RD") is False
        assert G.address_matches("0 Mule Branch Rd", "MULE BRANCH RD") is False

    def test_different_street_rejected(self):
        assert G.address_matches(
            "1696 Rocky Top Rd", "1696 ANGEL HILL RD") is False


class TestResultRows:
    # Gilmer renders "Parcel ID" and "Alternate ID" as two headers over one
    # cell, so the app's own KeyValue is the only dependable row identity.
    DUMP = [
        {"cells": ["Select", "Parcel ID", "Alternate ID", "Owner",
                   "Property Address", "Map"], "href": None},
        {"cells": ["056C 074 A", "6823", "KELLEY RONALD TERRY & PEGGY S",
                   "45 ANDERSON RD EXT", "Map"],
         "href": "https://q/Application.aspx?AppID=773&PageTypeID=4"
                 "&PageID=5643&Q=413&KeyValue=056C+++074+A"},
        {"cells": ["007 047 A07", "17364", "REED CRAIG & SHANNON TRUST",
                   "146 ANGEL HILL RD", "Map"],
         "href": "https://q/Application.aspx?KeyValue=007++++047+A07"},
    ]

    def test_only_rows_with_a_key_link_survive(self):
        assert len(G.result_rows(self.DUMP)) == 2

    def test_row_key_reads_the_apps_own_keyvalue(self):
        rows = G.result_rows(self.DUMP)
        assert G.row_key(rows[0]) == "056C074A"

    def test_parcel_matches_despite_our_separators(self):
        rows = G.result_rows(self.DUMP)
        assert G.pick_result_row(rows, parcel="056C-074-A") is rows[0]

    def test_unknown_parcel_matches_nothing(self):
        assert G.pick_result_row(G.result_rows(self.DUMP),
                                 parcel="ZZ99 111") is None

    def test_single_row_is_enough_for_an_address_search(self):
        one = G.result_rows(self.DUMP)[:1]
        assert G.pick_result_row(one, address="45 Anderson Rd Ext") is one[0]

    def test_ambiguous_address_list_is_refused(self):
        rows = G.result_rows(self.DUMP)
        assert G.pick_result_row(rows, address="99 Somewhere Rd") is None

    def test_address_picks_the_row_whose_cell_carries_the_number(self):
        rows = G.result_rows(self.DUMP)
        got = G.pick_result_row(rows, address="146 Angel Hill Rd, Blairsville")
        assert got is rows[1]


class TestDetailUrl:
    def test_session_nonce_is_dropped(self):
        assert G.clean_detail_url(
            "https://q/Application.aspx?AppID=1&Q=12345&KeyValue=X"
        ) == "https://q/Application.aspx?AppID=1&KeyValue=X"


class TestSearchPageCandidates:
    def test_decodes_entities_and_drops_the_map_landing(self):
        hrefs = [
            "/Application.aspx?AppID=635&amp;LayerID=11218&amp;PageTypeID=2&amp;PageID=4614",
            "/Application.aspx?AppID=635&PageTypeID=2&PageID=0",
            "Application.aspx?AppID=991&LayerID=20168&PageTypeID=2&PageID=8780",
            "/Application.aspx?AppID=635&PageTypeID=1&PageID=8779",
        ]
        assert G.search_page_candidates(hrefs) == [
            "https://qpublic.schneidercorp.com/Application.aspx"
            "?AppID=635&LayerID=11218&PageTypeID=2&PageID=4614",
            "https://qpublic.schneidercorp.com/Application.aspx"
            "?AppID=991&LayerID=20168&PageTypeID=2&PageID=8780",
        ]


# ---------------------------------------------------------------------------
# the queue
# ---------------------------------------------------------------------------

def _insert(conn, source, county, parcel=None, address=None):
    _kind, row = insert_property(
        conn, source=source,
        source_listing_id=f"{source}:{county}:{parcel or address}",
        url="http://x", address=address, city=None, county=county,
        state="GA", zip_code=None, latitude=None, longitude=None,
        price_cents=0, acres=None, parcel_number=parcel)
    return row["id"]


@pytest.fixture
def ga_db(tmp_path, monkeypatch):
    from scraper.config import config
    db_path = tmp_path / "ga.db"
    _ensure_db(db_path).close()
    monkeypatch.setattr(config, "db_path", db_path)
    return db_path


class _FakePage:
    """enrich_db only ever passes this to the patched browser functions."""

    def set_viewport_size(self, size):  # noqa: ARG002 - real page only
        return None


@pytest.fixture
def fake_browser(monkeypatch, tmp_path):
    """Patch the browser layer: discovery + record lookup are canned.

    ``save_apps`` is a no-op here — the real one writes
    ``scraper/ga_qpublic_apps.json`` (volume-mounted), and a canned
    ``https://q/<county>`` search URL must never reach that file.
    """
    calls = {"search": [], "discover": []}

    @contextmanager
    def _ctx():
        yield _FakePage()

    def _discover(page, county):
        calls["discover"].append(county)
        return {"found": True, "search_url": f"https://q/{county}"}

    monkeypatch.setattr(G, "camoufox_context", _ctx)
    monkeypatch.setattr(G, "discover_county", _discover)
    monkeypatch.setattr(G, "save_apps", lambda apps: None)
    monkeypatch.setattr(G, "load_apps", lambda: {})
    return calls


def _patch_records(monkeypatch, records):
    """``fetch_record`` returns records[key] keyed by (kind, value)."""
    def _fetch(page, search_url, kind, value, parcel=None, address=None):
        key = (kind, value)
        rec = records.get(key)
        if rec is None:
            return None
        return dict(rec)
    monkeypatch.setattr(G, "fetch_record", _fetch)


class TestEnrichDb:
    def test_acres_and_provenance_are_written(self, ga_db, fake_browser,
                                              monkeypatch):
        conn = _ensure_db(ga_db)
        pid = _insert(conn, "ga_publicnotice", "Lumpkin", parcel="059-029")
        conn.close()
        _patch_records(monkeypatch, {
            ("pin", "059-029"): {
                "fields": {"parcel number": "059 029", "acres": "0.7"},
                "acres": 0.7,
                "url": "https://q/record?KeyValue=059++++029",
            }})
        stats = G.enrich_db()
        assert (stats["processed"], stats["updated"]) == (1, 1)
        conn = _ensure_db(ga_db)
        row = conn.execute("SELECT acres, acres_source, gis_url FROM properties"
                           " WHERE id=?", (pid,)).fetchone()
        conn.close()
        assert row["acres"] == 0.7
        assert row["acres_source"] == "qpublic"
        assert row["gis_url"].endswith("KeyValue=059++++029")

    def test_no_acres_published_is_settled_once(self, ga_db, fake_browser,
                                                monkeypatch):
        conn = _ensure_db(ga_db)
        pid = _insert(conn, "ga_tax_rentals", "Barrow", parcel="AU02B 006")
        conn.close()
        _patch_records(monkeypatch, {
            ("pin", "AU02B 006"): {
                "fields": {"parcel number": "AU02B 006", "acres": "0"},
                "acres": None,
                "url": "https://q/record?KeyValue=AU02B++006",
            }})
        stats = G.enrich_db()
        assert stats["no_acres_published"] == 1
        conn = _ensure_db(ga_db)
        row = conn.execute("SELECT acres, acres_source FROM properties"
                           " WHERE id=?", (pid,)).fetchone()
        conn.close()
        assert row["acres"] is None
        assert row["acres_source"] == "qpublic_none"
        # The acreage question is settled — but the rentals board also
        # demands a verifiable location, so the row re-queues (CAPPED) for
        # situs/building/map. This canned record is silent about all three,
        # so after two paid attempts the queue stops re-paying for it.
        assert G.enrich_db()["processed"] == 1   # verifiability attempt 1
        assert G.enrich_db()["processed"] == 1   # verifiability attempt 2
        assert G.enrich_db()["processed"] == 0   # capped — never again

    def test_record_without_an_acres_field_stays_open(self, ga_db, fake_browser,
                                                      monkeypatch):
        """A page that failed to render must not be cached as "no acreage"."""
        conn = _ensure_db(ga_db)
        pid = _insert(conn, "ga_publicnotice", "Gilmer",
                      address="37 Lafayette Drive, Ellijay, GA")
        conn.close()
        _patch_records(monkeypatch, {
            ("address", "37 Lafayette Drive"): {
                "fields": {"parcel number": "3051K 001"},
                "acres": None,
                "url": "https://q/record?KeyValue=3051K++001",
            }})
        stats = G.enrich_db()
        assert stats["unmatched"] == 1
        conn = _ensure_db(ga_db)
        row = conn.execute("SELECT acres, acres_source FROM properties"
                           " WHERE id=?", (pid,)).fetchone()
        conn.close()
        assert row["acres"] is None and row["acres_source"] is None

    def test_unanswerable_county_cannot_starve_the_batch(
            self, ga_db, fake_browser, monkeypatch):
        """94 rows of a county with no parcel app used to fill the LIMIT."""
        conn = _ensure_db(ga_db)
        for i in range(5):
            _insert(conn, "ga_tax_rentals", "Somecounty", parcel=f"P{i}")
        answerable = _insert(conn, "ga_tax_rentals", "Lumpkin",
                             parcel="059-029")
        conn.close()
        monkeypatch.setattr(G, "load_apps", lambda: {
            "somecounty": {"found": False}})
        _patch_records(monkeypatch, {
            ("pin", "059-029"): {"fields": {"acres": "5"}, "acres": 5.0,
                                 "url": "https://q/r"}})
        stats = G.enrich_db(limit=1)
        assert stats["skipped_no_app"] == 5
        assert stats["updated"] == 1
        conn = _ensure_db(ga_db)
        acres = conn.execute("SELECT acres FROM properties WHERE id=?",
                             (answerable,)).fetchone()["acres"]
        conn.close()
        assert acres == 5.0

    def test_small_rental_lot_survives_the_acreage_rule(
            self, ga_db, fake_browser, monkeypatch):
        conn = _ensure_db(ga_db)
        pid = _insert(conn, "ga_tax_rentals", "Bibb", parcel="BC67-0120")
        conn.close()
        _patch_records(monkeypatch, {
            ("pin", "BC67-0120"): {"fields": {"acres": "0.41"}, "acres": 0.41,
                                   "url": "https://q/r"}})
        G.enrich_db()
        conn = _ensure_db(ga_db)
        status = conn.execute("SELECT status FROM properties WHERE id=?",
                              (pid,)).fetchone()["status"]
        conn.close()
        assert status == "active"

    def test_mountains_row_below_min_acres_is_archived(
            self, ga_db, fake_browser, monkeypatch):
        conn = _ensure_db(ga_db)
        pid = _insert(conn, "ga_publicnotice", "Union", parcel="056C 074 A")
        conn.close()
        _patch_records(monkeypatch, {
            ("pin", "056C 074 A"): {"fields": {"acres": "1.22"},
                                    "acres": 0.5, "url": "https://q/r"}})
        G.enrich_db()
        conn = _ensure_db(ga_db)
        row = conn.execute("SELECT status, archive_reason FROM properties"
                           " WHERE id=?", (pid,)).fetchone()
        conn.close()
        assert row["status"] == "archived"
        assert "qpublic" in (row["archive_reason"] or "")

    def test_only_active_rows_are_processed(self, ga_db, fake_browser,
                                            monkeypatch):
        conn = _ensure_db(ga_db)
        pid = _insert(conn, "ga_publicnotice", "Fannin", parcel="0016 012C")
        conn.execute("UPDATE properties SET status='archived' WHERE id=?",
                     (pid,))
        conn.commit()
        conn.close()
        _patch_records(monkeypatch, {})
        assert G.enrich_db()["processed"] == 0


# ---------------------------------------------------------------------------
# discovery honesty — a county is blacklisted only when the COUNTY said so
# ---------------------------------------------------------------------------

class _QPage:
    """Stand-in for the pages ``discover_county`` drives.

    ``evaluate`` is dispatched by script identity, so a test says exactly what
    the county's pages link and which of them carries a search field.
    """

    def __init__(self, links=None, fields=None, broken=()):
        self.links = links if links is not None else []
        self.fields = fields or {}          # url -> {"id", "pane"}
        self.broken = set(broken)           # urls whose goto raises
        self.visited = []

    def set_viewport_size(self, size):  # noqa: ARG002
        return None

    def goto(self, url, **kwargs):
        if url in self.broken:
            raise RuntimeError("navigation timed out")
        self.visited.append(url)

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, script, arg=None):
        if script is G._LINKS_JS:
            return self.links
        if script is G._FIELD_JS:
            return self.fields.get(self.visited[-1])
        raise AssertionError("unexpected evaluate call")


class TestAppLandingUrl:
    def test_the_apps_own_capitalisation(self):
        # qPublic's slug is "DeKalbCountyGA"; "dekalb" answers an error page.
        assert G.app_landing_url("dekalb").endswith("App=DeKalbCountyGA")
        assert G.app_landing_url("McIntosh").endswith("App=McIntoshCountyGA")
        assert G.app_landing_url("Lumpkin").endswith("App=LumpkinCountyGA")


class TestDiscoverCounty:
    """Three outcomes, and only two of them are facts about a county."""

    SEARCH = "/Application.aspx?AppID=991&amp;LayerID=20168&amp;" \
             "PageTypeID=2&amp;PageID=8780"

    def _url(self):
        return G.search_page_candidates([self.SEARCH])[0]

    def test_landing_failure_is_not_an_answer(self):
        page = _QPage(broken=[G.app_landing_url("bibb")])
        assert G.discover_county(page, "Bibb") is None

    def test_a_landing_linking_nothing_is_not_an_answer(self):
        # A county with no qPublic app and a page that never rendered look
        # identical here, so neither is cached.
        assert G.discover_county(_QPage(links=[]), "Fannin") is None

    def test_every_candidate_failing_to_render_is_not_an_answer(self):
        url = self._url()
        page = _QPage(links=[self.SEARCH], broken=[url])
        assert G.discover_county(page, "Lumpkin") is None

    def test_the_page_with_a_search_field_wins(self):
        url = self._url()
        page = _QPage(links=[self.SEARCH],
                      fields={url: {"id": "ctlBodyPane_ctl02_ctl01_txtParcelID",
                                    "pane": "ctlBodyPane_ctl02_ctl01"}})
        meta = G.discover_county(page, "Lumpkin")
        assert meta["found"] is True
        assert (meta["app_id"], meta["layer_id"], meta["search_page_id"]) \
            == ("991", "20168", "8780")
        assert meta["search_url"] == url

    def test_a_county_with_rendered_pages_but_no_search_is_an_answer(self):
        page = _QPage(links=[self.SEARCH])       # renders, no field
        assert G.discover_county(page, "Lumpkin") == {
            "found": False, "reason": "no_search_page"}


@pytest.fixture
def strict_browser(monkeypatch):
    """Browser stubbed, registry writes recorded, discovery set per test."""
    calls = {"discover": [], "saved": []}

    @contextmanager
    def _ctx():
        yield _FakePage()

    monkeypatch.setattr(G, "camoufox_context", _ctx)
    monkeypatch.setattr(G, "load_apps", lambda: {})
    monkeypatch.setattr(G, "save_apps",
                        lambda apps: calls["saved"].append(dict(apps)))

    def _stub(result):
        def _discover(page, county):
            calls["discover"].append(county)
            return result
        monkeypatch.setattr(G, "discover_county", _discover)

    calls["stub"] = _stub
    return calls


class TestDiscoveryIsHonest:
    def test_could_not_answer_is_never_cached(self, ga_db, strict_browser):
        """A browser that had a bad minute must not blacklist a county for good."""
        conn = _ensure_db(ga_db)
        _insert(conn, "ga_tax_rentals", "Bibb", parcel="BC67-0120")
        conn.commit()
        conn.close()
        strict_browser["stub"](None)
        stats = G.enrich_db()
        assert stats["failed"] == 1
        assert strict_browser["saved"] == []
        # ...and the row is still queued for the next pass.
        assert G.enrich_db()["processed"] == 1

    def test_a_county_is_asked_once_per_pass(self, ga_db, strict_browser):
        conn = _ensure_db(ga_db)
        for i in range(3):
            _insert(conn, "ga_tax_rentals", "Bibb", parcel=f"BC67-01{i}")
        conn.commit()
        conn.close()
        strict_browser["stub"](None)
        stats = G.enrich_db()
        assert stats["processed"] == 3
        assert strict_browser["discover"] == ["bibb"]

    def test_no_search_page_is_cached_once(self, ga_db, strict_browser):
        conn = _ensure_db(ga_db)
        _insert(conn, "ga_tax_rentals", "Fannin", parcel="0016 012C")
        conn.commit()
        conn.close()
        strict_browser["stub"]({"found": False, "reason": "no_search_page"})
        stats = G.enrich_db()
        assert stats["skipped_no_app"] == 1
        assert strict_browser["saved"][-1]["fannin"]["found"] is False



# ---------------------------------------------------------------------------
# rentals verifiability: situs address, building verdict, working map link
# ---------------------------------------------------------------------------

TROUP_CARD = {
    "parcel number": "0503C014003",
    "location address": "106 DIX ST",
    "class": "R3-Residential",
    "acres": "0.15",
    "style": "One Family",
    "heated square feet": "1400",
    "number of bedrooms": "3",
    "year built": "1900",
}


class TestRentalsVerification:
    def test_pin_shapes_are_not_addresses(self):
        assert G.is_pin_address("Parcel 0503C 014")
        assert G.is_pin_address("0503C 014 003")
        assert not G.is_pin_address("106 DIX ST")
        assert not G.is_pin_address("37 Lafayette Drive")
        assert not G.is_pin_address("")
        assert not G.is_pin_address(None)

    def test_situs_reads_location_not_mailing(self):
        situs = G.record_situs(TROUP_CARD)
        assert situs["street"] == "106 DIX ST"
        # Troup's card has no clean city/zip cell — empty, never invented
        assert situs["city"] == "" and situs["zip"] == ""
        mailed = G.record_situs({"mailing address": "PO BOX 741 HOGANSVILLE"})
        assert mailed["street"] == ""     # where the bill goes ≠ where the land is
        z = G.record_situs({"situs address": "5 MAIN ST",
                            "city": "LaGrange", "zip code": "30240-1234"})
        assert z == {"street": "5 MAIN ST", "city": "LaGrange",
                     "zip": "30240-1234"}

    def test_building_verdict_evidence_order(self):
        assert G.building_verdict(TROUP_CARD) == 1          # 1400 heated SF
        assert G.building_verdict({"heated square feet": "0",
                                   "class": "A-Agricultural"}) == 0
        # a lingering style row cannot outvote an unimproved class
        assert G.building_verdict({"class": "U-Unimproved",
                                   "style": "One Family"}) == 0
        # residential class + style, no SF row published: still a building
        assert G.building_verdict({"class": "R3-Residential",
                                   "style": "One Family"}) == 1
        # silent cards stay NULL — a false 1 buys dirt
        assert G.building_verdict({"acres": "40"}) is None
        assert G.building_verdict({"class": "C-Commercial"}) is None

    def test_city_from_notice(self):
        assert G.city_from_notice(
            "situate, lying and being in the City of LaGrange, "
            "Troup County, Georgia") == "LaGrange"
        assert G.city_from_notice("being in the Municipality of Winterville, "
                                  "Clarke County") == "Winterville"
        assert G.city_from_notice("in Troup County, Georgia") == ""
        assert G.city_from_notice(None) == ""

    def test_map_link_pin_first_and_never_bare(self):
        link = G.google_maps_link("106 DIX ST", "LaGrange", "30240",
                                  32.8868, -85.0412)
        assert link == ("https://www.google.com/maps/search/"
                        "?api=1&query=32.8868,-85.0412")
        link = G.google_maps_link("106 DIX ST", "LaGrange")
        assert link.startswith("https://www.google.com/maps/search/")
        assert "DIX" in link.upper() and "LAGRANGE" in link.upper()
        # a street with no city/zip is not a searchable place
        assert G.google_maps_link("106 DIX ST", "") == ""

    def test_map_link_falls_back_to_a_county_scoped_search(self):
        """A Troup notice sells the parcel — the county is certain even
        when no city is, and a road inside one county is findable."""
        link = G.google_maps_link("395 PINE HILL RD", "", county="Troup")
        assert link.startswith("https://www.google.com/maps/search/")
        assert "PINE" in link.upper() and "TROUP" in link.upper()
        # a PIN is still never searchable, county or not
        assert G.google_maps_link("Parcel 0521 000", "", county="Troup") == ""

    def test_geocode_must_stay_in_the_county_the_notice_sold(self):
        """Measured 2026-12-03: city-less '395 PINE HILL RD, GA' resolved
        to Bainbridge — 60 miles from Troup County — and poisoned the
        row's city/zip/pin. The town/ZIP index vetoes that."""
        from scraper.geo_lookup import load_index
        idx = load_index()

        def payload(city, zc):
            return {"result": {"addressMatches": [{
                "coordinates": {"x": -84.61, "y": 30.99},
                "addressComponents": {"state": "GA", "city": city,
                                      "zip": zc}}]}}

        assert G.parse_census_match(payload("BAINBRIDGE", "39817"),
                                    county="Troup", index=idx) is None
        # 30241 spans troup+meriwether — a Troup row accepts
        assert G.parse_census_match(payload("LAGRANGE", "30241"),
                                    county="Troup", index=idx) is not None
        # a place the index has never heard of is unknown, not a conflict
        assert G.parse_census_match(payload("SOMEWHERE", "99999"),
                                    county="Troup", index=idx) is not None
        # no county/index given: state guard alone (unit-level callers)
        assert G.parse_census_match(payload("BAINBRIDGE", "39817")) is not None

    def test_census_match_reads_both_response_shapes(self):
        """Two shapes, both real (geocoding.geo.census.gov): the LIVE one
        is ESRI-style camelCase — ``coordinates.x/y`` + ``addressComponents``
        with ``zip`` — measured 2026-12-03; the documented one is
        ``geocode.x/y`` + ``address_components`` with ``zin``. Reading
        either shape alone silently geocoded 0/7."""
        live = {"result": {"addressMatches": [{
            "matchedAddress": "106 DIX ST, LAGRANGE, GA, 30241",
            "coordinates": {"x": -85.024142, "y": 33.034244},
            "addressComponents": {"state": "GA", "city": "LAGRANGE",
                                  "zip": "30241"}}]}}
        got = G.parse_census_match(live)
        assert got["lat"] == 33.034244 and got["lon"] == -85.024142
        assert got["city"] == "LAGRANGE" and got["zip"] == "30241"
        documented = {"result": {"addressMatches": [{
            "geocode": {"x": -85.03, "y": 32.89},
            "address_components": {"state": "GA", "city": "LaGrange",
                                   "zin": "30240"}}]}}
        got = G.parse_census_match(documented)
        assert got["lat"] == 32.89 and got["zip"] == "30240"
        # wrong state: a "106 Dix St" in Alabama is a wrong pin, refused
        live["result"]["addressMatches"][0]["addressComponents"][
            "state"] = "AL"
        assert G.parse_census_match(live) is None
        assert G.parse_census_match({}) is None
        assert G.parse_census_match({"result": {"addressMatches": []}}) is None

    def test_vacant_style_outvotes_residential_class(self):
        # "R3-Residential" is the TAX USE ZONE; a Vacant style row says
        # nothing is built there — that is exactly the raw-land trap.
        assert G.building_verdict({"class": "R3-Residential",
                                   "style": "Vacant"}) == 0
        assert G.building_verdict({"class": "R3-Residential",
                                   "style": "One Family"}) == 1


class TestEnrichDbVerification:
    def _rental(self, conn, **kw):
        if "parcel" in kw:
            kw["parcel_number"] = kw.pop("parcel")
        base = dict(source="ga_tax_rentals", source_listing_id=kw.pop("lid"),
                    url="http://x", address=None, city=None, county="Troup",
                    state="GA", zip_code=None, latitude=None, longitude=None,
                    price_cents=0, acres=None, parcel_number=None)
        base.update(kw)
        _, row = insert_property(conn, **base)
        return row["id"]

    def test_settled_acres_row_still_queues_for_verifiability(
            self, ga_db, fake_browser, monkeypatch):
        """The board's troup rows: acreage settled, but nothing a buyer can
        click — the queue must take them again for situs/verdict/map."""
        conn = _ensure_db(ga_db)
        pid = self._rental(
            conn, lid="t1", parcel="0503C 014 003", acres=0.15,
            address="Parcel 0503C 014",
            raw_source_text="... in the City of LaGrange, Troup County, "
                            "Georgia ...")
        conn.execute("UPDATE properties SET acres_source='qpublic'"
                     " WHERE id=?", (pid,))
        conn.commit()
        _patch_records(monkeypatch, {
            ("pin", "0503C 014 003"): {
                "fields": dict(TROUP_CARD), "acres": 0.15,
                "url": "https://qpublic/rec1"}})
        monkeypatch.setattr(G, "geocode_in_browser",
                            lambda page, q, county="", index=None:
                            {"lat": 32.8868, "lon": -85.0412,
                             "city": "LaGrange", "zip": "30240"})
        stats = G.enrich_db()
        assert stats["processed"] == 1 and stats["situs_filled"] == 1
        row = conn.execute("SELECT * FROM properties WHERE id=?",
                           (pid,)).fetchone()
        assert row["address"] == "106 DIX ST"        # PIN replaced
        assert row["city"] == "LaGrange"             # from the notice
        assert row["has_building"] == 1
        assert row["land_use"] == "R3-Residential"
        assert abs(row["latitude"] - 32.8868) < 1e-6
        assert "query=32.8868,-85.0412" in row["google_maps_url"]
        conn.close()

    def test_pin_shaped_address_never_anchors_the_address_search(
            self, ga_db, fake_browser, monkeypatch):
        conn = _ensure_db(ga_db)
        self._rental(conn, lid="t2", parcel=None,
                     address="Parcel 0521 000")
        _patch_records(monkeypatch, {})   # nothing would match anyway
        stats = G.enrich_db()
        assert stats["processed"] == 1 and stats["unmatched"] == 1
        conn.close()

    def test_mountains_rows_do_not_requeue_for_verdicts(
            self, ga_db, fake_browser, monkeypatch):
        """A settled GA mountains row with a real address is done; the
        rentals verifiability clause must not re-pay browser sessions."""
        conn = _ensure_db(ga_db)
        pid = self._rental(conn, lid="m1", source="ga_publicnotice",
                           county="Gilmer", acres=0.89,
                           address="37 Lafayette Drive")
        conn.execute("UPDATE properties SET acres_source='qpublic'"
                     " WHERE id=?", (pid,))
        conn.commit()
        assert G.enrich_db()["processed"] == 0
        conn.close()
