"""Evidence reference builder and schema validation/serialization."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from core.ingest import DataStore, MarketingRequest
from core.metrics import PairMetrics
from core.optimizer import AllocationPlan


def _num_or_int(val: Decimal | None) -> float | int | None:
    if val is None:
        return None
    f = round(float(val), 2)
    return int(f) if f.is_integer() else f


def format_decision_metrics(case: MarketingRequest, metrics: list[PairMetrics]) -> list[dict[str, Any]]:
    """Serialize PairMetrics to the exact `decision_metrics_json` schema."""
    out: list[dict[str, Any]] = []
    for pm in metrics:
        p = pm.primary
        s = pm.secondary
        entry: dict[str, Any] = {
            "ad_variant_id": pm.ad_id,
            "scope": {"scope_id": pm.scope_id},
            "spend_usd": _num_or_int(p.spend_usd),
            "qualifying_outcomes": p.qualifying_outcomes,
            "primary": {
                "name": p.name,
                "value": _num_or_int(p.value),
                "unit": p.unit,
                "status": p.status,
            },
            "secondary": {
                "name": s.name,
                "value": _num_or_int(s.value),
                "unit": s.unit,
                "status": s.status,
                "operator": s.operator,
                "limit": _num_or_int(s.limit),
                "meets_limit": s.meets_limit,
            },
        }
        out.append(entry)
    return out


def build_evidence_refs(
    store: DataStore,
    case: MarketingRequest,
    metrics: list[PairMetrics],
    extra_source_ids: list[str],
) -> list[dict[str, str]]:
    """Build deduplicated, grounded `evidence_refs_json` from deterministic provenance."""
    refs: list[dict[str, str]] = [
        {
            "source_id": case.case_id,
            "detail": f"Objective {case.objective}, budget ${_num_or_int(case.budget_usd)}, cutoff {case.as_of}, limit {case.secondary_metric} {case.secondary_operator} {_num_or_int(case.secondary_limit_pct)}%.",
        }
    ]
    seen: set[str] = {case.case_id}

    def add_id(sid: str) -> None:
        if sid in seen:
            return
        seen.add(sid)
        if sid.startswith("scope_"):
            sc = store.scopes_by_id.get(sid)
            if sc:
                refs.append({"source_id": sid, "detail": f"{sc['region']} ({sc['platform']}), eligible={sc['eligible']}, cap=${sc['max_spend_usd']}."})
        elif sid.startswith("delivery_"):
            d = store.deliveries_by_id.get(sid)
            if d:
                refs.append({"source_id": sid, "detail": f"{d['ad_id']} ran on {d['delivery_date']}, spent ${d['spend_usd']}, {d['impressions']} impressions, {d['clicks']} clicks."})
        elif sid.startswith("outcome-report_"):
            refs.append({"source_id": sid, "detail": "Qualifying outcome report."})
        elif sid.startswith("secondary-report_"):
            refs.append({"source_id": sid, "detail": "Secondary metric report."})
        elif sid.startswith("ad-limit_"):
            refs.append({"source_id": sid, "detail": "Ad-specific spend or fulfillment limit."})
        elif sid.startswith("ab-test_"):
            refs.append({"source_id": sid, "detail": "Completed A/B comparison record."})
        elif sid.startswith("video-segment_"):
            refs.append({"source_id": sid, "detail": "Video segment playback and CTA report."})
        else:
            refs.append({"source_id": sid, "detail": "Supporting record."})

    for sid in extra_source_ids:
        add_id(sid)
    for pm in metrics:
        for sid in pm.primary.sources:
            add_id(sid)
        for sid in pm.secondary.sources:
            add_id(sid)

    return refs


def dumps_compact(obj: Any) -> str:
    """Compact single-line JSON serializer."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def validate_output_row(
    case: MarketingRequest,
    plan: AllocationPlan,
    allocs_json: list[dict[str, Any]],
    decision_metrics_json: list[dict[str, Any]],
    creative_recs_json: list[dict[str, Any]],
    comparisons_json: list[dict[str, Any]],
    evidence_refs_json: list[dict[str, str]],
) -> list[str]:
    """Check hard invariants before writing a row; return list of error strings."""
    errors: list[str] = []
    tot_alloc = sum((Decimal(str(a["allocation_usd"])) for a in allocs_json), Decimal("0"))
    if tot_alloc + plan.unallocated_budget_usd != case.budget_usd:
        errors.append(
            f"Budget mismatch: {tot_alloc} + {plan.unallocated_budget_usd} != {case.budget_usd}"
        )
    for a in allocs_json:
        if Decimal(str(a["allocation_usd"])) < 0:
            errors.append(f"Negative allocation for {a}")
    for name, val in [
        ("allocations_json", allocs_json),
        ("decision_metrics_json", decision_metrics_json),
        ("creative_recommendations_json", creative_recs_json),
        ("comparisons_json", comparisons_json),
        ("evidence_refs_json", evidence_refs_json),
    ]:
        if not isinstance(val, list):
            errors.append(f"{name} must be a JSON array")
    return errors
