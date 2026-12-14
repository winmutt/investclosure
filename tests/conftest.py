"""Session-wide test hygiene (applied at collection, before any test runs)."""
import os
import tempfile
from pathlib import Path

# Keep unit-test fixture verdicts out of the real per-notice JSONL logs in
# scraper/tmp/ — those files are the production diagnostic trail. A month of
# fixture rows (listing_id=1, "John Doe") poisoned the 2026-12-13 TN audit.
os.environ["INVESTCLOSURE_RAWLOG_DIR"] = tempfile.mkdtemp(prefix="rawlog-tests-")

# Same doctrine for data/logs/: the failure counters and IP-block backoff
# state in scraper_failures/ are production runtime state. A test that
# drives run_scraper must never read (or write) the live backoff — that
# made the offline TN pipeline test "skip" because the real IP block is
# armed (caught 2026-12-14). Tests needing specific state monkeypatch
# config.logs_dir themselves.
from scraper.config import config  # noqa: E402

config.logs_dir = Path(tempfile.mkdtemp(prefix="investclosure-logs-tests-"))
