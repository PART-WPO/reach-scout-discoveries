#!/usr/bin/env python3
"""Rapid, risk-based monthly DOI-to-human-review intake.

Requires independently fetched, checksum-verified public REACH & SPARK snapshots.
No network calls in this script, no direct Hub insertion, no human approval.
Separate DOI-seeded research remains independent of original-review intake.
"""
import argparse
import csv
import hashlib
import html
import io
import json
import re
import sys
from datetime import date
from html.parser import HTMLParser
from urllib.parse import unquote
from pathlib import Path

from decision_pipeline import build_index as shared_build_index, lookup as shared_lookup, norm_url
from identity_disposition import decide as shared_disposition
from reach_version_identity import version_links
from wpo_awards import is_wpo_459
from monthly_project_relevance import (ProjectRelevance, corroborated_project, funding_references,
                                       pending_project_attribution)
from reviewer_feedback_guard import known_feedback_by_doi, reviewer_hold_for_proposal

ROOT = Path(__file__).resolve().parents[2]
DOI = re.compile(r"10\.\d{4,9}/[^\s\"'<>;,]+", re.I)
AWARD = re.compile(r"(?<![A-Z0-9-])NA\d{2}[A-Z0-9]{7,}(?:-[A-Z0-9]+)*(?![A-Z0-9-])", re.I)
URL = re.compile(r"https?://[^\s\"'<>]+", re.I)


class StripTags(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def clean(value):
    parser = StripTags()
    parser.feed(html.unescape(value or ""))
    return " ".join("".join(parser.parts).split())


def norm_title(value):
    return re.sub(r"[^a-z0-9]+", "", clean(value).lower())


def norm_doi(value):
    value = html.unescape(value or "").strip().lower()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
    found = DOI.search(value)
    return found.group(0).rstrip(".)") if found else ""


def ids_in(text):
    return {norm_doi(m.group(0)) for m in DOI.finditer(html.unescape(text or ""))}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def verify_sha(path, expected):
    if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("Source SHA mismatch: " + str(path))


def rows_from_csv(path):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def gather_feed(root, subdir, manifest_rel, section):
    manifest_path = root / manifest_rel
    manifest = read_json(manifest_path)
    files = manifest[section]["files"] if section else manifest["batches"]
    rows = []
    for f in files:
        path = root / f["path"]
        verify_sha(path, f["sha256"])
        data = rows_from_csv(path)
        if len(data) != f.get("rows", f.get("record_count")):
            raise ValueError("Source row count mismatch: " + str(path))
        rows.extend(data)
    return rows, hashlib.sha256(manifest_path.read_bytes()).hexdigest()


def load_external(reach_root, spark_root):
    reach_index, rh = gather_feed(reach_root, "", "agent-data/manifest.json", "index")
    reach_details, _ = gather_feed(reach_root, "", "agent-data/manifest.json", "details")
    spark_index, sh = gather_feed(spark_root, "", "agent-data/manifest.json", "index")
    if len(reach_index) != read_json(reach_root / "agent-data/manifest.json")["source"]["rows"]:
        raise ValueError("Incomplete public REACH index")
    detail_ids = {e["Record ID"] for e in reach_details}
    if detail_ids != {e["Record ID"] for e in reach_index}:
        raise ValueError("REACH detail/index identities disagree")
    return reach_index, reach_details, spark_index, rh, sh


def match_reach(doi, title, url, index, details):
    """Check DOI, normalized title and full secondary/detail fields, not index only."""
    title_key = norm_title(title)
    url_key = (url or "").strip().lower().rstrip("/")
    matches = []
    for row in index + details:
        rid = row.get("Record ID", "")
        checked_cols = ("Title", "Link to Output", "Publications",
                        "Journal Article Link", "Data & Instruments", "Code",
                        "Other Knowledge Products", "Search Combined")
        candidate = "\n".join(str(row.get(k, "") or "") for k in checked_cols)
        doi_hit = doi and doi in ids_in(candidate)
        title_hit = title_key and norm_title(row.get("Title", "")) == title_key
        url_hit = url_key and any(url_key == u.rstrip(".,);").lower().rstrip("/")
                                  for u in URL.findall(candidate))
        if doi_hit or title_hit or url_hit:
            matches.append({"reach_id": rid,
                            "match_basis": "exact_doi" if doi_hit else
                            ("normalized_title" if title_hit else "exact_url")})
    return list({x["reach_id"]: x for x in matches}.values())


def shared_identity_route(public_result, shared_result, title):
    """Resolve monthly public identities using the same Scout decision index.

    The legacy full index+detail comparison is still an independent
    precaution. Title-only, multiple REACH identities or differing versions
    require a targeted identity review, not a final duplicate claim.
    """
    matched=public_result or []
    shared=shared_result or {"status":"UNAVAILABLE","matches":[]}
    reach=[m for m in shared.get("matches",[]) if m["source"]=="REACH"]
    strong=[m for m in reach if {"exact_doi","exact_url"}.intersection(m["match_bases"])
            and norm_title(m["title"])==norm_title(title)]
    if (len(reach)==1 and len(strong)==1
        and shared["status"]=="CONFIRMED_PUBLIC_REACH_IDENTITY"
        and len({m["reach_id"] for m in matched})<=1):
        return "already_in_reach"
    if matched or reach:
        return "reach_identity_review"
    if shared["status"]=="IN_PUBLIC_SCOUT_QUEUE":
        return "already_in_scout_or_inbox"
    if any(m["source"].startswith("SCOUT_") for m in shared.get("matches",[])):
        return "scout_identity_review"
    return "no_public_identity_match"


def award_numbers(value):
    return {award.upper() for award in AWARD.findall(value or "")}


def check_funding(row, entry, spark, exact_wpo_awards=()):
    # The harvest has already selected SPARK PRIMARY award matches. Recheck them
    # independently against SPARK primary Award Number(s), NEVER Related Award(s).
    awards = award_numbers(row.get("NOAA Award Number(s)"))
    candidates = [row for row in spark if awards & award_numbers(row.get("Award Number(s)"))]
    found = set().union(*(award_numbers(row.get("Award Number(s)")) for row in candidates))
    missing = sorted(awards - found)
    independently_matched = any(is_wpo_459(award) and award in awards and award in found
                                for award in exact_wpo_awards)
    if not awards or (missing and not independently_matched):
        return candidates, "unmatched_primary_award", ["Missing matching primary SPARK award"]
    issues = ["Unresolved primary SPARK award: " + award for award in missing]
    research = entry.get("substantive_research") or {}
    assessment = research.get("funding_assessment") or {}
    # Hold only EXPLICIT contradicting source evidence, not missing independent
    # same-project proof. Lack of an acknowledgement is not a contradiction.
    reason = (assessment.get("reason", "") + " " + assessment.get("publisher_attribution", "")).lower()
    contradiction_tokens = ("different named funding purpose", "different research activities",
                            "materially different", "objectives differ", "land-site",
                            "not aqpi", "different stated project", "project-purpose mismatch",
                            "vs glore", "vs saildrone", "ocean reanalysis/sea ice")
    if any(token in reason for token in contradiction_tokens) or entry.get("funding_anomaly_verified") is True:
        return candidates, "funding_anomaly", ["Explicit conflicting funded-project attribution requires human investigation"]
    # When one source award points to multiple unrelated parent projects, keep
    # all eligible associations but require a reviewer to select the parent.
    unique = {r.get("Record ID") for r in candidates}
    if len(unique) > 1 or len(awards) > 1:
        return candidates, "multiple_project_matches", issues + ["Check award-specific parent projects; do not assign one arbitrarily"]
    return candidates, "primary_award_matched", []


def is_preprint_on_hold(root, doi, rationale=""):
    """A tracked preprint DOI is never eligible as an official new output."""
    if re.search(r"(?im)^API publication status:\s*Preprint\s*$", rationale or ""):
        return True
    watch_path = root / "scout-operations/preprint-watchlist.json"
    if not watch_path.exists():
        return False
    data = read_json(watch_path)
    if data.get("schema") != "reach-scout-preprint-watchlist-v1":
        raise ValueError("Invalid preprint watchlist schema")
    return any(norm_doi(x.get("preprint_doi", "")) == doi
               for x in data.get("entries", []))


def detect_version(entry, doi):
    relation = (entry.get("substantive_research") or {}).get("identity_and_related_outputs") or {}
    if relation.get("historical_review_unit") or relation.get("duplicate_cross_cohort_seed"):
        return "existing_historical_review_family"
    if relation.get("concept_doi") and relation.get("version_doi"):
        return "concept_version_family"
    return ""


def pre_stage_metadata_recovery(entry, source_row):
    """Mandatory evidence-backed enrichment before a NEW monthly original is staged.

    This function is offline/read-only. Scout must first conduct appropriate
    DataCite/Crossref exact-DOI, publisher/NOAA IR, native repository and
    project-identity checks, then persist metadata_recovery in monthly-triage.
    A missing field never becomes a guessed value, and an access failure never
    counts as metadata absence. Already staged original DOIs are not re-staged.
    """
    row = dict(source_row)
    check_fields = ("Authors / PI", "Publication Date", "Output Type",
                    "Output URL", "Evidence URL", "Funding Evidence URL")
    check_fields += ("Brief Abstract",)  # Required in the REACH reviewer/audit contract for all output types.
    missing_initial = [field for field in check_fields if not str(row.get(field, "")).strip()]
    if not missing_initial:
        return row, [], "not_needed", []
    recovery = entry.get("metadata_recovery") or {}
    status = recovery.get("status", "")
    checks = recovery.get("checks", [])
    if status not in {"resolved", "exhausted"} or not isinstance(checks, list) or not checks:
        return row, missing_initial, "required", []
    verified_checks = [check for check in checks if isinstance(check, dict)
                       and str(check.get("url", "")).startswith("https://")
                       and str(check.get("result", "")).strip()
                       and str(check.get("method", "")).strip()]
    if not verified_checks:
        return row, missing_initial, "required", []
    recovered = recovery.get("resolved_fields") or {}
    if not isinstance(recovered, dict):
        raise ValueError("metadata_recovery.resolved_fields must be a dict")
    verified_urls = {check["url"] for check in verified_checks}
    for field, record in recovered.items():
        if field not in missing_initial or not isinstance(record, dict):
            raise ValueError("Metadata recovery may only populate originally missing critical fields")
        value = str(record.get("value", "")).strip()
        evidence = record.get("evidence_url", "")
        if not value or evidence not in verified_urls:
            raise ValueError("Recovered metadata requires a checked source URL and nonempty value")
        if field == "Publication Date":
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError("Publication Date must use the approved full YYYY-MM-DD format")
            from datetime import date
            try:
                date.fromisoformat(value)
            except ValueError:
                raise ValueError("Publication Date must be a real YYYY-MM-DD calendar date")
        if field == "Brief Abstract" and len(value) < 60:
            raise ValueError("Brief Abstract recovery is too short to review")
        row[field] = value
    missing_remaining = [field for field in check_fields if not str(row.get(field, "")).strip()]
    if status == "resolved" and missing_remaining:
        raise ValueError("Metadata recovery marked resolved but critical fields remain missing")
    return row, missing_remaining, status, verified_checks



API_ALIASES = re.compile(r"(?im)^API output alias:[ \t]*(https?://[^\s]+)$")


REVIEWABLE_GAPS = {"Authors / PI", "Brief Abstract"}
ORIGINAL_TERMINAL = {"no_action", "already_in_reach", "forwarded_to_hub",
                     "staged_for_hub_import", "metadata_update_forwarded", "human_metadata_needed"}


def monthly_source_gate(row, doi, rationale, recovery_state):
    """Require exact registry identity and publication evidence before routing."""
    if (not row.get("Title", "").strip()
            or row["Title"].startswith("Provisional metadata for DOI ")
            or row.get("Output Type") not in {"1", "2", "3", "4"}
            or norm_doi(row.get("Output URL")) != doi):
        return "unverified_output_identity"
    evidence = {
        f"https://api.crossref.org/works/{doi}",
        f"https://api.datacite.org/dois/{doi}",
    }
    if any(unquote(row.get(field, "")).casefold() not in evidence
           for field in ("Evidence URL", "Funding Evidence URL")):
        return "unverified_source_evidence"
    try:
        pub = row.get("Publication Date", "")
        if date.fromisoformat(pub).isoformat() != pub:
            return "unverified_publication"
    except ValueError:
        return "unverified_publication"
    bases = re.search(r"(?im)^API date basis:[ \t]*([^\r\n]+)", rationale)
    if recovery_state != "resolved" and (not bases or not any(
        re.search(r"\bpublished(?:_|\b)", basis)
        and "registration_only_publication_unverified" not in basis
        and "published_outside_window" not in basis
        for basis in bases[1].split(",")
    )):
        return "unverified_publication"
    return ""


def monthly_review_guidance(entry, row, status, funding_status, missing, recovery_state):
    """Plain-English, evidence-limited reviewer narrative for every monthly proposal.

    The monthly direct-API check must be as actionable for a person as the
    historical finding. This only paraphrases evidence recorded in the monthly
    ledger and computed comparison; it NEVER asserts human approval, private
    Hub import, REACH publication or complete independent verification.
    """
    awards = clean(row.get("NOAA Award Number(s)", "")) or "the listed NOAA awards"
    kind = {"1": "journal publication", "2": "software output",
            "3": "dataset or instrument", "4": "research product",
            "5": "value story"}.get(str(row.get("Output Type", "")), "research output")
    research = entry.get("substantive_research") or {}
    funding = research.get("funding_assessment") or {}
    identity = research.get("identity_and_related_outputs") or {}
    first = entry.get("first_pass_screening") or {}
    notes = []

    # Distinguish the structured API grant match from independent confirmation
    # that THIS output belongs to a particular WPO-funded project.
    if funding.get("same_project_verified") is True:
        project = (funding.get("spark_primary_project")
                   or funding.get("spark_project") or "")
        project_desc = (" for the named SPARK project " + project) if project else ""
        funding_summary = (
            "Source-specific research corroborates an output-level WPO award "
            + awards + project_desc + "; confirm the live funded parent during review.")
    elif funding_status == "multiple_project_matches":
        funding_summary = (
            "The API lists awards " + awards +
            " with multiple possible or unresolved SPARK associations; which "
            "project supported this output remains a human attribution question.")
    else:
        funding_summary = (
            "The API supplied NOAA award " + awards +
            " and Scout matched it to a SPARK PRIMARY award, but this alone "
            "does not independently establish the article's exact funded project.")

    checked = first.get("normalized_reach_exact_lookup_completed") is True
    if checked:
        reach_summary = (
            "Initial exact DOI/title screening did not locate this output in "
            "the public REACH index.")
    else:
        reach_summary = (
            "Scout's snapshot-backed comparison did not identify an exact "
            "public REACH match; independent secondary-link review may still be needed.")
    finding = (
        "Finding: The " + entry.get("cohort", "current") +
        " monthly API intake identified this " + kind + ". " +
        reach_summary + " " + funding_summary)
    if missing and recovery_state == "required":
        finding += " The API record omits " + ", ".join(missing) + "; these fields remain open for review."
    elif missing and recovery_state == "exhausted":
        finding += (
            " Targeted metadata recovery was completed, but " +
            ", ".join(missing) + " remains unavailable and requires human review.")
    elif recovery_state == "resolved":
        recovered = sorted((entry.get("metadata_recovery") or {})
                           .get("resolved_fields", {}).keys())
        if recovered:
            finding += (" Scout recovered " + ", ".join(recovered) +
                        " from checked independent sources.")

    checks = []
    if missing:
        checks.append(
            "Resolve missing " + ", ".join(missing) +
            " using documented source checks; do not invent required values")
    if funding_status == "multiple_project_matches":
        checks.append(
            "Confirm which of the listed SPARK primary-award projects actually "
            "funded the output; do not choose a parent from the grant string alone")
    elif funding.get("same_project_verified") is not True:
        checks.append(
            "Verify the output-specific funding acknowledgment and its "
            "connection to the named SPARK parent project")
    else:
        checks.append("Confirm the corroborated NOAA award against the live parent project")
    if identity.get("full_alt_link_version_dedup_verified") is not True:
        checks.append(
            "Check publisher/repository alternative URLs, other DOI versions, "
            "and REACH secondary links before declaring the output distinct")
    related = (identity.get("reach_detail_followup") or {}).get("related_existing_reach_ids") or []
    if related:
        checks.append(
            "Compare " + str(len(related)) +
            " already-cataloged related project products; do not assume "
            "they are duplicates of the proposed output")
    if row.get("Publication Date", "").strip():
        basis = ((research.get("source_specific_metadata") or {})
                 .get("reach_pub_date_basis") or "")
        if basis:
            checks.append(
                "Verify the proposed publication date follows its recorded "
                "source convention: " + clean(basis))
    checks.append("Confirm all required metadata before approving for REACH staging")
    question = (
        "Reviewer question: Can this " + kind + " be accepted as a distinct "
        "WPO-funded output under the correct parent after resolving the "
        "specific checks above, or should it remain Needs Investigation?")
    return [finding,
            "What to check before adding this output: " + " | ".join(checks),
            question]


def build(root, reach_root, spark_root, write_drafts=False, cohort=None):
    sys.path.insert(0, str(root / "scout-discoveries/tools"))
    from prepare_batch import prepare
    source = read_json(root / "api-discoveries/manifest.json")
    ledger = read_json(root / "scout-operations/monthly-triage.json")
    attribution_holds = pending_project_attribution(ledger)
    reach_index, reach_details, spark, reach_hash, spark_hash = load_external(reach_root, spark_root)
    # Read-only shared DOI/URL/title index for all five discovery lanes.
    # A stale REACH source must not certify a newly screened candidate.
    shared_index=shared_build_index(root)
    if shared_index["sources"]["reach_manifest_sha256"] != reach_hash:
        if write_drafts:
            raise ValueError("Monthly intake blocked: public REACH source SHA differs from shared verified identity cache")
        shared_index=None
    spark_details, detail_manifest_sha = gather_feed(spark_root, "", "agent-data/manifest.json", "details")
    if (detail_manifest_sha != spark_hash
            or len(spark_details) != len(spark)
            or {r["Record ID"] for r in spark_details} != {r["Record ID"] for r in spark}):
        raise ValueError("SPARK detail/index identities disagree")
    relevance = ProjectRelevance(spark_details)
    preprint_watch=read_json(root / "scout-operations/preprint-watchlist.json")
    if preprint_watch.get("schema") != "reach-scout-preprint-watchlist-v1":
        raise ValueError("Unverified monthly preprint watchlist")
    reviewer_feedback=known_feedback_by_doi(root)
    known_versions = version_links(root)
    published, _ = gather_feed(root, "", "scout-discoveries/manifest.json", None)
    inbox = []
    for file in (root / "scout-discoveries/inbox").glob("*.csv"):
        inbox.extend(rows_from_csv(file))
    prior = published + inbox
    staged_monthly_originals = set()
    for r in published:
        rationale = r.get("Scout Discovery Rationale", "")
        m = re.search(r"(?im)^Monthly intake:\s*(20\d{2}-\d{2})\s*$", rationale)
        if m and re.search(r"(?im)^Intake origin: Monthly API[ \t]*$", rationale):
            staged_monthly_originals.add((norm_doi(r.get("DOI", "")), m.group(1)))
    existing_dois = {norm_doi(r.get("DOI", "")) for r in prior}
    existing_titles = {norm_title(r.get("Title", "")) for r in prior}
    existing_urls = {norm_url(url) for r in prior for url in (
        r.get("Output URL", ""), *API_ALIASES.findall(r.get("Scout Discovery Rationale", ""))
    )}
    retired_path = root / "scout-operations/preprint-retirement-archive.json"
    retired_preprints = {norm_doi(e.get("preprint_doi")) for e in read_json(retired_path)["entries"]}
    terminal_identities = {e["identity"] for e in ledger["entries"] + ledger.get("archived_entries", [])
                           if e["status"] in ORIGINAL_TERMINAL}
    ledgers = {(e["source_batch_id"], e["identity"]): e for e in ledger["entries"]}
    outcomes, drafts = [], []
    for batch in source["batches"]:
        path = root / batch["path"]
        verify_sha(path, batch["sha256"])
        originals = rows_from_csv(path)
        if len(originals) != batch["record_count"]:
            raise ValueError("Monthly source row count changed")
        for raw in originals:
            doi = norm_doi(raw.get("DOI", ""))
            if not doi:
                raise ValueError("Monthly DOI missing or malformed")
            key = (batch["id"], "doi:" + doi)
            if key not in ledgers:
                raise ValueError("Missing ledger identity: " + doi)
            entry = ledgers[key]
            if cohort and entry["cohort"] != cohort:
                continue
            raw, missing_after_recovery, recovery_gate, recovery_checks = pre_stage_metadata_recovery(entry, raw)
            title = clean(raw.get("Title", ""))
            rationale = raw.get("Scout Discovery Rationale", "")
            aliases = API_ALIASES.findall(rationale)
            alt_hits = [shared_lookup(shared_index, url=alias) for alias in aliases] if shared_index else []
            alias_overlap = any(hit["matches"] for hit in alt_hits) or any(
                norm_url(alias) in existing_urls for alias in aliases)
            source_hold = monthly_source_gate(raw, doi, rationale, recovery_gate)
            found = match_reach(doi, title, raw.get("Output URL"), reach_index, reach_details)
            shared = (shared_lookup(shared_index, doi, title, raw.get("Output URL"))
                      if shared_index is not None else None)
            identity_route = shared_identity_route(found, shared, title)
            public_disposition = (shared_disposition(shared_index, preprint_watch, doi=doi,
                                 title=title, url=raw.get("Output URL", "")) if shared_index else None)
            prior_human_review=reviewer_hold_for_proposal(doi, reviewer_feedback)
            refs = funding_references(doi, rationale)
            awards = award_numbers(raw.get("NOAA Award Number(s)"))
            exact_wpo_awards = {award for award, _ in refs if award in awards and is_wpo_459(award)}
            funding_matches, funding_status, issues = check_funding(raw, entry, spark, exact_wpo_awards)
            primary_awards = set().union(*(award_numbers(row.get("Award Number(s)"))
                                           for row in funding_matches))
            direct_awards = exact_wpo_awards & primary_awards
            assessment = (entry.get("substantive_research") or {}).get("funding_assessment") or {}
            non459 = bool(awards) and not any(is_wpo_459(award) for award in awards)
            source_project_refs = clean(assessment.get("publisher_attribution", ""))
            ci_screen = (relevance.compare(raw, funding_matches, refs, source_project_refs)
                         if non459 else None)
            corroboration = (corroborated_project(doi, assessment, funding_matches, refs, relevance)
                             if non459 else None)
            if ci_screen is not None:
                ci_screen["disposition"] = ("contradictory" if funding_status == "funding_anomaly"
                                            else "independently_corroborated" if corroboration
                                            else ci_screen["relevance"])
                ci_screen["source_url"] = raw.get("Evidence URL", "")
                ci_screen["funding_evidence_url"] = raw.get("Funding Evidence URL", "")
                ci_screen["spark_manifest_url"] = (
                    "https://github.com/PART-WPO/SPARK/blob/main/agent-data/manifest.json")
                ci_screen["spark_manifest_sha256"] = spark_hash
                ci_screen["corroborating_evidence"] = corroboration
            if identity_route == "already_in_reach":
                status = "already_in_reach"
            elif identity_route == "reach_identity_review":
                status = "reach_identity_review"
                issues.append("Possible REACH title, DOI or version identity overlap requires targeted comparison before a new-output proposal")
            elif doi in retired_preprints or is_preprint_on_hold(root, doi, rationale):
                status = "preprint_watchlist_hold"
                issues.append("Preprint DOI stays in the monthly Watchlist, not the Discovery Hub. A separately verified official journal DOI must complete normal REACH/Scout identity, funding, and metadata review.")
            elif (doi, entry["cohort"]) in staged_monthly_originals:
                status = "staged_in_scout_feed"
            elif doi in existing_dois or norm_title(title) in existing_titles or identity_route=="already_in_scout_or_inbox":
                status = "already_in_scout_or_inbox"
            elif identity_route == "scout_identity_review":
                status = "scout_identity_review"
                issues.append("A possible Scout queue title/version match needs focused review, not another public proposal")
            elif prior_human_review is not None:
                status = "prior_human_review_requires_reconciliation"
                issues.append("Authenticated prior Discovery Hub decision must be checked before another candidate proposal")
            elif (detect_version(entry, doi) or known_versions.get(doi)
                  or re.search(r"(?im)^API explicit version relationship: present$", rationale)):
                status = "cross_cohort_version_review"
                issues.append("Existing or explicit DOI version relationship requires reconciliation before staging")
            elif alias_overlap or norm_url(raw.get("Output URL", "")) in existing_urls:
                status = "alternate_identity_review"
            elif doi in attribution_holds:
                status = "wpo_project_attribution_pending"
                issues.append(attribution_holds[doi]["reason"])
            elif funding_status in {"funding_anomaly", "unmatched_primary_award"}:
                status = "funding_exception"
            elif key[1] in terminal_identities:
                status = "prior_original_disposition"
            elif source_hold:
                status = source_hold
            elif non459 and not corroboration:
                status = ("non459_attribution_research" if ci_screen["relevance"] == "plausible"
                          else "non459_project_evidence_hold")
                issues.append(ci_screen["question"])
            elif not non459 and not direct_awards:
                status = "direct_wpo_funding_unverified"
                issues.append("Exact DOI registry funding evidence for the WPO 459 award is missing")
            elif recovery_gate == "required" and not set(missing_after_recovery) <= REVIEWABLE_GAPS:
                status = "metadata_recovery_required"
                issues.append("Critical metadata missing in API pull; Scout must document targeted exact-DOI and secondary-source recovery BEFORE preparing a Hub draft: " + ", ".join(missing_after_recovery))
            else:
                missing = [label for label in ("Authors / PI", "Publication Date", "Output Type",
                                                 "Evidence URL", "Funding Evidence URL")
                           if not raw.get(label, "").strip()]
                if not raw.get("Brief Abstract", "").strip():
                    missing.append("Brief Abstract")
                if missing:
                    issues.append("Missing intake fields: " + ", ".join(missing))
                if funding_status == "multiple_project_matches":
                    status = "parent_attribution_review"
                elif missing:
                    status = "metadata_review"
                elif corroboration or (direct_awards and assessment.get("same_project_verified") is not False):
                    status = "fast_track"
                else:
                    status = "funding_attribution_review"
            project = (funding_matches[0] if len(funding_matches) == 1
                       and funding_status != "multiple_project_matches" else None)
            if project and raw.get("Suggested Parent Project", "").strip():
                if norm_title(raw["Suggested Parent Project"]) != norm_title(project["Project Title"]):
                    issues.append("Source parent and current SPARK title differ; verify")
                    if status == "fast_track":
                        status = "parent_attribution_review"
            classification = {
                "fast_track": "NEW CANDIDATE",
                "metadata_review": "NEEDS INVESTIGATION",
                "parent_attribution_review": "NEEDS INVESTIGATION",
                "funding_attribution_review": "NEEDS INVESTIGATION",
            }.get(status)
            output = {"identity": "doi:" + doi, "cohort": entry["cohort"],
                      "status": status, "classification": classification, "api_funding_basis": funding_status,
                      "verified_direct_wpo_awards": sorted(direct_awards),
                      "non459_project_screen": ci_screen,
                      "funding_attribution_hold": attribution_holds.get(doi),
                      "attribution_research_seed": ({
                          "identity": key[1],
                          "method": "original_project_attribution",
                          "status": "prioritized_pending_eligibility_review",
                          "source_batch_sha256": batch["sha256"],
                      } if status == "non459_attribution_research" else None),
                      "funding_awards": raw.get("NOAA Award Number(s)", ""),
                      "reach_matches": found,
                      "shared_public_identity_result":shared["status"] if shared else "SOURCE_SHA_NOT_RECONCILED",
                      "shared_public_disposition":public_disposition["disposition"] if public_disposition else "SOURCE_SHA_NOT_RECONCILED",
                      "shared_preprint_family":public_disposition["explicit_version_family"] if public_disposition else None,
                      "shared_identity_route":identity_route,
                      "shared_identity_index_fingerprint":shared_index["source_fingerprint"] if shared_index else None,
                      "prior_authenticated_human_review": prior_human_review is not None,
                      "metadata_missing": missing_after_recovery,
              "metadata_recovery_state": recovery_gate,
              "metadata_recovery_checks": len(recovery_checks),
                      "exceptions": issues,
                      "source_batch_id": batch["id"],
                      "review_feed_status": ("MANIFEST_PUBLISHED" if (doi, entry["cohort"]) in staged_monthly_originals else "NOT_STAGED"),
                      "private_hub_import": "NOT_VERIFIED",
                      "expansion_required_before_intake": False}
            # No fabricated metadata, no automatic human decision. A metadata-gap
            # candidate can use existing human Needs Investigation review format
            # only if the Hub's existing validated schema accepts the blanks.
            if classification:
                normalized = dict(raw)
                normalized["Title"] = title
                normalized["Candidate ID"] = ""
                normalized["Principal Investigator Email(s)"] = ""
                normalized["Existing REACH Match"] = "No DOI/normalized-title/URL match in full verified REACH index + details or published/pending Scout feed."
                normalized["Scout Confidence"] = "Medium" if status != "fast_track" else "High"
                normalized["Source Run ID"] = "REACH-SCOUT-MONTHLY-FAST-" + entry["cohort"].replace("-", "")
                normalized.pop("Scout Discovery Rationale", None)
                if not normalized.get("Principal Investigators", "").strip():
                    issues.append("PI attribution requires human verification; author names are not assumed to be PIs")
                if funding_status == "multiple_project_matches":
                    normalized["Suggested Parent Project"] = ""
                    normalized["Proposed Project Title"] = ""
                if project and not normalized.get("Suggested Parent Project", "").strip():
                    normalized["Suggested Parent Project"] = project["Project Title"]
                if project and not normalized.get("Proposed Project Title", "").strip():
                    normalized["Proposed Project Title"] = project["Project Title"]
                if project and not normalized.get("WPO Program", "").strip():
                    normalized["WPO Program"] = project.get("Managing WPO Program", "")
                funding_source = raw.get("Funding Evidence URL", "")
                if direct_awards:
                    funding_source = next(url for award, url in sorted(refs) if award in direct_awards)
                    normalized["Funding Evidence URL"] = funding_source
                elif corroboration:
                    funding_source = corroboration["source_url"]
                    normalized["Funding Evidence URL"] = funding_source
                evidence = [raw.get("Evidence URL", ""), funding_source,
                            "https://github.com/PART-WPO/reach-dashboard/blob/main/agent-data/manifest.json",
                            "https://github.com/PART-WPO/SPARK/blob/main/agent-data/manifest.json"]
                provenance = {
                    "classification": classification,
                    "route": "Direct API", "origin_method": "Direct API",
                    "path_evidence": funding_source,
                    "intake_origin": "Monthly API",
                    "monthly_intake": entry["cohort"],
                    "reach_snapshot": reach_hash,
                    "sources_checked": evidence,
                    "funding_basis": ("Crossref/DataCite structured grant number(s) "
                                      + raw.get("NOAA Award Number(s)", "")
                                      + ("; at least one exact WPO award matches the SPARK PRIMARY award field; other awards require their own verification. "
                                         if funding_status == "multiple_project_matches" and direct_awards
                                         else " independently matched to SPARK PRIMARY award field. ")
                                      + "Human reviewer confirms exact funded project."),
                    "related_outputs_checked": "Initial monthly DOI verified independently of related-output expansion. Linked research must be tracked separately, never block intake.",
                    "notes": ["Quick intake: review original DOI before DOI-seeded research expansion",
                              "Funding context: " + funding_status,
                              "PI attribution from authors not assumed; human review required."]
                }
                if corroboration:
                    provenance["notes"].append("Independent attribution to " + corroboration["spark_record"]
                                               + ": " + clean(corroboration["statement"]))
                for award, url in sorted(refs):
                    provenance["notes"].append("Registry award evidence: " + award + " " + url)
                if funding_status == "multiple_project_matches":
                    for candidate in funding_matches:
                        provenance["notes"].append(
                            "Possible SPARK primary-award parent: " + clean(candidate["Project Title"])
                        )
                provenance["notes"].extend("API output alias: " + alias for alias in aliases)
                provenance["notes"].append("Monthly source batch SHA-256: " + batch["sha256"])
                if recovery_gate == "required" and set(missing_after_recovery) <= REVIEWABLE_GAPS:
                    provenance["monthly_api_optional_gaps"] = missing_after_recovery
                if recovery_gate in {"resolved", "exhausted"}:
                    provenance["notes"].append("Metadata recovery: Completed")
                    provenance["notes"].append(
                        "Metadata checks: " + " ; ".join(check["url"] for check in recovery_checks))
                    if missing_after_recovery:
                        provenance["notes"].append(
                            "Metadata still missing: " + ", ".join(missing_after_recovery))
                provenance["notes"].extend(monthly_review_guidance(
                    entry, normalized, status, funding_status,
                    missing_after_recovery, recovery_gate))
                name = batch["id"][:10] + "-monthly-fast-" + hashlib.sha256((batch["id"]+doi).encode()).hexdigest()[:14] + ".csv"
                target = root / "scout-discoveries/inbox" / name
                if target.exists():
                    output["review_feed_status"] = "ALREADY_IN_INBOX"
                elif write_drafts:
                    structured = root / "scout-operations" / (".quick-monthly-" + hashlib.sha256(doi.encode()).hexdigest()[:14] + ".json")
                    structured.write_text(json.dumps({"candidates": [{"fields": normalized, "provenance": provenance}]}))
                    try:
                        prepare(structured, target)
                    finally:
                        structured.unlink(missing_ok=True)
                    drafts.append(str(target.relative_to(root)))
                    output["review_feed_status"] = "INBOX_DRAFT_PREVALIDATED"
                else:
                    output["review_feed_status"] = "READY_FOR_VALIDATED_DRAFT"
                existing_dois.add(doi)
                existing_titles.add(norm_title(title))
                existing_urls.update(norm_url(url) for url in [raw["Output URL"], *aliases])
            outcomes.append(output)
    counts = {}
    for item in outcomes:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    eligible_counts = {label: sum(x["classification"] == label for x in outcomes)
                       for label in ("NEW CANDIDATE", "NEEDS INVESTIGATION")}
    report = {"schema": "reach-scout-monthly-fast-intake-v1",
              "policy": "Monthly originals first; lightweight PRIMARY award provenance check and full snapshot-backed REACH/Scout duplicate screening. API grant metadata is strong review evidence, not human approval or project-level proof.",
              "reach_snapshot_sha256": reach_hash,
              "spark_snapshot_sha256": spark_hash,
              "source_monthly_records": len(outcomes),
              "counts": counts, "originals": outcomes,
              "new_proposals_eligible_before_promotion": eligible_counts,
              "existing_monthly_originals_manifest_published": sum(
                  x["review_feed_status"] == "MANIFEST_PUBLISHED" for x in outcomes),
              "new_private_hub_imports_confirmed": 0,
              "draft_paths_created": drafts,
              "published_scout_feed_unverified_for_new_drafts": True,
              "private_hub_import": "NOT_VERIFIED",
              "reviewer_approval": "NOT_VERIFIED",
              "public_reach_updates": 0}
    report_path = root / "scout-operations/monthly-fast-intake.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print("Monthly quick intake:", len(outcomes), "DOIs,", counts,
          len(drafts), "new validated inbox drafts; no private Hub import asserted")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reach-root", type=Path, required=True)
    parser.add_argument("--spark-root", type=Path, required=True)
    parser.add_argument("--write-drafts", action="store_true")
    parser.add_argument("--month")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "scout-discoveries/tools"))
    build(ROOT, args.reach_root, args.spark_root, args.write_drafts, cohort=args.month)


if __name__ == "__main__":
    main()
