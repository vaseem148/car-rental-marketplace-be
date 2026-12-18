"""Helpers for raw (non-multipart) image request bodies.

Images are posted as the raw request body (`Content-Type: image/jpeg`), not multipart: the
bytes stay in memory instead of being spooled to a temporary file, which matters for licence
photos that must never touch the disk.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.core.errors import AppError

IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp")

IMAGE_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            media_type: {"schema": {"type": "string", "format": "binary"}}
            for media_type in IMAGE_TYPES
        },
    }
}


async def read_image_body(request: Request, max_bytes: int) -> bytes:
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in IMAGE_TYPES:
        raise AppError(
            "Send the photo as the request body with Content-Type image/jpeg, image/png or "
            "image/webp.",
            code="UNSUPPORTED_MEDIA_TYPE",
            status_code=415,
        )
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise _too_large(max_bytes)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise _too_large(max_bytes)
    if not body:
        raise AppError("The photo is empty.", code="EMPTY_BODY")
    return bytes(body)


def _too_large(max_bytes: int) -> AppError:
    return AppError(
        f"Photos can be at most {max_bytes // (1024 * 1024)} MB.",
        code="PAYLOAD_TOO_LARGE",
        status_code=413,
    )
