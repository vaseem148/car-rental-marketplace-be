from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.schemas import ApiModel


class ExtractedLicence(BaseModel):
    """What Claude returns (structured output). Internal: never sent to the browser as-is."""

    is_driving_licence: bool = Field(description="False if the image is not a driving licence.")
    full_name: str = Field(description="Holder's full name as printed, given names first.")
    licence_number: str = Field(description="Licence number exactly as printed.")
    issuing_country: str = Field(
        description="ISO 3166-1 alpha-2 code of the issuing country, e.g. AE, GB, IN."
    )
    issue_date: date | None = Field(description="Date of issue (YYYY-MM-DD), null if absent.")
    expiry_date: date | None = Field(description="Expiry date (YYYY-MM-DD), null if absent.")
    date_of_birth: date | None = Field(description="Holder's date of birth (YYYY-MM-DD).")
    classes: list[str] = Field(description="Vehicle classes/categories printed, e.g. ['B'].")
    confidence: float = Field(description="Overall confidence from 0 to 1 that fields are right.")


class LicenceFields(ApiModel):
    full_name: str
    licence_number: str
    issuing_country: str
    issue_date: date | None
    expiry_date: date | None
    date_of_birth: date | None
    classes: list[str]


class ScanOut(ApiModel):
    source: Literal["claude", "demo"]
    fields: LicenceFields
    confidence: float
    warnings: list[str]
    model: str | None = None


class LicenceIn(ApiModel):
    full_name: str = Field(min_length=2, max_length=120)
    licence_number: str = Field(min_length=4, max_length=30)
    issuing_country: str = Field(pattern=r"^[A-Za-z]{2}$")
    issue_date: date
    expiry_date: date
    date_of_birth: date
    classes: list[str] = Field(min_length=1, max_length=10)
    has_international_permit: bool = False
    source: Literal["claude", "demo", "manual"] = "manual"
    confidence: float | None = Field(default=None, ge=0, le=1)

    @field_validator("issuing_country")
    @classmethod
    def upper_country(cls, value: str) -> str:
        return value.upper()

    @field_validator("classes")
    @classmethod
    def clean_classes(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip().upper()[:20] for item in value if item.strip()]
        if not cleaned:
            raise ValueError("Add at least one licence class.")
        return cleaned

    @model_validator(mode="after")
    def dates_make_sense(self) -> LicenceIn:
        if self.expiry_date <= self.issue_date:
            raise ValueError("The expiry date must be after the issue date.")
        if self.date_of_birth >= self.issue_date:
            raise ValueError("The date of birth must be before the issue date.")
        return self


class LicenceOut(ApiModel):
    full_name: str
    licence_number_masked: str
    issuing_country: str
    country_name: str | None
    country_policy: str | None
    issue_date: date
    expiry_date: date
    date_of_birth: date
    classes: list[str]
    has_international_permit: bool
    source: str
    confidence: float | None
    confirmed_at: datetime


class CheckOut(ApiModel):
    code: str
    severity: str
    message: str
    params: dict[str, Any]


class EligibilityOut(ApiModel):
    status: Literal["eligible", "needs_review", "ineligible"]
    checks: list[CheckOut]


class CategoryEligibility(ApiModel):
    category: str
    min_age: int
    status: Literal["eligible", "needs_review", "ineligible"]


class LicenceSummaryOut(ApiModel):
    licence: LicenceOut | None
    eligibility: EligibilityOut | None
    categories: list[CategoryEligibility]


class LicenceCheckIn(ApiModel):
    licence: LicenceIn | None = None
    car_id: int | None = None
    pickup_at: datetime | None = None
    return_at: datetime | None = None


class LicenceCheckOut(EligibilityOut):
    categories: list[CategoryEligibility]


class CountryRuleOut(ApiModel):
    country_code: str
    name_en: str
    name_ar: str
    policy: Literal["accepted", "home_licence", "idp_required"]


class CountryRuleIn(ApiModel):
    name_en: str = Field(min_length=2, max_length=60)
    name_ar: str = Field(min_length=2, max_length=60)
    policy: Literal["accepted", "home_licence", "idp_required"]
