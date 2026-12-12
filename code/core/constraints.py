"""Eligibility, guardrail, and capacity constraint engine."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from core.metrics import PairMetrics, compute_pair_metrics
from core.temporal import AsOfView


@dataclass(frozen=True)
class CandidateOption:
    ad_id: str
    scope_id: str
    metrics: PairMetrics
    scope_cap_usd: Decimal
    ad_cap_usd: Decimal
    sources: tuple[str, ...]


@dataclass
class ConstraintResult:
    candidates: list[CandidateOption]
    all_metrics: list[PairMetrics]
    scope_caps: dict[str, Decimal]
    exclusions: dict[tuple[str, str], str]


def evaluate_candidates(view: AsOfView) -> ConstraintResult:
    """Evaluate all (client_ad, scope) pairs in `view` and filter to fundable candidates."""
    case = view.case
    scopes_by_id = {s["scope_id"]: s for s in view.scopes}
    scope_caps: dict[str, Decimal] = {}
    for s in view.scopes:
        if s["eligible"] == 1 and s["max_spend_usd"] is not None:
            scope_caps[s["scope_id"]] = Decimal(str(s["max_spend_usd"]))

    all_metrics: list[PairMetrics] = []
    candidates: list[CandidateOption] = []
    exclusions: dict[tuple[str, str], str] = {}

    client_ad_ids = {a["ad_id"] for a in view.client_ads}

    for (ad_id, scope_id), deliveries in sorted(view.deliveries_by_pair.items()):
        if ad_id not in client_ad_ids:
            exclusions[(ad_id, scope_id)] = "Peer or non-campaign ad cannot receive rollout budget."
            continue

        pm = compute_pair_metrics(view, ad_id, scope_id)
        if pm is None:
            continue
        all_metrics.append(pm)

        scope = scopes_by_id.get(scope_id)
        if not scope or scope["eligible"] != 1:
            exclusions[(ad_id, scope_id)] = f"Scope {scope_id} is ineligible."
            continue

        scope_cap = scope_caps.get(scope_id, Decimal("0"))
        if scope_cap <= 0:
            exclusions[(ad_id, scope_id)] = f"Scope {scope_id} has zero remaining spend cap."
            continue

        if pm.secondary.status != "confirmed" or pm.secondary.meets_limit is not True:
            if pm.secondary.status == "pending":
                exclusions[(ad_id, scope_id)] = (
                    f"Secondary metric {pm.secondary.name} is pending"
                    + (f" (settles {pm.secondary.settles_on})." if pm.secondary.settles_on else ".")
                )
            elif pm.secondary.meets_limit is False:
                exclusions[(ad_id, scope_id)] = (
                    f"Secondary metric {pm.secondary.name} failed limit "
                    f"({pm.secondary.operator} {pm.secondary.limit}%)."
                )
            else:
                exclusions[(ad_id, scope_id)] = f"Secondary metric {pm.secondary.name} is {pm.secondary.status}."
            continue

        if pm.primary.status != "confirmed" or pm.primary.qualifying_outcomes is None:
            exclusions[(ad_id, scope_id)] = f"Primary outcome is {pm.primary.status}."
            continue

        if pm.primary.qualifying_outcomes < case.min_confirmed_outcomes:
            exclusions[(ad_id, scope_id)] = (
                f"Confirmed outcomes ({pm.primary.qualifying_outcomes}) below minimum ({case.min_confirmed_outcomes})."
            )
            continue

        if case.objective == "net_value" and (pm.primary.net_value_usd is None or pm.primary.net_value_usd <= 0):
            exclusions[(ad_id, scope_id)] = "Net value is non-positive or unavailable."
            continue

        # Check ad_limits
        lim = view.ad_limits_by_pair.get((ad_id, scope_id))
        ad_cap = scope_cap
        extra_sources: list[str] = [scope_id]
        if lim is not None:
            extra_sources.append(lim["limit_id"])
            if lim["max_spend_usd"] is not None:
                ad_cap = min(ad_cap, Decimal(str(lim["max_spend_usd"])))
            if lim["remaining_capacity"] is not None:
                rem_cap = int(lim["remaining_capacity"])
                if rem_cap <= 0:
                    ad_cap = Decimal("0")
                elif pm.primary.spend_usd > 0 and pm.primary.qualifying_outcomes and pm.primary.qualifying_outcomes > 0:
                    cpo = pm.primary.spend_usd / Decimal(pm.primary.qualifying_outcomes)
                    ad_cap = min(ad_cap, cpo * Decimal(rem_cap))

        if ad_cap <= 0:
            exclusions[(ad_id, scope_id)] = f"Ad limit cap is 0 for ({ad_id}, {scope_id})."
            continue

        candidates.append(
            CandidateOption(
                ad_id=ad_id,
                scope_id=scope_id,
                metrics=pm,
                scope_cap_usd=scope_cap,
                ad_cap_usd=ad_cap,
                sources=tuple(extra_sources),
            )
        )

    return ConstraintResult(
        candidates=candidates,
        all_metrics=all_metrics,
        scope_caps=scope_caps,
        exclusions=exclusions,
    )
