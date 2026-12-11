from __future__ import annotations

import json
from typing import Any

import aiohttp
import pytest
from narada import (
    Agent,
    AgentKind,
    BaseBrowserEnvironment,
    RemoteBrowserEnvironment,
)
from narada._http import _raise_for_status
from yarl import URL

_PILOT_ACCESS_DETAIL = (
    "This feature is only available to Pilot and Enterprise users. "
    "Book a call with our Sales team to get access: https://narada.ai/book-demo."
)


class _FakeHttpResponse:
    def __init__(
        self,
        *,
        status: int,
        reason: str = "Forbidden",
        body: str = "",
        text_error: Exception | None = None,
        url: str = "https://api.narada.ai/fast/v2/remote-dispatch",
    ) -> None:
        self.status = status
        self.ok = status < 400
        self.reason = reason
        self._body = body
        self._text_error = text_error
        self.headers: dict[str, str] = {"Content-Type": "application/json"}
        self.request_info = aiohttp.RequestInfo(
            url=URL(url),
            method="POST",
            headers=self.headers,  # type: ignore[arg-type]
            real_url=URL(url),
        )
        self.history: tuple[aiohttp.ClientResponse, ...] = ()

    async def __aenter__(self) -> _FakeHttpResponse:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def text(self) -> str:
        if self._text_error is not None:
            raise self._text_error
        return self._body

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                self.request_info,
                self.history,
                status=self.status,
                message=self.reason,
                headers=self.headers,  # type: ignore[arg-type]
            )


class _FakeClientSession:
    def __init__(self, response: _FakeHttpResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeClientSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def get(self, *_args: Any, **_kwargs: Any) -> _FakeHttpResponse:
        return self._response

    def post(self, *_args: Any, **_kwargs: Any) -> _FakeHttpResponse:
        return self._response


@pytest.mark.asyncio
async def test_raise_for_status_includes_json_detail_on_403() -> None:
    response = _FakeHttpResponse(
        status=403,
        body=json.dumps({"detail": _PILOT_ACCESS_DETAIL}),
    )

    with pytest.raises(aiohttp.ClientResponseError) as exc_info:
        await _raise_for_status(response)  # type: ignore[arg-type]

    assert exc_info.value.status == 403
    assert exc_info.value.message == f"Forbidden: {_PILOT_ACCESS_DETAIL}"


@pytest.mark.asyncio
async def test_raise_for_status_handles_structured_detail_and_empty_body() -> None:
    structured = _FakeHttpResponse(
        status=403,
        body=json.dumps(
            {
                "detail": {
                    "code": "enterprise_required",
                    "message": "Enterprise tier required.",
                }
            }
        ),
    )
    with pytest.raises(aiohttp.ClientResponseError) as structured_exc:
        await _raise_for_status(structured)  # type: ignore[arg-type]

    assert structured_exc.value.message == "Forbidden: Enterprise tier required."

    empty = _FakeHttpResponse(status=403, body="")
    with pytest.raises(aiohttp.ClientResponseError) as empty_exc:
        await _raise_for_status(empty)  # type: ignore[arg-type]

    assert empty_exc.value.status == 403
    assert empty_exc.value.message == "Forbidden"

    unreadable = _FakeHttpResponse(
        status=403,
        text_error=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    )
    with pytest.raises(aiohttp.ClientResponseError) as unreadable_exc:
        await _raise_for_status(unreadable)  # type: ignore[arg-type]

    assert unreadable_exc.value.status == 403
    assert unreadable_exc.value.message == "Forbidden"


@pytest.mark.asyncio
async def test_fetch_sdk_config_fails_fast_on_403_but_tolerates_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = BaseBrowserEnvironment(api_key="test-key")

    forbidden = _FakeHttpResponse(
        status=403,
        body=json.dumps({"detail": _PILOT_ACCESS_DETAIL}),
        url="https://api.narada.ai/fast/v2/sdk/config",
    )
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: _FakeClientSession(forbidden))

    with pytest.raises(aiohttp.ClientResponseError) as exc_info:
        await env._fetch_sdk_config()

    assert exc_info.value.status == 403
    assert _PILOT_ACCESS_DETAIL in exc_info.value.message

    server_error = _FakeHttpResponse(
        status=500,
        reason="Internal Server Error",
        body="upstream error",
        url="https://api.narada.ai/fast/v2/sdk/config",
    )
    monkeypatch.setattr(
        aiohttp, "ClientSession", lambda: _FakeClientSession(server_error)
    )

    assert await env._fetch_sdk_config() is None


@pytest.mark.asyncio
async def test_remote_dispatch_403_surfaces_backend_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbidden = _FakeHttpResponse(
        status=403,
        body=json.dumps({"detail": _PILOT_ACCESS_DETAIL}),
    )
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: _FakeClientSession(forbidden))

    env = RemoteBrowserEnvironment(
        browser_window_id="window-123",
        api_key="test-key",
    )
    agent = Agent(environment=env, kind=AgentKind.OPERATOR)

    with pytest.raises(aiohttp.ClientResponseError) as exc_info:
        await agent.run("Do something")

    assert exc_info.value.status == 403
    assert _PILOT_ACCESS_DETAIL in str(exc_info.value)
