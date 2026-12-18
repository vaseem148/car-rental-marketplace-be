from __future__ import annotations

import asyncio
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response, status
from sqlalchemy import select

from app.ai.images import normalize_upload
from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import Forbidden, NotFound
from app.core.http import IMAGE_BODY, read_image_body
from app.core.schemas import ApiModel
from app.modules.auth.deps import CurrentUser
from app.modules.auth.models import Role
from app.modules.uploads.models import Upload

router = APIRouter(prefix="/api/uploads", tags=["uploads"])


class UploadOut(ApiModel):
    id: uuid.UUID
    url: str
    width: int
    height: int
    size_bytes: int


@router.post(
    "", response_model=UploadOut, status_code=status.HTTP_201_CREATED, openapi_extra=IMAGE_BODY
)
async def upload_image(
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    kind: Annotated[Literal["car_photo", "inspection_photo"], Query()] = "car_photo",
) -> UploadOut:
    """Car and inspection photos (vendors and admins). Re-encoded as JPEG, which strips EXIF
    data such as GPS coordinates, and stored in Postgres so they survive redeploys."""
    if user.role not in (Role.VENDOR, Role.ADMIN):
        raise Forbidden("Only rental companies can upload photos.", code="FORBIDDEN")
    data = await read_image_body(request, settings.max_upload_mb * 1024 * 1024)
    jpeg, width, height = await asyncio.to_thread(normalize_upload, data)
    upload = Upload(
        owner_id=user.id,
        kind=kind,
        content_type="image/jpeg",
        size_bytes=len(jpeg),
        width=width,
        height=height,
        data=jpeg,
    )
    session.add(upload)
    await session.commit()
    return UploadOut(
        id=upload.id,
        url=f"/api/uploads/{upload.id}",
        width=width,
        height=height,
        size_bytes=len(jpeg),
    )


@router.get(
    "/{upload_id}",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
async def get_upload(upload_id: uuid.UUID, session: SessionDep) -> Response:
    row = (
        await session.execute(
            select(Upload.data, Upload.content_type).where(Upload.id == upload_id)
        )
    ).first()
    if row is None:
        raise NotFound("Image not found.", code="UPLOAD_NOT_FOUND")
    return Response(
        row[0],
        media_type=row[1],
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
