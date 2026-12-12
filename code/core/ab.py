"""Deterministic A/B comparison analyzer and test-feasibility checker."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from core.ingest import DataStore
from core.temporal import AsOfView


def _fmt_num(val: Decimal | float | int | None) -> float | int | None:
    if val is None:
        return None
    f = round(float(val), 2)
    return int(f) if f.is_integer() else f


def analyze_ab_tests(store: DataStore, view: AsOfView, unallocated_usd: Decimal) -> tuple[list[dict[str, Any]], list[str]]:
    """Reconstruct visible completed A/B tests with per-arm metrics and provenance."""
    case = view.case
    as_of = case.as_of
    analyzed: list[dict[str, Any]] = []
    sources: list[str] = []

    for comp_id in sorted(view.ab_tests_by_id):
        rows = view.ab_tests_by_id[comp_id]
        sources.append(comp_id)

        arms_map: dict[str, list[dict[str, Any]]] = {}
        changed_elems: set[str] = set()
        held_fixed_items: set[str] = set()

        for r in rows:
            arms_map.setdefault(r["arm_id"], []).append(r)
            if r["changed_element"]:
                changed_elems.add(r["changed_element"].strip())
            if r["held_fixed"]:
                for part in str(r["held_fixed"]).split(","):
                    p = part.strip()
                    if p:
                        held_fixed_items.add(p)

        arm_summaries: list[str] = []
        for arm_id in sorted(arms_map):
            arm_rows = arms_map[arm_id]
            spend = Decimal("0")
            outcomes = 0
            has_outcome = False
            sec_num = 0
            sec_den = 0
            sec_pending = False

            for ar in arm_rows:
                did = ar["delivery_id"]
                d = store.deliveries_by_id.get(did)
                if not d or d["delivery_date"] > as_of:
                    continue
                sources.append(did)
                spend += Decimal(str(d["spend_usd"]))

                for o in view.outcomes_by_delivery.get(did, []):
                    if o["event"] == case.success_event and o["stage"] == "outcome":
                        sources.append(o["report_id"])
                        if o["count"] is not None and (not o["settles_on"] or o["settles_on"] <= as_of):
                            outcomes += int(o["count"])
                            has_outcome = True

                for s in view.secondary_by_delivery.get(did, []):
                    if s["metric"] == case.secondary_metric:
                        sources.append(s["report_id"])
                        if s["numerator"] is None or (s["settles_on"] and s["settles_on"] > as_of):
                            sec_pending = True
                        else:
                            sec_num += int(s["numerator"])
                            sec_den += int(s["denominator"] or 0)

            cpo_str = f"${_fmt_num(spend / outcomes)}" if has_outcome and outcomes > 0 else "unavailable"
            if sec_pending:
                sec_str = "pending"
            elif sec_den > 0:
                rate = (Decimal(sec_num) / Decimal(sec_den)) * Decimal("100")
                passed = (rate <= case.secondary_limit_pct) if case.secondary_operator == "<=" else (rate >= case.secondary_limit_pct)
                sec_str = f"{_fmt_num(rate)}% ({'passes' if passed else 'fails'} {case.secondary_operator} {case.secondary_limit_pct}%)"
            else:
                sec_str = "unavailable"

            arm_summaries.append(
                f"{arm_id}: ${ _fmt_num(spend) } spend, {outcomes} outcomes ({cpo_str} each), {case.secondary_metric} {sec_str}"
            )

        analyzed.append(
            {
                "status": "analyzed",
                "comparison_id": comp_id,
                "arms": sorted(arms_map.keys()),
                "varied": sorted(changed_elems) if changed_elems else ["unspecified"],
                "held_fixed": sorted(held_fixed_items) if held_fixed_items else ["unspecified"],
                "finding": "; ".join(arm_summaries) + ".",
            }
        )

    return analyzed, list(dict.fromkeys(sources))
