"""Main entry point for the Orchestrate Campaign Agent."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

# Ensure `code/` is on sys.path when invoked from repo root (`uv run python code/main.py`)
CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from core.ab import analyze_ab_tests
from core.constraints import evaluate_candidates
from core.evidence import (
    build_evidence_refs,
    dumps_compact,
    format_decision_metrics,
    validate_output_row,
)
from core.ingest import DataStore
from core.optimizer import optimize_allocations
from core.temporal import view_as_of
from creative.index_build import build_creative_index
from llm.client import GeminiClient
from llm.synthesis import (
    build_proposed_comparisons,
    build_rationale,
    select_creative_recommendations,
)


def _num(val) -> float | int:
    f = round(float(val), 2)
    return int(f) if f.is_integer() else f


def run_pipeline(
    dataset_dir: Path,
    input_csv: Path,
    output_csv: Path,
    use_llm: bool = True,
    case_limit: int | None = None,
    usage_report_path: Path | None = None,
) -> dict[str, Any]:
    store = DataStore(dataset_dir)
    creative_index = build_creative_index(store, CODE_DIR / "cache" / "creative_index.json")
    requests = store.load_requests(input_csv)
    if case_limit is not None:
        requests = requests[:case_limit]

    llm = GeminiClient(use_llm=use_llm)
    prepared: list[tuple[Any, Any, Any, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]] = []
    invariant_errors: list[tuple[str, list[str]]] = []

    for req in requests:
        view = view_as_of(store, req)
        cr = evaluate_candidates(view)
        plan = optimize_allocations(req, cr)

        allocs_json = [
            {
                "ad_variant_id": a.ad_variant_id,
                "scope": {"scope_id": a.scope_id},
                "allocation_usd": _num(a.allocation_usd),
            }
            for a in plan.allocations
        ]
        dm_json = format_decision_metrics(req, cr.all_metrics)
        analyzed_comps, ab_sources = analyze_ab_tests(store, view, plan.unallocated_budget_usd)
        creative_recs, cre_sources = select_creative_recommendations(store, view, plan, creative_index)
        proposed_comps = build_proposed_comparisons(req, plan, analyzed_comps, creative_recs)
        comparisons_json = analyzed_comps + proposed_comps

        extra_sources = (
            [s for opt in cr.candidates for s in opt.sources]
            + ab_sources
            + cre_sources
        )
        evidence_refs_json = build_evidence_refs(store, req, cr.all_metrics, extra_sources)
        prepared.append((req, cr, plan, allocs_json, dm_json, creative_recs, comparisons_json, evidence_refs_json))

    if llm.enabled and len(prepared) > 1:
        with ThreadPoolExecutor(max_workers=10) as pool:
            rationales = list(pool.map(lambda item: build_rationale(item[0], item[1], item[2], llm), prepared))
    else:
        rationales = [build_rationale(item[0], item[1], item[2], llm) for item in prepared]

    rows_out: list[list[str]] = []
    for (req, cr, plan, allocs_json, dm_json, creative_recs, comparisons_json, evidence_refs_json), rationale in zip(prepared, rationales):
        errs = validate_output_row(
            req,
            plan,
            allocs_json,
            dm_json,
            creative_recs,
            comparisons_json,
            evidence_refs_json,
        )
        if errs:
            invariant_errors.append((req.case_id, errs))

        rows_out.append(
            [
                req.case_id,
                dumps_compact(allocs_json),
                str(_num(plan.unallocated_budget_usd)),
                dumps_compact(dm_json),
                dumps_compact(creative_recs),
                dumps_compact(comparisons_json),
                dumps_compact(evidence_refs_json),
                rationale,
            ]
        )

    llm.ledger.requests_processed = len(requests)

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_csv.with_suffix(".csv.tmp")
    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            [
                "case_id",
                "allocations_json",
                "unallocated_budget_usd",
                "decision_metrics_json",
                "creative_recommendations_json",
                "comparisons_json",
                "evidence_refs_json",
                "rationale",
            ]
        )
        writer.writerows(rows_out)
    tmp_path.replace(output_csv)

    if usage_report_path is not None:
        usage_report_path.parent.mkdir(parents=True, exist_ok=True)
        usage_report_path.write_text(llm.ledger.to_markdown(), encoding="utf-8")

    return {
        "processed": len(rows_out),
        "invariant_errors": invariant_errors,
        "output_csv": str(output_csv),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Orchestrate Campaign Agent.")
    parser.add_argument("--dataset", default="dataset", help="Path to dataset directory")
    parser.add_argument("--input", default="dataset/marketing_requests.csv", help="Input CSV")
    parser.add_argument("--output", default="output.csv", help="Output CSV path")
    parser.add_argument("--limit", type=int, default=None, help="Optional max cases to process")
    parser.add_argument("--no-llm", action="store_true", help="Run deterministic-only mode without Gemini API calls")
    args = parser.parse_args()

    summary = run_pipeline(
        dataset_dir=Path(args.dataset),
        input_csv=Path(args.input),
        output_csv=Path(args.output),
        use_llm=not args.no_llm,
        case_limit=args.limit,
        usage_report_path=CODE_DIR / "evaluation" / "usage_report.md",
    )
    print(json.dumps(summary, indent=2))
    if summary["invariant_errors"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
