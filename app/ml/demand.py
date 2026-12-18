"""Demand forecasting and price suggestions (pure, deterministic, explainable).

The model is a classic seasonal decomposition, fitted per car category on booking history:

    forecast(day) = recent level x month seasonality x weekday effect x event uplift

with already-confirmed bookings as a floor ("on the books"). With ~18 months of data per
category this is more robust and far easier to explain to a vendor than a black-box model,
and it sits behind a small interface that a gradient-boosted model could replace later.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from app.core.money import aed

# Dubai demand by month (tourism high season Nov-Mar, summer low Jun-Aug). Used as a prior and
# blended with what the data says, so a thin history cannot produce silly seasonality.
SEASONALITY_PRIOR: dict[int, float] = {
    1: 1.15, 2: 1.15, 3: 1.10, 4: 1.00, 5: 0.88, 6: 0.75,
    7: 0.70, 8: 0.72, 9: 0.85, 10: 1.00, 11: 1.10, 12: 1.20,
}  # fmt: skip
PRIOR_WEIGHT = 0.3
TARGET_UTILISATION = 0.70
SENSITIVITY = 0.9  # +10 points of utilisation above target -> +9% price
MAX_INCREASE = 0.35
MAX_DECREASE = 0.20
MIN_CHANGE_BPS = 500  # suggestions under 5% are noise


@dataclass(frozen=True)
class EventWindow:
    name: str
    starts_on: date
    ends_on: date
    uplift_bps: int
    categories: Sequence[str] | None = None

    def covers(self, day: date, category: str) -> bool:
        in_range = self.starts_on <= day <= self.ends_on
        return in_range and (not self.categories or category in self.categories)


def events_on(day: date, category: str, events: Sequence[EventWindow]) -> list[EventWindow]:
    return [event for event in events if event.covers(day, category)]


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


@dataclass
class DemandModel:
    level: float
    season: dict[int, float] = field(default_factory=lambda: dict(SEASONALITY_PRIOR))
    weekday: dict[int, float] = field(default_factory=lambda: dict.fromkeys(range(7), 1.0))

    @classmethod
    def fit(
        cls,
        history: Mapping[date, float],
        *,
        category: str,
        events: Sequence[EventWindow],
        as_of: date,
        recent_days: int = 42,
    ) -> DemandModel:
        """`history` maps past days to utilisation (0..1) for one category."""
        clean = {
            day: util
            for day, util in history.items()
            if day < as_of and not events_on(day, category, events)
        }
        overall = _mean(list(clean.values()))
        if overall <= 0:
            return cls(level=TARGET_UTILISATION)

        by_month: dict[int, list[float]] = defaultdict(list)
        by_weekday: dict[int, list[float]] = defaultdict(list)
        for day, util in clean.items():
            by_month[day.month].append(util)
            by_weekday[day.weekday()].append(util)

        season = {}
        for month, prior in SEASONALITY_PRIOR.items():
            observed = _mean(by_month[month]) / overall if by_month[month] else prior
            season[month] = PRIOR_WEIGHT * prior + (1 - PRIOR_WEIGHT) * observed
        weekday = {
            wd: (_mean(by_weekday[wd]) / overall) if by_weekday[wd] else 1.0 for wd in range(7)
        }

        # Recent level, de-seasonalised so a quiet August does not drag down December.
        recent = [
            (day, util)
            for day, util in clean.items()
            if as_of - timedelta(days=recent_days) <= day < as_of
        ]
        if recent:
            deseasonalised = [
                util / (season[day.month] * weekday[day.weekday()] or 1.0) for day, util in recent
            ]
            level = _mean(deseasonalised)
        else:
            level = overall
        return cls(level=level, season=season, weekday=weekday)

    def forecast(
        self,
        day: date,
        *,
        category: str,
        events: Sequence[EventWindow],
        on_books: float = 0.0,
    ) -> float:
        uplift = math.prod(
            1 + event.uplift_bps / 10_000 for event in events_on(day, category, events)
        )
        baseline = self.level * self.season[day.month] * self.weekday[day.weekday()] * uplift
        return round(min(0.99, max(on_books, baseline, 0.0)), 4)


@dataclass(frozen=True)
class RateSuggestion:
    rate_fils: int
    change_bps: int
    capped: str | None  # "floor" | "ceiling" | None


def round_to_aed5(fils: float) -> int:
    return math.floor(fils / 500 + 0.5) * 500


def suggest_rate(
    base_rate_fils: int,
    *,
    forecast_utilisation: float,
    floor_fils: int,
    ceiling_fils: int,
) -> RateSuggestion:
    """Price moves with forecast utilisation around the target, bounded by the vendor's
    guardrails. Monotonic: a higher forecast never suggests a lower price."""
    if not floor_fils <= base_rate_fils <= ceiling_fils:
        raise ValueError("base rate must be inside the guardrails")
    change = SENSITIVITY * (forecast_utilisation - TARGET_UTILISATION)
    change = max(-MAX_DECREASE, min(MAX_INCREASE, change))
    raw = round_to_aed5(base_rate_fils * (1 + change))
    capped: str | None = None
    if raw > ceiling_fils:
        raw, capped = ceiling_fils, "ceiling"
    elif raw < floor_fils:
        raw, capped = floor_fils, "floor"
    change_bps = round((raw - base_rate_fils) * 10_000 / base_rate_fils)
    return RateSuggestion(rate_fils=raw, change_bps=change_bps, capped=capped)


def season_label(month: int) -> str | None:
    prior = SEASONALITY_PRIOR[month]
    if prior >= 1.1:
        return "winter peak season"
    if prior <= 0.8:
        return "summer low season"
    return None


def explain(
    *,
    change_bps: int,
    forecast_utilisation: float,
    event_names: Sequence[str],
    month: int,
    capped: str | None,
    guardrail_fils: int | None = None,
) -> str:
    """e.g. '+18%: GITEX Global, 87% forecast utilisation'."""
    sign = "+" if change_bps >= 0 else "−"
    reasons = list(event_names)
    if not reasons and (label := season_label(month)):
        reasons.append(label)
    reasons.append(f"{round(forecast_utilisation * 100)}% forecast utilisation")
    text = f"{sign}{round(abs(change_bps) / 100)}%: {', '.join(reasons)}"
    if capped and guardrail_fils is not None:
        bound = "maximum" if capped == "ceiling" else "minimum"
        text += f" (held at your {bound} of {aed(guardrail_fils)})"
    return text
