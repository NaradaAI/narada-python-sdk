import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
async def test_acknowledge_uses_current_browser_identity(pyodide_narada, monkeypatch):
    import narada.environment as environment

    monkeypatch.delenv("NARADA_API_KEY", raising=False)
    monkeypatch.setattr(
        environment,
        "_narada_get_id_token",
        AsyncMock(return_value="token"),
        raising=False,
    )
    post = AsyncMock(return_value=SimpleNamespace(status=204))
    monkeypatch.setattr(environment, "pyfetch", post)
    browser = pyodide_narada.BrowserEnvironment(
        browser_window_id="window", user_id="user", env="dev"
    )
    agent = pyodide_narada.Agent(environment=browser)
    assert await agent.acknowledge("child-1") is None
    post.assert_awaited_once()
    assert post.await_args.args[0].endswith(
        "/remote-dispatch/responses/child-1/acknowledge"
    )
    options = post.await_args.kwargs
    assert options["method"] == "POST"
    assert "body" not in options
    assert options["headers"]["Authorization"] == "Bearer token"
    assert options["headers"]["X-Narada-User-ID"] == "user"
    assert options["headers"]["X-Narada-Env"] == "dev"


@pytest.mark.asyncio
async def test_acknowledge_reports_incomplete_run(pyodide_narada, monkeypatch):
    import narada.environment as environment

    post = AsyncMock(
        return_value=SimpleNamespace(
            status=409, text=AsyncMock(return_value="not terminal")
        )
    )
    monkeypatch.setattr(environment, "pyfetch", post)
    browser = pyodide_narada.BrowserEnvironment(
        browser_window_id="window", api_key="test-key"
    )
    agent = pyodide_narada.Agent(environment=browser)
    with pytest.raises(pyodide_narada.NaradaError, match="409 not terminal"):
        await agent.acknowledge("child-1")
    assert post.await_args.kwargs["headers"]["x-api-key"] == "test-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_acknowledge_aborts_fetch_on_timeout_or_cancellation(
    pyodide_narada, monkeypatch, cancel
):
    import narada.environment as environment

    controller = SimpleNamespace(signal=object(), abort=Mock())
    monkeypatch.setattr(environment.AbortController, "new", lambda: controller)
    started = asyncio.Event()

    async def stalled_fetch(url, **options):
        assert options["signal"] is controller.signal
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(environment, "pyfetch", stalled_fetch)
    browser = pyodide_narada.BrowserEnvironment(
        browser_window_id="window", api_key="test-key"
    )
    agent = pyodide_narada.Agent(environment=browser)
    async with asyncio.timeout(3):
        if cancel:
            task = asyncio.create_task(agent.acknowledge("child-1"))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(pyodide_narada.NaradaTimeoutError):
                await agent.acknowledge("child-1", timeout=0.01)
    assert started.is_set()
    controller.abort.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
async def test_acknowledge_rejects_invalid_timeout(pyodide_narada, timeout):
    browser = pyodide_narada.BrowserEnvironment(
        browser_window_id="window", api_key="test-key"
    )
    agent = pyodide_narada.Agent(environment=browser)
    with pytest.raises(ValueError, match="timeout"):
        await agent.acknowledge("child-1", timeout=timeout)
