"""Temporal cutoff, restatement resolution, and settlement filtering as of `as_of`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.ingest import DataStore, MarketingRequest


@dataclass
class AsOfView:
    """All evidence visible for a single case on or before `case.as_of`."""

    case: MarketingRequest
    scopes: list[dict[str, Any]]
    client_ads: list[dict[str, Any]]
    peer_ads: list[dict[str, Any]]
    deliveries_by_pair: dict[tuple[str, str], list[dict[str, Any]]]
    outcomes_by_delivery: dict[str, list[dict[str, Any]]]
    secondary_by_delivery: dict[str, list[dict[str, Any]]]
    ad_limits_by_pair: dict[tuple[str, str], dict[str, Any]]
    ab_tests_by_id: dict[str, list[dict[str, Any]]]
    video_segments_by_delivery: dict[str, list[dict[str, Any]]]


def _latest_by_key(
    rows: list[dict[str, Any]],
    key_fn,
    order_fn,
) -> list[dict[str, Any]]:
    """Keep only the latest restated row for each logical key."""
    best: dict[Any, dict[str, Any]] = {}
    for row in rows:
        k = key_fn(row)
        if k not in best or order_fn(row) > order_fn(best[k]):
            best[k] = row
    return list(best.values())


def view_as_of(store: DataStore, case: MarketingRequest) -> AsOfView:
    """Build a strictly cutoff-filtered view of all records for `case`."""
    as_of = case.as_of
    scopes = store.scopes_by_case.get(case.case_id, [])
    all_campaign_ads = store.ads_by_campaign.get(case.campaign_id, [])
    client_ads = [a for a in all_campaign_ads if a["ad_source"] == "campaign"]
    peer_ads = [a for a in all_campaign_ads if a["ad_source"] != "campaign"]

    scope_ids = {s["scope_id"] for s in scopes}
    deliveries_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    visible_delivery_ids: set[str] = set()

    for sid in scope_ids:
        for d in store.deliveries_by_scope.get(sid, []):
            if d["delivery_date"] <= as_of:
                deliveries_by_pair.setdefault((d["ad_id"], sid), []).append(d)
                visible_delivery_ids.add(d["delivery_id"])

    # Also include deliveries linked to visible A/B tests for this campaign
    visible_ab_tests: dict[str, list[dict[str, Any]]] = {}
    campaign_ad_ids = {a["ad_id"] for a in all_campaign_ads}
    for comp_id, rows in store.ab_tests_by_id.items():
        vis_rows = [r for r in rows if r["reported_on"] <= as_of]
        if not vis_rows:
            continue
        # Check if any delivery in this comparison belongs to a scope in this case or campaign ad
        touches_case = False
        for r in vis_rows:
            d = store.deliveries_by_id.get(r["delivery_id"])
            if d and (d["scope_id"] in scope_ids or d["ad_id"] in campaign_ad_ids):
                touches_case = True
                break
        if touches_case:
            visible_ab_tests[comp_id] = vis_rows
            for r in vis_rows:
                visible_delivery_ids.add(r["delivery_id"])

    outcomes_by_delivery: dict[str, list[dict[str, Any]]] = {}
    secondary_by_delivery: dict[str, list[dict[str, Any]]] = {}
    video_segments_by_delivery: dict[str, list[dict[str, Any]]] = {}

    for did in visible_delivery_ids:
        raw_out = [
            r
            for r in store.outcomes_by_delivery.get(did, [])
            if r["reported_on"] <= as_of
        ]
        outcomes_by_delivery[did] = _latest_by_key(
            raw_out,
            key_fn=lambda r: (r["event"], r["stage"]),
            order_fn=lambda r: (r["reported_on"], r["report_id"]),
        )

        raw_sec = [
            r
            for r in store.secondary_by_delivery.get(did, [])
            if r["reported_on"] <= as_of
        ]
        secondary_by_delivery[did] = _latest_by_key(
            raw_sec,
            key_fn=lambda r: r["metric"],
            order_fn=lambda r: (r["reported_on"], r["report_id"]),
        )

        raw_vid = [
            r
            for r in store.video_segments_by_delivery.get(did, [])
            if r["reported_on"] <= as_of
        ]
        if raw_vid:
            video_segments_by_delivery[did] = raw_vid

    # Ad limits: filter effective_on <= as_of and reported_on <= as_of, keep latest version
    ad_limits_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for sid in scope_ids:
        for ad in client_ads:
            key = (sid, ad["ad_id"])
            raw_lims = [
                r
                for r in store.ad_limits_by_key.get(key, [])
                if r["effective_on"] <= as_of and r["reported_on"] <= as_of
            ]
            if raw_lims:
                latest = max(
                    raw_lims,
                    key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]),
                )
                ad_limits_by_pair[(ad["ad_id"], sid)] = latest

    return AsOfView(
        case=case,
        scopes=scopes,
        client_ads=client_ads,
        peer_ads=peer_ads,
        deliveries_by_pair=deliveries_by_pair,
        outcomes_by_delivery=outcomes_by_delivery,
        secondary_by_delivery=secondary_by_delivery,
        ad_limits_by_pair=ad_limits_by_pair,
        ab_tests_by_id=visible_ab_tests,
        video_segments_by_delivery=video_segments_by_delivery,
    )
