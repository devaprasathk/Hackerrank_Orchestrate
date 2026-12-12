"""Data ingestion for CSVs, SQLite databases, campaign briefs, and request constraints."""

from __future__ import annotations

import csv
import os
import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MarketingRequest:
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: Decimal
    objective: str
    success_event: str
    outcome_value_usd: Decimal | None
    incentive_cost_usd: Decimal
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: Decimal
    per_ad_outcome_values: dict[str, Decimal] = field(default_factory=dict)
    min_confirmed_outcomes: int = 1
    test_arm_cost_usd: Decimal | None = None
    test_total_cost_usd: Decimal | None = None


def _dec(val: str | float | int | None) -> Decimal | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return Decimal(s)


def parse_question_constraints(question: str) -> dict[str, Any]:
    """Extract structured constraints embedded in the request question text."""
    per_ad_values: dict[str, Decimal] = {}
    # Pattern: "$22 per qualifying unit for ad_09 and $25 for ad_11" or "$22 for ad_09"
    for m in re.finditer(
        r"\$(\d+(?:\.\d+)?)\s+(?:per\s+[\w\s-]+?\s+)?for\s+(ad_\d+)",
        question,
        flags=re.IGNORECASE,
    ):
        per_ad_values[m.group(2)] = Decimal(m.group(1))

    # Also handle "ad_09 at $22" or "ad_09: $22"
    for m in re.finditer(
        r"(ad_\d+)\s*(?:at|:|=)\s*\$(\d+(?:\.\d+)?)",
        question,
        flags=re.IGNORECASE,
    ):
        per_ad_values.setdefault(m.group(1), Decimal(m.group(2)))

    min_outcomes = 1
    m_min = re.search(
        r"at\s+least\s+(\d+)\s+confirmed\s+outcomes", question, flags=re.IGNORECASE
    )
    if m_min:
        min_outcomes = int(m_min.group(1))

    test_arm_cost: Decimal | None = None
    m_arm = re.search(
        r"\$(\d+(?:\.\d+)?)(?:\s*-?\s*per\s*-?\s*arm|\s+of\s+media\s+for\s+each\s+arm)",
        question,
        flags=re.IGNORECASE,
    )
    if m_arm:
        test_arm_cost = Decimal(m_arm.group(1))

    return {
        "per_ad_outcome_values": per_ad_values,
        "min_confirmed_outcomes": min_outcomes,
        "test_arm_cost_usd": test_arm_cost,
        "test_total_cost_usd": (test_arm_cost * 2) if test_arm_cost is not None else None,
    }


class DataStore:
    """In-memory indexed store loaded from the dataset directory."""

    def __init__(self, dataset_dir: str | Path = "dataset") -> None:
        self.dataset_dir = Path(dataset_dir)
        self.briefs: dict[str, str] = {}
        self.campaign_to_brief_path: dict[str, str] = {}
        self.scopes_by_case: dict[str, list[dict[str, Any]]] = {}
        self.scopes_by_id: dict[str, dict[str, Any]] = {}
        self.ads_by_id: dict[str, dict[str, Any]] = {}
        self.ads_by_campaign: dict[str, list[dict[str, Any]]] = {}
        self.ad_limits_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.deliveries_by_id: dict[str, dict[str, Any]] = {}
        self.deliveries_by_scope: dict[str, list[dict[str, Any]]] = {}
        self.deliveries_by_ad: dict[str, list[dict[str, Any]]] = {}
        self.outcomes_by_delivery: dict[str, list[dict[str, Any]]] = {}
        self.secondary_by_delivery: dict[str, list[dict[str, Any]]] = {}
        self.ab_tests_by_id: dict[str, list[dict[str, Any]]] = {}
        self.ab_tests_by_delivery: dict[str, list[dict[str, Any]]] = {}
        self.video_segments_by_delivery: dict[str, list[dict[str, Any]]] = {}

        self._load_briefs()
        self._load_sqlite()

    def _connect_ro(self, filename: str) -> sqlite3.Connection:
        path = self.dataset_dir / filename
        if not path.exists():
            raise FileNotFoundError(f"Required database not found: {path}")
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _load_briefs(self) -> None:
        brief_dir = self.dataset_dir / "campaign_briefs"
        if not brief_dir.exists():
            raise FileNotFoundError(f"Campaign briefs directory not found: {brief_dir}")
        for md_path in sorted(brief_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            m = re.search(r"Campaign ID\*\*?\s*`?(campaign_\d+)`?", text)
            if m:
                cid = m.group(1)
                self.briefs[cid] = text
                self.campaign_to_brief_path[cid] = str(md_path)

    def _load_sqlite(self) -> None:
        with self._connect_ro("case_scopes.sqlite") as conn:
            for row in conn.execute("SELECT * FROM case_scopes"):
                d = dict(row)
                self.scopes_by_id[d["scope_id"]] = d
                if d["case_id"] is not None:
                    self.scopes_by_case.setdefault(d["case_id"], []).append(d)

        with self._connect_ro("ads.sqlite") as conn:
            for row in conn.execute("SELECT * FROM ads"):
                d = dict(row)
                self.ads_by_id[d["ad_id"]] = d
                if d["campaign_id"] is not None:
                    self.ads_by_campaign.setdefault(d["campaign_id"], []).append(d)

        with self._connect_ro("ad_limits.sqlite") as conn:
            for row in conn.execute("SELECT * FROM ad_limits"):
                d = dict(row)
                self.ad_limits_by_key.setdefault((d["scope_id"], d["ad_id"]), []).append(d)

        with self._connect_ro("delivery_report.sqlite") as conn:
            for row in conn.execute("SELECT * FROM delivery_report"):
                d = dict(row)
                self.deliveries_by_id[d["delivery_id"]] = d
                self.deliveries_by_scope.setdefault(d["scope_id"], []).append(d)
                self.deliveries_by_ad.setdefault(d["ad_id"], []).append(d)

        with self._connect_ro("outcome_reports.sqlite") as conn:
            for row in conn.execute("SELECT * FROM outcome_reports"):
                d = dict(row)
                self.outcomes_by_delivery.setdefault(d["delivery_id"], []).append(d)

        with self._connect_ro("secondary_reports.sqlite") as conn:
            for row in conn.execute("SELECT * FROM secondary_reports"):
                d = dict(row)
                self.secondary_by_delivery.setdefault(d["delivery_id"], []).append(d)

        with self._connect_ro("ab_tests.sqlite") as conn:
            for row in conn.execute("SELECT * FROM ab_tests"):
                d = dict(row)
                self.ab_tests_by_id.setdefault(d["comparison_id"], []).append(d)
                self.ab_tests_by_delivery.setdefault(d["delivery_id"], []).append(d)

        with self._connect_ro("video_segment_metrics.sqlite") as conn:
            for row in conn.execute("SELECT * FROM video_segment_metrics"):
                d = dict(row)
                self.video_segments_by_delivery.setdefault(d["delivery_id"], []).append(d)

    def load_requests(self, csv_path: str | Path) -> list[MarketingRequest]:
        requests: list[MarketingRequest] = []
        with open(csv_path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                q_info = parse_question_constraints(row["question"])
                requests.append(
                    MarketingRequest(
                        case_id=row["case_id"],
                        campaign_id=row["campaign_id"],
                        question=row["question"],
                        as_of=row["as_of"],
                        decision_deadline=row["decision_deadline"],
                        budget_usd=Decimal(row["budget_usd"]),
                        objective=row["objective"],
                        success_event=row["success_event"],
                        outcome_value_usd=_dec(row["outcome_value_usd"]),
                        incentive_cost_usd=_dec(row["incentive_cost_usd"]) or Decimal("0"),
                        secondary_metric=row["secondary_metric"],
                        secondary_operator=row["secondary_operator"],
                        secondary_limit_pct=Decimal(row["secondary_limit_pct"]),
                        per_ad_outcome_values=q_info["per_ad_outcome_values"],
                        min_confirmed_outcomes=q_info["min_confirmed_outcomes"],
                        test_arm_cost_usd=q_info["test_arm_cost_usd"],
                        test_total_cost_usd=q_info["test_total_cost_usd"],
                    )
                )
        return requests

    def resolve_media_paths(self, ad_id: str) -> list[Path]:
        ad = self.ads_by_id.get(ad_id)
        if not ad or not ad.get("media_path"):
            return []
        paths: list[Path] = []
        for line in str(ad["media_path"]).splitlines():
            p = line.strip()
            if p:
                full = self.dataset_dir / p
                if full.exists():
                    paths.append(full)
        return paths
