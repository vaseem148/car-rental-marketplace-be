"""Demand forecast, rate suggestions and the licence eligibility rules."""

from __future__ import annotations

from datetime import date, timedelta

from hypothesis import given
from hypothesis import strategies as st

from app.ml.demand import DemandModel, EventWindow, explain, round_to_aed5, suggest_rate
from app.modules.licence.eligibility import LicenceFacts, evaluate, mask_licence_number

GITEX = EventWindow("GITEX Global", date(2026, 10, 12), date(2026, 10, 16), 1_800, None)


def test_forecast_rises_during_events() -> None:
    history = {date(2025, 6, 1) + timedelta(days=i): 0.6 for i in range(500)}
    model = DemandModel.fit(history, category="economy", events=[GITEX], as_of=date(2026, 10, 1))
    quiet = model.forecast(date(2026, 10, 7), category="economy", events=[GITEX])
    busy = model.forecast(date(2026, 10, 14), category="economy", events=[GITEX])
    assert busy > quiet
    assert model.forecast(date(2026, 10, 14), category="economy", events=[], on_books=0.97) >= 0.97


def test_suggestion_explains_itself() -> None:
    suggestion = suggest_rate(
        20_000, forecast_utilisation=0.9, floor_fils=16_000, ceiling_fils=30_000
    )
    assert suggestion.rate_fils == 23_500  # +18% rounded to AED 5
    text = explain(
        change_bps=suggestion.change_bps,
        forecast_utilisation=0.87,
        event_names=["GITEX Global"],
        month=10,
        capped=None,
    )
    assert text == "+18%: GITEX Global, 87% forecast utilisation"


@given(
    st.integers(min_value=5_000, max_value=500_000),
    st.floats(min_value=0, max_value=1),
    st.floats(min_value=0, max_value=1),
)
def test_suggestions_respect_guardrails_and_are_monotonic(
    base: int, low: float, high: float
) -> None:
    low, high = min(low, high), max(low, high)
    floor, ceiling = base * 8 // 10, base * 15 // 10
    a = suggest_rate(base, forecast_utilisation=low, floor_fils=floor, ceiling_fils=ceiling)
    b = suggest_rate(base, forecast_utilisation=high, floor_fils=floor, ceiling_fils=ceiling)
    for suggestion in (a, b):
        assert floor <= suggestion.rate_fils <= ceiling
        assert suggestion.capped or suggestion.rate_fils == round_to_aed5(suggestion.rate_fils)
    assert b.rate_fils >= a.rate_fils


TODAY = date(2026, 12, 17)


def facts(**kw: object) -> LicenceFacts:
    values: dict[str, object] = {
        "issuing_country": "GB",
        "issue_date": date(2016, 4, 2),
        "expiry_date": date(2031, 4, 1),
        "date_of_birth": date(1992, 7, 15),
        "classes": ["B"],
    }
    values.update(kw)
    return LicenceFacts(**values)  # type: ignore[arg-type]


def check(licence: LicenceFacts, policy: str | None = "home_licence", min_age: int = 21) -> str:
    return evaluate(
        licence,
        min_age=min_age,
        rental_start=TODAY + timedelta(days=5),
        rental_end=TODAY + timedelta(days=8),
        country_policy=policy,  # type: ignore[arg-type]
        today=TODAY,
    ).status


def test_eligibility_rules() -> None:
    assert check(facts()) == "eligible"
    assert check(facts(date_of_birth=date(2003, 1, 1)), min_age=25) == "ineligible"
    assert check(facts(expiry_date=TODAY + timedelta(days=6))) == "ineligible"
    assert check(facts(issue_date=TODAY - timedelta(days=100))) == "ineligible"
    assert check(facts(classes=["A"])) == "ineligible"
    assert check(facts(issuing_country="IN"), policy="idp_required") == "needs_review"
    # With a permit the rental company still verifies it at the desk.
    idp = facts(issuing_country="IN", has_international_permit=True)
    assert check(idp, policy="idp_required") == "needs_review"
    assert check(facts(issuing_country="SA"), policy="accepted") == "eligible"
    assert check(facts(issuing_country="XX"), policy=None) == "needs_review"


def test_licence_numbers_are_masked() -> None:
    masked, last4 = mask_licence_number("SMPL 1234 5678 4821")
    assert last4 == "4821"
    assert "1234" not in masked
    assert masked.endswith("4821")
