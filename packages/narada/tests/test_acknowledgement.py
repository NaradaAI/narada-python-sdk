import asyncio

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from narada import Agent, BrowserEnvironment, NaradaError, NaradaTimeoutError


@pytest.mark.asyncio
async def test_acknowledge_uses_bound_credentials_without_starting_browser(monkeypatch):
    calls = []

    async def acknowledge(request):
        calls.append((request.headers["X-API-Key"], await request.read()))
        return web.Response(status=204)

    app = web.Application()
    app.router.add_post(
        "/fast/v2/remote-dispatch/responses/req_1-x/acknowledge", acknowledge
    )
    async with TestServer(app) as server:
        monkeypatch.setenv("NARADA_API_BASE_URL", str(server.make_url("/fast/v2/")))
        agent = Agent(environment=BrowserEnvironment(api_key="test-key"))
        assert await agent.acknowledge("req_1-x") is None
        await agent.acknowledge(request_id="req_1-x")

    assert calls == [("test-key", b""), ("test-key", b"")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 409, 503])
async def test_acknowledge_preserves_http_error_and_retry_headers(monkeypatch, status):
    async def acknowledge(request):
        return web.json_response(
            {"detail": "cleanup failed"}, status=status, headers={"Retry-After": "3"}
        )

    app = web.Application()
    app.router.add_post("/remote-dispatch/responses/req-1/acknowledge", acknowledge)
    async with TestServer(app) as server:
        monkeypatch.setenv("NARADA_API_BASE_URL", str(server.make_url("/")))
        agent = Agent(environment=BrowserEnvironment(api_key="test-key"))
        with pytest.raises(aiohttp.ClientResponseError, match="cleanup failed") as exc:
            await agent.acknowledge("req-1")
    assert exc.value.status == status
    assert exc.value.headers["Retry-After"] == "3"


@pytest.mark.asyncio
async def test_acknowledge_rejects_redirect(monkeypatch):
    async def acknowledge(request):
        raise web.HTTPTemporaryRedirect(location="/unexpected")

    app = web.Application()
    app.router.add_post("/remote-dispatch/responses/req-1/acknowledge", acknowledge)
    async with TestServer(app) as server:
        monkeypatch.setenv("NARADA_API_BASE_URL", str(server.make_url("/")))
        agent = Agent(environment=BrowserEnvironment(api_key="test-key"))
        with pytest.raises(NaradaError, match="307"):
            await agent.acknowledge("req-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", ["", " ", "../other", "req?key=value"])
async def test_acknowledge_rejects_invalid_request_id(request_id):
    agent = Agent(environment=BrowserEnvironment(api_key="test-key"))
    with pytest.raises(ValueError, match="request ID"):
        await agent.acknowledge(request_id)


@pytest.mark.asyncio
async def test_acknowledge_timeout_allows_explicit_retry(monkeypatch):
    release = asyncio.Event()
    calls = []

    async def acknowledge(request):
        calls.append(request.path)
        await release.wait()
        return web.Response(status=204)

    app = web.Application()
    app.router.add_post("/remote-dispatch/responses/req-1/acknowledge", acknowledge)
    async with TestServer(app) as server:
        monkeypatch.setenv("NARADA_API_BASE_URL", str(server.make_url("/")))
        agent = Agent(environment=BrowserEnvironment(api_key="test-key"))
        try:
            async with asyncio.timeout(3):
                with pytest.raises(NaradaTimeoutError, match="same request ID"):
                    await agent.acknowledge("req-1", timeout=0.1)
        finally:
            release.set()
        assert await agent.acknowledge("req-1") is None

    assert calls == ["/remote-dispatch/responses/req-1/acknowledge"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
async def test_acknowledge_rejects_invalid_timeout(timeout):
    agent = Agent(environment=BrowserEnvironment(api_key="test-key"))
    with pytest.raises(ValueError, match="timeout"):
        await agent.acknowledge("req-1", timeout=timeout)
