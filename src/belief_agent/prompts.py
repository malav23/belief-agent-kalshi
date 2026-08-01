"""Load versioned prompt files from `prompts/`.

Prompts are files, not string literals, and every forecast records the `version` that
produced it. Without that, a belief from three weeks ago cannot be explained and
calibration cannot be compared across a prompt change.

Rendering fails loudly on a missing or unknown slot. A half-rendered prompt containing
a literal `{articles}` would still get a confident answer out of the model, which is
far worse than an exception.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import frontmatter

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"

# The prompt files use {slot} for readability; string.Template wants ${slot}.
_BRACED = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

# Slots that must never exist. Showing a framing the market price anchors it, and the
# belief collapses into "price plus noise" — which invalidates every calibration
# number the project produces.
FORBIDDEN_SLOTS = frozenset(
    {"price", "mid", "market_price", "last_trade", "last_price", "yes_bid", "yes_ask", "volume"}
)


class PromptError(RuntimeError):
    pass


@dataclass(frozen=True)
class Prompt:
    id: str
    version: int
    model: str | None
    effort: str
    schema: str | None
    template: string.Template
    path: Path

    @property
    def slots(self) -> set[str]:
        return {
            m.group("named") or m.group("braced")
            for m in self.template.pattern.finditer(self.template.template)
            if m.group("named") or m.group("braced")
        }


@dataclass(frozen=True)
class RenderedPrompt:
    text: str
    id: str
    version: int
    model: str | None
    effort: str


def _prompt_path(prompt_id: str) -> Path:
    for candidate in (
        PROMPTS_DIR / f"{prompt_id}.md",
        PROMPTS_DIR / "framings" / f"{prompt_id}.md",
    ):
        if candidate.exists():
            return candidate
    raise PromptError(f"no prompt file for id {prompt_id!r} under {PROMPTS_DIR}")


@cache
def load_prompt(prompt_id: str) -> Prompt:
    path = _prompt_path(prompt_id)
    post = frontmatter.load(path)

    declared_id = post.get("id", prompt_id)
    if declared_id != prompt_id:
        raise PromptError(f"{path.name} declares id {declared_id!r}, expected {prompt_id!r}")

    version = post.get("version")
    if not isinstance(version, int):
        raise PromptError(f"{path.name} must declare an integer `version` in frontmatter")

    # `string.Template` uses $slot; the prompt files use {slot} for readability, so
    # convert. Escape any literal $ first so it survives the round trip.
    body = post.content.replace("$", "$$")
    body = _BRACED.sub(r"${\1}", body)
    prompt = Prompt(
        id=prompt_id,
        version=version,
        model=post.get("model"),
        effort=post.get("effort", "medium"),
        schema=post.get("schema"),
        template=string.Template(body),
        path=path,
    )

    forbidden = prompt.slots & FORBIDDEN_SLOTS
    if forbidden:
        raise PromptError(
            f"{path.name} references market-price slots {sorted(forbidden)}. Framings "
            "must never see the price — it anchors the model and invalidates "
            "calibration. Compute edge in portfolio/policy.py instead."
        )
    return prompt


def render_prompt(prompt_id: str, **values: object) -> RenderedPrompt:
    """Render a prompt, failing loudly on a missing slot."""
    prompt = load_prompt(prompt_id)

    missing = prompt.slots - set(values)
    if missing:
        raise PromptError(f"{prompt.path.name} needs slots {sorted(missing)}")

    text = prompt.template.safe_substitute({k: str(v) for k, v in values.items()})
    return RenderedPrompt(
        text=text,
        id=prompt.id,
        version=prompt.version,
        model=prompt.model,
        effort=prompt.effort,
    )
