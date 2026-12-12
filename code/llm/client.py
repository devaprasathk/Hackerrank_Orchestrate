"""Gemini API wrapper with usage accounting and deterministic fallback."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# Pricing per 1M tokens (USD) for Gemini models used
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.15, 0.60),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
}


def _load_dotenv_if_present() -> None:
    env_path = Path(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass
class UsageStats:
    model: str
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def estimated_cost_usd(self) -> float:
        in_rate, out_rate = MODEL_PRICING_PER_1M.get(self.model, (0.15, 0.60))
        return (self.input_tokens / 1_000_000.0) * in_rate + (
            self.output_tokens / 1_000_000.0
        ) * out_rate


@dataclass
class UsageLedger:
    by_model: dict[str, UsageStats] = field(default_factory=dict)
    requests_processed: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, model: str, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            st = self.by_model.setdefault(model, UsageStats(model=model))
            st.calls += 1
            st.input_tokens += input_tokens
            st.output_tokens += output_tokens

    def to_markdown(self) -> str:
        lines = [
            "# Token Usage and Cost Report",
            "",
            f"- **Requests processed:** {self.requests_processed}",
        ]
        if not self.by_model:
            lines.extend(
                [
                    "- **Model calls:** 0 (ran in deterministic `--no-llm` / fallback mode; no API key configured or LLM disabled)",
                    "- **Total tokens:** 0",
                    "- **Average tokens per request:** 0.00",
                    "- **Estimated total cost (USD):** $0.0000",
                    "- **Estimated cost per request (USD):** $0.0000",
                ]
            )
            return "\n".join(lines) + "\n"

        tot_calls = sum(s.calls for s in self.by_model.values())
        tot_in = sum(s.input_tokens for s in self.by_model.values())
        tot_out = sum(s.output_tokens for s in self.by_model.values())
        tot_tok = tot_in + tot_out
        tot_cost = sum(s.estimated_cost_usd for s in self.by_model.values())
        n = max(self.requests_processed, 1)

        lines.extend(
            [
                f"- **Total model calls:** {tot_calls}",
                f"- **Total input tokens:** {tot_in}",
                f"- **Total output tokens:** {tot_out}",
                f"- **Total tokens:** {tot_tok}",
                f"- **Average tokens per request:** {tot_tok / n:.2f}",
                f"- **Estimated total cost (USD):** ${tot_cost:.6f}",
                f"- **Estimated cost per request (USD):** ${tot_cost / n:.6f}",
                "",
                "## Per-Model Breakdown",
                "",
                "| Provider | Model | Calls | Input Tokens | Output Tokens | Total Tokens | Estimated Cost (USD) |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for m, s in sorted(self.by_model.items()):
            lines.append(
                f"| Google Gemini | `{m}` | {s.calls} | {s.input_tokens} | {s.output_tokens} | {s.total_tokens} | ${s.estimated_cost_usd:.6f} |"
            )
        return "\n".join(lines) + "\n"


class GeminiClient:
    """Wrapper around `google-genai` that falls back cleanly when disabled or unconfigured."""

    def __init__(self, use_llm: bool = True, model: str | None = None) -> None:
        _load_dotenv_if_present()
        self.model = model or os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        self.api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        self.ledger = UsageLedger()
        self._client: Any = None
        self.enabled = False

        if use_llm and self.api_key:
            try:
                from google import genai  # type: ignore

                self._client = genai.Client(api_key=self.api_key)
                self.enabled = True
            except Exception:
                self.enabled = False

    def generate_text(self, prompt: str, temperature: float = 0.0) -> str | None:
        if not self.enabled or self._client is None:
            return None
        try:
            resp = self._client.models.generate_content(
                model=self.model,
                contents=prompt,
                config={"temperature": temperature},
            )
            um = getattr(resp, "usage_metadata", None)
            in_tok = int(getattr(um, "prompt_token_count", 0) or 0)
            out_tok = int(getattr(um, "candidates_token_count", 0) or 0)
            self.ledger.record(self.model, in_tok, out_tok)
            return (resp.text or "").strip()
        except Exception:
            return None
