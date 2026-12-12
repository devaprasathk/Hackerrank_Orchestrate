"""Independent evaluator for output.csv against raw dataset inputs and SQLite DBs."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

EXPECTED_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def evaluate_output(
    dataset_dir: Path,
    requests_csv: Path,
    output_csv: Path,
    report_path: Path,
) -> tuple[int, int]:
    """Independently audit every row in `output_csv` and write `evaluation.md`."""
    with open(requests_csv, newline="", encoding="utf-8") as f:
        requests = {r["case_id"]: r for r in csv.DictReader(f)}

    with open(output_csv, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        if header != EXPECTED_HEADER:
            raise ValueError(f"Header mismatch: {header} != {EXPECTED_HEADER}")
        out_rows = {row[0]: dict(zip(header, row)) for row in reader}

    # Independent SQLite connections
    c_scopes = _ro_conn(dataset_dir / "case_scopes.sqlite")
    c_ads = _ro_conn(dataset_dir / "ads.sqlite")
    c_limits = _ro_conn(dataset_dir / "ad_limits.sqlite")
    c_del = _ro_conn(dataset_dir / "delivery_report.sqlite")
    c_out = _ro_conn(dataset_dir / "outcome_reports.sqlite")
    c_sec = _ro_conn(dataset_dir / "secondary_reports.sqlite")
    c_ab = _ro_conn(dataset_dir / "ab_tests.sqlite")
    c_vid = _ro_conn(dataset_dir / "video_segment_metrics.sqlite")

    scopes = {r["scope_id"]: dict(r) for r in c_scopes.execute("SELECT * FROM case_scopes")}
    ads = {r["ad_id"]: dict(r) for r in c_ads.execute("SELECT * FROM ads")}
    valid_ids: set[str] = (
        set(requests.keys())
        | set(scopes.keys())
        | set(ads.keys())
        | {r[0] for r in c_limits.execute("SELECT limit_id FROM ad_limits")}
        | {r[0] for r in c_del.execute("SELECT delivery_id FROM delivery_report")}
        | {r[0] for r in c_out.execute("SELECT report_id FROM outcome_reports")}
        | {r[0] for r in c_sec.execute("SELECT report_id FROM secondary_reports")}
        | {r[0] for r in c_ab.execute("SELECT comparison_id FROM ab_tests")}
        | {r[0] for r in c_vid.execute("SELECT segment_report_id FROM video_segment_metrics")}
    )

    # Index dated limits and deliveries for independent cap/guardrail checks
    limits_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in c_limits.execute("SELECT * FROM ad_limits"):
        d = dict(r)
        limits_by_pair.setdefault((d["ad_id"], d["scope_id"]), []).append(d)

    verdicts: list[tuple[str, str, str]] = []
    passed = 0
    failed = 0

    for cid, req in requests.items():
        reasons: list[str] = []
        row = out_rows.get(cid)
        if row is None:
            verdicts.append((cid, "FAIL", "Missing row in output.csv"))
            failed += 1
            continue

        parsed: dict[str, Any] = {}
        for col in JSON_COLS:
            try:
                val = json.loads(row[col])
                if not isinstance(val, list):
                    reasons.append(f"{col} is not a JSON array")
                parsed[col] = val
            except Exception as e:
                reasons.append(f"{col} invalid JSON: {e}")

        if not reasons:
            # 1. Budget reconciliation
            budget = Decimal(req["budget_usd"])
            unalloc = Decimal(str(row["unallocated_budget_usd"]))
            allocs = parsed["allocations_json"]
            tot_alloc = sum((Decimal(str(a["allocation_usd"])) for a in allocs), Decimal("0"))
            if tot_alloc + unalloc != budget:
                reasons.append(f"Budget mismatch: {tot_alloc} + {unalloc} != {budget}")

            # 2. Scope eligibility, client ownership, caps, and guardrail checks
            scope_totals: dict[str, Decimal] = {}
            dm_index = {
                (m["ad_variant_id"], m["scope"]["scope_id"]): m
                for m in parsed["decision_metrics_json"]
            }
            for a in allocs:
                aid = a["ad_variant_id"]
                sid = a["scope"]["scope_id"]
                amt = Decimal(str(a["allocation_usd"]))
                if amt < 0:
                    reasons.append(f"Negative allocation for ({aid}, {sid})")
                sc = scopes.get(sid)
                if not sc or sc["case_id"] != cid or sc["eligible"] != 1:
                    reasons.append(f"Ineligible or wrong-case scope {sid}")
                ad = ads.get(aid)
                if not ad or ad["campaign_id"] != req["campaign_id"] or ad["ad_source"] != "campaign":
                    reasons.append(f"Non-campaign or peer ad {aid}")
                scope_totals[sid] = scope_totals.get(sid, Decimal("0")) + amt
                if sc and sc["max_spend_usd"] is not None and scope_totals[sid] > Decimal(str(sc["max_spend_usd"])):
                    reasons.append(f"Scope cap exceeded on {sid}")

                vis_lims = [
                    l
                    for l in limits_by_pair.get((aid, sid), [])
                    if l["effective_on"] <= req["as_of"] and l["reported_on"] <= req["as_of"]
                ]
                if vis_lims:
                    latest = max(vis_lims, key=lambda l: (l["effective_on"], l["reported_on"], l["limit_id"]))
                    if latest["max_spend_usd"] is not None and amt > Decimal(str(latest["max_spend_usd"])):
                        reasons.append(f"Ad limit exceeded on ({aid}, {sid})")
                    if latest["remaining_capacity"] is not None and int(latest["remaining_capacity"]) <= 0 and amt > 0:
                        reasons.append(f"Zero remaining capacity on ({aid}, {sid})")

                dm = dm_index.get((aid, sid))
                if not dm or dm["primary"]["status"] != "confirmed" or dm["secondary"]["status"] != "confirmed" or dm["secondary"]["meets_limit"] is not True:
                    reasons.append(f"Funded ({aid}, {sid}) lacks confirmed passing metrics")

            # 3. Evidence reference existence
            for ref in parsed["evidence_refs_json"]:
                if ref.get("source_id") not in valid_ids:
                    reasons.append(f"Unknown source_id {ref.get('source_id')}")

            if not row["rationale"].strip():
                reasons.append("Empty rationale")

        if reasons:
            failed += 1
            verdicts.append((cid, "FAIL", "; ".join(reasons)))
        else:
            passed += 1
            verdicts.append((cid, "PASS", "All schema, budget, temporal, eligibility, guardrail, and evidence checks passed."))

    for c in (c_scopes, c_ads, c_limits, c_del, c_out, c_sec, c_ab, c_vid):
        c.close()

    lines = [
        "# Independent Evaluation Report",
        "",
        f"- **Total cases evaluated:** {len(requests)}",
        f"- **PASS:** {passed}",
        f"- **FAIL:** {failed}",
        "",
        "## Per-Case Verdicts",
        "",
        "| Case ID | Verdict | Details |",
        "| --- | --- | --- |",
    ]
    for cid, v, detail in verdicts:
        lines.append(f"| `{cid}` | **{v}** | {detail} |")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return passed, failed


def main() -> None:
    parser = argparse.ArgumentParser(description="Independent evaluator for output.csv.")
    parser.add_argument("--dataset", default="dataset")
    parser.add_argument("--requests", default="dataset/marketing_requests.csv")
    parser.add_argument("--output", default="output.csv")
    parser.add_argument("--report", default="code/evaluation/evaluation.md")
    args = parser.parse_args()

    passed, failed = evaluate_output(
        Path(args.dataset),
        Path(args.requests),
        Path(args.output),
        Path(args.report),
    )
    print(f"Evaluation complete: PASS={passed}, FAIL={failed}")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
