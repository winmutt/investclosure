"""Rentals vertical tests: RentCast screen, scope, scraper, dashboard.

The product: GA tax sales within 100 mi of downtown Atlanta in towns where
RentCast says a small house rents near $1,000/mo. What must hold:

  * the zip screen judges rent band / listing counts / sale cheapness;
  * scope = screened counties (∩ radius), with a radius-only fallback and
    an EMPTY refusal when neither data file exists (never "all GA");
  * the scraper writes tax-only rows under its own source, keeps small
    town lots (the mountains MIN_ACRES floor must not apply), and rows
    carry the area market rent;
  * the dashboard serves rentals as its own board and keeps those rows
    OFF the mountains board.
"""
import base64
import json

import pytest

from scraper.config import config, VERTICALS, RENTAL_SOURCES
from scraper import rent_scope
from scraper.rentcast import judge, summarize_market


def _markets_file(tmp_path, entries):
    p = tmp_path / "rent_markets.json"
    p.write_text(json.dumps({"generated": "2026-11-21", "zips": entries}))
    return str(p)


def _atl_file(tmp_path, counties):
    p = tmp_path / "county_radius_atlanta.json"
    p.write_text(json.dumps({"counties": counties}))
    return str(p)


class TestRentCastScreen:
    """summarize_market + judge — the rent-band logic, no network."""

    def _payload(self, rent3=1050, listings3=12, median_price=140000):
        return {
            "zipCode": "30517",
            "rentalData": {
                "medianRent": 1100, "averageRent": 1150, "totalListings": 30,
                "dataByBedrooms": [
                    {"bedrooms": 3, "medianRent": rent3,
                     "totalListings": listings3},
                    {"bedrooms": 2, "medianRent": 950, "totalListings": 9},
                ],
            },
            "saleData": {"medianPrice": median_price, "totalListings": 40},
        }

    def test_summary_picks_small_home_rent(self):
        s = summarize_market(self._payload())
        assert s["rent_small_home"] == 1050
        assert s["rent_basis"] == "3bd"
        assert s["median_price"] == 140000

    def test_summary_falls_back_to_2bd(self):
        payload = self._payload()
        payload["rentalData"]["dataByBedrooms"] = [
            {"bedrooms": 4, "medianRent": 1500, "totalListings": 3},
            {"bedrooms": 2, "medianRent": 950, "totalListings": 6},
        ]
        s = summarize_market(payload)
        assert s["rent_small_home"] == 950
        assert s["rent_basis"] == "2bd"

    def test_pass_in_band_cheap_enough(self):
        res = judge(summarize_market(self._payload()))
        assert res["verdict"] == "pass"
        assert res["gross_yield_pct"] == round(1050 * 12 / 140000 * 100, 1)

    def test_fail_when_rent_far_off_band(self):
        res = judge(summarize_market(self._payload(rent3=1900)))
        assert res["verdict"] == "fail"

    def test_borderline_when_too_few_listings(self):
        res = judge(summarize_market(self._payload(listings3=1)),
                    min_listings=4)
        assert res["verdict"] == "borderline"

    def test_borderline_when_price_above_cap(self):
        res = judge(summarize_market(self._payload(median_price=300000)))
        assert res["verdict"] == "borderline"
        res = judge(summarize_market(self._payload(median_price=600000)))
        assert res["verdict"] == "fail"

    def test_no_data_when_no_rentals(self):
        payload = self._payload()
        payload.pop("rentalData")
        res = judge(summarize_market(payload))
        assert res["verdict"] == "no_data"


class TestRentScope:
    """County scope (the whole radius since 2026-12-04) + rent stamp."""

    def test_scope_is_the_whole_radius_screen_or_no_screen(self, tmp_path,
                                                           monkeypatch):
        """The screen no longer gates the scope: every in-radius county
        scrapes, fail-verdicted ones included. The radius table alone
        decides, and a far county stays out even with a pass zip."""
        monkeypatch.setattr(rent_scope, "MARKETS_PATH", _markets_file(tmp_path, {
            "30517": {"verdict": "pass", "counties": ["jackson"],
                      "rent": 1000},
            "30547": {"verdict": "borderline", "counties": ["white"],
                      "rent": 900},
            "30102": {"verdict": "fail", "counties": ["cherokee"]},
            "31088": {"verdict": "pass", "counties": ["dooly"]},  # out of radius
        }))
        monkeypatch.setattr(rent_scope, "ATL_TABLE_PATH", _atl_file(tmp_path, {
            "GA/jackson": {"boundary_mi": 60, "measured": True},
            "GA/white": {"boundary_mi": 80, "measured": True},
            "GA/cherokee": {"boundary_mi": 35, "measured": True},
            "GA/dooly": {"boundary_mi": 150, "measured": True},
        }))
        monkeypatch.setattr(config, "RENT_RADIUS_MILES", 100.0)
        assert rent_scope.target_counties() == ["cherokee", "jackson", "white"]

    def test_unmeasured_counties_cannot_prove_in(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rent_scope, "MARKETS_PATH", str(tmp_path / "x"))
        monkeypatch.setattr(rent_scope, "ATL_TABLE_PATH", _atl_file(tmp_path, {
            "GA/houston": {"boundary_mi": 80, "measured": False},
            "GA/jackson": {"boundary_mi": 60, "measured": True},
        }))
        monkeypatch.setattr(config, "RENT_RADIUS_MILES", 100.0)
        assert rent_scope.target_counties() == ["jackson"]

    def test_screened_everything_out_still_scrapes_the_radius(
            self, tmp_path, monkeypatch):
        """A run of fails must NOT empty the scope — the screen measures
        rent on a capped sample; it does not decide what may post."""
        monkeypatch.setattr(rent_scope, "MARKETS_PATH", _markets_file(tmp_path, {
            "30102": {"verdict": "fail", "counties": ["cherokee"]},
        }))
        monkeypatch.setattr(rent_scope, "ATL_TABLE_PATH", _atl_file(tmp_path, {
            "GA/cherokee": {"boundary_mi": 35, "measured": True},
        }))
        monkeypatch.setattr(config, "RENT_RADIUS_MILES", 100.0)
        assert rent_scope.target_counties() == ["cherokee"]

    def test_no_radius_table_means_no_scope(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rent_scope, "MARKETS_PATH", str(tmp_path / "a"))
        monkeypatch.setattr(rent_scope, "ATL_TABLE_PATH", str(tmp_path / "b"))
        assert rent_scope.target_counties() == []
        assert "NO SCOPE" in rent_scope.describe_scope()

    def test_county_rent_prefers_qualifying_zips(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rent_scope, "MARKETS_PATH", _markets_file(tmp_path, {
            "30517": {"verdict": "pass", "counties": ["jackson"], "rent": 1000},
            "30518": {"verdict": "pass", "counties": ["jackson"], "rent": 1100},
            "30519": {"verdict": "fail", "counties": ["jackson"], "rent": 1800},
        }))
        assert rent_scope.county_rent("jackson") == 1050
        assert rent_scope.county_rent("nope") is None


class TestRentalsScraper:
    """GATaxRentalsScraper — tax-only policy, scope, small lots, source."""

    BUNDLED = (
        "PUBLIC NOTICE TAX SALE. COUNTY OF WHITE, GEORGIA. "
        "File #: 12 Map/Parcel Number: 045 012 Defendant DOE "
        "being known as 111 Holly Springs Road containing 1.5 acres. "
        "File #: 13 Map/Parcel Number: 045 013 Defendant ROE "
        "known as 222 Hollis Lane, 0.4 acres. "
        "Sale pursuant to tax sale law, first Tuesday in January 2027."
    )

    def _scraper(self):
        from scraper.ga_tax_rentals import GATaxRentalsScraper
        return GATaxRentalsScraper(solve_captcha=False)

    def test_source_is_a_rental_source(self):
        from scraper.ga_tax_rentals import GATaxRentalsScraper
        assert GATaxRentalsScraper.SOURCE_NAME in RENTAL_SOURCES

    def test_tax_sales_category_only(self):
        assert self._scraper()._get_categories() == "Tax Sales"

    def test_mortgage_signal_pinned_off(self):
        text = ("NOTICE OF SALE UNDER POWER — security deed, Georgia. "
                "Will sell lot 12 in block 4.")
        from scraper.ga_tax_rentals import GATaxRentalsScraper
        assert GATaxRentalsScraper._is_mortgage_foreclosure(text) is False

    def test_rows_written_under_rentals_source(self):
        props = self._scraper()._parse_parcels(
            self.BUNDLED, "white", "2027-01-05", "http://x/ID=1",
            kind="tax_foreclosure", source="ga_tax_rentals")
        assert props and all(p["source"] == "ga_tax_rentals" for p in props)

    def test_mountain_county_rows_keep_their_source(self):
        """ga_publicnotice defaults unchanged by the shared parser."""
        from scraper.ga_publicnotice import GAPublicNoticeScraper
        props = GAPublicNoticeScraper()._parse_parcels(
            self.BUNDLED, "white", "2027-01-05", "http://x/ID=1")
        assert props and all(p["source"] == "ga_publicnotice" for p in props)

    def test_small_lots_survive_the_filter(self, monkeypatch):
        scraper = self._scraper()
        monkeypatch.setattr(scraper, "_get_target_counties",
                            lambda: {"white"})
        props = [
            {"county": "White", "acres": 0.4},   # town lot — the product
            {"county": "White", "acres": None},  # unknown acres
            {"county": "Fulton", "acres": 2.0},  # outside scope
        ]
        kept = scraper._apply_county_acreage_filter(props)
        assert [p["county"] for p in kept] == ["White", "White"]

    def test_scope_comes_from_rent_scope(self, monkeypatch):
        from scraper import ga_tax_rentals
        monkeypatch.setattr(ga_tax_rentals.rent_scope, "target_counties",
                            lambda: ["jackson", "white"])
        assert self._scraper()._get_target_counties() == {"jackson", "white"}


class TestInsertPlumbing:
    def test_market_rent_inserted_and_refreshed(self, tmp_path):
        from scraper.db import _ensure_db, insert_property
        conn = _ensure_db(tmp_path / "rent.db")
        kw = dict(source="ga_tax_rentals", source_listing_id="r1", url=None,
                  address="111 Main St", city=None, county="White", state="GA",
                  zip_code=None, latitude=None, longitude=None,
                  price_cents=50000, property_type="tax_foreclosure")
        _, row = insert_property(conn, market_rent_monthly=1050, **kw)
        assert row["market_rent_monthly"] == 1050
        # A re-sighting without a value never clobbers it…
        _, row = insert_property(conn, market_rent_monthly=None, **kw)
        assert row["market_rent_monthly"] == 1050
        # …and a refreshed screen value wins.
        _, row = insert_property(conn, market_rent_monthly=990, **kw)
        assert row["market_rent_monthly"] == 990
        conn.close()

    def test_acreage_reap_exempts_rentals(self, tmp_path):
        from scraper.db import _ensure_db, insert_property, archive_below_acres
        conn = _ensure_db(tmp_path / "rent.db")
        base = dict(url=None, address=None, city=None, county="White",
                    state="GA", zip_code=None, latitude=None, longitude=None,
                    price_cents=10000, property_type="tax_foreclosure")
        insert_property(conn, source="ga_tax_rentals",
                        source_listing_id="keep-me", acres=0.4, **base)
        insert_property(conn, source="other", source_listing_id="reap-me",
                        acres=0.4, **base)
        archived = archive_below_acres(conn, 1.1,
                                       include_sources=["ga_tax_rentals",
                                                        "other"],
                                       exclude_sources=RENTAL_SOURCES)
        assert archived == 1
        status = dict(conn.execute(
            "SELECT source_listing_id, status FROM properties").fetchall())
        assert status["keep-me"] == "active"
        assert status["reap-me"] == "archived"
        conn.close()


class TestRentalsDashboard:
    """The '/' route: vertical boards, counts, and mountains isolation."""

    @pytest.fixture()
    def app(self, tmp_path, monkeypatch):
        from scraper.server import app
        from scraper.config import config as cfg
        cfg.db_path = tmp_path / "test.db"
        app.config["TESTING"] = True
        app.config["SECRET_KEY"] = "test-secret"
        token = base64.b64encode(b"winmutt:1234asdf").decode()
        orig = app.test_client

        def authed(*a, **kw):
            client = orig(*a, **kw)
            client.environ_base["HTTP_AUTHORIZATION"] = f"Basic {token}"
            return client

        monkeypatch.setattr(app, "test_client", authed)
        return app

    @staticmethod
    def _seed():
        from scraper.db import _ensure_db, insert_property
        conn = _ensure_db()
        base = dict(url=None, city=None, zip_code=None, latitude=None,
                    longitude=None, price_cents=100000)
        insert_property(conn, source="ga_publicnotice",
                        source_listing_id="mtg1", address="9 Mountain Rd",
                        county="White", state="GA", acres=5.0,
                        property_type="tax_foreclosure", **base)
        insert_property(conn, source="nc_publicnotice",
                        source_listing_id="nc1", address="8 Ridge Rd",
                        county="Macon", state="NC", acres=5.0,
                        property_type="tax_foreclosure", **base)
        insert_property(conn, source="ga_tax_rentals",
                        source_listing_id="rent1", address="111 Main St",
                        county="Jasper", state="GA",
                        property_type="tax_foreclosure", acres=0.4,
                        market_rent_monthly=1050, **base)
        conn.close()

    def test_rentals_row_not_on_mountains_board(self, app):
        self._seed()
        with app.test_client() as client:
            html = client.get("/?st=GA").get_data(as_text=True)
        assert "9 Mountain Rd" in html
        assert "111 Main St" not in html
        # GA's state-tab count excludes the rentals row (1, not 2).
        assert "GA <span class=\"tab-count\">1</span>" in html
        # Vertical tab carries its own count (1 rentals row, 2 mountains).
        assert 'href="/?vt=rentals"' in html

    def test_rentals_board_isolates_its_rows(self, app):
        self._seed()
        with app.test_client() as client:
            html = client.get("/?vt=rentals").get_data(as_text=True)
        assert "111 Main St" in html
        assert "9 Mountain Rd" not in html
        assert "8 Ridge Rd" not in html
        # GA is the only state on the rentals board.
        assert "1050" in html or "$1,050" in html or "≈$" in html

    def test_stub_vertical_renders_stub(self, app):
        self._seed()
        with app.test_client() as client:
            html = client.get("/?vt=beach").get_data(as_text=True)
        assert "coming soon" in html

    def test_unknown_vertical_falls_back_to_default(self, app):
        self._seed()
        with app.test_client() as client:
            html = client.get("/?vt=bogus&st=GA").get_data(as_text=True)
        assert "9 Mountain Rd" in html


class TestRentCastBudget:
    """The monthly request cap — a free plan must never see overage.

    The ledger (data/rentcast_usage.json) is the single source of truth:
    it anchors a window, counts ATTEMPTS (not successes), rolls monthly
    exactly like the provider's quota, and get_json refuses past the cap
    before any network or key handling happens.
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "data_dir", tmp_path)
        monkeypatch.setattr(config, "RENTCAST_MONTHLY_BUDGET", 50)

    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch):
        """A free-plan meter is a hard boundary: no test may reach the
        API. get_json imports curl_cffi lazily, so the wall goes on the
        library attribute itself — any call that slipped past every guard
        dies here loudly instead of billing us. (It earned its place: the
        zero-budget test relied on an unset key to stop before HTTP, and
        stopped doing so the day a real key landed in .env.)"""
        def _boom(*args, **kwargs):
            raise AssertionError(
                "test attempted a REAL RentCast request — patch the "
                "budget/key or stub curl_cffi.requests.get explicitly")
        monkeypatch.setattr("curl_cffi.requests.get", _boom)

    def test_first_use_anchors_window(self, tmp_path):
        from datetime import date
        from scraper.rentcast import budget_status
        s = budget_status(today=date(2026, 11, 27))
        assert s["window_start"] == "2026-11-27"
        assert s["calls"] == 0 and s["remaining"] == 50

    def test_add_month_clamps(self):
        from datetime import date
        from scraper.rentcast import _add_month
        assert _add_month(date(2026, 1, 31)) == date(2026, 2, 28)
        assert _add_month(date(2026, 12, 5)) == date(2027, 1, 5)

    def test_window_rolls_on_the_billing_day(self, tmp_path):
        from datetime import date
        from scraper.rentcast import budget_status
        (tmp_path / "rentcast_usage.json").write_text(
            json.dumps({"window_start": "2026-11-22", "calls": 50}))
        # Day before the roll: spent is spent.
        s = budget_status(today=date(2026, 12, 21))
        assert s["calls"] == 50 and s["remaining"] == 0
        # The roll day itself: fresh window, zeroed count.
        s = budget_status(today=date(2026, 12, 22))
        assert s["window_start"] == "2026-12-22"
        assert s["calls"] == 0 and s["remaining"] == 50

    def test_count_call_persists(self, tmp_path):
        from scraper.rentcast import _count_call, budget_status
        s = _count_call()
        assert s["calls"] == 1 and s["remaining"] == 49
        _count_call()
        assert budget_status()["calls"] == 2
        assert json.loads(
            (tmp_path / "rentcast_usage.json").read_text())["calls"] == 2

    def test_get_json_refuses_past_cap_before_any_network(self, tmp_path,
                                                          monkeypatch):
        from scraper.rentcast import BudgetExhausted, get_json
        (tmp_path / "rentcast_usage.json").write_text(
            json.dumps({"window_start": "2026-11-22", "calls": 50}))
        # A usable-looking key: if the guard mis-ordered, this would try the
        # network instead — the BudgetExhausted type IS the no-network proof.
        monkeypatch.setattr(config, "RENTCAST_API_KEY", "looks-valid")
        with pytest.raises(BudgetExhausted):
            get_json("/markets", {"zipCode": "30517"})

    def test_missing_key_error_survives_when_budget_open(self, monkeypatch):
        from scraper.rentcast import BudgetExhausted, RentCastError, get_json
        monkeypatch.setattr(config, "RENTCAST_API_KEY", "")
        with pytest.raises(RentCastError):
            get_json("/markets", {"zipCode": "30517"})

    def test_zero_budget_disables_the_guard(self, tmp_path, monkeypatch):
        from scraper.rentcast import BudgetExhausted, RentCastError, get_json
        monkeypatch.setattr(config, "RENTCAST_MONTHLY_BUDGET", 0)
        (tmp_path / "rentcast_usage.json").write_text(
            json.dumps({"window_start": "2026-11-22", "calls": 999}))
        from scraper.rentcast import budget_status
        assert budget_status()["remaining"] is None
        # The gate that remains once the guard is off is the key check —
        # patched EMPTY on purpose. An unset-key assumption would have
        # shipped a live request the moment .env carried a real one.
        monkeypatch.setattr(config, "RENTCAST_API_KEY", "")
        with pytest.raises(RentCastError):  # key error, not budget error
            get_json("/markets", {"zipCode": "30517"})


class TestRankQueue:
    """Census-rank order = where the 50 paid calls should go first."""

    ZIPS = {"00001": {"counties": ["x"], "mi_atl": 50},
            "00002": {"counties": ["x"], "mi_atl": 20},
            "00003": {"counties": ["x"], "mi_atl": 90},
            "00004": {"counties": ["x"], "mi_atl": 10},
            "00005": {"counties": ["x"], "mi_atl": 70},
            "00006": {"counties": ["x"], "mi_atl": 30}}

    ACS = {"00001": {"rent": 1800, "units": 5000},   # far out, thick
           "00002": {"rent": 1010, "units": 120},    # in band, THIN
           "00003": {"rent": 700, "units": 800},     # near band (>=640)
           "00004": {"rent": 1000, "units": 900},    # in band, thick
           # 00005: no ACS at all
           "00006": {"rent": None, "units": None}}   # ACS knows nothing

    def test_band_leads_thin_demotes_within_band(self):
        from scraper.rent_market_scan import rank_queue
        q = rank_queue(["00005", "00006", "00001", "00003", "00002",
                        "00004"], self.ZIPS, self.ACS,
                       rent_min=800, rent_max=1200)
        # in-band: thick 00004 then thin 00002; near-band 00003; far 00001;
        # no-ACS last, nearest-Atlanta-first (00006 mi 30 < 00005 mi 70).
        assert q == ["00004", "00002", "00003", "00001", "00006", "00005"]

    def test_within_band_closer_to_band_wins(self):
        from scraper.rent_market_scan import rank_queue
        acs = {"a": {"rent": 810, "units": 900}, "b": {"rent": 1000,
                                                       "units": 900}}
        zips = {"a": {"counties": ["x"], "mi_atl": 10},
                "b": {"counties": ["x"], "mi_atl": 10}}
        # 1000 is mid-band (dist 0); 810 is in-band too (dist 0) —
        # then -units tie, then zip: deterministic, no input-order leak.
        assert rank_queue(["a", "b"], zips, acs,
                          rent_min=800, rent_max=1200) == ["a", "b"]


class TestInventoryBoost:
    """Counties that POST the product screen first within their band."""

    ZIPS = {"11111": {"counties": ["troup"], "mi_atl": 80},
            "22222": {"counties": ["x"], "mi_atl": 5},
            "33333": {"counties": ["troup"], "mi_atl": 90}}
    ACS = {"11111": {"rent": 1000, "units": 900},   # in band, far
           "22222": {"rent": 1000, "units": 9900},  # in band, thick, near
           "33333": {"rent": 1500, "units": 900}}   # near-band, inventory

    def test_inventory_wins_within_band_but_not_across_it(self):
        from scraper.rent_market_scan import rank_queue
        # Without the boost: thick+near 22222 beats far 11111.
        plain = rank_queue(["11111", "22222", "33333"], self.ZIPS, self.ACS,
                           rent_min=800, rent_max=1200)
        assert plain == ["22222", "11111", "33333"]
        # With it: the inventory county's in-band zip goes first, but the
        # inventory near-band zip still stays behind both in-band zips —
        # supply sharpens WHERE to look, ACS still says WHAT it rents for.
        boosted = rank_queue(["11111", "22222", "33333"], self.ZIPS,
                             self.ACS, rent_min=800, rent_max=1200,
                             inventory=frozenset({"troup"}))
        assert boosted == ["11111", "22222", "33333"]

    def test_boost_covers_the_no_acs_tier(self):
        from scraper.rent_market_scan import rank_queue
        zips = {"a": {"counties": ["troup"], "mi_atl": 95},
                "b": {"counties": ["x"], "mi_atl": 5}}
        # both unknown to ACS: inventory-first even when farther
        assert rank_queue(["a", "b"], zips, {}, rent_min=800,
                          rent_max=1200) == ["b", "a"]
        assert rank_queue(["a", "b"], zips, {}, rent_min=800,
                          rent_max=1200,
                          inventory=frozenset({"troup"})) == ["a", "b"]

    def test_inventory_counties_reads_the_board(self, tmp_path, monkeypatch):
        from scraper.db import _ensure_db, insert_property
        from scraper import rent_scope
        db = tmp_path / "inv.db"
        conn = _ensure_db(db)

        def add(county, status, reason, source="ga_tax_rentals"):
            _, row = insert_property(
                conn, source=source, source_listing_id=f"{county}{status}",
                url=None, address=f"1 {county} St", city=None, county=county,
                state="GA", zip_code=None, latitude=None, longitude=None,
                price_cents=90000, property_type="tax_foreclosure",
                acres=0.5, auction_date="2027-01-05")
            if status == "archived":
                conn.execute(
                    "UPDATE properties SET status='archived', "
                    "archive_reason=? WHERE id=?", (reason, row["id"]))
            return row["id"]

        add("Troup", "active", None)
        add("Bibb", "archived", "auction_passed (sale 2026-12-01)")
        add("Walker", "archived", "rent_screen_fail (zip 30750 fail)")
        add("Fulton", "archived", "threshold_reap", source="zillow")
        add("Bartow", "active", None, source="zillow")
        conn.commit()
        conn.close()
        monkeypatch.setattr(config, "db_path", db)
        monkeypatch.setattr(rent_scope, "load_markets",
                            lambda: {"30046": {"verdict": "fail",
                                               "counties": ["bibb"]}})
        # active rentals + temporally-archived rentals ONLY: a passed sale
        # still means the county posts the product; a verdict/threshold
        # archive and every mountains source say nothing here. And a county
        # the screen condemned stays out even with passed-sale supply —
        # its answer is already paid for.
        assert rent_scope.inventory_counties() == frozenset({"troup"})

    def test_auction_passed_supply_boosts_an_endorsed_county(
            self, tmp_path, monkeypatch):
        from scraper.db import _ensure_db, insert_property
        from scraper import rent_scope
        db = tmp_path / "inv2.db"
        conn = _ensure_db(db)
        insert_property(conn, source="ga_tax_rentals",
                        source_listing_id="b1", url=None, address="1 B St",
                        city=None, county="Bibb", state="GA", zip_code=None,
                        latitude=None, longitude=None, price_cents=90000,
                        property_type="tax_foreclosure", acres=0.5,
                        auction_date="2026-12-01")
        conn.execute("UPDATE properties SET status='archived', "
                     "archive_reason='auction_passed (sale 2026-12-01)'")
        conn.commit()
        conn.close()
        monkeypatch.setattr(config, "db_path", db)
        monkeypatch.setattr(rent_scope, "load_markets",
                            lambda: {"31204": {"verdict": "pass",
                                               "counties": ["bibb"]}})
        # bibb sold 73 homes in December and PASSES the screen: its January
        # zips are the single best place to spend the next window
        assert rent_scope.inventory_counties() == frozenset({"bibb"})

    def test_inventory_counties_degrades_to_empty(self, tmp_path,
                                                  monkeypatch):
        from scraper.rent_scope import inventory_counties
        # a DB path with no schema: ranking must continue WITHOUT the boost,
        # not crash and not pretend every county is unknown-but-first
        monkeypatch.setattr(config, "db_path", tmp_path / "nothing.db")
        assert inventory_counties() == frozenset()


class TestScanBudgetStop:
    """The screen walk must stop AT the cap, keeping what it learned."""

    def test_pass_halts_on_budget_exhausted(self, monkeypatch):
        from scraper import rent_market_scan as rms
        from scraper.rentcast import BudgetExhausted

        calls = []

        def fake_market(zip_code):
            calls.append(zip_code)
            if len(calls) >= 2:
                raise BudgetExhausted("50/50 since 2026-11-22")
            return {"zip": zip_code, "rent_small_home": 1000,
                    "rent_basis": "3bd", "rent_basis_listings": 9,
                    "median_price": 120000}

        monkeypatch.setattr(rms, "market_for_zip", fake_market)
        zips = {str(i): {"counties": ["x"], "mi_atl": i} for i in range(1, 6)}
        out = rms.screen(zips, {}, refresh=False, limit=None, only=None,
                         only_county=None, refresh_days=28,
                         on_progress=lambda *a: None)
        assert "1" in out and out["1"]["verdict"] == "pass"
        assert "2" not in out and "3" not in out  # the walk halted
        assert calls == ["1", "2"]                # the 2nd was refused


class TestAcsFetch:
    """The free pre-rank feeds the paid screen — garbage in is refused."""

    def test_backend_payload_locates_columns_by_name(self):
        from scraper.fetch_acs_ranks import parse_backend_payload
        payload = {"response": {"data": [
            ["NAME", "GEO_ID", "B25064_001M", "B25064_001E"],
            ["ZCTA5 30517", "860Z200US30517", "61", "1810"],
            ["ZCTA5 30018", "860Z200US30018", None, "-666666666"],
            ["ZCTA5 999", "040Z00USxx", "1", "5"],  # not a ZCTA row
        ]}}
        out = parse_backend_payload(payload, "B25064")
        assert out == {"30517": 1810}          # sentinel and junk dropped

    def test_backend_payload_wrong_shape_raises(self):
        from scraper.fetch_acs_ranks import parse_backend_payload
        with pytest.raises(ValueError):
            parse_backend_payload({"response": {"data": [["GEO_ID"]]}},
                                  "B25064")
        with pytest.raises(ValueError):
            parse_backend_payload({"response": {"data": [
                ["GEO_ID", "B01003_001E"], ["860Z200US30517", "12"]]}},
                "B25064")

    def test_validate_refuses_semantically_broken_estimates(self):
        from scraper.fetch_acs_ranks import _validate
        good = {str(i): 900 for i in range(400)}
        _validate("rent", good, (100, 5000), required=True)  # no raise
        # The 2026-11-27 measured failure: a distribution table answered
        # with 6-figure counts under a rent column name.
        broken = {str(i): (900 if i % 10 else 278900) for i in range(400)}
        with pytest.raises(RuntimeError, match="outside"):
            _validate("rent", broken, (100, 5000), required=True)

    def test_validate_refuses_partial_universe(self):
        from scraper.fetch_acs_ranks import _validate
        with pytest.raises(RuntimeError, match="partial"):
            _validate("rent", {"3%02d" % i: 900 for i in range(50)},
                      (100, 5000), required=True)


class TestRentalsHygiene:
    """The board must show buyable sales, not sales that already happened
    or counties the screen condemned — and never a county it never judged.
    """

    MARKETS = {
        "30750": {"verdict": "fail", "counties": ["walker", "dade"],
                  "rent": 2600},
        "30046": {"verdict": "fail", "counties": ["gwinnett"], "rent": 2049},
        "31204": {"verdict": "pass", "counties": ["bibb"], "rent": 1200},
        "30680": {"verdict": "fail", "counties": ["barrow", "oconee"],
                  "rent": 1895},
        # oconee ALSO holds a pass zip: the best verdict endorses the county
        "30115": {"verdict": "pass", "counties": ["oconee"], "rent": 950},
    }

    @staticmethod
    def _row(conn, lid, county, auction, source="ga_tax_rentals", **kw):
        from scraper.db import insert_property
        base = dict(source=source, source_listing_id=lid, url=None,
                    address=f"{lid} Main St", city=None, county=county,
                    state="GA", zip_code=None, latitude=None, longitude=None,
                    price_cents=90000, property_type="tax_foreclosure",
                    acres=0.5, auction_date=auction)
        base.update(kw)
        _, row = insert_property(conn, **base)
        return row["id"]

    def _status(self, conn, rid):
        r = conn.execute("SELECT status, archive_reason FROM properties"
                         " WHERE id=?", (rid,)).fetchone()
        return r["status"], r["archive_reason"]

    def test_passed_sale_archives_future_rows_kept(
            self, tmp_path):
        from scraper.db import _ensure_db
        from scraper.backfill_rentals import apply_rentals_hygiene
        conn = _ensure_db(tmp_path / "h.db")
        sold = self._row(conn, "sold", "Bibb", "2026-12-01")
        upcoming = self._row(conn, "soon", "Bibb", "2027-01-05")
        undated = self._row(conn, "free", "Troup", None)
        stats = apply_rentals_hygiene(conn, today="2026-12-03")
        assert stats["archived"] == 1
        status, reason = self._status(conn, sold)
        assert status == "archived" and reason.startswith("auction_passed")
        # the audit trail carries it (dashboard History), system-actor
        aud = conn.execute("SELECT actor, action FROM audit_log WHERE"
                           " property_id=?", (sold,)).fetchall()
        assert ("system", "archive") in [(a["actor"], a["action"]) for a in aud]
        assert self._status(conn, upcoming)[0] == "active"
        assert self._status(conn, undated)[0] == "active"
        # idempotent: a second pass finds nothing new
        assert apply_rentals_hygiene(conn, today="2026-12-03")["archived"] == 0

    def test_screen_fail_reap_retired_fail_counties_keep_scraping(
            self, tmp_path):
        """2026-12-04: the scope became the whole Atlanta radius — a
        county's fail verdict measures rent, it no longer reaps rows."""
        from scraper.db import _ensure_db
        from scraper.backfill_rentals import (apply_rentals_hygiene,
                                              fail_counties)
        fails = fail_counties(self.MARKETS)
        # fail_counties itself still answers (ranking excludes them)
        assert "walker" in fails and "gwinnett" in fails
        assert "oconee" not in fails   # one pass zip endorses the county
        assert "hart" not in fails     # never screened = unknown
        conn = _ensure_db(tmp_path / "h2.db")
        walker = self._row(conn, "w", "Walker", "2027-02-02")
        gwin = self._row(conn, "g", "Gwinnett", None)
        sold = self._row(conn, "s", "Walker", "2020-01-01")
        mtn = self._row(conn, "m", "Bibb", "2020-01-01",
                        source="nc_publicnotice")
        stats = apply_rentals_hygiene(conn, today="2026-12-03")
        # only the passed sale goes; a fail-county row is product again
        assert stats["archived"] == 1
        assert self._status(conn, walker)[0] == "active"
        assert self._status(conn, gwin)[0] == "active"
        assert self._status(conn, sold)[0] == "archived"
        assert self._status(conn, mtn)[0] == "active"  # mountains untouched
        conn.close()

    def test_screen_fail_archives_revive_once(self, tmp_path):
        """The rule that archived them is retired — release those rows;
        a passed date re-archives as the honest temporal reason."""
        from scraper.db import _ensure_db
        from scraper.backfill_rentals import (apply_rentals_hygiene,
                                              revive_screen_fail_rows)
        conn = _ensure_db(tmp_path / "h4.db")
        live = self._row(conn, "lv", "Walker", "2027-02-02")
        conn.execute("UPDATE properties SET status='archived',"
                     " archive_reason='rent_screen_fail (zip 30750 fail)'"
                     " WHERE id=?", (live,))
        past = self._row(conn, "pt", "Gwinnett", "2026-11-02")
        conn.execute("UPDATE properties SET status='archived',"
                     " archive_reason='rent_screen_fail (zip 30041 fail)'"
                     " WHERE id=?", (past,))
        other = self._row(conn, "ot", "Fulton", "2027-02-02")
        conn.execute("UPDATE properties SET status='archived',"
                     " archive_reason='right_to_redeem (already sold)'"
                     " WHERE id=?", (other,))
        conn.commit()
        revived = revive_screen_fail_rows(conn)
        assert sorted(revived) == sorted([live, past])
        assert self._status(conn, other)[0] == "archived"  # rule still live
        # the re-run has nothing left to revive
        assert revive_screen_fail_rows(conn) == []
        # and the next hygiene pass keeps the live one, reaps the stale
        stats = apply_rentals_hygiene(conn, today="2026-12-03")
        assert stats["archived"] == 1
        assert self._status(conn, live)[0] == "active"
        s, r = self._status(conn, past)
        assert s == "archived" and r.startswith("auction_passed")
        conn.close()

    def test_adjourned_sale_revives_itself_on_a_live_relisting(self, tmp_path):
        """GA tax sales adjourn and re-post; the auction_passed reap is
        temporal, so a re-sighting with a FUTURE sale date revives the row.
        Archives of any other reason never revive on a re-sighting."""
        from datetime import date, timedelta
        from scraper.db import _ensure_db, insert_property
        from scraper.backfill_rentals import apply_rentals_hygiene
        conn = _ensure_db(tmp_path / "h3.db")
        past = (date.today() - timedelta(days=2)).isoformat()
        future = (date.today() + timedelta(days=30)).isoformat()
        rid = self._row(conn, "adj", "Bibb", past)
        apply_rentals_hygiene(conn)
        assert self._status(conn, rid)[0] == "archived"

        # county re-posts the sale at the next month's first Tuesday
        insert_property(conn, source="ga_tax_rentals",
                        source_listing_id="adj", url=None,
                        address="adj Main St", city=None, county="Bibb",
                        state="GA", zip_code=None, latitude=None,
                        longitude=None, price_cents=90000,
                        property_type="tax_foreclosure", acres=0.5,
                        auction_date=future)
        status, reason = self._status(conn, rid)
        assert status == "active" and reason is None
        aud = conn.execute("SELECT actor, action FROM audit_log"
                           " WHERE property_id=? AND action='unarchive'",
                           (rid,)).fetchall()
        assert aud and aud[0]["actor"] == "system"

        # re-sighting WITHOUT a live date keeps it archived
        insert_property(conn, source="ga_tax_rentals",
                        source_listing_id="adj", url=None,
                        address="adj Main St", city=None, county="Bibb",
                        state="GA", zip_code=None, latitude=None,
                        longitude=None, price_cents=90000,
                        property_type="tax_foreclosure", acres=0.5,
                        auction_date=past)
        assert self._status(conn, rid)[0] == "active"  # revived already
        # but a right_to_redeem archive must NOT revive on a live date —
        # that rule is not temporal: the property still is already sold.
        rtr = self._row(conn, "r2", "Troup", past)
        conn.execute("UPDATE properties SET status='archived',"
                     " archive_reason='right_to_redeem (already sold)'"
                     " WHERE id=?", (rtr,))
        conn.commit()
        insert_property(conn, source="ga_tax_rentals",
                        source_listing_id="r2", url=None,
                        address="r2 Main St", city=None, county="Troup",
                        state="GA", zip_code=None, latitude=None,
                        longitude=None, price_cents=90000,
                        property_type="tax_foreclosure", acres=0.5,
                        auction_date=future)
        assert self._status(conn, rtr)[0] == "archived"
        conn.close()


class TestParcelReparse:
    """Full map/parcel/lot keys come from the notices themselves — a
    two-group key is only a prefix qPublic cannot resolve."""

    def test_full_key_recovered_and_duplicate_collapsed(self, tmp_path):
        from scraper.db import _ensure_db, insert_property
        from scraper.backfill_rentals import reparse_parcels
        conn = _ensure_db(tmp_path / "rp.db")

        def add(lid, parcel, raw):
            _, row = insert_property(
                conn, source="ga_tax_rentals", source_listing_id=lid,
                url=None, address=None, city=None, county="Troup",
                state="GA", zip_code=None, latitude=None, longitude=None,
                price_cents=0, acres=None, parcel_number=parcel,
                raw_source_text=raw)
            return row["id"]

        raw = ("NOTICE OF FORECLOSURE ... Map and Parcel: 0503C 014 003 "
               "All that tract ... in the City of LaGrange, Troup County")
        a = add("troup:0503C 014", "0503C 014", raw)
        b = add("troup:notice:9460366", None, raw)
        c = add("troup:0521 000", "0521 000",
                "Map and Parcel: 0521 000 060 All that tract")
        stats = reparse_parcels(conn)
        assert sorted(x[0] for x in stats["recovered"]) == sorted([a, b, c])
        got = dict(conn.execute(
            "SELECT id, parcel_number FROM properties").fetchall())
        assert got[a] == got[b] == "0503C 014 003"
        assert got[c] == "0521 000 060"
        dup = conn.execute("SELECT status, archive_reason FROM properties"
                           " WHERE id=?", (b,)).fetchone()
        assert dup["status"] == "archived"
        assert f"#{a}" in dup["archive_reason"]
        # idempotent: keys stable, nothing new to collapse
        again = reparse_parcels(conn)
        assert again["recovered"] == [] and again["duplicates"] == []

    def test_prose_never_becomes_a_parcel(self, tmp_path):
        from scraper.db import _ensure_db, insert_property
        from scraper.backfill_rentals import reparse_parcels
        conn = _ensure_db(tmp_path / "rp2.db")
        _, row = insert_property(
            conn, source="ga_tax_rentals", source_listing_id="x", url=None,
            address=None, city=None, county="Troup", state="GA",
            zip_code=None, latitude=None, longitude=None, price_cents=0,
            acres=None, parcel_number=None,
            raw_source_text="The parcel number of the sale is subject to"
                            " change. Parcel 45 feet of right of way")
        conn.commit()
        stats = reparse_parcels(conn)
        assert stats["recovered"] == []
        assert conn.execute("SELECT parcel_number FROM properties WHERE"
                            " id=?", (row["id"],)).fetchone()[0] is None
        conn.close()


class TestRightToRedeem:
    """"Foreclosure of right to redeem after tax sale" sells nothing —
    the property was already sold at a prior sheriff sale (2026-12-03:
    that was every active rentals row and three Rabun rows)."""

    RTR = ("PUBLIC NOTICE\nNOTICE OF FORECLOSURE\nOF RIGHT TO REDEEM\n"
           "PROPERTY AFTER TAX\nSALE | STATE OF GEORGIA, COUNTY OF TROUP | "
           "The right to redeem the following described property, to wit: "
           "Map and Parcel: 0503C 014 003")

    def test_notice_type_recognized(self):
        from scraper.ga_publicnotice import is_right_to_redeem
        assert is_right_to_redeem(self.RTR)          # OCR line-wrapped title
        assert is_right_to_redeem(
            "NOTICE OF FORECLOSURE OF THE RIGHT OF REDEMPTION after tax "
            "sale pursuant to O.C.G.A. 48-4-45")

    def test_genuine_sales_and_boilerplate_never_match(self):
        """A purchasable GA tax sale sells THE PROPERTY, never "the right
        to redeem" it; and every security-deed notice recites "the right
        of redemption of any taxing authority" as a surviving lien — that
        aside must not drop a real sale (measured over all 292 GA rows)."""
        from scraper.ga_publicnotice import is_right_to_redeem
        assert not is_right_to_redeem(
            "will sell to the highest bidder the following described "
            "property for delinquent taxes, subject to the right of "
            "redemption of any taxing authority")
        assert not is_right_to_redeem(
            "NOTICE OF SALE UNDER POWER ... default under Security Deed "
            "... foreclosure will be had ... (c) the right of redemption "
            "of any taxing authority; matters which would be disclosed")
        assert not is_right_to_redeem("")
        assert not is_right_to_redeem(None)

    def test_tax_classifier_refuses_rtr(self):
        """The RTR notice recites the old tax sale — the classifier must
        not read that as an upcoming purchasable tax sale."""
        from scraper.ga_publicnotice import GAPublicNoticeScraper as GA
        assert not GA._is_tax_foreclosure(
            self.RTR + " ... and the tax sale of the following described "
            "property for delinquent taxes due")

    def test_reap_archives_only_rtr_and_is_idempotent(self, tmp_path):
        from scraper.db import _ensure_db, insert_property
        from scraper.backfill_rentals import reap_right_to_redeem
        conn = _ensure_db(tmp_path / "rtr.db")

        def add(state, county, raw, lid):
            _, row = insert_property(
                conn, source="ga_tax_rentals", source_listing_id=lid,
                url=None, address=None, city=None, county=county,
                state=state, zip_code=None, latitude=None, longitude=None,
                price_cents=0, acres=None, parcel_number=None,
                raw_source_text=raw)
            return row["id"]

        rtr = add("GA", "Troup", self.RTR, "rtr")
        real = add("GA", "Bibb", "will sell the following described "
                                 "property for delinquent taxes", "real")
        nc = add("NC", "Buncombe", self.RTR, "nc")   # other states untouched
        hits = reap_right_to_redeem(conn)
        assert [h[0] for h in hits] == [rtr]
        row = conn.execute("SELECT status, archive_reason FROM properties"
                           " WHERE id=?", (rtr,)).fetchone()
        assert row["status"] == "archived"
        assert row["archive_reason"].startswith("right_to_redeem")
        for pid in (real, nc):
            assert conn.execute("SELECT status FROM properties WHERE id=?"
                                , (pid,)).fetchone()["status"] == "active"
        assert reap_right_to_redeem(conn) == []     # nothing left to reap
        conn.close()


class TestPipelineOrder:
    """Revive FIRST, re-judge SECOND: resurrected rows must face the
    rules that survive — measured 2026-12-04, the whole revived
    screen-fail set was right-to-redeem notices and stayed active only
    because the RTR reap ran before the revive."""

    def test_revived_rtr_rows_end_archived(self, tmp_path):
        from scraper.db import _ensure_db, insert_property
        from scraper.backfill_rentals import run_pipeline
        conn = _ensure_db(tmp_path / "pipe.db")
        _, row = insert_property(
            conn, source="ga_tax_rentals", source_listing_id="rtr-old",
            url=None, address=None, city=None, county="Walker", state="GA",
            zip_code=None, latitude=None, longitude=None, price_cents=0,
            acres=None,
            raw_source_text=TestRightToRedeem.RTR)
        conn.execute("UPDATE properties SET status='archived',"
                     " archive_reason='rent_screen_fail (zip 30750 fail)'"
                     " WHERE id=?", (row["id"],))
        conn.commit()
        res = run_pipeline(conn)
        assert res["revived"] == [row["id"]]
        status, reason = conn.execute(
            "SELECT status, archive_reason FROM properties WHERE id=?",
            (row["id"],)).fetchone()
        assert status == "archived"
        assert reason.startswith("right_to_redeem")
        # and a second run is a no-op
        again = run_pipeline(conn)
        assert again["revived"] == [] and again["right_to_redeem"] == []
        conn.close()
