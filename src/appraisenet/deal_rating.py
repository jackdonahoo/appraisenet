"""Explainable shopping scores for listings with uneven market evidence."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .deals import Deal

WEIGHTS = {"market_price": 60, "model_year": 12, "mileage": 12, "budget_fit": 8, "trim_fit": 4, "upgrades": 4}
BRANDED_TITLES = {"salvage", "rebuilt", "branded"}
TITLE_OPTIONS = re.compile(
    r"\b(?:TRD[ -]Off[ -]Road Package|SR5 Premium Package|SR5 Convenience Package|"
    r"Technology Package|Tow Package|Towing Package|Tow Tech Package|Bed Liner|Heated Seats)\b",
    re.I,
)


def option_key(value: str) -> str:
    key = " ".join(re.findall(r"[a-z0-9]+", value.casefold()))
    return {"towing package": "tow package", "bedliner": "bed liner"}.get(key, key)


def read_upgrades(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values = value.split("|")
    elif isinstance(value, (tuple, list)):
        values = value
    else:
        return ()
    distinct = {}
    for label in values:
        if isinstance(label, str) and (key := option_key(label)):
            distinct.setdefault(key, label.strip())
    return tuple(distinct.values())


def title_upgrades(title: object) -> tuple[str, ...]:
    # Use package names only when explicit in the title. A trim alone is not equipment evidence.
    text = str(title or "")
    return read_upgrades([
        match[0] for match in TITLE_OPTIONS.finditer(text)
        if not re.search(r"\b(no|without|delete)\s*$", text[:match.start()], re.I)
    ])


@dataclass(frozen=True)
class DealRating:
    score: int
    confidence: str
    components: dict[str, int | None]
    matched_upgrades: tuple[str, ...]
    cap_reason: str | None


def bounded(value: float) -> float:
    return max(0, min(100, value))


def rate_deal(
    deal: Deal,
    *,
    current_year: int,
    budget: int,
    preferred_trims: frozenset[str],
    preferred_upgrades: frozenset[str],
    quoted_price: float | None = None,
    otd_budget: int | None = None,
) -> DealRating:
    row = deal.listing
    age = max(0, current_year - row.year)
    market = None
    if deal.discount_pct is not None and deal.comp_count >= 3:
        # Pull small samples toward neutral. A 20% market discount fills the raw price scale.
        reliability = min(1, 0.7 + 0.03 * (deal.comp_count - 3))
        market = 50 + (bounded(50 + 2.5 * deal.discount_pct) - 50) * reliability

    mileage = None
    if row.mileage is not None:
        if row.condition == "new":
            mileage = bounded(100 - row.mileage / 100)
        else:
            expected = max(8_000, 12_000 * age)
            mileage = bounded(50 + 45 * (1 - row.mileage / expected))

    price, limit = (quoted_price, otd_budget) if quoted_price is not None and otd_budget else (row.price, budget)
    trim = option_key(row.trim)
    trim_fit = (100 if trim in preferred_trims else 25) if trim and preferred_trims else None
    matched = tuple(label for label in row.upgrades if option_key(label) in preferred_upgrades)
    upgrade_fit = 50 + 50 * len(matched) / len(preferred_upgrades) if matched else None
    metrics = {
        "market_price": market,
        "model_year": bounded(100 - 8 * age),
        "mileage": mileage,
        "budget_fit": bounded(50 + 100 * (1 - price / limit)),
        "trim_fit": trim_fit,
        "upgrades": upgrade_fit,
    }
    score = round(sum((50 if value is None else value) * WEIGHTS[key] for key, value in metrics.items()) / 100)
    confidence = "low"
    if market is not None:
        confidence = "moderate"
        if deal.comp_count >= 10 and trim and (mileage is not None or row.condition == "new"):
            confidence = "high"
    cap_reason = None
    if market is None and score > 69:
        score, cap_reason = 69, "insufficient market comparables"
    if row.title_status.casefold() in BRANDED_TITLES and score > 40:
        score, cap_reason = 40, "reported branded title"
    return DealRating(max(1, score), confidence,
                      {key: round(value) if value is not None else None for key, value in metrics.items()},
                      matched, cap_reason)
