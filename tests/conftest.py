"""Session-wide test hygiene (applied at collection, before any test runs)."""
import os
import tempfile

# Keep unit-test fixture verdicts out of the real per-notice JSONL logs in
# scraper/tmp/ — those files are the production diagnostic trail. A month of
# fixture rows (listing_id=1, "John Doe") poisoned the 2026-12-13 TN audit.
os.environ["INVESTCLOSURE_RAWLOG_DIR"] = tempfile.mkdtemp(prefix="rawlog-tests-")
