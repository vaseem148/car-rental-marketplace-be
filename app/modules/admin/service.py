"""Runtime platform settings (admin-editable), with environment defaults as fallback."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.admin.models import PlatformSetting
from app.modules.catalog.models import Vendor

COMMISSION_KEY = "commission_bps"
MAX_COMMISSION_BPS = 3000


async def get_setting(session: AsyncSession, key: str) -> Any:
    return await session.scalar(select(PlatformSetting.value).where(PlatformSetting.key == key))


async def set_setting(
    session: AsyncSession, key: str, value: Any, *, updated_by: uuid.UUID | None
) -> None:
    stmt = insert(PlatformSetting).values(key=key, value=value, updated_by=updated_by)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[PlatformSetting.key],
            set_={"value": stmt.excluded.value, "updated_by": updated_by},
        )
    )


async def platform_commission_bps(session: AsyncSession, settings: Settings) -> int:
    value = await get_setting(session, COMMISSION_KEY)
    return int(value) if value is not None else settings.default_commission_bps


async def commission_bps_for_vendor(
    session: AsyncSession, settings: Settings, vendor_id: uuid.UUID
) -> int:
    """A vendor-specific rate (negotiated) wins over the platform default."""
    vendor_rate = await session.scalar(select(Vendor.commission_bps).where(Vendor.id == vendor_id))
    if vendor_rate is not None:
        return vendor_rate
    return await platform_commission_bps(session, settings)
