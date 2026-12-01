# Monthly harvest orchestration review

## Execution plan

Freeze the cohort once for scan, publish, and handoff. After the monthly
harvest publishes its complete receipt, explicitly dispatch existing monthly
coverage on main with that cohort. Historical runs do not dispatch. Coverage
checks the completed receipt, screens against verified REACH and SPARK
snapshots, and persists its intake report and validated drafts before explicitly
dispatching the existing reviewed-feed publisher. Keep the existing schedule
as a catch-up and use the existing concurrency groups.

The cohort-scoped publisher checks out current main and repeats the existing
screening against current validated sources with its own pending drafts
temporarily removed from the duplicate inputs. It promotes only unchanged
drafts whose bytes passed the official publication gate. Publication,
manifest and reconciliation reports are committed together. A competing push
fails the scoped update so a retry revalidates on current main. Replay never
rewrites an immutable batch. Other publisher entry points retain their existing
behavior. A changed or ineligible draft stays pending for owner reconciliation.

## Validation and release gates

Replay the December 1 published receipt and all eleven records offline from
the production state. Use the actual funding and identity checks and official
DOI registry lookups, with no added funding evidence. Verify draft checksums,
the publication gate, the full public manifest audit, and idempotent promotion.
Check missing versus incomplete harvests, publication holds, a mismatched
fresh-screen result and preservation of drafts after a failed recheck.
The workflow readies public Scout staging only.

The pilot exposed a release blocker. The tree-population study
10.1002/ecs2.70796 entered the isolated New Candidate path on an exact Crossref
award match, but the linked SPARK project (spark-000531) concerns severe-weather
sheltering and risk communication. Wiley returned HTTP 403 during review.
The independent scope comparison is unresolved and merits an evidence hold
or an authoritative confirmation before this cohort is used for unattended
publication. No funding rules were changed here.
The non-459 forestry and ocean examples also need output-specific project
evidence. The six Zenodo records remain blocked pending reconciliation of
three likely related version families and independent output funding.

Before merging, resolve or record the tree-study hold through the existing
attribution review process, and replay the resulting cohort in an authorized
Actions sandbox with the same permissions/ref policy. Confirm the repository
allows Actions-token workflow dispatch, the writers can fast-forward under
branch protection, and the pinned public REACH cache matches its checkout.
An accepted dispatch does not prove the downstream job succeeded. A release
needs evidence of a completed downstream run and a correct cohort report.

## Proposed watchdog (read-only first)

After the month-start harvest window (for example, 7:30 a.m. Eastern on the
first and second days), derive the previous UTC calendar month. Run
`monthly_ready.py --month YYYY-MM`, then compare the validated source-batch IDs
and counts with the cohort's durable handoff report. Inspect Actions runs for
the matching harvest, coverage and manifest stages and list unresolved drafts
or publication holds, keeping expected evidence holds separate from technical
failures. A completed report with no eligible drafts is a valid outcome.
Alert on missing/inconsistent receipts, failure, a stale or missing cohort
report, and drafts pending beyond the expected window. No automatic
reharvest, promotion or reviewer action is required. For recovery, an operator
uses the existing manual coverage or scoped publisher with the same month
after confirming no matching work is in progress. If the completed harvest
is missing, check the receipt and workflow history before rerunning harvest.
