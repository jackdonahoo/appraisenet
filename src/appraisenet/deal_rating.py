"""Explainable shopping scores for listings with uneven market evidence."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .deals import Deal

WEIGHTS = {
    "market_price": 44,
    "reliability": 20,
    "model_year": 12,
    "mileage": 12,
    "budget_fit": 4,
    "trim_fit": 4,
    "upgrades": 4,
}
TX_SALES_TAX_RATE = 0.0625
TX_TITLE_REG_FEES = 150.0
TX_DOC_FEE = 225.0

TRIM_TIERS = (
    (re.compile(r"\b(?:TRD\s*Pro|Trailhunter|Capstone|1794(?:\s*Limited)?|Platinum)\b", re.I), ("high_trim", 96)),
    (re.compile(r"\b(?:Limited|TRD\s*Off[- ]Road)\b", re.I), ("trd_off_road_or_limited", 85)),
    (re.compile(r"\bTRD\s*Sport\b", re.I), ("trd_sport", 78)),
    (re.compile(r"\b(?:SR5|Touring|EX-L|Premier|Preferred|Outer Banks|SX(?:-Prestige)?)\b", re.I), ("mid_trim", 68)),
    (re.compile(r"\b(?:SR|Base|WT|Work Truck|Tradesman|XL|SE|LX)\b", re.I), ("base_trim", 45)),
)

TRIM_FAMILIES = (
    (re.compile(r"\b1794(?:\s+Limited)?(?:\s+Edition)?\b", re.I), "1794"),
    (re.compile(r"\bTRD\s+Pro\b", re.I), "trd pro"),
    (re.compile(r"\bTrailhunter\b", re.I), "trailhunter"),
    (re.compile(r"\bCapstone\b", re.I), "capstone"),
    (re.compile(r"\bPlatinum\b", re.I), "platinum"),
    (re.compile(r"\bTRD\s+Off[- ]Road\b", re.I), "trd off road"),
    (re.compile(r"\bTRD\s+Sport\b", re.I), "trd sport"),
    (re.compile(r"\bLimited\b", re.I), "limited"),
    (re.compile(r"\bSR5\b", re.I), "sr5"),
    (re.compile(r"\bSR\b", re.I), "sr"),
)


def base_trim(value: str) -> str:
    """Extract canonical trim family (e.g. 'sr5', 'trd off road') from noisy listing trim strings."""
    text = str(value or "").strip()
    for pattern, label in TRIM_FAMILIES:
        if pattern.search(text):
            return label
    return option_key(text)


def trim_tier_score(trim: str) -> int | None:
    text = str(trim or "").strip()
    if not text:
        return None
    for pattern, (_, score) in TRIM_TIERS:
        if pattern.search(text):
            return score
    return None


def estimate_texas_otd(
    asking_price: float,
    *,
    trade_in: float = 0.0,
    tax_rate: float = TX_SALES_TAX_RATE,
    title_reg_fees: float = TX_TITLE_REG_FEES,
    doc_fee: float = TX_DOC_FEE,
) -> float:
    """Estimate Texas out-the-door price (6.25% tax on price minus trade-in + title/reg + doc fee)."""
    taxable = max(0.0, asking_price - max(0.0, trade_in))
    return round(asking_price + taxable * tax_rate + title_reg_fees + doc_fee, 2)
BRANDED_TITLES = {"salvage", "rebuilt", "branded"}
TITLE_OPTIONS = re.compile(
    r"\b(?:"
    r"TRD[ -]Off[ -]Road Upgrade Package|TRD[ -]Off[ -]Road Package|"
    r"TRD[ -]Sport Upgrade Package|TRD[ -]Sport Package|"
    r"SR5 Upgrade Package|SR5 Premium Package|SR5 Convenience Package|"
    r"Convenience Package|Technology Package|Cold Weather Package|Premium Package|"
    r"Tow Tech(?:nology)? Package|Towing Package|Tow Package|"
    r"Spray[- ]On Bed ?Liner|Bed ?Liner|"
    r"Heated (?:and Ventilated )?(?:Front )?Seats|Ventilated Seats|Heated Steering Wheel|"
    r"(?:JBL|Premium) Audio|Moonroof|Sunroof|Leather(?: Seats)?|"
    r"Blind Spot Monitor|360[- ]?Degree Camera|Panoramic View Monitor|"
    r"Wireless (?:Phone )?Charging|(?:Rear )?Locking Differential"
    r")\b",
    re.I,
)


def option_key(value: str) -> str:
    key = " ".join(re.findall(r"[a-z0-9]+", value.casefold()))
    return {
        "towing package": "tow package",
        "bedliner": "bed liner",
        "spray on bedliner": "spray on bed liner",
        "sunroof": "moonroof",
        "jbl audio": "premium audio",
    }.get(key, key)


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
    reliability_notes: tuple[str, ...] = ()


def bounded(value: float) -> float:
    return max(0, min(100, value))


def score_reliability(listing: object) -> tuple[float, list[str]]:
    """Return a 0-100 reliability score and explanatory notes by generation, powertrain, and trim."""
    make = str(getattr(listing, "make", "") or "").strip().casefold()
    model = str(getattr(listing, "model", "") or "").strip().casefold()
    year = int(getattr(listing, "year", 0) or 0)
    trim = str(getattr(listing, "trim", "") or "")
    powertrain = str(getattr(listing, "powertrain", "") or "")
    mileage = getattr(listing, "mileage", None)
    spec = f"{trim} {powertrain}".strip()
    is_hybrid = bool(re.search(r"\b(?:Hybrid|i-FORCE\s*MAX)\b", spec, re.I))
    is_manual = bool(re.search(r"\b(?:Manual|MT|6[- ]?Speed)\b", spec, re.I))
    notes: list[str] = []

    if make == "toyota" and model == "tacoma":
        if 2020 <= year <= 2023:
            score = 95.0
            notes.append("2020-2023 3rd Gen Tacoma (peak proven reliability)")
        elif 2018 <= year <= 2019:
            score = 88.0
            notes.append("2018-2019 3rd Gen Tacoma (solid; verify brake-light seal)")
        elif year >= 2026:
            score = 82.0
            notes.append("2026+ 4th Gen Tacoma (early recalls resolved; newer 2.4T platform)")
        elif 2016 <= year <= 2017:
            score = 76.0
            notes.append("2016-2017 early 3rd Gen Tacoma (check transmission/timing-cover/crank-sensor)")
        elif 2024 <= year <= 2025:
            score = 66.0
            notes.append("2024-2025 early 4th Gen Tacoma (8AT/brake-hose/cluster/4WD driveshaft recalls)")
        else:
            score = 84.0
            notes.append("2nd Gen or earlier Tacoma")

        if is_manual or (2016 <= year <= 2023 and re.search(r"\b(?:2\.7L?|I4)\b", spec, re.I)):
            score += 4.0
            notes.append("+4 manual/2.7L simplicity")
        if 2024 <= year <= 2025 and is_hybrid:
            score -= 12.0
            notes.append("-12 2024-2025 Tacoma Hybrid powertrain complaint rate")
        if 2024 <= year <= 2025 and re.search(r"\bTRD\s+(?:Off[- ]Road|Pro)\b", trim, re.I):
            score -= 5.0
            notes.append("-5 verify 2024-2025 TRD shock reservoir recall")
        return bounded(score), notes

    if make == "toyota" and "tundra" in model:
        if 2019 <= year <= 2021:
            score = 97.0
            notes.append("2019-2021 5.7L V8 Tundra (gold-standard durability)")
        elif 2014 <= year <= 2018:
            score = 92.0
            notes.append("2014-2018 5.7L V8 Tundra (proven durability)")
        elif year >= 2025:
            score = 74.0
            notes.append("2025-2026 3.4L twin-turbo V6 Tundra (post-recall updates)")
        elif 2012 <= year <= 2013:
            score = 72.0
            notes.append("2012-2013 5.7L V8 Tundra (watch secondary air injection pumps)")
        elif 2022 <= year <= 2024:
            score = 45.0
            notes.append("2022-2024 Tundra V35A engine-bearing recall risk")
        else:
            score = 80.0
            notes.append("early Tundra V8")

        if 2022 <= year <= 2024 and is_hybrid:
            score += 10.0
            notes.append("+10 Hybrid excluded from V35A shutdown recall")
        if year >= 2022 and mileage is not None and mileage > 75_000:
            score -= 10.0
            notes.append("-10 >75k mi out of powertrain warranty on turbo/hybrid")
        return bounded(score), notes

    if make == "chevrolet" and "silverado" in model and year >= 2024:
        return 72.0, ["2024-2026 Silverado 1500 (watch valvetrain TSB PIP6101B)"]
    if make == "ram" and "1500" in model and year >= 2025:
        if year == 2025 or re.search(r"\bHurricane\b", spec, re.I):
            return 58.0, ["early 2025/Hurricane twin-turbo Ram 1500 baseline"]
        return 68.0, ["2026-2027 Ram 1500 Pentastar V6 baseline"]
    if make in {"toyota", "lexus", "honda", "acura", "mazda", "subaru"}:
        return 85.0, [f"established reliable {make.title()} nameplate"]
    return 70.0, ["neutral cross-brand reliability baseline"]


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
    canonical_trim = base_trim(row.trim)
    if preferred_trims:
        trim_match = trim in preferred_trims or canonical_trim in preferred_trims
        trim_fit = (100 if trim_match else 25) if trim else None
    else:
        trim_fit = trim_tier_score(row.trim)

    matched = tuple(label for label in row.upgrades if option_key(label) in preferred_upgrades)
    has_4wd = row.drivetrain.casefold() in {"4wd", "4x4", "awd", "four-wheel drive", "all-wheel drive"}
    if preferred_upgrades:
        upgrade_fit = (50 + 50 * len(matched) / len(preferred_upgrades)) if matched else 30.0
    elif row.upgrades or has_4wd:
        upgrade_fit = bounded(50 + 12 * len(row.upgrades) + (15 if has_4wd else 0))
    else:
        upgrade_fit = None

    reliability_score, reliability_notes = score_reliability(row)
    budget_fit = 100.0 if price <= limit else bounded(100.0 - 200.0 * (price / limit - 1.0))
    metrics = {
        "market_price": market,
        "reliability": reliability_score,
        "model_year": bounded(100 - 8 * age),
        "mileage": mileage,
        "budget_fit": budget_fit,
        "trim_fit": trim_fit,
        "upgrades": upgrade_fit,
    }
    active = {
        key: WEIGHTS[key]
        for key in metrics
        if metrics[key] is not None
        or key == "market_price"
        or (key == "trim_fit" and preferred_trims)
        or (key == "upgrades" and preferred_upgrades)
    }
    total_weight = sum(active.values()) or 100
    score = round(sum((50 if metrics[key] is None else metrics[key]) * w for key, w in active.items()) / total_weight)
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
                      matched, cap_reason, tuple(reliability_notes))
