from __future__ import annotations

import builtins
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from narada_core.actions.models import (
    DEFAULT_HITL_TIMEOUT_SECONDS,
    AgenticSelectorBatchResponse,
    AgenticSelectorResponse,
    AgenticSelectors,
    AppendGoogleSheetRowRequest,
    AppendGoogleSheetRowResponse,
    PromptForUserInputVariable,
)
from narada_core.models import AgentKind, AgentSpeed, ReasoningEffort
from narada_core.tracing.model import parse_action_trace
from packaging.version import InvalidVersion
from pydantic import ValidationError

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PYODIDE_SRC = PROJECT_ROOT / "packages" / "narada-pyodide" / "src"
CORE_SRC = PROJECT_ROOT / "packages" / "narada-core" / "src"


class _FakeResponse:
    def __init__(
        self,
        *,
        ok: bool = True,
        status: int = 200,
        json_data: object | None = None,
        text_data: str = "",
    ) -> None:
        self.ok = ok
        self.status = status
        self._json_data = json_data
        self._text_data = text_data

    async def json(self) -> object | None:
        return self._json_data

    async def text(self) -> str:
        return self._text_data


class _FakeJsProxy:
    def __init__(self, value: object):
        self._value = value

    def to_py(self) -> object:
        return self._value


def _sdk_config_response() -> _FakeResponse:
    return _FakeResponse(
        json_data={"packages": {"narada-pyodide": {"min_required_version": "0.0.1"}}}
    )


def _clear_modules() -> None:
    for name in list(sys.modules):
        if name == "narada" or name.startswith("narada."):
            sys.modules.pop(name, None)
    for name in ("js", "pyodide", "pyodide.http", "pyodide.ffi"):
        sys.modules.pop(name, None)


def _assert_hitl_action(
    action: dict[str, object], expected_without_step_id: dict[str, object]
) -> None:
    step_id = action.get("step_id")
    assert isinstance(step_id, str)
    parsed_step_id = UUID(step_id)
    assert parsed_step_id.version == 4
    assert parsed_step_id.hex == step_id
    assert action == {**expected_without_step_id, "step_id": step_id}


def _import_pyodide_narada(monkeypatch: pytest.MonkeyPatch, *, pyfetch: AsyncMock):
    _clear_modules()
    monkeypatch.syspath_prepend(str(CORE_SRC))
    monkeypatch.syspath_prepend(str(PYODIDE_SRC))

    js_module = ModuleType("js")

    class _AbortController:
        @staticmethod
        def new() -> SimpleNamespace:
            return SimpleNamespace(signal=object(), abort=lambda: None)

    js_module.AbortController = _AbortController
    js_module.setTimeout = lambda callback, timeout: None

    pyodide_module = ModuleType("pyodide")
    pyodide_module.__path__ = []
    pyodide_http_module = ModuleType("pyodide.http")
    pyodide_http_module.pyfetch = pyfetch
    pyodide_ffi_module = ModuleType("pyodide.ffi")
    pyodide_ffi_module.JsProxy = _FakeJsProxy
    pyodide_ffi_module.create_once_callable = lambda fn: fn

    monkeypatch.setitem(sys.modules, "js", js_module)
    monkeypatch.setitem(sys.modules, "pyodide", pyodide_module)
    monkeypatch.setitem(sys.modules, "pyodide.http", pyodide_http_module)
    monkeypatch.setitem(sys.modules, "pyodide.ffi", pyodide_ffi_module)

    import importlib

    narada_pkg = importlib.import_module("narada")
    env_module = importlib.import_module("narada.environment")
    env_module._narada_parent_run_ids = _FakeJsProxy([])
    env_module._narada_request_id = None
    monkeypatch.setattr(builtins, "_narada_request_id", None, raising=False)
    env_module._narada_get_id_token = AsyncMock(return_value="frontend-id-token")
    return narada_pkg, env_module


@pytest.mark.asyncio
async def test_append_google_sheet_row_matches_desktop_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=AsyncMock())
    environment = narada_pkg.BaseBrowserEnvironment(
        api_key="test-api-key",
        browser_window_id="browser-window-id",
        initialized=True,
    )
    response = AppendGoogleSheetRowResponse.model_validate(
        {"updatedRange": "People!A4:D4"}
    )
    run_extension_action = AsyncMock(return_value=response)
    monkeypatch.setattr(environment, "_run_extension_action", run_extension_action)

    result = await narada_pkg.Agent(environment=environment).append_google_sheet_row(
        spreadsheet_id="spreadsheet-id",
        header_range="People!A1:D1",
        row={"Name": "Ada", "Age": 36},
        timeout=30,
    )

    request, response_model = run_extension_action.await_args.args
    assert isinstance(request, AppendGoogleSheetRowRequest)
    assert request.model_dump() == {
        "name": "append_google_sheet_row",
        "spreadsheet_id": "spreadsheet-id",
        "header_range": "People!A1:D1",
        "row": {"Name": "Ada", "Age": 36},
    }
    assert response_model is AppendGoogleSheetRowResponse
    assert run_extension_action.await_args.kwargs == {"timeout": 30}
    assert result.updated_range == "People!A4:D4"


@pytest.mark.asyncio
async def test_cloud_browser_environment_maps_backend_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID", "request-maps-123"
    )
    pyfetch = AsyncMock(
        side_effect=[
            _sdk_config_response(),
            _FakeResponse(
                json_data={
                    "session_id": "session-123",
                    "session_name": "demo",
                    "browser_window_id": "browser-window-123",
                }
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.CloudBrowserEnvironment(
        api_key="test-api-key",
        session_name="demo",
        session_timeout=321,
    )
    await env.start()

    assert env.browser_window_id == "browser-window-123"
    assert env.cloud_browser_session_id == "session-123"

    create_call = pyfetch.await_args_list[1]
    assert create_call.args[0].endswith(
        "/cloud-browser/create-and-initialize-cloud-browser-session"
    )
    assert create_call.kwargs["method"] == "POST"
    assert create_call.kwargs["headers"] == {
        "Content-Type": "application/json",
        "x-api-key": "test-api-key",
    }
    assert json.loads(create_call.kwargs["body"]) == {
        "session_name": "demo",
        "session_timeout": 321,
        "require_extension": True,
        "initiator_remote_dispatch_request_id": "request-maps-123",
    }


@pytest.mark.asyncio
async def test_lambda_environment_uses_extensionless_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID", "request-lambda-123"
    )
    pyfetch = AsyncMock(
        side_effect=[
            _sdk_config_response(),
            _FakeResponse(
                json_data={
                    "session_id": "session-123",
                    "browser_window_id": "browser-window-123",
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.LambdaEnvironment(
        api_key="test-api-key",
        session_name="lambda-session",
        session_timeout=300,
    )
    await env.start()

    assert env.session_id == "session-123"
    create_call = pyfetch.await_args_list[1]
    assert json.loads(create_call.kwargs["body"]) == {
        "session_name": "lambda-session",
        "session_timeout": 300,
        "require_extension": False,
        "initiator_remote_dispatch_request_id": "request-lambda-123",
    }


@pytest.mark.asyncio
async def test_cloud_browser_environment_requires_initiator_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID", raising=False)
    pyfetch = AsyncMock(side_effect=[_sdk_config_response()])
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.CloudBrowserEnvironment(api_key="test-api-key")
    with pytest.raises(ValueError, match="NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID"):
        await env.start()

    assert pyfetch.await_count == 1


@pytest.mark.asyncio
async def test_cloud_browser_environment_supports_frontend_bearer_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NARADA_API_KEY", raising=False)
    monkeypatch.setenv("NARADA_USER_ID", "user-123")
    monkeypatch.setenv("NARADA_ENV", "dev")
    monkeypatch.setenv(
        "NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID", "request-bearer-123"
    )

    pyfetch = AsyncMock(
        side_effect=[
            _sdk_config_response(),
            _FakeResponse(
                json_data={
                    "session_id": "session-456",
                    "session_name": "demo",
                    "browser_window_id": "browser-window-456",
                }
            ),
            _FakeResponse(json_data={"success": True}),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.CloudBrowserEnvironment(session_name="demo", session_timeout=321)
    await env.start()
    await env.close()

    for call in pyfetch.await_args_list:
        assert call.kwargs["headers"] == {
            "Content-Type": "application/json",
            "Authorization": "Bearer frontend-id-token",
            "X-Narada-User-ID": "user-123",
            "X-Narada-Env": "dev",
        }


@pytest.mark.asyncio
async def test_cloud_browser_environment_raises_when_version_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={
                "packages": {"narada-pyodide": {"min_required_version": "999.0.0"}}
            }
        )
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    monkeypatch.setattr(env_module, "__version__", "unknown")

    env = narada_pkg.CloudBrowserEnvironment(api_key="test-api-key")
    with pytest.raises(InvalidVersion) as exc_info:
        await env.start()

    assert "Invalid version: 'unknown'" in str(exc_info.value)
    assert pyfetch.await_count == 1


@pytest.mark.asyncio
async def test_remote_browser_environment_close_stops_cloud_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(return_value=_FakeResponse(json_data={"success": True}))
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    await env.close()

    call = pyfetch.await_args
    assert call is not None
    assert call.args[0].endswith("/cloud-browser/stop-cloud-browser-session")
    assert call.kwargs["method"] == "POST"
    assert json.loads(call.kwargs["body"]) == {"session_id": "session-123"}


@pytest.mark.asyncio
async def test_remote_browser_environment_dispatch_omits_parent_run_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "req-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env_module._narada_parent_run_ids = _FakeJsProxy(["outer-run", "inner-run"])

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await env._dispatch_request(prompt="hello from cloud browser")

    assert response["status"] == "success"
    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["browserWindowId"] == "browser-window-123"
    assert payload["cloudBrowserSessionId"] == "session-123"
    assert payload["prompt"] == "/Operator hello from cloud browser"
    assert "parentRunIds" not in payload


@pytest.mark.asyncio
async def test_dispatch_request_waits_through_hitl_input_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "req-123"}),
            _FakeResponse(
                json_data={
                    "status": "input-required",
                    "completedAt": None,
                    "response": None,
                    "hitlInputMetadata": {
                        "inputId": "input-123",
                        "action": {
                            "name": "prompt_for_user_input",
                            "step_id": "step-123",
                            "variables": [
                                {
                                    "name": "email",
                                    "type": "string",
                                    "required": True,
                                }
                            ],
                        },
                    },
                }
            ),
            _FakeResponse(
                json_data={
                    "status": "input-required",
                    "completedAt": None,
                    "response": None,
                    "hitlInputMetadata": {
                        "inputId": "input-123",
                        "action": {
                            "name": "prompt_for_user_input",
                            "step_id": "step-123",
                            "variables": [
                                {
                                    "name": "email",
                                    "type": "string",
                                    "required": True,
                                }
                            ],
                        },
                    },
                }
            ),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    sleep = AsyncMock()
    on_input_required = AsyncMock()
    monkeypatch.setattr(env_module.asyncio, "sleep", sleep)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await env._dispatch_request(
        prompt="hello from cloud browser",
        on_input_required=on_input_required,
    )

    assert response["status"] == "success"
    assert pyfetch.await_count == 4
    assert sleep.await_count == 2
    on_input_required.assert_awaited_once()
    hitl_input_metadata = on_input_required.await_args.args[0]
    assert hitl_input_metadata.input_id == "input-123"
    assert hitl_input_metadata.action.name == "prompt_for_user_input"


@pytest.mark.asyncio
async def test_agent_run_keeps_parent_request_id_from_injected_builtins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env_module._narada_parent_run_ids = _FakeJsProxy(["outer-run", "inner-run"])
    monkeypatch.setattr(
        builtins, "_narada_request_id", "parent-request-123", raising=False
    )

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await narada_pkg.Agent(environment=env, kind="/$USER/gui-child").run(
        "run gui child"
    )

    assert response.status == "success"
    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["parentRequestId"] == "parent-request-123"


@pytest.mark.asyncio
async def test_agent_run_forwards_clear_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace = {"schemaVersion": 1, "traceId": "synthetic"}
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "executionTraceContext": trace,
                        "output": {"type": "text", "content": "done"},
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    result = await narada_pkg.Agent(environment=env).run(
        "fresh task", clear_chat=True, require_execution_trace=True
    )

    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["requireExecutionTrace"] is True
    assert result.execution_trace_context == trace
    assert payload["clearChat"] is True
    assert "reasoningMode" not in payload
    assert "modelTier" not in payload


@pytest.mark.asyncio
async def test_agent_run_serializes_managed_and_external_vector_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    managed = narada_pkg.ManagedVectorStore(
        id="store-1",
        name="Managed metadata is not sent",
    )
    external = narada_pkg.ExternalVectorStore(
        id="bedrock-kb-1",
        name="External knowledge",
        description="Product documentation",
        connection=narada_pkg.BedrockConnectionConfig(
            credentials=narada_pkg.BedrockCredentials(
                accessKeyId="access-key",
                secretAccessKey="secret-key",
                region="us-east-1",
            ),
            knowledgeBaseId="kb-1",
        ),
    )

    await narada_pkg.Agent(environment=env).run(
        "Use the attached knowledge bases",
        vector_stores=[managed, external],
    )

    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["vectorStores"] == [
        {"id": "store-1", "isExternal": False},
        {
            "id": "bedrock-kb-1",
            "name": "External knowledge",
            "description": "Product documentation",
            "connection": {
                "type": "bedrock",
                "credentials": {
                    "accessKeyId": "access-key",
                    "secretAccessKey": "secret-key",
                    "region": "us-east-1",
                },
                "knowledgeBaseId": "kb-1",
            },
            "isExternal": True,
        },
    ]


@pytest.mark.asyncio
async def test_managed_vector_store_catalog_uses_runtime_auth_and_encodes_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(
                json_data=[
                    {
                        "id": "store-1",
                        "name": "Policies",
                        "path": "/owner@example.com/Knowledge/Policies",
                        "fileCount": 2,
                        "updatedAt": "2026-08-25T12:00:00Z",
                    }
                ]
            ),
            _FakeResponse(
                json_data={
                    "id": "store-1",
                    "name": "Policies",
                    "path": "/owner@example.com/Knowledge/Policies",
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    listed = await env.vector_stores.list()
    by_path = await env.vector_stores.get(path="/owner@example.com/Knowledge/Policies")

    assert listed[0].id == "store-1"
    assert listed[0].fileCount == 2
    assert by_path.path == "/owner@example.com/Knowledge/Policies"
    assert pyfetch.await_args_list[0].args[0].endswith("/agent-studio/vector-stores")
    assert pyfetch.await_args_list[0].kwargs["headers"] == {
        "Content-Type": "application/json",
        "x-api-key": "test-api-key",
    }
    assert (
        pyfetch.await_args_list[1]
        .args[0]
        .endswith(
            "/agent-studio/vector-stores/by-path?"
            "path=%2Fowner%40example.com%2FKnowledge%2FPolicies"
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selector",
    [
        {"id": "missing-store"},
        {"path": "/owner@example.com/Knowledge/Missing policies"},
    ],
)
async def test_managed_vector_store_catalog_returns_none_for_not_found(
    monkeypatch: pytest.MonkeyPatch,
    selector: dict[str, str],
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            ok=False,
            status=404,
            text_data="Vector store not found",
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    vector_store = await env.vector_stores.get(**selector)

    assert vector_store is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 409, 422, 500])
async def test_managed_vector_store_catalog_raises_non_not_found_errors(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            ok=False,
            status=status,
            text_data="Vector store request failed",
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    with pytest.raises(
        narada_pkg.NaradaError,
        match=f"Vector store request failed: {status}",
    ):
        await env.vector_stores.get(path="/owner@example.com/Knowledge/Policies")


@pytest.mark.asyncio
async def test_managed_vector_store_catalog_encodes_id_path_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(json_data={"id": "store/with?reserved#chars"})
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    vector_store = await env.vector_stores.get(id="store/with?reserved#chars")

    assert vector_store.id == "store/with?reserved#chars"
    assert pyfetch.await_args.args[0].endswith(
        "/agent-studio/vector-stores/store%2Fwith%3Freserved%23chars"
    )


@pytest.mark.asyncio
async def test_agent_run_sends_operator_mini_command_without_transport_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    await narada_pkg.Agent(
        environment=env,
        kind=narada_pkg.AgentKind.OPERATOR_MINI,
    ).run("fast task")

    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["prompt"] == "/OperatorMini fast task"
    assert "modelTier" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "reasoning", "expected_prompt"),
    [
        (AgentKind.PRODUCTIVITY, ReasoningEffort.NONE, "analyze"),
        (AgentKind.PRODUCTIVITY, ReasoningEffort.XHIGH, "analyze"),
        (AgentKind.OPERATOR, ReasoningEffort.LOW, "/Operator analyze"),
        (AgentKind.OPERATOR_MINI, ReasoningEffort.LOW, "/OperatorMini analyze"),
        (AgentKind.CORE_AGENT, ReasoningEffort.MEDIUM, "/coreAgent analyze"),
        (AgentKind.CORE_AGENT_MINI, ReasoningEffort.MEDIUM, "/CoreAgentMini analyze"),
    ],
)
async def test_agent_run_forwards_reasoning_for_every_agent_kind(
    monkeypatch: pytest.MonkeyPatch,
    kind: AgentKind | str,
    reasoning: ReasoningEffort,
    expected_prompt: str,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    await narada_pkg.Agent(environment=env, kind=kind).run(
        "analyze",
        reasoning=reasoning,
    )

    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["prompt"] == expected_prompt
    assert payload["reasoningMode"] == reasoning.value


@pytest.mark.asyncio
async def test_agent_run_rejects_top_level_reasoning_for_named_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=AsyncMock())
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )

    with pytest.raises(ValueError, match="named Agent Studio agents"):
        await narada_pkg.Agent(environment=env, kind="/owner/custom-agent").run(
            "analyze",
            reasoning=narada_pkg.ReasoningEffort.HIGH,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("speed", list(AgentSpeed))
@pytest.mark.parametrize("required_trace", [False, True])
async def test_agent_run_forwards_speed(
    monkeypatch: pytest.MonkeyPatch,
    speed: AgentSpeed,
    required_trace: bool,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )

    await narada_pkg.Agent(environment=env).run(
        "analyze", speed=speed, require_execution_trace=required_trace
    )

    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["speed"] == speed.value
    assert payload.get("requireExecutionTrace", False) is required_trace


@pytest.mark.asyncio
async def test_agent_run_rejects_top_level_speed_for_named_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=AsyncMock())
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )

    with pytest.raises(ValueError, match="named Agent Studio agents"):
        await narada_pkg.Agent(environment=env, kind="/owner/custom-agent").run(
            "analyze",
            speed=narada_pkg.AgentSpeed.FAST,
        )


@pytest.mark.asyncio
async def test_agent_run_exposes_workflow_trace_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_trace = {"step_type": "workflow", "children": []}
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "child-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                        "workflowTrace": workflow_trace,
                    },
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    emitted_events: list[str] = []
    monkeypatch.setattr(
        sys.modules["narada._trace"],
        "_narada_emit_trace_event",
        emitted_events.append,
        raising=False,
    )

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await narada_pkg.Agent(environment=env).run("return a trace")

    assert response.workflow_trace == workflow_trace
    assert response.model_dump(by_alias=True)["workflowTrace"] == workflow_trace
    sub_workflow_events = [
        json.loads(event)
        for event in emitted_events
        if json.loads(event)["kind"] == "subWorkflow"
    ]
    assert sub_workflow_events == [
        {"kind": "subWorkflow", "workflowTrace": workflow_trace}
    ]


@pytest.mark.asyncio
async def test_agent_run_emits_combined_critic_workflow_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_trace = {
        "workflowId": "main-workflow",
        "workflowName": "Main Workflow",
        "runtime": "gui",
        "status": "success",
        "startTs": 100,
        "children": [],
    }
    critic_workflow_trace = {
        "workflowId": "critic-workflow",
        "workflowName": "Critic Workflow",
        "runtime": "gui",
        "status": "success",
        "startTs": 200,
        "children": [],
    }
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "main-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": {
                        "text": "done",
                        "output": {"type": "text", "content": "done"},
                        "workflowTrace": workflow_trace,
                    },
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
            _FakeResponse(json_data={"requestId": "critic-request-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": {
                        "text": '{"narada_validation_passed":true}',
                        "output": {
                            "type": "structured",
                            "content": {"narada_validation_passed": True},
                        },
                        "workflowTrace": critic_workflow_trace,
                    },
                    "usage": {"actions": 0, "credits": 0},
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    emitted_events: list[str] = []
    monkeypatch.setattr(
        sys.modules["narada._trace"],
        "_narada_emit_trace_event",
        emitted_events.append,
        raising=False,
    )

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await narada_pkg.Agent(environment=env).run(
        "return a trace", critic={}, guardrails=narada_pkg.Guardrails()
    )
    for call in (pyfetch.await_args_list[0], pyfetch.await_args_list[2]):
        assert json.loads(call.kwargs["body"])["guardrails"] == {
            "urlAllowlist": [],
            "urlBlocklist": [],
        }

    combined_workflow_trace = {
        **workflow_trace,
        "children": [{"kind": "sub_workflow", "trace": critic_workflow_trace}],
    }
    assert response.critic_result is not None
    assert response.critic_result.workflow_trace == critic_workflow_trace
    assert response.workflow_trace == combined_workflow_trace
    sub_workflow_events = [
        json.loads(event)
        for event in emitted_events
        if json.loads(event)["kind"] == "subWorkflow"
    ]
    assert sub_workflow_events == [
        {"kind": "subWorkflow", "workflowTrace": combined_workflow_trace}
    ]


@pytest.mark.asyncio
async def test_dispatch_request_retries_poll_fetch_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "req-123"}),
            RuntimeError("temporary fetch failure"),
            _FakeResponse(ok=False, status=502, text_data="bad gateway"),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    retry_module = sys.modules["narada.retry"]
    monkeypatch.setattr(retry_module.asyncio, "sleep", fake_sleep)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await env._dispatch_request(prompt="hello from cloud browser")

    assert response["status"] == "success"
    assert pyfetch.await_count == 4
    assert sleep_delays == [0.5, 1.0]


@pytest.mark.asyncio
async def test_pyfetch_with_retries_does_not_start_retry_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(ok=False, status=502, text_data="bad gateway")
    )
    _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    retry_module = sys.modules["narada.retry"]
    sleep = AsyncMock()

    monkeypatch.setattr(retry_module.asyncio, "sleep", sleep)
    monkeypatch.setattr(retry_module.time, "monotonic", lambda: 10.0)

    response = await retry_module.pyfetch_with_retries(
        "https://example.test/retry",
        retry_deadline=10.5,
    )

    assert response.status == 502
    assert pyfetch.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_request_emits_string_trace_agent_type_for_sdk_enum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "req-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    emitted_events: list[str] = []
    monkeypatch.setattr(
        sys.modules["narada._trace"],
        "_narada_emit_trace_event",
        emitted_events.append,
        raising=False,
    )

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await env._dispatch_request(
        prompt="hello from cloud browser",
        agent=narada_pkg.AgentKind.OPERATOR,
    )

    assert response["status"] == "success"
    assert json.loads(pyfetch.await_args_list[0].kwargs["body"])["prompt"] == (
        "/Operator hello from cloud browser"
    )
    assert len(emitted_events) == 1
    assert json.loads(emitted_events[0])["agent_type"] == "operator"


@pytest.mark.asyncio
async def test_dispatch_request_emits_success_text_and_execution_trace_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution_trace_context = {
        "type": "executionTraceContext",
        "schemaVersion": 1,
        "label": "cloud child",
        "traceId": "trace-parent",
        "segmentId": "segment-cloud",
        "executionTraceS3Key": "s3://trace/segment-cloud/index.json",
        "executionTraceSegmentS3Key": "s3://trace/segment-cloud/index.json",
        "status": "completed",
    }
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "req-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": {
                        "text": "TRACE_CORE_AGENT_DONE",
                        "actionTrace": [],
                        "executionTraceContext": execution_trace_context,
                    },
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    emitted_events: list[str] = []
    monkeypatch.setattr(
        sys.modules["narada._trace"],
        "_narada_emit_trace_event",
        emitted_events.append,
        raising=False,
    )

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    response = await env._dispatch_request(
        prompt="reply with marker",
        agent=narada_pkg.AgentKind.CORE_AGENT,
    )

    from narada_core.tracing.model import PythonSubAgentCallEvent

    assert response["status"] == "success"
    assert len(emitted_events) == 1
    parsed_event = PythonSubAgentCallEvent.model_validate(json.loads(emitted_events[0]))
    assert parsed_event.agent_type == "coreAgent"
    assert parsed_event.text == "TRACE_CORE_AGENT_DONE"
    assert parsed_event.execution_trace_context == execution_trace_context


@pytest.mark.asyncio
async def test_dispatch_request_preserves_current_file_variable_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "req-123"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    file_variable = {
        "source": "agentStudioAttachment",
        "id": "file-123",
        "filename": "report.pdf",
        "mimeType": "application/pdf",
        "itemId": "workflow-123",
    }

    response = await env._dispatch_request(
        prompt="summarize {{ $doc }}",
        input_variables={"doc": file_variable},
    )

    assert response["status"] == "success"
    payload = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    assert payload["inputVariables"] == {"doc": file_variable}


@pytest.mark.asyncio
async def test_dispatch_request_rejects_file_uploads_in_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO

    pyfetch = AsyncMock()
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )

    # Reading file contents from disk is not possible in the browser, so passing a file-like
    # object (rather than an already-uploaded reference) must fail fast instead of attempting
    # an upload over the network.
    file_obj = BytesIO(b"hello")
    file_obj.name = "report.txt"

    with pytest.raises(
        NotImplementedError, match="not supported in the browser environment"
    ):
        await env._dispatch_request(
            prompt="summarize {{ $doc }}",
            input_variables={"doc": file_obj},
        )

    pyfetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_cloud_browser_downloads_return_presigned_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(
                json_data={
                    "downloaded_files": [
                        {
                            "file_name": "report.pdf",
                            "key": "downloads/session-123/report.pdf",
                            "size": 42,
                        }
                    ]
                }
            ),
            _FakeResponse(
                json_data={"presigned_url": "https://example.com/report.pdf"}
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        cloud_browser_session_id="session-123",
        api_key="test-api-key",
    )
    files = await env.get_downloaded_files()

    assert files == [
        env_module.SessionDownloadItem(
            file_name="report.pdf",
            size=42,
            download_url="https://example.com/report.pdf",
        )
    ]
    first_call, second_call = pyfetch.await_args_list
    assert first_call.args[0].endswith(
        "/cloud-browser/replay/downloads?session_id=session-123"
    )
    assert "key=downloads%2Fsession-123%2Freport.pdf" in second_call.args[0]


@pytest.mark.asyncio
async def test_lambda_environment_downloads_return_presigned_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(
                json_data={
                    "downloaded_files": [
                        {
                            "file_name": "report.pdf",
                            "key": "downloads/session-123/report.pdf",
                            "size": 42,
                        }
                    ]
                }
            ),
            _FakeResponse(
                json_data={"presigned_url": "https://example.com/report.pdf"}
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.LambdaEnvironment(api_key="test-api-key")
    env._session_id = "session-123"
    files = await env.get_downloaded_files()

    assert files == [
        env_module.SessionDownloadItem(
            file_name="report.pdf",
            size=42,
            download_url="https://example.com/report.pdf",
        )
    ]
    first_call, second_call = pyfetch.await_args_list
    assert first_call.args[0].endswith(
        "/cloud-browser/replay/downloads?session_id=session-123"
    )
    assert "key=downloads%2Fsession-123%2Freport.pdf" in second_call.args[0]


@pytest.mark.asyncio
async def test_agent_prompt_for_user_input_uses_hitl_default_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={
                "status": "success",
                "data": '{"values_by_name":{"name":"Narada"}}',
            }
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    agent = narada_pkg.Agent(environment=env)
    values = await agent.prompt_for_user_input(
        variables=[
            PromptForUserInputVariable(name="name", type="string", required=True),
        ],
    )

    assert values == {"name": "Narada"}
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["timeout"] == DEFAULT_HITL_TIMEOUT_SECONDS
    _assert_hitl_action(
        payload["action"],
        {
            "name": "prompt_for_user_input",
            "variables": [
                {
                    "name": "name",
                    "type": "string",
                    "required": True,
                    "enum_values": None,
                }
            ],
            "prompt_message": None,
        },
    )


@pytest.mark.asyncio
async def test_agent_prompt_for_user_file_dispatches_extension_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_value = {
        "source": "inMemoryFile",
        "filename": "invoice.pdf",
        "mimeType": "application/pdf",
        "base64": "JVBERi0=",
    }
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={
                "status": "success",
                "data": json.dumps({"file": file_value}),
            }
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    result = await narada_pkg.Agent(environment=env).prompt_for_user_file(
        variable_name="invoice_file",
        prompt_message="Upload the invoice",
    )

    assert result == file_value
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["timeout"] == DEFAULT_HITL_TIMEOUT_SECONDS
    _assert_hitl_action(
        payload["action"],
        {
            "name": "prompt_for_user_file",
            "variable_name": "invoice_file",
            "prompt_message": "Upload the invoice",
        },
    )


@pytest.mark.asyncio
async def test_agentic_mouse_action_preserves_resize_window_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(json_data={"status": "success", "data": None})
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    await narada_pkg.Agent(environment=env).agentic_mouse_action(
        action={"type": "click"},
        recorded_click={"x": 500, "y": 300, "viewport": {"width": 1280, "height": 720}},
        fallback_operator_query="click the target",
        resize_window=False,
    )

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"]["resize_window"] is False


@pytest.mark.asyncio
async def test_agentic_mouse_action_returns_verification_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"verified":true}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    verified = await narada_pkg.Agent(environment=env).agentic_mouse_action(
        action={"type": "click"},
        recorded_click={"x": 500, "y": 300, "viewport": {"width": 1280, "height": 720}},
        fallback_operator_query="click the target",
        verification_description="The target was clicked.",
        verification_delay_ms=750,
    )

    assert verified is True
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {
        "name": "agentic_mouse_action",
        "action": {"type": "click"},
        "recorded_click": {
            "x": 500,
            "y": 300,
            "viewport": {"width": 1280, "height": 720},
        },
        "resize_window": True,
        "fallback_operator_query": "click the target",
        "verification_description": "The target was clicked.",
        "verification_delay_ms": 750,
    }


@pytest.mark.asyncio
async def test_agentic_selector_returns_verification_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"verified":true}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    result = await narada_pkg.Agent(environment=env).agentic_selector(
        action={"type": "click"},
        selectors={"tag_name": "button", "aria_label": "Submit"},
        fallback_operator_query="Click the submit button",
        verification_description="A confirmation dialog is visible.",
        verification_delay_ms=750,
    )

    assert isinstance(result, AgenticSelectorResponse)
    assert result.value is None
    assert result.verified is True
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {
        "name": "agentic_selector",
        "action": {"type": "click"},
        "selectors": {
            "ariaLabel": {"value": "Submit"},
            "tagName": {"value": "button"},
        },
        "fallback_operator_query": "Click the submit button",
        "fallback_agent_type": "operator",
        "fallback_speed": "standard",
        "verification_description": "A confirmation dialog is visible.",
        "verification_delay_ms": 750,
    }


@pytest.mark.asyncio
async def test_agentic_selector_batch_dispatches_grouped_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={
                "status": "success",
                "data": '{"values":[null,"Ready"],"verified":false}',
            }
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    result = await narada_pkg.Agent(environment=env).agentic_selector(
        actions=[
            {"action": {"type": "click"}, "selectors": {"id": "open"}},
            {"action": {"type": "get_text"}, "selectors": {"id": "status"}},
        ],
        fallback_operator_query="Open the panel and read its status",
        verification_description="The panel is open.",
    )

    assert isinstance(result, AgenticSelectorBatchResponse)
    assert result.values == [None, "Ready"]
    assert result.verified is False
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {
        "name": "agentic_selector",
        "actions": [
            {"action": {"type": "click"}, "selectors": {"id": {"value": "open"}}},
            {"action": {"type": "getText"}, "selectors": {"id": {"value": "status"}}},
        ],
        "fallback_operator_query": "Open the panel and read its status",
        "fallback_agent_type": "operator",
        "fallback_speed": "standard",
        "verification_description": "The panel is open.",
        "verification_delay_ms": 500,
    }


@pytest.mark.asyncio
async def test_agentic_selector_preserves_file_value_for_select_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(json_data={"status": "success", "data": None})
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    file_value = {
        "source": "agentStudioAttachment",
        "id": "file-123",
        "filename": "invoice.pdf",
        "mimeType": "application/pdf",
        "itemId": "workflow-123",
    }
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    await narada_pkg.Agent(environment=env).agentic_selector(
        action={"type": "select_file", "file": file_value},
        selectors={"tag_name": "input", "type": "file"},
        fallback_operator_query="Select the invoice file",
    )

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {
        "name": "agentic_selector",
        "action": {"type": "selectFile", "file": file_value},
        "selectors": {
            "type": {"value": "file"},
            "tagName": {"value": "input"},
        },
        "fallback_operator_query": "Select the invoice file",
        "fallback_agent_type": "operator",
        "fallback_speed": "standard",
    }


@pytest.mark.asyncio
async def test_agentic_selector_serializes_fallback_model_and_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(json_data={"status": "success", "data": None})
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    await narada_pkg.Agent(environment=env).agentic_selector(
        action={"type": "click"},
        selectors={"tag_name": "button"},
        fallback_operator_query="Click the submit button",
        fallback_agent=narada_pkg.AgentKind.OPERATOR_MINI,
        fallback_speed="fast",
    )

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {
        "name": "agentic_selector",
        "action": {"type": "click"},
        "selectors": {"tagName": {"value": "button"}},
        "fallback_operator_query": "Click the submit button",
        "fallback_agent_type": "operatorMini",
        "fallback_speed": "fast",
    }


@pytest.mark.asyncio
async def test_agentic_selector_batch_with_one_action_normalizes_value_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"value":"Hello"}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    result = await narada_pkg.Agent(environment=env).agentic_selector(
        actions=[{"action": {"type": "get_text"}, "selectors": {"id": "title"}}],
        fallback_operator_query="Read the title",
    )

    assert isinstance(result, AgenticSelectorBatchResponse)
    assert result.values == ["Hello"]
    assert result.verified is None
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"]["actions"] == [
        {"action": {"type": "getText"}, "selectors": {"id": {"value": "title"}}}
    ]


@pytest.mark.asyncio
async def test_agentic_selector_batch_with_one_mutation_returns_batch_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"value":null}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )

    result = await narada_pkg.Agent(environment=env).agentic_selector(
        actions=[{"action": {"type": "click"}, "selectors": {"id": "submit"}}],
        fallback_operator_query="Click submit",
    )

    assert isinstance(result, AgenticSelectorBatchResponse)
    assert result.values == [None]
    assert result.verified is None


@pytest.mark.asyncio
async def test_agent_user_approval_respects_explicit_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"approved":true}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    approved = await narada_pkg.Agent(environment=env).user_approval(
        prompt_message="Proceed?",
        approve_label="Approve",
        reject_label="Reject",
        timeout=600,
    )

    assert approved is True
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["timeout"] == 600
    _assert_hitl_action(
        payload["action"],
        {
            "name": "user_approval",
            "prompt_message": "Proceed?",
            "approve_label": "Approve",
            "reject_label": "Reject",
        },
    )


@pytest.mark.asyncio
async def test_remote_browser_environment_without_cloud_session_uses_extension_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(json_data={"status": "success", "data": None})
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env_module._narada_parent_run_ids = _FakeJsProxy(["outer-run", "inner-run"])

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    await env.close()

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["browserWindowId"] == "browser-window-123"
    assert payload["action"]["name"] == "close_window"
    assert "parentRunIds" not in payload


@pytest.mark.asyncio
async def test_agent_close_tab_dispatches_extension_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"closes_window":false}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    await narada_pkg.Agent(environment=env).close_tab(timeout=15)

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {"name": "close_tab"}
    assert payload["timeout"] == 15


@pytest.mark.asyncio
async def test_desktop_actions_wire_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    pyfetch = AsyncMock(return_value=_FakeResponse(json_data={"status": "success"}))
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="window", api_key="test-api-key"
    )
    agent = narada_pkg.Agent(environment=env)

    path = r"C:\Users\Reports\app.exe"
    assert (
        await agent.open_desktop_application(executable_path=path, timeout=40) is None
    )
    uia = {"technology": "uia", "path_locator": "path:1"}
    assert (
        await agent.desktop_agentic_selector(
            window_title="Reports",
            selectors={
                **uia,
                "automation_id": "report",
                "element_id": "id",
                "control_type": "Edit",
                "element_name": "Name",
                "window_locator": "win",
                "window_exe_path": path,
                "window_title_contains": "(2026)",
                "bounding_rect": [0, 1, 2, 3],
                "window_rect": [0, 1, 20, 30],
                "index_path": [0, 1],
                "index_path_walker": "control",
                "top_props": ["top"],
                "parent_props": ["parent"],
                "element_props": ["element"],
                "uia_window_click_fraction": [0.25, 0.75],
            },
            action={"type": "type", "text": "{{$x}}", "press_enter": True},
            timeout=45,
        )
        is None
    )
    await agent.desktop_agentic_selector(
        window_title="Reports", selectors=uia, action={"type": "click"}
    )
    await agent.desktop_agentic_selector(
        window_title="Reports",
        selectors={"technology": "jab", "index_in_parent": 0},
        action={"type": "double_click"},
    )
    await agent.desktop_agentic_selector(
        window_title="Reports",
        selectors={
            "technology": "jab",
            "cpu_architecture": "x86",
            "role_path": [
                {"role": "frame", "name": "Reports", "index_in_parent": -1},
                {"role": "panel", "name": "", "index_in_parent": 0},
                {"role": "push button", "index_in_parent": 2},
            ],
            "jab_click_offset_fraction": [0, 1],
        },
        action={"type": "send_key", "key": "PageDown"},
    )

    payloads = [json.loads(call.kwargs["body"]) for call in pyfetch.await_args_list]
    assert [payload.get("timeout") for payload in payloads] == [
        40,
        45,
        None,
        None,
        None,
    ]
    actions = [payload["action"] for payload in payloads]

    base = {"name": "desktop_agentic_selector", "window_title": "Reports"}
    assert actions == [
        {"name": "open_desktop_application", "executable_path": path},
        {
            **base,
            "selectors": {
                "technology": "uia",
                "values": {
                    "pathLocator": "path:1",
                    "automationId": "report",
                    "elementId": "id",
                    "controlType": "Edit",
                    "elementName": "Name",
                    "windowLocator": "win",
                    "windowExePath": path,
                    "windowTitleContains": "(2026)",
                    "boundingRect": [0, 1, 2, 3],
                    "windowRect": [0, 1, 20, 30],
                    "indexPath": [0, 1],
                    "indexPathWalker": "control",
                    "topProps": ["top"],
                    "parentProps": ["parent"],
                    "elementProps": ["element"],
                    "uiaWindowClickFraction": [0.25, 0.75],
                },
            },
            "action": {"type": "type", "text": "{{$x}}", "sendEnter": True},
        },
        {
            **base,
            "selectors": {"technology": "uia", "values": {"pathLocator": "path:1"}},
            "action": {"type": "click"},
        },
        {
            **base,
            "selectors": {
                "technology": "jab",
                "cpuArchitecture": "x64",
                "values": {"indexInParent": 0},
            },
            "action": {"type": "double_click"},
        },
        {
            **base,
            "selectors": {
                "technology": "jab",
                "cpuArchitecture": "x86",
                "values": {
                    "rolePath": [
                        {"role": "frame", "name": "Reports", "indexInParent": -1},
                        {"role": "panel", "name": "", "indexInParent": 0},
                        {"role": "push button", "indexInParent": 2},
                    ],
                    "jabClickOffsetFraction": [0, 1],
                },
            },
            "action": {"type": "sendKey", "key": "PageDown"},
        },
    ]


@pytest.mark.asyncio
async def test_desktop_validation_precedes_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(return_value=_FakeResponse(json_data={"status": "success"}))
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="window", api_key="test-api-key"
    )
    agent = narada_pkg.Agent(environment=env)

    with pytest.raises(ValidationError):
        await agent.open_desktop_application(executable_path="  ")
    uia = {"technology": "uia", "path_locator": "path:1"}
    jab = {"technology": "jab", "role": "button"}
    entry = {"role": "frame", "index_in_parent": -1}
    for title, selectors in [
        (" ", uia),
        ("Reports", {**jab, "role_path": [{"role": "frame", "indexInParent": 0}]}),
        ("Reports", {**jab, "role_path": [{}]}),
        ("Reports", {**jab, "role_path": [{**entry, "role": " "}]}),
        ("Reports", {**jab, "role_path": [{"role": "frame"}]}),
        ("Reports", {**jab, "role_path": entry}),
        ("Reports", {**uia, "locator": "loc"}),
        ("Reports", {**jab, "locator": "loc"}),
        ("Reports", {"technology": "uia"}),
        ("Reports", {**uia, "path_locator": "\t"}),
        ("Reports", {**uia, "automationId": "wrong"}),
        ("Reports", {"technology": "jab", "role": "button", "typo": 1}),
        (
            "Reports",
            {
                "technology": "jab",
                "role": " ",
                "description": " ",
                "role_path": [],
                "element_name": " ",
            },
        ),
        ("Reports", {"technology": "unknown"}),
    ]:
        with pytest.raises(ValidationError):
            await agent.desktop_agentic_selector(
                window_title=title, selectors=selectors, action={"type": "click"}
            )
    with pytest.raises(ValidationError):
        await agent.desktop_agentic_selector(
            window_title="Reports",
            selectors=uia,
            action={"type": "send_key", "key": "F13"},
        )
    pyfetch.assert_not_awaited()


def test_desktop_action_traces() -> None:
    traces = [
        {"step_type": step_type, "description": "desktop", **extra}
        for step_type in ["desktopAgenticSelector", "openDesktopApplication"]
        for extra in [{}, {"url": "about:blank"}]
    ]
    assert [
        step.model_dump(exclude_none=True) for step in parse_action_trace(traces)
    ] == traces


@pytest.mark.asyncio
async def test_agent_resize_window_dispatches_outer_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(return_value=_FakeResponse(json_data={"status": "success"}))
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123", api_key="test-api-key"
    )
    await narada_pkg.Agent(environment=env).resize_window(width=1280, height=800)

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {"name": "resize_window", "width": 1280, "height": 800}


@pytest.mark.asyncio
async def test_close_after_closing_last_tab_does_not_send_close_window_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"closes_window":true}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    await narada_pkg.Agent(environment=env).close_tab()
    await env.close()

    assert pyfetch.await_count == 1
    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["action"] == {"name": "close_tab"}


@pytest.mark.asyncio
async def test_agent_execute_javascript_on_page_dispatches_extension_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={
                "status": "success",
                "data": '{"result":{"title":"Example Domain","count":3}}',
            }
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    result = await narada_pkg.Agent(environment=env).execute_javascript_on_page(
        code="(() => ({ title: document.title, count: 3 }))()",
    )

    assert result == {"title": "Example Domain", "count": 3}
    call = pyfetch.await_args
    assert call is not None
    payload = json.loads(call.kwargs["body"])
    assert payload["action"] == {
        "name": "execute_javascript_on_page",
        "code": "(() => ({ title: document.title, count: 3 }))()",
    }


@pytest.mark.asyncio
async def test_extension_action_includes_remote_dispatch_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NARADA_REMOTE_DISPATCH_REQUEST_ID", "request-123")
    monkeypatch.setenv("NARADA_REMOTE_DISPATCH_API_KEY_ID", "api-key-123")
    pyfetch = AsyncMock(
        return_value=_FakeResponse(json_data={"status": "success", "data": None})
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    await env.close()

    payload = json.loads(pyfetch.await_args.kwargs["body"])
    assert payload["requestId"] == "request-123"
    assert payload["apiKeyId"] == "api-key-123"
    assert payload["actionExecutionId"].startswith("action_")


@pytest.mark.asyncio
async def test_extension_action_request_and_trace_share_action_execution_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={
                "status": "success",
                "data": json.dumps({"url": "https://example.com"}),
            }
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    emitted_events: list[str] = []
    monkeypatch.setattr(
        sys.modules["narada._trace"],
        "_narada_emit_trace_event",
        emitted_events.append,
        raising=False,
    )

    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="browser-window-123",
        api_key="test-api-key",
    )
    assert (
        await narada_pkg.Agent(environment=env).get_url()
    ).url == "https://example.com"

    request_body = json.loads(pyfetch.await_args.kwargs["body"])
    assert request_body["actionExecutionId"].startswith("action_")
    assert len(emitted_events) == 1
    trace_event = json.loads(emitted_events[0])
    assert trace_event["kind"] == "extensionAction"
    assert trace_event["action_name"] == "get_url"
    assert trace_event["action_execution_id"] == request_body["actionExecutionId"]


@pytest.mark.asyncio
async def test_local_browser_environment_dispatch_uses_latest_parent_run_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NARADA_API_KEY", "test-api-key")
    monkeypatch.setenv("NARADA_BROWSER_WINDOW_ID", "browser-window-123")
    monkeypatch.setenv(
        "NARADA_EXECUTION_TRACE_CONTEXT",
        json.dumps(
            {
                "type": "executionTraceInheritanceContext",
                "schemaVersion": 1,
                "traceId": "trace-parent",
                "parentSegmentId": "segment-local",
            }
        ),
    )
    pyfetch = AsyncMock(
        side_effect=[
            _sdk_config_response(),
            _FakeResponse(json_data={"requestId": "req-1"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
            _FakeResponse(json_data={"requestId": "req-2"}),
            _FakeResponse(
                json_data={
                    "status": "success",
                    "completedAt": "2026-05-08T00:00:00+00:00",
                    "response": None,
                    "hitlInputMetadata": None,
                }
            ),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)

    env = narada_pkg.BrowserEnvironment()

    env_module._narada_parent_run_ids = _FakeJsProxy(["run-a"])
    first_response = await env._dispatch_request(prompt="first prompt")

    env_module._narada_parent_run_ids = _FakeJsProxy(["run-b", "run-c"])
    second_response = await env._dispatch_request(prompt="second prompt")

    assert first_response["status"] == "success"
    assert second_response["status"] == "success"

    first_post = json.loads(pyfetch.await_args_list[1].kwargs["body"])
    second_post = json.loads(pyfetch.await_args_list[3].kwargs["body"])
    assert first_post["parentRunIds"] == ["run-a"]
    assert second_post["parentRunIds"] == ["run-b", "run-c"]
    assert first_post["executionTraceContext"] == {
        "type": "executionTraceInheritanceContext",
        "schemaVersion": 1,
        "traceId": "trace-parent",
        "parentSegmentId": "segment-local",
    }
    assert second_post["executionTraceContext"] == first_post["executionTraceContext"]


@pytest.mark.asyncio
async def test_local_browser_environment_extension_action_includes_parent_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NARADA_API_KEY", "test-api-key")
    monkeypatch.setenv("NARADA_BROWSER_WINDOW_ID", "browser-window-123")
    pyfetch = AsyncMock(
        side_effect=[
            _sdk_config_response(),
            _FakeResponse(json_data={"status": "success", "data": None}),
        ]
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env_module._narada_parent_run_ids = _FakeJsProxy(["run-a"])
    monkeypatch.setattr(
        builtins, "_narada_request_id", "parent-request-123", raising=False
    )

    env = narada_pkg.BrowserEnvironment()
    await env.close()

    post_payload = json.loads(pyfetch.await_args_list[1].kwargs["body"])
    assert post_payload["requestId"] == "parent-request-123"
    assert post_payload["parentRunIds"] == ["run-a"]


@pytest.mark.asyncio
async def test_google_drive_lists_and_downloads_without_browser_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed_file = {
        "id": "file-1",
        "name": "Report.pdf",
        "mimeType": "application/pdf",
        "url": "https://drive.google.com/file/d/file-1/view?resourcekey=file-key",
        "resourceKey": "file-key",
    }
    downloaded_file = {
        "source": "inMemoryFile",
        "filename": "Report.pdf",
        "mimeType": "application/pdf",
        "base64": "JVBERi0=",
    }
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"files": [listed_file]}),
            _FakeResponse(json_data=downloaded_file),
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.Environment(
        api_key="test-api-key", base_url="https://api.example.test/fast/v2"
    )

    files = await env.google_drive.list_files(
        folder="folder-1", auth={"type": "public"}
    )
    downloaded = await env.google_drive.download_file(file=files[0])

    assert files == [listed_file]
    assert downloaded == downloaded_file
    assert env._initialized is False
    list_call, download_call = pyfetch.await_args_list
    assert list_call.args == (
        "https://api.example.test/fast/v2/google/drive/list-files",
    )
    assert list_call.kwargs["method"] == "POST"
    assert list_call.kwargs["headers"] == {
        "x-api-key": "test-api-key",
        "Content-Type": "application/json",
    }
    assert json.loads(list_call.kwargs["body"]) == {
        "folder": "folder-1",
        "auth": {"type": "public"},
    }
    assert download_call.args == (
        "https://api.example.test/fast/v2/google/drive/download-file",
    )
    assert json.loads(download_call.kwargs["body"]) == {"file": listed_file}


@pytest.mark.asyncio
async def test_google_drive_refreshes_pyodide_auth_and_surfaces_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            ok=False, status=403, text_data="Not publicly shared"
        )
    )
    narada_pkg, env_module = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    monkeypatch.delenv("NARADA_API_KEY", raising=False)
    env = narada_pkg.Environment(user_id="user-1", env="dev")

    with pytest.raises(
        narada_pkg.NaradaError, match="Google Drive request failed: 403"
    ):
        await env.google_drive.download_file(file="file-1")

    env_module._narada_get_id_token.assert_awaited_once()
    assert (
        pyfetch.await_args.kwargs["headers"]["Authorization"]
        == "Bearer frontend-id-token"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selectors, expected",
    [
        ({"text_content": "Save"}, {"textContent": {"value": "Save"}}),
        (
            {"text_content": "Save", "tag_name": "button"},
            {"textContent": {"value": "Save"}, "tagName": {"value": "button"}},
        ),
        (
            {"text_content": " Save ", "role": "button", "class_name": "primary"},
            {
                "textContent": {"value": " Save "},
                "role": {"value": "button"},
                "className": {"value": "primary"},
            },
        ),
        ({"tag_name": "button"}, {"tagName": {"value": "button"}}),
    ],
)
@pytest.mark.parametrize("method", ["agentic_selector", "wait_for_element"])
async def test_text_selectors_dispatch_without_a_mode(
    monkeypatch: pytest.MonkeyPatch,
    selectors: AgenticSelectors,
    expected: dict[str, object],
    method: str,
) -> None:
    pyfetch = AsyncMock(
        return_value=_FakeResponse(
            json_data={"status": "success", "data": '{"found":true}'}
        )
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="bw-1", api_key="test-key"
    )
    agent = narada_pkg.Agent(environment=env)
    if method == "agentic_selector":
        await agent.agentic_selector(
            action={"type": "click"},
            selectors=selectors,
            fallback_operator_query="Click Save",
        )
    else:
        await agent.wait_for_element(selectors=selectors, state="visible", timeout=1000)
    action = json.loads(pyfetch.await_args.kwargs["body"])["action"]
    assert action["selectors"] == expected
    assert "selectorMode" not in action["selectors"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", " \t\n"])
@pytest.mark.parametrize("tag", [False, True])
@pytest.mark.parametrize("method", ["agentic_selector", "wait_for_element"])
async def test_blank_text_selector_is_rejected_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    tag: bool,
    method: str,
) -> None:
    pyfetch = AsyncMock()
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="bw-1", api_key="test-key"
    )
    agent = narada_pkg.Agent(environment=env)
    selectors: AgenticSelectors = {"text_content": text}
    if tag:
        selectors["tag_name"] = "button"
    with pytest.raises(ValueError, match="text_content must not be empty"):
        if method == "agentic_selector":
            await agent.agentic_selector(
                action={"type": "click"},
                selectors=selectors,
                fallback_operator_query="Click Save",
            )
        else:
            await agent.wait_for_element(
                selectors=selectors, state="visible", timeout=1000
            )
    pyfetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "entries"),
    [
        ("builtin", None),
        ("gui", {}),
        ("builtin", {"url_allowlist": ["*.example.com/*"]}),
        ("builtin", {"url_blocklist": ["blocked.example"]}),
    ],
)
async def test_agent_run_guardrails_serialization(
    monkeypatch: pytest.MonkeyPatch,
    entries: dict[str, list[str]] | None,
    kind: str,
) -> None:
    terminal_response = _FakeResponse(
        json_data={
            "status": "success",
            "completedAt": "2026-01-01T00:00:01Z",
            "response": {"text": "ok", "output": {"type": "text", "content": "ok"}},
            "usage": {"actions": 0, "credits": 0},
            "hitlInputMetadata": None,
        }
    )
    pyfetch = AsyncMock(
        side_effect=[
            _FakeResponse(json_data={"requestId": "guardrails-request"}),
            terminal_response,
            _FakeResponse(json_data={"requestId": "next-request"}),
            terminal_response,
        ]
    )
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="window-1", api_key="test-key"
    )
    guardrails = None if entries is None else narada_pkg.Guardrails(**entries)
    agent = narada_pkg.Agent(
        environment=env,
        kind=narada_pkg.AgentKind.OPERATOR
        if kind == "builtin"
        else "/owner/gui-workflow",
    )
    await agent.run("task", guardrails=guardrails)
    body = json.loads(pyfetch.await_args_list[0].kwargs["body"])
    if entries is None:
        assert "guardrails" not in body
    else:
        assert body["guardrails"] == {
            "urlAllowlist": entries.get("url_allowlist", []),
            "urlBlocklist": entries.get("url_blocklist", []),
        }

    await agent.run("next invocation")
    assert "guardrails" not in json.loads(pyfetch.await_args_list[2].kwargs["body"])


@pytest.mark.asyncio
async def test_pyodide_agent_run_rejects_mutated_guardrails_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyfetch = AsyncMock()
    narada_pkg, _ = _import_pyodide_narada(monkeypatch, pyfetch=pyfetch)
    env = narada_pkg.RemoteBrowserEnvironment(
        browser_window_id="window-1", api_key="test-key"
    )
    ensure_initialized = AsyncMock()
    monkeypatch.setattr(env, "_ensure_initialized", ensure_initialized)
    guardrails = narada_pkg.Guardrails(url_allowlist=["*.example.com/*"])
    guardrails.url_blocklist.append("blocked.example")

    with pytest.raises(ValidationError, match="cannot both be specified"):
        await narada_pkg.Agent(environment=env).run("task", guardrails=guardrails)
    ensure_initialized.assert_not_awaited()
    pyfetch.assert_not_awaited()
