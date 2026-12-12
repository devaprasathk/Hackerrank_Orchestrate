"""Grounded creative recommendations, proposed A/B tests, and rationale synthesis."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from core.constraints import ConstraintResult
from core.ingest import DataStore, MarketingRequest
from core.optimizer import AllocationPlan
from core.temporal import AsOfView
from llm.client import GeminiClient


def _num(val: Decimal | float | int | None) -> float | int | None:
    if val is None:
        return None
    f = round(float(val), 2)
    return int(f) if f.is_integer() else f


def build_proposed_comparisons(
    case: MarketingRequest,
    plan: AllocationPlan,
    analyzed: list[dict[str, Any]],
    creative_recs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build deterministic proposed A/B test entries when test pricing or edits are present."""
    if not creative_recs and case.test_total_cost_usd is None:
        return []

    need_test = (
        case.test_total_cost_usd is not None
        or bool(creative_recs)
        or "test" in case.question.lower()
        or "follow-up" in case.question.lower()
    )
    if not need_test:
        return []

    avail = plan.unallocated_budget_usd
    comp: dict[str, Any] = {
        "status": "proposed",
        "comparison_id": None,
        "arms": ["Control (current ad)", "Treatment (proposed edit)"],
        "varied": [creative_recs[0]["element"]] if creative_recs else ["single creative element"],
        "held_fixed": ["audience", "placement", "offer", "CTA", "budget per arm"],
        "decision_rule": (
            f"Switch if the edit improves {case.objective} and {case.secondary_metric} "
            f"stays {case.secondary_operator} {_num(case.secondary_limit_pct)}% after both arms settle."
        ),
    }
    if case.test_total_cost_usd is not None:
        comp["estimated_cost_usd"] = _num(case.test_total_cost_usd)
        comp["available_for_test_usd"] = _num(avail)
        comp["fits_budget"] = avail >= case.test_total_cost_usd

    return [comp]


def select_creative_recommendations(
    store: DataStore,
    view: AsOfView,
    plan: AllocationPlan,
    creative_index: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Select grounded creative recommendations when the request asks for creative/video/test ideas."""
    q = view.case.question.lower()
    asks_creative = any(
        kw in q
        for kw in (
            "creative",
            "edit",
            "opening",
            "video",
            "timestamp",
            "copy",
            "sentence",
            "test",
            "still",
            "image",
            "peer",
        )
    )
    if not asks_creative:
        return [], []

    target_ads = [a.ad_variant_id for a in plan.allocations]
    if not target_ads:
        target_ads = [a["ad_id"] for a in view.client_ads[:1]]

    recs: list[dict[str, Any]] = []
    extra_refs: list[str] = []
    for ad_id in target_ads[:1]:
        info = creative_index.get(ad_id, {})
        segs = [
            s
            for s in info.get("video_segments", [])
            if s.get("reported_on", "") <= view.case.as_of
        ]
        if segs:
            best_seg = max(segs, key=lambda s: (s["cta_per_100_starts"], -s["segment_start_ms"]))
            extra_refs.append(best_seg["segment_report_id"])
            recs.append(
                {
                    "ad_variant_id": ad_id,
                    "element": "video opening",
                    "reference": best_seg["window"],
                    "proposed_change": (
                        f"Test opening with the {best_seg['window']} segment, which drew "
                        f"{best_seg['cta_clicks']} CTA clicks across {best_seg['playbacks_at_start']} starts."
                    ),
                    "source_id": best_seg["segment_report_id"],
                }
            )
        elif info.get("ad_copy"):
            first_line = str(info["ad_copy"]).splitlines()[0][:120]
            recs.append(
                {
                    "ad_variant_id": ad_id,
                    "element": "primary copy",
                    "reference": first_line,
                    "proposed_change": f"Test a clearer single-variable revision of the copy for {ad_id} while holding placement and offer fixed.",
                    "source_id": ad_id,
                }
            )
    return recs, extra_refs


def build_rationale(
    case: MarketingRequest,
    cr: ConstraintResult,
    plan: AllocationPlan,
    llm: GeminiClient,
) -> str:
    """Build a concise, fact-grounded rationale using Gemini with deterministic fallback."""
    if plan.allocations:
        alloc_parts = [
            f"{a.ad_variant_id} in {a.scope_id} (${_num(a.allocation_usd)})"
            for a in plan.allocations
        ]
        det_rationale = (
            f"Allocated ${_num(case.budget_usd - plan.unallocated_budget_usd)} of ${_num(case.budget_usd)} "
            f"for {case.objective} to {', '.join(alloc_parts)}, respecting {case.secondary_metric} "
            f"{case.secondary_operator} {_num(case.secondary_limit_pct)}% and leaving "
            f"${_num(plan.unallocated_budget_usd)} unallocated."
        )
    else:
        reasons = list(dict.fromkeys(cr.exclusions.values()))[:3]
        det_rationale = (
            f"Hold all ${_num(case.budget_usd)} unallocated as of {case.as_of}. "
            + (" ".join(reasons) if reasons else "No eligible candidate met all constraints.")
        )

    if not llm.enabled:
        return det_rationale

    facts = {
        "case_id": case.case_id,
        "objective": case.objective,
        "budget_usd": _num(case.budget_usd),
        "unallocated_budget_usd": _num(plan.unallocated_budget_usd),
        "allocations": [
            {"ad": a.ad_variant_id, "scope": a.scope_id, "usd": _num(a.allocation_usd)}
            for a in plan.allocations
        ],
        "exclusions_sample": [
            {"ad": k[0], "scope": k[1], "reason": v}
            for k, v in list(cr.exclusions.items())[:5]
        ],
    }
    prompt = (
        "Write a concise 2-3 sentence budget rationale for a marketing client using ONLY the JSON facts below. "
        "Do not invent any numbers, IDs, or dates.\n\n"
        f"Question: {case.question}\nFacts: {json.dumps(facts)}\n"
    )
    text = llm.generate_text(prompt, temperature=0.0)
    if not text:
        return det_rationale
    return " ".join(text.split())
