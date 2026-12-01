"""Regression tests for scoped publication and retry isolation."""
import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import monthly_handoff


class MonthlyHandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.inbox = self.root / "scout-discoveries/inbox"
        self.inbox.mkdir(parents=True)
        self.batches = self.inbox.parent / "batches"
        self.batches.mkdir()
        self.manifest = self.inbox.parent / "manifest.json"
        self.report = self.root / "scout-operations/monthly-fast-intake.json"
        self.report.parent.mkdir()
        self.report.write_text("original report")
        self.manifest.write_text('{"batches": []}')

    def draft(self, suffix, month):
        path = self.inbox / f"2026-12-01-monthly-fast-{suffix * 14}.csv"
        with path.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["Source Run ID", "DOI"])
            writer.writerow(["REACH-SCOUT-MONTHLY-FAST-" + month, "10.1234/" + suffix])
        return path

    def test_only_requested_pending_drafts_can_be_promoted(self):
        one = self.draft("a", "202611")
        two = self.draft("b", "202611")
        other = self.draft("c", "202610")
        (self.batches / one.name).write_bytes(one.read_bytes())
        self.manifest.write_text(json.dumps({"batches": [{"id": one.stem}]}))
        self.assertEqual(monthly_handoff.pending_drafts(self.root, "2026-11"), [two])
        self.assertEqual(monthly_handoff.pending_drafts(self.root, "2026-10"), [other])
        with self.assertRaisesRegex(ValueError, "cohort"):
            monthly_handoff.pending_drafts(self.root, "2026-99")

    def test_revalidation_requires_same_current_evidence_and_keeps_originals(self):
        first = self.draft("a", "202611")
        stale = self.draft("b", "202611")
        other = self.draft("c", "202610")
        before = {path: path.read_bytes() for path in (first, stale, other)}

        def replay(root, reach, spark, write_drafts=False, cohort=None):
            self.assertEqual(cohort, "2026-11")
            self.assertTrue(write_drafts)
            self.assertFalse(first.exists())
            self.assertTrue(other.exists())
            first.write_bytes(before[first])
            stale.write_text("different source evidence")
            self.report.write_text("temporary report")
            return {"draft_paths_created": [str(path.relative_to(root)) for path in (first, stale)]}

        with patch.object(monthly_handoff, "build", side_effect=replay):
            _, eligible = monthly_handoff.revalidate(self.root, "2026-11", None, None, [first, stale])
        self.assertEqual(eligible, [first])
        for path, raw in before.items():
            self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(self.report.read_text(), "original report")

    def test_screening_failure_leaves_inbox_intact_and_skips_promotion(self):
        draft = self.draft("a", "202611")
        original = draft.read_bytes()
        with (patch.object(monthly_handoff, "build", side_effect=ValueError("stale snapshot")),
              patch.object(monthly_handoff, "promote") as promote):
            with self.assertRaisesRegex(ValueError, "stale snapshot"):
                monthly_handoff.stage(self.root, "2026-11", None, None)
            promote.assert_not_called()
        self.assertEqual(draft.read_bytes(), original)

    def test_a_publication_hold_never_reaches_promoter(self):
        draft = self.draft("a", "202611")
        with (patch.object(monthly_handoff, "revalidate", return_value=({}, [draft])),
              patch.object(monthly_handoff, "verify", return_value={"checks": [{
                  "path": draft.relative_to(self.root).as_posix(), "verdict": "hold"}]}),
              patch.object(monthly_handoff, "promote") as promote):
            monthly_handoff.stage(self.root, "2026-11", None, None)
            promote.assert_called_once_with(paths=[])
