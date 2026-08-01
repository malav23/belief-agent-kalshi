"""Structured-output schemas for the forecasting prompts.

Framings return validated objects, never text to be regex'd. These are passed to
`messages.parse()`, so the SDK validates and retries on mismatch and downstream code
can trust that `probability` really is a float in [0, 1].
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ForecastOutput(BaseModel):
    """One framing's answer for one market."""

    probability: float = Field(
        ge=0.0, le=1.0, description="Probability the market resolves YES, in [0, 1]."
    )
    reasoning: str = Field(description="How you reached this number.")
    key_evidence: list[str] = Field(
        default_factory=list,
        description="The specific facts that moved you. Cite articles, don't restate the question.",
    )
    biggest_uncertainty: str = Field(
        default="",
        description="The one thing you'd most want to know that would change this estimate.",
    )


# Deliberately absent: a self-reported `confidence` field. Confidence is derived from
# the ensemble's spread, which is a measurement. A model's own confidence number is
# not, and carrying both invites using the wrong one.
