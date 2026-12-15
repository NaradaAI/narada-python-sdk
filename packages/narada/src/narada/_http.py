from __future__ import annotations

import json
from typing import Any

import aiohttp
from pydantic import BaseModel, ValidationError

_MAX_RAW_ERROR_TEXT_LENGTH = 500


class ApiErrorPayload(BaseModel):
    detail: Any | None = None

    @classmethod
    def from_error_text(cls, error_text: str | None) -> ApiErrorPayload:
        if not error_text:
            return cls()

        try:
            return cls.model_validate_json(error_text)
        except ValidationError:
            try:
                body = json.loads(error_text)
            except (ValueError, TypeError):
                return cls()

            if isinstance(body, dict):
                return cls(detail=body.get("detail", body))

            return cls()


def _format_api_error_detail(error_text: str) -> str | None:
    stripped = error_text.strip()
    if not stripped:
        return None

    payload = ApiErrorPayload.from_error_text(stripped)
    detail = payload.detail
    if isinstance(detail, str):
        return detail.strip() or None
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return json.dumps(detail)
    if detail is not None:
        return json.dumps(detail)

    if len(stripped) > _MAX_RAW_ERROR_TEXT_LENGTH:
        return f"{stripped[:_MAX_RAW_ERROR_TEXT_LENGTH]}..."
    return stripped


async def _raise_for_status(resp: aiohttp.ClientResponse) -> None:
    if resp.status < 400:
        resp.raise_for_status()
        return

    try:
        error_text = await resp.text()
    except Exception:
        error_text = ""

    detail = _format_api_error_detail(error_text)
    if detail is not None:
        message = f"{resp.reason}: {detail}" if resp.reason else detail
        raise aiohttp.ClientResponseError(
            resp.request_info,
            resp.history,
            status=resp.status,
            message=message,
            headers=resp.headers,
        )

    resp.raise_for_status()
