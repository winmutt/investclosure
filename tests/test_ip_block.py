"""IPA notice-site IP-block handling.

tnpublicnotice.com (and the rest of the IPA network) answers Details.aspx
with an app-level block page once it rate-flags an egress IP, while the
search grid keeps working. From 2026-10-20 to 2026-12-13 that page cost 54
days of TN inventory while every run "completed" with found=0. These tests
pin the recovery: the block page RAISES, the runner windows retries, and a
blocked run never feeds the auto-disable counter.
"""
import json
import sqlite3
import time

import pytest

from scraper.config import config
from scraper.publicnotice_base import (
    IP_BLOCK_MARKER,
    IpBlockedError,
    PublicNoticeScraper,
)
from scraper.run import (
    _clear_ip_block,
    _get_failure_count,
    _ip_block_until,
    _note_ip_block,
    run_scraper,
)

BLOCK_BODY = (
    "About Public Notices | Help Smart Search Sign-in For more Public "
    "Notices visit: usalegalnotice.com You are not permitted to view "
    "public notices from this computer at this time. Please contact IPA."
)


class _FakePage:
    """Minimal page double for _extract_notice_text."""

    def __init__(self, body: str):
        self._body = body

    def goto(self, url, **kwargs):
        return None

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, script):
        return self._body


class _ConcreteScraper(PublicNoticeScraper):
    """PublicNoticeScraper is abstract (_get_target_counties) — pin it."""

    def _get_target_counties(self):  # pragma: no cover - unused here
        return set()


def _scraper() -> PublicNoticeScraper:
    scr = _ConcreteScraper.__new__(_ConcreteScraper)
    scr.BASE_URL = "https://example.test"
    scr.SOURCE_NAME = "unit_test"
    scr.TURNSTILE_SITE_KEY = "k"
    scr._pass_turnstile_gate = lambda page, key: False
    return scr


class TestBlockPageDetection:
    def test_block_page_raises_instead_of_quiet_none(self):
        with pytest.raises(IpBlockedError) as exc:
            _scraper()._extract_notice_text(
                _FakePage(BLOCK_BODY), "sid", "12345")
        assert IP_BLOCK_MARKER in str(exc.value)

    def test_other_gate_failure_still_returns_none(self):
        # A plain challenge/expiry page is NOT the block page: the old
        # per-detail warning path must stay a None (retried next run).
        assert _scraper()._extract_notice_text(
            _FakePage("Please verify you are human."), "sid", "1") is None


@pytest.fixture()
def tmp_logs(monkeypatch, tmp_path):
    """Keep block state out of the real data/logs/ tree."""
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(config, "logs_dir", logs)
    monkeypatch.setattr(config, "db_path", tmp_path / "t.db")
    return logs


@pytest.fixture()
def conn(tmp_path):
    from scraper.db import _ensure_db
    return _ensure_db(tmp_path / "t.db")


class TestBackoffWindow:
    def test_note_then_until_then_clear(self, tmp_logs, monkeypatch):
        monkeypatch.setattr(config, "IP_BACKOFF_HOURS", 72.0)
        assert _ip_block_until("src") is None
        _note_ip_block("src")
        until = _ip_block_until("src")
        assert until is not None
        assert until - time.time() == pytest.approx(72 * 3600, abs=5)
        _clear_ip_block("src")
        assert _ip_block_until("src") is None

    def test_expired_window_does_not_skip(self, tmp_logs, monkeypatch):
        monkeypatch.setattr(config, "IP_BACKOFF_HOURS", 1.0)
        _note_ip_block("src")
        # pretend the window already passed
        f = tmp_logs / "scraper_failures" / "blocks" / "src.json"
        f.write_text(json.dumps({"blocked_at": time.time() - 2 * 3600}))
        until = _ip_block_until("src")
        assert until is not None and time.time() >= until

    def test_corrupt_state_degrades_to_not_blocked(self, tmp_logs):
        f = tmp_logs / "scraper_failures" / "blocks"
        f.mkdir(parents=True)
        (f / "src.json").write_text("{not json")
        assert _ip_block_until("src") is None


class _RaisingScraper:
    def __init__(self, *a, **k):
        pass

    def run(self):
        raise IpBlockedError("unit test: site IP block page on detail 1")


class _EmptyScraper:
    def __init__(self, *a, **k):
        pass

    def run(self):
        return []


class TestRunScraperBlockPolicy:
    def test_blocked_run_fails_and_arms_backoff(self, conn, tmp_logs):
        result = run_scraper(conn, "unit_src", _RaisingScraper)
        assert result.get("ip_blocked") is True
        assert _ip_block_until("unit_src") is not None
        row = conn.execute(
            "SELECT status, error_message FROM scrape_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row[0] == "failed"
        assert "block page" in (row[1] or "")

    def test_block_never_feeds_auto_disable(self, conn, tmp_logs):
        # Three blocked runs must NOT disable the scraper (a site-side
        # block is retryable by design).
        for _ in range(3):
            run_scraper(conn, "unit_src", _RaisingScraper)
        assert _get_failure_count("unit_src") == 0

    def test_active_backoff_skips_before_touching_the_site(self, conn, tmp_logs):
        class _ExplosiveScraper:
            def __init__(self, *a, **k):
                raise AssertionError("site must not be touched while blocked")

            def run(self):
                raise AssertionError("unreachable")

        _note_ip_block("unit_src")
        result = run_scraper(conn, "unit_src", _ExplosiveScraper)
        assert result.get("skipped") == "ip_blocked"
        row = conn.execute(
            "SELECT status, error_message FROM scrape_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row[0] == "skipped"
        assert row[1] == "ip_blocked_backoff"

    def test_successful_run_clears_backoff(self, conn, tmp_logs):
        _note_ip_block("unit_src")
        assert _ip_block_until("unit_src") is not None
        # expire the window manually so the run actually executes
        f = tmp_logs / "scraper_failures" / "blocks" / "unit_src.json"
        f.write_text(json.dumps({"blocked_at": time.time() - 99 * 3600}))
        result = run_scraper(conn, "unit_src", _EmptyScraper)
        assert result.get("error") is None
        assert _ip_block_until("unit_src") is None
