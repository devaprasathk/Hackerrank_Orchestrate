"""Deterministic Decimal budget allocation optimizer."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from core.constraints import CandidateOption, ConstraintResult
from core.ingest import MarketingRequest


@dataclass(frozen=True)
class Allocation:
    ad_variant_id: str
    scope_id: str
    allocation_usd: Decimal


@dataclass(frozen=True)
class AllocationPlan:
    allocations: list[Allocation]
    unallocated_budget_usd: Decimal


def _sort_key(opt: CandidateOption, objective: str):
    pm = opt.metrics.primary
    outcomes = pm.qualifying_outcomes or 0
    spend = pm.spend_usd if pm.spend_usd > 0 else Decimal("1")

    if objective == "cost_per_outcome":
        cpo = pm.value if pm.value is not None else Decimal("999999999")
        return (cpo, -outcomes, opt.ad_id, opt.scope_id)
    if objective == "max_confirmed_outcomes":
        rate = Decimal(outcomes) / spend
        return (-rate, -outcomes, opt.ad_id, opt.scope_id)
    if objective == "net_value":
        nv = pm.net_value_usd if pm.net_value_usd is not None else Decimal("-999999999")
        nv_per_dollar = nv / spend
        return (-nv_per_dollar, -nv, opt.ad_id, opt.scope_id)
    raise ValueError(f"Unsupported objective: {objective}")


def optimize_allocations(case: MarketingRequest, cr: ConstraintResult) -> AllocationPlan:
    """Allocate `case.budget_usd` deterministically across eligible candidates."""
    remaining_budget = case.budget_usd
    if remaining_budget <= 0 or not cr.candidates:
        return AllocationPlan(allocations=[], unallocated_budget_usd=remaining_budget)

    remaining_scope = dict(cr.scope_caps)
    ordered = sorted(cr.candidates, key=lambda o: _sort_key(o, case.objective))

    allocations: list[Allocation] = []
    for opt in ordered:
        if remaining_budget <= 0:
            break
        s_rem = remaining_scope.get(opt.scope_id, Decimal("0"))
        avail = min(remaining_budget, s_rem, opt.ad_cap_usd)
        if avail <= 0:
            continue

        allocations.append(
            Allocation(
                ad_variant_id=opt.ad_id,
                scope_id=opt.scope_id,
                allocation_usd=avail,
            )
        )
        remaining_budget -= avail
        remaining_scope[opt.scope_id] = s_rem - avail

    return AllocationPlan(
        allocations=allocations,
        unallocated_budget_usd=remaining_budget,
    )
