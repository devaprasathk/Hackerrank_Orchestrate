"""Deterministic primary and secondary metric calculations with provenance."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from core.temporal import AsOfView

MetricStatus = Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]


@dataclass(frozen=True)
class PrimaryMetricResult:
    name: str
    value: Decimal | None
    unit: str
    status: MetricStatus
    spend_usd: Decimal
    qualifying_outcomes: int | None
    net_value_usd: Decimal | None
    sources: tuple[str, ...]


@dataclass(frozen=True)
class SecondaryMetricResult:
    name: str
    value: Decimal | None
    unit: str
    status: MetricStatus
    operator: str
    limit: Decimal
    meets_limit: bool | None
    numerator: int | None
    denominator: int | None
    settles_on: str | None
    sources: tuple[str, ...]


@dataclass(frozen=True)
class PairMetrics:
    ad_id: str
    scope_id: str
    primary: PrimaryMetricResult
    secondary: SecondaryMetricResult


def _round2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _check_operator(val: Decimal, op: str, limit: Decimal) -> bool:
    if op == "<=":
        return val <= limit
    if op == ">=":
        return val >= limit
    raise ValueError(f"Unsupported secondary_operator: {op}")


def compute_pair_metrics(view: AsOfView, ad_id: str, scope_id: str) -> PairMetrics | None:
    """Compute primary and secondary metrics for `(ad_id, scope_id)` as of `view.case.as_of`."""
    deliveries = view.deliveries_by_pair.get((ad_id, scope_id), [])
    if not deliveries:
        return None

    case = view.case
    as_of = case.as_of
    spend = sum((Decimal(str(d["spend_usd"])) for d in deliveries), Decimal("0"))
    sources: list[str] = [d["delivery_id"] for d in deliveries]

    # --- Primary metric ---
    total_outcomes = 0
    has_pending_outcome = False
    has_confirmed_outcome_row = False
    outcome_sources: list[str] = []

    for d in deliveries:
        did = d["delivery_id"]
        matching = [
            r
            for r in view.outcomes_by_delivery.get(did, [])
            if r["event"] == case.success_event and r["stage"] == "outcome"
        ]
        for r in matching:
            outcome_sources.append(r["report_id"])
            if r["count"] is None or (r["settles_on"] and r["settles_on"] > as_of):
                has_pending_outcome = True
            else:
                total_outcomes += int(r["count"])
                has_confirmed_outcome_row = True

    if has_pending_outcome or not has_confirmed_outcome_row:
        primary_status: MetricStatus = "pending" if has_pending_outcome else "unavailable"
        q_outcomes: int | None = None
    else:
        primary_status = "confirmed"
        q_outcomes = total_outcomes

    unit_val = case.per_ad_outcome_values.get(ad_id, case.outcome_value_usd)
    net_val: Decimal | None = None
    primary_val: Decimal | None = None
    primary_unit = "USD" if case.objective in ("cost_per_outcome", "net_value") else "count"

    if primary_status == "confirmed" and q_outcomes is not None:
        if case.objective == "cost_per_outcome":
            if q_outcomes > 0:
                primary_val = spend / Decimal(q_outcomes)
            else:
                primary_status = "unavailable"
        elif case.objective == "max_confirmed_outcomes":
            primary_val = Decimal(q_outcomes)
        elif case.objective == "net_value":
            if unit_val is not None:
                net_val = Decimal(q_outcomes) * (unit_val - case.incentive_cost_usd) - spend
                primary_val = net_val
            else:
                primary_status = "unavailable"

    primary = PrimaryMetricResult(
        name=case.objective,
        value=primary_val,
        unit=primary_unit,
        status=primary_status,
        spend_usd=spend,
        qualifying_outcomes=q_outcomes,
        net_value_usd=net_val,
        sources=tuple(sources + outcome_sources),
    )

    # --- Secondary metric ---
    total_num = 0
    total_den = 0
    sec_pending = False
    sec_has_row = False
    sec_settles_on: str | None = None
    sec_sources: list[str] = []

    for d in deliveries:
        did = d["delivery_id"]
        matching_sec = [
            r
            for r in view.secondary_by_delivery.get(did, [])
            if r["metric"] == case.secondary_metric
        ]
        for r in matching_sec:
            sec_has_row = True
            sec_sources.append(r["report_id"])
            if r["settles_on"]:
                if sec_settles_on is None or r["settles_on"] > sec_settles_on:
                    sec_settles_on = r["settles_on"]
            if r["numerator"] is None or (r["settles_on"] and r["settles_on"] > as_of):
                sec_pending = True
            else:
                total_num += int(r["numerator"])
                total_den += int(r["denominator"] or 0)

    if sec_pending:
        sec_status: MetricStatus = "pending"
        sec_val: Decimal | None = None
        meets: bool | None = None
    elif not sec_has_row or total_den == 0:
        sec_status = "unavailable"
        sec_val = None
        meets = None
    else:
        sec_status = "confirmed"
        sec_val = (Decimal(total_num) / Decimal(total_den)) * Decimal("100")
        meets = _check_operator(sec_val, case.secondary_operator, case.secondary_limit_pct)

    secondary = SecondaryMetricResult(
        name=case.secondary_metric,
        value=sec_val,
        unit="percent",
        status=sec_status,
        operator=case.secondary_operator,
        limit=case.secondary_limit_pct,
        meets_limit=meets,
        numerator=None if sec_status != "confirmed" else total_num,
        denominator=None if sec_status != "confirmed" else total_den,
        settles_on=sec_settles_on,
        sources=tuple(sec_sources),
    )

    return PairMetrics(
        ad_id=ad_id,
        scope_id=scope_id,
        primary=primary,
        secondary=secondary,
    )
