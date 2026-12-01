import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from monthly_watchdog import inspect_progress


class MonthlyWatchdogTests(unittest.TestCase):
    month = "2026-11"
    doi = "10.1234/fixture"
    batch = "fixture-batch"

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ops = self.root / "scout-operations"
        self.ops.mkdir()
        self.records = {(self.batch, self.doi)}
        self.write("monthly-triage.json", {"entries": [
            {"cohort": self.month, "source_batch_id": self.batch, "identity": "doi:" + self.doi}
        ]})

    def write(self, name, data):
        (self.ops / name).write_text(json.dumps(data))

    def report(self, outcome, status, batch=None):
        self.write(f"monthly-handoff-{self.month}.json", {
            "cohort": self.month, "source_batches": [batch or self.batch], "processed": 1,
            "records": [{"doi": self.doi, "outcome": outcome, "screening_status": status}],
            "counts": {outcome: 1},
        })

    def test_missing_handoff_alerts(self):
        alerts, _ = inspect_progress(self.root, self.month, self.records)
        self.assertEqual(len(alerts), 2)

    def test_scientific_hold_is_a_completed_disposition(self):
        self.report("draft_requires_reconciliation", "wpo_project_attribution_pending")
        self.assertEqual(inspect_progress(self.root, self.month, self.records),
                         ([], {"draft_requires_reconciliation": 1}))

    def test_stale_report_with_unpublished_draft_alerts(self):
        self.report("draft_ready", "fast_track", "old")
        alerts, _ = inspect_progress(self.root, self.month, self.records)
        self.assertEqual(len(alerts), 2)

    def test_published_claim_missing_from_feed_alerts(self):
        self.report("published", "fast_track")
        path = self.root / "scout-discoveries"
        path.mkdir()
        (path / "manifest.json").write_text('{"batches":[]}')
        alerts, _ = inspect_progress(self.root, self.month, self.records)
        self.assertEqual(alerts, ["Published DOI claims are missing from the active reviewed feed."])
