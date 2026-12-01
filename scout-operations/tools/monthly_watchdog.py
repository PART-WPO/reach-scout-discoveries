"""Read-only checks for the completed monthly Scout pipeline."""
import argparse
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def source_records(root, month):
    manifest = read(root / "api-discoveries/manifest.json")
    run_id = f"REACH-MONTHLY-API-{month}"
    records = set()
    for batch in manifest["batches"]:
        if run_id in batch["source_run_ids"]:
            with (root / batch["path"]).open(newline="", encoding="utf-8-sig") as stream:
                records.update((batch["id"], row["DOI"].strip().lower())
                               for row in csv.DictReader(stream))
    return records


def inspect_progress(root, month, records):
    operations = root / "scout-operations"
    alerts = []
    ledger = read(operations / "monthly-triage.json")
    triaged = {(row["source_batch_id"], row["identity"].removeprefix("doi:").lower())
               for row in ledger["entries"] if row["cohort"] == month}
    if triaged != records:
        alerts.append("Coverage triage is incomplete for the active harvest batches.")
    report_path = operations / f"monthly-handoff-{month}.json"
    if not report_path.is_file():
        screening_path = operations / "monthly-fast-intake.json"
        if not screening_path.is_file() or not records.issubset({
            (row["source_batch_id"], row["identity"].removeprefix("doi:").lower())
            for row in read(screening_path)["originals"] if row["cohort"] == month
        }):
            alerts.append("Screening has not been verified for this cohort.")
        alerts.append("The reviewed-feed handoff report is missing.")
        return alerts, {}
    report = read(report_path)
    outcomes = report["records"]
    by_doi = {item["doi"].lower(): item for item in outcomes}
    if (report["cohort"] != month or set(report["source_batches"]) != {batch for batch, _ in records}
            or set(by_doi) != {doi for _, doi in records}
            or len(outcomes) != len(records) or report["processed"] != len(records)):
        alerts.append("The handoff report does not match the active harvest.")
    claimed = {doi for doi, item in by_doi.items() if item["outcome"] == "published"}
    if claimed:
        active = set()
        feed = read(root / "scout-discoveries/manifest.json")
        for batch in feed["batches"]:
            raw = (root / batch["path"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != batch["sha256"]:
                raise ValueError("Reviewed-feed manifest checksum mismatch.")
            for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
                if f"Monthly intake: {month}" in row["Scout Discovery Rationale"].splitlines():
                    active.add(row["DOI"].strip().lower())
        if not claimed.issubset(active):
            alerts.append("Published DOI claims are missing from the active reviewed feed.")
    unresolved = [item["doi"] for item in outcomes if item["outcome"] in {
        "draft_ready", "draft_requires_reconciliation"
    } and item["screening_status"] not in {
        "wpo_project_attribution_pending", "non459_project_evidence_hold",
        "cross_cohort_version_review", "prior_human_review_requires_reconciliation",
    }]
    if unresolved:
        alerts.append("Drafts still need publication or reconciliation: " + ", ".join(unresolved))
    return alerts, report["counts"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    first = datetime.now(timezone.utc).date().replace(day=1)
    month = args.month or (first - timedelta(days=1)).strftime("%Y-%m")
    if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
        parser.error("Expected cohort in YYYY-MM format.")
    receipt = subprocess.run(
        [sys.executable, str(ROOT / "api-discoveries/tools/monthly_ready.py"),
         "--root", str(args.root), "--month", month],
        capture_output=True, text=True, check=False)
    if receipt.returncode != 0:
        detail = receipt.stderr.strip() or receipt.stdout.strip()
        alerts, counts = ["Harvest receipt missing or inconsistent. " + detail], {}
    else:
        try:
            alerts, counts = inspect_progress(args.root, month, source_records(args.root, month))
        except (OSError, KeyError, ValueError, TypeError) as error:
            alerts, counts = ["Invalid downstream evidence. " + str(error)], {}
    print(f"## Monthly Scout watchdog — {month}")
    for alert in alerts:
        print("- " + alert)
    if not alerts:
        print("Harvest receipt and downstream coverage are complete.")
    if counts:
        print("\nRecorded outcomes:", json.dumps(counts, sort_keys=True))
    return int(bool(alerts))


if __name__ == "__main__":
    raise SystemExit(main())
