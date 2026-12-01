"""Revalidate and promote only the requested monthly fast-intake drafts."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

from quick_monthly_intake import build, norm_doi, rows_from_csv, ROOT, gather_feed
from verify_preprint_intake import verify

sys.path.insert(0, str(ROOT / "scout-discoveries/tools"))
from promote_inbox import promote


def pending_drafts(root, month):
    if not re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])", month):
        raise ValueError("Invalid monthly handoff cohort")
    feed = root / "scout-discoveries"
    inbox = feed / "inbox"
    paths = []
    for path in sorted(inbox.glob("*-monthly-fast-*.csv")):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}-monthly-fast-[0-9a-f]{14}\.csv", path.name):
            continue
        if path.resolve().parent != inbox.resolve():
            raise ValueError("Unexpected monthly inbox path")
        rows = rows_from_csv(path)
        if len(rows) != 1:
            raise ValueError("Expected a single original per monthly fast draft")
        if rows[0]["Source Run ID"] != "REACH-SCOUT-MONTHLY-FAST-" + month.replace("-", ""):
            continue
        target = feed / "batches" / path.name
        if target.exists():
            if target.read_bytes() != path.read_bytes():
                raise ValueError("Monthly inbox conflicts with immutable batch")
            # A copied file without a manifest still requires verification.
            if any(x["id"] == path.stem for x in read(feed / "manifest.json")["batches"]):
                continue
        paths.append(path)
    return paths


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def revalidate(root, month, reach, spark, paths):
    """Replay the existing classifier without letting a draft match itself."""
    draft_bytes = {path: path.read_bytes() for path in paths}
    report_path = root / "scout-operations/monthly-fast-intake.json"
    report_bytes = report_path.read_bytes() if report_path.exists() else None
    try:
        for path in paths:
            path.unlink()
        report = build(root, reach, spark, write_drafts=True, cohort=month)
        emitted = {root / path for path in report["draft_paths_created"]}
        eligible = [path for path in paths if path in emitted
                    and path.read_bytes() == draft_bytes[path]]
    finally:
        for path in locals().get("emitted", set()):
            path.unlink(missing_ok=True)
        for path, raw in draft_bytes.items():
            path.write_bytes(raw)
        if report_bytes is None:
            report_path.unlink(missing_ok=True)
        else:
            report_path.write_bytes(report_bytes)
    return report, eligible


def stage(root, month, reach, spark):
    paths = pending_drafts(root, month)
    report, eligible = revalidate(root, month, reach, spark, paths)
    gate = verify(root, paths=eligible)
    publication_eligible = {item["path"] for item in gate["checks"] if item["verdict"] == "eligible"}
    promote(paths=[path for path in eligible if path.relative_to(root).as_posix() in publication_eligible])
    return report, paths, eligible, gate


def record(root, month, report, paths, eligible, gate):
    published, _ = gather_feed(root, "", "scout-discoveries/manifest.json", None)
    published_dois = {norm_doi(row["DOI"]) for row in published if re.search(
        rf"(?im)^Monthly intake:[ \t]*{re.escape(month)}[ \t]*$", row["Scout Discovery Rationale"])}
    in_scope = {norm_doi(rows_from_csv(path)[0]["DOI"]): path for path in paths}
    verdicts = {item["path"]: item["verdict"] for item in gate["checks"]}
    records = []
    for item in report["originals"]:
        doi = item["identity"].removeprefix("doi:")
        path = in_scope.get(doi)
        eligible_draft = path in eligible
        publication = verdicts.get(path.relative_to(root).as_posix()) if path else None
        if doi in published_dois:
            outcome = "published"
        elif path and not eligible_draft:
            outcome = "draft_requires_reconciliation"
        elif publication == "hold":
            outcome = "publication_hold"
        elif item["classification"]:
            outcome = "draft_ready"
        elif item["status"].startswith("already_in_"):
            outcome = "processed_existing"
        else:
            outcome = "held_or_unresolved"
        records.append({"doi": doi, "outcome": outcome, "screening_status": item["status"],
                        "classification": item["classification"], "exceptions": item["exceptions"],
                        "publication_gate": publication})
    result = {"cohort": month, "processed": len(records),
              "source_batches": sorted({item["source_batch_id"] for item in report["originals"]}),
              "counts": dict(Counter(item["outcome"] for item in records)),
              "reach_snapshot_sha256": report["reach_snapshot_sha256"],
              "spark_snapshot_sha256": report["spark_snapshot_sha256"],
              "private_hub_import": "NOT_VERIFIED", "records": records}
    path = root / f"scout-operations/monthly-handoff-{month}.json"
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(f"Monthly handoff {month}: {result['counts']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True)
    parser.add_argument("--reach-root", type=Path, required=True)
    parser.add_argument("--spark-root", type=Path, required=True)
    args = parser.parse_args()
    from build_manifest import main as build_manifest
    from verify_preprint_intake import audit_active_feed
    report = stage(ROOT, args.month, args.reach_root, args.spark_root)
    build_manifest()
    audit_active_feed()
    record(ROOT, args.month, *report)


if __name__ == "__main__":
    main()
