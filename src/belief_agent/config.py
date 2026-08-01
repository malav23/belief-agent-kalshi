"""Configuration.

Every tunable lives here — thresholds, model choices, cost guards, bankroll. Nothing
in this project should hard-code a number that a user might reasonably want to change.
"""

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

Effort = Literal["low", "medium", "high", "xhigh", "max"]
Mode = Literal["live", "fixtures"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        protected_namespaces=(),
    )

    # --- credentials --------------------------------------------------------
    # The only one needed. Kalshi's public market-data endpoints require no auth.
    anthropic_api_key: str | None = None

    # --- runtime ------------------------------------------------------------
    belief_agent_mode: Mode = "live"
    belief_agent_db: Path = Path("data/belief.db")

    # --- models -------------------------------------------------------------
    # A prompt file's frontmatter overrides these per-prompt.
    framing_model: str = "claude-opus-5"
    gate_model: str = "claude-haiku-4-5"
    effort: Effort = "medium"

    # --- market scope -------------------------------------------------------
    # Category lives on the *series*, not the market — see kalshi/sync.py.
    #
    # Kalshi's real category values (verified 2026-08-01): Climate and Weather,
    # Commodities, Companies, Crypto, Economics, Education, Elections, Entertainment,
    # Exotics, Financials, Health, Mentions, Politics, Science and Technology, Social,
    # Sports, Transportation, World.
    #
    # We take the four where news genuinely moves prices. Note "Elections" is a
    # separate category from "Politics" and is the most news-driven of all — omitting
    # it would silently exclude the project's best markets. Sports, Crypto, and
    # Climate and Weather are excluded deliberately: the agent would produce
    # confident noise on them.
    categories: list[str] = ["Politics", "Elections", "Economics", "World"]
    # Optional explicit series allowlist. Empty means "filter by category instead".
    series_tickers: list[str] = []

    # --- cost guards --------------------------------------------------------
    # The ensemble is len(active_framings) model calls per market, per cycle.
    max_markets_per_cycle: int = 50
    active_framings: list[str] = ["base_rate", "news_first", "devils_advocate"]

    # --- news ---------------------------------------------------------------
    article_lookback_days: int = 7
    max_articles_per_market: int = 8
    bm25_candidates: int = 20

    # --- trade policy -------------------------------------------------------
    # Probabilities in [0, 1]; money in integer cents.
    edge_threshold: float = 0.07
    spread_max: float = 0.15
    kelly_fraction: float = 0.25
    max_position_fraction: float = 0.02
    starting_bankroll_cents: int = 100_000

    # --- dashboard ----------------------------------------------------------
    host: str = "127.0.0.1"
    port: int = 8000

    @property
    def use_fixtures(self) -> bool:
        return self.belief_agent_mode == "fixtures"


settings = Settings()
