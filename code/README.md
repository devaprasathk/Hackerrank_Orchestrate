# Orchestrate December 2026 — Campaign Agent & Evaluator

## Architecture Overview

This solution uses a **deterministic financial & evidence core** paired with **bounded Gemini synthesis**:

- `core/ingest.py`: Loads `dataset/marketing_requests.csv`, 30 `campaign_briefs/*.md`, and all 8 SQLite databases (read-only), plus parses embedded request constraints (`per_ad_outcome_values`, `min_confirmed_outcomes`, `test_arm_cost_usd`).
- `core/temporal.py`: Enforces strict `as_of` cutoffs (`delivery_date <= as_of`, `reported_on <= as_of`, `effective_on <= as_of`), resolves restatements to the latest visible record, and flags unsettled (`settles_on > as_of`) reports as `pending`.
- `core/metrics.py`: Computes `Decimal`-exact `cost_per_outcome`, `max_confirmed_outcomes`, `net_value`, and pooled secondary guardrail rates (`sum(numerator) / sum(denominator) * 100`) with full source-ID provenance.
- `core/constraints.py` & `core/optimizer.py`: Enforces `eligible == 1`, `ad_source == 'campaign'`, confirmed passing secondary guardrails, `ad_limits` (including `remaining_capacity`), and scope caps across all three objectives.
- `core/ab.py`: Reconstructs `ab_tests` visible by `as_of` and computes per-arm spend, outcomes, primary/secondary metrics, and proposed test budget feasibility (`available_for_test_usd`, `fits_budget`).
- `creative/index_build.py`: Builds and caches `code/cache/creative_index.json` across all 221 ads, 88 media files (handling `\n`-separated carousel paths), and `video_segment_metrics`.
- `llm/client.py` & `llm/synthesis.py`: Uses `google-genai` (`gemini-3.5-flash-lite` at `temperature=0.0` when `GEMINI_API_KEY` or `GOOGLE_API_KEY` is set) for grounded rationale synthesis and tracks token/cost usage in `evaluation/usage_report.md`. Automatically falls back to deterministic templates when `--no-llm` is passed or no API key is configured.
- `evaluation/main.py`: Independently re-reads raw CSVs and all 8 SQLite databases to verify schema, budget reconciliation, eligibility, caps, guardrails, and evidence IDs, writing `evaluation/evaluation.md`.

## Setup & Reproduction

Dependencies are listed in `code/requirements.txt` (`google-genai`, `pillow`, `python-dotenv`).

To enable Gemini synthesis, set `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) in your environment or a `.env` file at the repository root (do not include `.env` in `code.zip`).

Reproduce `output.csv`, `code/evaluation/usage_report.md`, and `code/evaluation/evaluation.md` from the repository root:

```bash
uv run --with-requirements code/requirements.txt python code/main.py
uv run python code/evaluation/main.py
```

Run unit and 37-sample regression tests:

```bash
uv run python code/tests/test_core.py
```

## Nondeterminism & Reproducibility

All allocations, unallocated budgets, metric values, statuses, guardrail checks, A/B arm metrics, and `evidence_refs_json` are **100% deterministic**. When `GEMINI_API_KEY` is configured, Gemini (`temperature=0.0`) is used only for natural-language rationale phrasing, grounded strictly in the deterministic fact sheet.
