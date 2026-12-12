"""Unit and 37-sample regression tests for the Orchestrate Campaign Agent."""

from __future__ import annotations

import csv
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.constraints import evaluate_candidates
from core.ingest import DataStore, parse_question_constraints
from core.optimizer import optimize_allocations
from core.temporal import view_as_of


class TestCoreAndSamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = DataStore("dataset")
        cls.samples = cls.store.load_requests("dataset/sample_marketing_requests.csv")
        with open("dataset/sample_output.csv", newline="", encoding="utf-8") as f:
            cls.expected = {r["case_id"]: r for r in csv.DictReader(f)}

    def test_question_constraint_parsing(self) -> None:
        q = "Signed terms are $22 per qualifying unit for ad_09 and $25 for ad_11. Require at least 9 confirmed outcomes. Test at $25-per-arm."
        parsed = parse_question_constraints(q)
        self.assertEqual(str(parsed["per_ad_outcome_values"]["ad_09"]), "22")
        self.assertEqual(str(parsed["per_ad_outcome_values"]["ad_11"]), "25")
        self.assertEqual(parsed["min_confirmed_outcomes"], 9)
        self.assertEqual(str(parsed["test_total_cost_usd"]), "50")

    def test_all_37_sample_allocations_exact(self) -> None:
        for req in self.samples:
            view = view_as_of(self.store, req)
            cr = evaluate_candidates(view)
            plan = optimize_allocations(req, cr)
            got = sorted((a.ad_variant_id, a.scope_id, float(a.allocation_usd)) for a in plan.allocations)
            exp = sorted(
                (a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"]))
                for a in json.loads(self.expected[req.case_id]["allocations_json"])
            )
            self.assertEqual(got, exp, f"Allocation mismatch on {req.case_id}")
            self.assertAlmostEqual(
                float(plan.unallocated_budget_usd),
                float(self.expected[req.case_id]["unallocated_budget_usd"]),
                places=2,
                msg=f"Unallocated budget mismatch on {req.case_id}",
            )


if __name__ == "__main__":
    unittest.main()
