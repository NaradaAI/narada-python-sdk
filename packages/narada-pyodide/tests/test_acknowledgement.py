from types import SimpleNamespace
from unittest.mock import AsyncMock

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
