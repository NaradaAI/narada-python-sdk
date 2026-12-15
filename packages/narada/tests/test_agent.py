from __future__ import annotations

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from narada import (
    Agent,
    AgentKind,
    AgentSpeed,
    BaseBrowserEnvironment,
    BedrockConnectionConfig,
    BedrockCredentials,
    ControlRoom,
    ControlRoomWorkerEnvironment,
    Environment,
    ExternalVectorStore,
    Guardrails,
    LambdaEnvironment,
    ManagedVectorStore,
    NaradaError,
    ReasoningEffort,
)
from narada_core.actions.models import CloseTabRequest, CloseTabResponse
from narada_core.tracing.model import parse_action_trace
from pydantic import ValidationError


class _FakeResponse:
    ok = True
    status = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> dict[str, Any]:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)


class _RemoteDispatchFakeClientSession:
    def __init__(self) -> None:
        self.dispatched_bodies: list[dict[str, Any]] = []
        self.dispatched_headers: list[dict[str, str]] = []
        self.polled_headers: list[dict[str, str]] = []
        self.finalized_urls: list[str] = []
        self.finalization_response = _FakeResponse(
            {
                "outcome": "published",
                "policyRevision": "etag-1",
                "usageIsFinal": True,
                "usage": {"actions": 1, "credits": 11},
            }
        )
        self.poll_status = "success"

        self._poll_count = 0

    async def __aenter__(self) -> "_RemoteDispatchFakeClientSession":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/remote-dispatch"):
            self.dispatched_bodies.append(kwargs["json"])
            self.dispatched_headers.append(kwargs["headers"].copy())
            return _FakeResponse({"requestId": f"req-{len(self.dispatched_bodies)}"})
        if url.endswith("/operator-memory/finalize"):
            assert set(kwargs) == {"headers"}
            self.finalized_urls.append(url)
            return self.finalization_response
        raise AssertionError(f"Unexpected POST URL: {url}")

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        if "/remote-dispatch/responses/" not in url:
            raise AssertionError(f"Unexpected GET URL: {url}")

        self._poll_count += 1
        self.polled_headers.append(kwargs["headers"].copy())
        return _FakeResponse(
            {
                "status": self.poll_status,
                "response": {
                    "text": f"ok-{self._poll_count}",
                    "output": {"type": "text", "content": f"ok-{self._poll_count}"},
                },
                "usage": {"actions": 1, "credits": 1},
                "createdAt": "2026-01-01T00:00:00Z",
                "completedAt": "2026-01-01T00:00:01Z",
                "hitlInputMetadata": None,
            }
        )


class _CountingEnvironment(Environment):
    def __init__(self) -> None:
        super().__init__(auth_headers={})
        self.initialize_count = 0

    @property
    def _validates_sdk_config(self) -> bool:
        return False

    async def _initialize(self) -> None:
        self.initialize_count += 1


def test_control_room_reads_dedicated_env_vars_without_cloud_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NARADA_API_KEY", "cloud-org-key")
    monkeypatch.setenv("NARADA_API_BASE_URL", "https://api.narada.ai/fast/v2")
    monkeypatch.delenv("NARADA_CONTROL_ROOM_URL", raising=False)
    monkeypatch.delenv("NARADA_CONTROL_ROOM_API_KEY", raising=False)

    with pytest.raises(ValueError, match="NARADA_CONTROL_ROOM_URL"):
        ControlRoom()

    monkeypatch.setenv("NARADA_CONTROL_ROOM_URL", "https://narada.corp.internal/")
    with pytest.raises(ValueError, match="NARADA_CONTROL_ROOM_API_KEY"):
        ControlRoom()

    monkeypatch.setenv("NARADA_CONTROL_ROOM_API_KEY", "local-sdk-key")
    control_room = ControlRoom()
    worker_a = control_room.worker("finance-vm-01")
    worker_b = control_room.worker("finance-vm-02")

    assert control_room.url == "https://narada.corp.internal"
    assert isinstance(worker_a, ControlRoomWorkerEnvironment)
    assert worker_a.url == "https://narada.corp.internal"
    assert worker_a.worker_name == "finance-vm-01"
    assert worker_b.worker_name == "finance-vm-02"
    assert not hasattr(worker_a, "google_drive")
    assert not hasattr(worker_a, "vector_stores")
    assert not hasattr(worker_a, "cloud_browser_session_id")


def test_environment_preserves_published_cloud_constructor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NARADA_API_BASE_URL", raising=False)

    class _CustomCloudEnvironment(Environment):
        pass

    by_key = _CustomCloudEnvironment(api_key="cloud-key")
    by_headers = Environment(auth_headers={"x-api-key": "header-key"})

    assert by_key._auth_headers == {"x-api-key": "cloud-key"}
    assert by_key._base_url == "https://api.narada.ai/fast/v2"
    assert by_key.cloud_browser_session_id is None
    assert hasattr(by_key, "google_drive")
    assert hasattr(by_key, "vector_stores")
    assert by_headers._auth_headers == {"x-api-key": "header-key"}
    assert by_headers._base_url == "https://api.narada.ai/fast/v2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_kind", "expected_prompt"),
    [
        (AgentKind.OPERATOR, "/Operator Summarize the page"),
        (AgentKind.PRODUCTIVITY, "Summarize the page"),
    ],
)
@pytest.mark.parametrize(
    ("worker_name", "expected_header"),
    [("Test worker", "Test%20worker"), ("München %", "M%C3%BCnchen%20%25")],
)
async def test_control_room_worker_environment_reuses_dispatch_and_polling(
    monkeypatch: pytest.MonkeyPatch,
    agent_kind: AgentKind,
    expected_prompt: str,
    worker_name: str,
    expected_header: str,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )
    control_room = ControlRoom(
        url="http://control-room/fast/v2/",
        api_key="local-key",
    )
    worker = control_room.worker(worker_name)

    response = await Agent(environment=worker, kind=agent_kind).run(
        "Summarize the page"
    )

    assert response.text == "ok-1"
    assert fake_session.dispatched_bodies == [
        {"prompt": expected_prompt, "timeZone": "America/Los_Angeles"}
    ]
    assert fake_session.dispatched_headers == [
        {"x-api-key": "local-key", "x-narada-worker-name": expected_header}
    ]
    assert fake_session.polled_headers == fake_session.dispatched_headers
    assert worker.worker_name == worker_name
    assert worker.url == "http://control-room/fast/v2"


@pytest.mark.asyncio
async def test_control_room_worker_environment_sends_input_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )
    worker = ControlRoom(url="http://control-room", api_key="local-key").worker(
        "Test worker"
    )
    inputs = {"customer": "Acme", "max_pages": 2, "include_links": True}

    await Agent(environment=worker, kind="/Saved_agent").run("", input_variables=inputs)

    assert fake_session.dispatched_bodies == [
        {
            "prompt": "/Saved_agent ",
            "timeZone": "America/Los_Angeles",
            "inputVariables": inputs,
        }
    ]


@pytest.mark.asyncio
async def test_control_room_worker_environment_rejects_local_file_uploads_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    def _fail_session(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "HTTP session should not open when file upload is rejected"
        )

    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", _fail_session)
    worker = ControlRoom(url="http://control-room", api_key="local-key").worker(
        "Test worker"
    )
    agent = Agent(environment=worker, kind="/Saved_agent")

    upload = BytesIO(b"hello")
    upload.name = "hello.txt"

    with pytest.raises(NaradaError, match="does not support file uploads"):
        await agent.run("", attachment=upload)

    with pytest.raises(NaradaError, match="does not support file uploads"):
        await agent.run("", input_variables={"document": upload})

    with pytest.raises(NaradaError, match="does not support file uploads"):
        await agent.serve_html(file=upload)

    with pytest.raises(NaradaError, match="does not support file uploads"):
        await agent.agentic_selector(
            action={"type": "select_file", "file": upload},
            selectors={"id": "upload"},
            fallback_operator_query="Upload file",
        )


@pytest.mark.asyncio
async def test_control_room_worker_environment_shows_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    class RejectedResponse(_FakeResponse):
        status = 409
        reason = "Conflict"
        request_info = SimpleNamespace(real_url="http://control-room/remote-dispatch")
        history: tuple[()] = ()
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            raise aiohttp.ClientResponseError(
                self.request_info, self.history, status=self.status, message="Conflict"
            )

    session = _RemoteDispatchFakeClientSession()
    rejection = RejectedResponse(
        {"code": "worker_not_ready", "detail": "Worker has no ready extension runtime"}
    )
    session.post = lambda url, **kwargs: rejection  # type: ignore[method-assign]
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)

    worker = ControlRoom(url="http://control-room", api_key="local-key").worker(
        "Test worker"
    )
    with pytest.raises(
        aiohttp.ClientResponseError, match="Worker has no ready extension runtime"
    ) as error:
        await Agent(environment=worker).run("Summarize the page")
    assert error.value.status == 409


@pytest.mark.asyncio
async def test_control_room_worker_environment_runs_browser_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    class ActionSession:
        def __init__(self) -> None:
            self.actions: list[dict[str, Any]] = []
            self.polls: dict[str, int] = {}

        async def __aenter__(self) -> "ActionSession":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            assert url == "http://control-room/extension-actions"
            self.actions.append(kwargs)
            return _FakeResponse({"requestId": f"action-{len(self.actions)}"})

        def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            request_id = url.rsplit("/", 1)[-1]
            self.polls[request_id] = self.polls.get(request_id, 0) + 1
            if self.polls[request_id] == 1:
                return _FakeResponse({"status": "pending"})
            action_name = self.actions[int(request_id.split("-")[-1]) - 1]["json"][
                "action"
            ]["name"]
            data_by_name = {
                "get_url": {"url": "https://example.com/record"},
                "close_tab": {"closes_window": False},
                "go_to_url": None,
                "get_full_html": {"html": "<html>full</html>"},
                "get_simplified_html": {"html": "<main>simple</main>"},
                "get_screenshot": {
                    "base64_content": "aGVsbG8=",
                    "name": "screenshot.png",
                    "mime_type": "image/png",
                    "timestamp": "2026-12-08T00:00:00Z",
                },
                "execute_javascript_on_page": {"result": 42},
                "press_key": None,
                "agentic_selector": {"value": "Record"},
                "wait_for_element": {"found": True},
            }
            data = json.dumps(data_by_name[action_name])
            return _FakeResponse({"status": "success", "data": data})

    session = ActionSession()
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)
    worker = ControlRoom(url="http://control-room", api_key="local-key").worker(
        "Test worker"
    )
    agent = Agent(environment=worker)

    assert (await agent.get_url()).url == "https://example.com/record"
    await agent.go_to_url(url="https://example.com/next")
    await agent.go_to_url(url="https://example.com/another", new_tab=True)
    await agent.close_tab()
    assert (await agent.get_full_html()).html == "<html>full</html>"
    assert (await agent.get_simplified_html()).html == "<main>simple</main>"
    assert (await agent.get_screenshot()).mime_type == "image/png"
    assert await agent.execute_javascript_on_page(code="return 42") == 42
    await agent.press_key(events=[{"type": "press", "code": "Enter"}])
    assert (
        await agent.agentic_selector(
            action={"type": "get_text"},
            selectors={"id": "record"},
            fallback_operator_query="Read record",
        )
    ).value == "Record"
    assert await agent.wait_for_element(
        selectors={"id": "record"}, state="visible", timeout=1000
    )

    assert [call["json"]["action"] for call in session.actions] == [
        {"name": "get_url"},
        {"name": "go_to_url", "url": "https://example.com/next", "new_tab": False},
        {"name": "go_to_url", "url": "https://example.com/another", "new_tab": True},
        {"name": "close_tab"},
        {"name": "get_full_html"},
        {"name": "get_simplified_html"},
        {"name": "get_screenshot"},
        {"name": "execute_javascript_on_page", "code": "return 42"},
        {
            "name": "press_key",
            "events": [
                {"type": "press", "code": "Enter", "key": None, "modifiers": None}
            ],
        },
        {
            "name": "agentic_selector",
            "action": {"type": "getText"},
            "selectors": {"id": {"value": "record"}},
            "fallback_operator_query": "Read record",
            "fallback_agent_type": "operator",
            "fallback_speed": "standard",
        },
        {
            "name": "wait_for_element",
            "selectors": {"id": {"value": "record"}},
            "state": "visible",
            "timeout": 1000,
        },
    ]
    assert all(
        call["headers"]["x-narada-worker-name"] == "Test%20worker"
        for call in session.actions
    )
    assert session.polls == {f"action-{index}": 2 for index in range(1, 12)}


@pytest.mark.asyncio
async def test_lambda_environment_rejects_browser_actions_before_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    def _fail_session(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "HTTP session should not open for unsupported browser actions"
        )

    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", _fail_session)
    agent = Agent(environment=LambdaEnvironment(api_key="test-key"))

    with pytest.raises(
        ValueError, match="LambdaEnvironment does not support browser actions"
    ):
        await agent.get_url()

    upload = BytesIO(b"<html></html>")
    upload.name = "page.html"
    with pytest.raises(
        ValueError, match="LambdaEnvironment does not support browser actions"
    ):
        await agent.serve_html(file=upload)

    with pytest.raises(
        ValueError, match="LambdaEnvironment does not support browser actions"
    ):
        await agent.agentic_selector(
            action={"type": "select_file", "file": upload},
            selectors={"id": "upload"},
            fallback_operator_query="Upload file",
        )


@pytest.mark.asyncio
async def test_control_room_browser_action_reports_worker_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    class RejectedActionSession(_RemoteDispatchFakeClientSession):
        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            return _FakeResponse({"requestId": "action-1"})

        def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            return _FakeResponse(
                {"status": "error", "error": "Current tab is unavailable"}
            )

    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", RejectedActionSession
    )
    worker = ControlRoom(url="http://control-room", api_key="local-key").worker(
        "Test worker"
    )
    with pytest.raises(NaradaError, match="Current tab is unavailable"):
        await Agent(environment=worker).get_url()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_poll", [False, True])
async def test_control_room_browser_action_preserves_http_error_detail(
    monkeypatch: pytest.MonkeyPatch, reject_poll: bool
) -> None:
    import narada.environment as environment_module

    class RejectedResponse(_FakeResponse):
        status = 404 if reject_poll else 409
        reason = "Not Found" if reject_poll else "Conflict"
        request_info = SimpleNamespace(real_url="http://control-room/extension-actions")
        history: tuple[()] = ()
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            raise aiohttp.ClientResponseError(
                self.request_info, self.history, status=self.status, message=self.reason
            )

    class ActionSession(_RemoteDispatchFakeClientSession):
        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            if reject_poll:
                return _FakeResponse({"requestId": "action-1"})
            return RejectedResponse({"detail": "Specific Control Room error"})

        def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            return RejectedResponse({"detail": "Specific Control Room error"})

    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", ActionSession)
    worker = ControlRoom(url="http://control-room", api_key="local-key").worker(
        "Test worker"
    )

    with pytest.raises(
        aiohttp.ClientResponseError, match="Specific Control Room error"
    ) as error:
        await Agent(environment=worker).get_url()
    assert error.value.status == (404 if reject_poll else 409)


@pytest.mark.asyncio
async def test_agent_close_tab_dispatches_extension_action() -> None:
    env = BaseBrowserEnvironment(auth_headers={}, browser_window_id="window-1")
    env._run_extension_action = AsyncMock(  # type: ignore[method-assign]
        return_value=CloseTabResponse(closes_window=False)
    )

    await Agent(environment=env).close_tab(timeout=15)

    env._run_extension_action.assert_awaited_once()
    request = env._run_extension_action.await_args.args[0]
    assert isinstance(request, CloseTabRequest)
    assert request.model_dump() == {"name": "close_tab"}
    assert env._run_extension_action.await_args.args[1] is CloseTabResponse
    assert env._run_extension_action.await_args.kwargs == {"timeout": 15}
    assert env.browser_window_id == "window-1"


@pytest.mark.asyncio
async def test_desktop_actions_wire_payloads() -> None:
    env = BaseBrowserEnvironment(auth_headers={}, browser_window_id="window")
    env._run_extension_action = AsyncMock()  # type: ignore[method-assign]
    agent = Agent(environment=env)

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
                "locator": "loc",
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
            "role_path": [{"indexInParent": 2}],
            "jab_click_offset_fraction": [0, 1],
        },
        action={"type": "send_key", "key": "PageDown"},
    )

    calls = env._run_extension_action.await_args_list
    assert [call.kwargs["timeout"] for call in calls] == [40, 45, None, None, None]
    actions = [call.args[0].model_dump() for call in calls]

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
                    "locator": "loc",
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
                    "rolePath": [{"indexInParent": 2}],
                    "jabClickOffsetFraction": [0, 1],
                },
            },
            "action": {"type": "sendKey", "key": "PageDown"},
        },
    ]


@pytest.mark.asyncio
async def test_desktop_validation_precedes_dispatch() -> None:
    env = BaseBrowserEnvironment(auth_headers={}, browser_window_id="window")
    env._run_extension_action = AsyncMock()  # type: ignore[method-assign]
    agent = Agent(environment=env)

    with pytest.raises(ValidationError):
        await agent.open_desktop_application(executable_path="  ")
    uia = {"technology": "uia", "path_locator": "path:1"}
    for title, selectors in [
        (" ", uia),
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
    env._run_extension_action.assert_not_awaited()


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
async def test_agent_resize_window_dispatches_outer_dimensions() -> None:
    env = BaseBrowserEnvironment(auth_headers={}, browser_window_id="window-1")
    env._run_extension_action = AsyncMock()  # type: ignore[method-assign]

    await Agent(environment=env).resize_window(width=1280, height=800, timeout=15)

    request = env._run_extension_action.await_args.args[0]
    assert request.model_dump() == {
        "name": "resize_window",
        "width": 1280,
        "height": 800,
    }
    assert env._run_extension_action.await_args.kwargs == {"timeout": 15}


@pytest.mark.asyncio
async def test_agent_close_tab_marks_environment_closed_for_last_tab() -> None:
    env = BaseBrowserEnvironment(auth_headers={}, browser_window_id="window-1")
    env._run_extension_action = AsyncMock(  # type: ignore[method-assign]
        return_value=CloseTabResponse(closes_window=True)
    )

    await Agent(environment=env).close_tab()

    assert env._browser_window_id is None


@pytest.mark.asyncio
async def test_agent_run_reruns_but_environment_initialization_is_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )

    env = _CountingEnvironment()
    agent = Agent(environment=env)

    first = await agent.run("first")
    second = await agent.run("second")

    assert env.initialize_count == 1
    assert first.request_id == "req-1"
    assert second.request_id == "req-2"
    assert [body["prompt"] for body in fake_session.dispatched_bodies] == [
        "/Operator first",
        "/Operator second",
    ]
    assert all("reasoningMode" not in body for body in fake_session.dispatched_bodies)
    assert all("speed" not in body for body in fake_session.dispatched_bodies)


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
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )

    await Agent(environment=_CountingEnvironment(), kind=kind).run(
        "analyze",
        reasoning=reasoning,
    )

    assert fake_session.dispatched_bodies[0]["prompt"] == expected_prompt
    assert fake_session.dispatched_bodies[0]["reasoningMode"] == reasoning.value


@pytest.mark.asyncio
async def test_agent_run_rejects_top_level_reasoning_for_named_agent() -> None:
    agent = Agent(environment=_CountingEnvironment(), kind="/owner/custom-agent")

    with pytest.raises(ValueError, match="named Agent Studio agents"):
        await agent.run("analyze", reasoning=ReasoningEffort.HIGH)


@pytest.mark.asyncio
@pytest.mark.parametrize("speed", list(AgentSpeed))
@pytest.mark.parametrize("required_trace", [False, True])
async def test_agent_run_forwards_speed(
    monkeypatch: pytest.MonkeyPatch,
    speed: AgentSpeed,
    required_trace: bool,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )

    await Agent(environment=_CountingEnvironment()).run(
        "analyze", speed=speed, require_execution_trace=required_trace
    )

    assert fake_session.dispatched_bodies[0]["speed"] == speed.value
    assert (
        fake_session.dispatched_bodies[0].get("requireExecutionTrace", False)
        is required_trace
    )


@pytest.mark.asyncio
async def test_agent_run_rejects_top_level_speed_for_named_agent() -> None:
    agent = Agent(environment=_CountingEnvironment(), kind="/owner/custom-agent")

    with pytest.raises(ValueError, match="named Agent Studio agents"):
        await agent.run("analyze", speed=AgentSpeed.FAST)


@pytest.mark.asyncio
async def test_agent_run_forwards_clear_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )

    env = _CountingEnvironment()
    agent = Agent(environment=env)

    await agent.run("fresh task", clear_chat=True)

    assert fake_session.dispatched_bodies[0]["clearChat"] is True


@pytest.mark.asyncio
async def test_agent_run_serializes_managed_and_external_vector_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )
    managed = ManagedVectorStore(
        id="store-1",
        name="Managed metadata is not sent",
        path="/owner@example.com/Knowledge/Policies",
    )
    external = ExternalVectorStore(
        id="bedrock-kb-1",
        name="External knowledge",
        description="Product documentation",
        connection=BedrockConnectionConfig(
            credentials=BedrockCredentials(
                accessKeyId="access-key",
                secretAccessKey="secret-key",
                region="us-east-1",
            ),
            knowledgeBaseId="kb-1",
        ),
    )

    await Agent(environment=_CountingEnvironment()).run(
        "Use the attached knowledge bases",
        vector_stores=[managed, external],
    )

    assert fake_session.dispatched_bodies[0]["vectorStores"] == [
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
async def test_agent_run_sends_operator_mini_command_without_transport_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    fake_session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(
        environment_module.aiohttp, "ClientSession", lambda: fake_session
    )

    await Agent(
        environment=_CountingEnvironment(),
        kind=AgentKind.OPERATOR_MINI,
    ).run("fast task")

    assert fake_session.dispatched_bodies[0]["prompt"] == "/OperatorMini fast task"
    assert "modelTier" not in fake_session.dispatched_bodies[0]


@pytest.mark.asyncio
async def test_submission_identity_hook_finishes_before_any_poll(monkeypatch):
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    observed = []
    original_get = session.get

    def get(url, **kwargs):
        assert observed == ["req-1"]
        return original_get(url, **kwargs)

    session.get = get
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)

    class TrackedEnvironment(_CountingEnvironment):
        async def _internal_on_request_submitted(self, request_id):
            assert session._poll_count == 0
            observed.append(request_id)

    await Agent(environment=TrackedEnvironment()).run("synthetic")
    assert observed == ["req-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "guardrails"),
    [
        (AgentKind.OPERATOR, None),
        ("/owner/gui-workflow", Guardrails()),
        (
            AgentKind.OPERATOR,
            Guardrails(
                url_allowlist=["https://Example.com/Path?x=1", "*.example.org/*"],
            ),
        ),
        (
            AgentKind.OPERATOR,
            Guardrails(
                url_blocklist=["blocked.example"],
            ),
        ),
    ],
)
async def test_agent_run_guardrails_wire_format_and_invocation_isolation(
    monkeypatch: pytest.MonkeyPatch,
    kind: AgentKind | str,
    guardrails: Guardrails | None,
) -> None:
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)
    agent = Agent(environment=_CountingEnvironment(), kind=kind)
    await agent.run("first", guardrails=guardrails)
    await agent.run("second")

    first, second = session.dispatched_bodies
    if guardrails is None:
        assert "guardrails" not in first
    else:
        assert first["guardrails"] == {
            "urlAllowlist": guardrails.url_allowlist,
            "urlBlocklist": guardrails.url_blocklist,
        }
    assert "guardrails" not in second


def test_guardrails_rejects_both_allowlist_and_blocklist() -> None:
    with pytest.raises(ValidationError, match="cannot both be specified"):
        Guardrails(
            url_allowlist=["https://example.com/*"],
            url_blocklist=["https://example.com/private/*"],
        )
    with pytest.raises(ValidationError, match="cannot both be specified"):
        Guardrails.model_validate(
            {
                "urlAllowlist": ["https://example.com/*"],
                "urlBlocklist": ["https://example.com/private/*"],
            }
        )


@pytest.mark.asyncio
async def test_agent_run_rejects_mutated_guardrails_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)
    env = _CountingEnvironment()
    guardrails = Guardrails(url_allowlist=["https://example.com/*"])
    guardrails.url_blocklist.append("https://example.com/private/*")

    with pytest.raises(ValidationError, match="cannot both be specified"):
        await Agent(environment=env).run("task", guardrails=guardrails)
    assert env.initialize_count == 0
    assert session.dispatched_bodies == []


@pytest.mark.asyncio
async def test_agent_run_passes_guardrails_to_critic_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import narada.agent as agent_module
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)

    async def critic_dispatch(**kwargs: Any) -> None:
        await kwargs["dispatch_request"](prompt="verify", agent=AgentKind.PRODUCTIVITY)

    monkeypatch.setattr(agent_module, "run_critic", critic_dispatch)
    await Agent(environment=_CountingEnvironment()).run(
        "task", guardrails=Guardrails(), critic={}
    )
    assert len(session.dispatched_bodies) == 2
    assert all(
        body["guardrails"] == {"urlAllowlist": [], "urlBlocklist": []}
        for body in session.dispatched_bodies
    )


@pytest.mark.parametrize("kind", [AgentKind.OPERATOR, AgentKind.OPERATOR_MINI])
@pytest.mark.asyncio
async def test_memory_refreshes_usage_after_operator_success(monkeypatch, kind):
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)
    agent = Agent(environment=_CountingEnvironment(), kind=kind)

    result = await agent.run("bookings", operator_memory_key="hotel_rates-1")

    assert result.text == "ok-1"
    assert result.usage.credits == 11
    assert result.operator_memory.outcome == "published"
    assert "policy_revision" not in result.operator_memory.model_dump()
    assert result.operator_memory.usage_is_final is True
    assert session.dispatched_bodies[0]["operatorMemoryKey"] == "hotel_rates-1"
    assert "memoryId" not in session.dispatched_bodies[0]
    assert session.dispatched_bodies[0]["requireExecutionTrace"] is True
    assert session.finalized_urls == [
        f"{agent.environment._base_url}/remote-dispatch/responses/req-1/operator-memory/finalize"
    ]


@pytest.mark.parametrize("operator_memory_key", ["", "a" * 129, "a/b", "ñ", "a\n", 1])
@pytest.mark.asyncio
async def test_memory_rejects_invalid_keys_before_dispatch(operator_memory_key):
    env = _CountingEnvironment()
    with pytest.raises(ValueError, match="ASCII"):
        await Agent(environment=env).run(
            "task", operator_memory_key=operator_memory_key
        )
    assert env.initialize_count == 0


@pytest.mark.parametrize("kind", [AgentKind.CORE_AGENT, "Operator"])
@pytest.mark.asyncio
async def test_memory_rejects_non_operator_before_dispatch(kind):
    env = _CountingEnvironment()
    with pytest.raises(ValueError, match="only supported"):
        await Agent(environment=env, kind=kind).run(
            "task", operator_memory_key="example"
        )
    assert env.initialize_count == 0


@pytest.mark.asyncio
async def test_memory_rejects_critic_before_dispatch():
    from narada_core.models import CriticConfig

    env = _CountingEnvironment()
    with pytest.raises(ValueError, match="cannot be combined"):
        await Agent(environment=env).run(
            "task",
            operator_memory_key="example",
            critic=CriticConfig(prompt="check task"),
        )
    assert env.initialize_count == 0


@pytest.mark.asyncio
async def test_control_room_worker_environment_rejects_critic_before_dispatch(
    monkeypatch,
):
    import narada.environment as environment_module
    from narada_core.models import CriticConfig

    def _fail_session(*args, **kwargs):
        raise AssertionError(
            "HTTP session should not be opened when critic is rejected"
        )

    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", _fail_session)
    env = ControlRoom(
        url="https://control-room.example",
        api_key="sdk-key",
    ).worker("worker-1")
    with pytest.raises(NaradaError, match="critic"):
        await Agent(environment=env).run(
            "task",
            critic=CriticConfig(prompt="check task"),
        )


@pytest.mark.asyncio
async def test_memory_finalizes_only_opted_in_successes(monkeypatch):
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)
    agent = Agent(environment=_CountingEnvironment())

    ordinary = await agent.run("ordinary")
    assert ordinary.operator_memory is None
    assert "operator_memory" not in ordinary.model_dump()
    session.poll_status = "error"
    result = await agent.run("failed", operator_memory_key="example")

    assert result.status == "error"
    assert result.operator_memory.outcome == "skipped"
    assert result.operator_memory.usage_is_final is True
    assert "operatorMemoryKey" not in session.dispatched_bodies[0]
    assert "requireExecutionTrace" not in session.dispatched_bodies[0]
    assert session.finalized_urls == []


class _FailingMemoryResponse(_FakeResponse):
    def __init__(self, error: BaseException) -> None:
        super().__init__({})
        self.error = error

    async def json(self) -> dict[str, Any]:
        raise self.error


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("bad receipt")])
@pytest.mark.asyncio
async def test_memory_failure_keeps_operator_result(monkeypatch, caplog, error):
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    session.finalization_response = _FailingMemoryResponse(error)
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)

    result = await Agent(environment=_CountingEnvironment()).run(
        "task", operator_memory_key="example"
    )

    assert result.status == "success"
    assert result.text == "ok-1"
    assert result.usage.credits == 1
    assert result.operator_memory.outcome == "unknown"
    assert result.operator_memory.usage_is_final is False
    assert len(session.finalized_urls) == 1
    assert "finalization for request req-1 is uncertain" in caplog.text


@pytest.mark.asyncio
async def test_memory_propagates_caller_cancellation(monkeypatch):
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    session.finalization_response = _FailingMemoryResponse(asyncio.CancelledError())
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)

    with pytest.raises(asyncio.CancelledError):
        await Agent(environment=_CountingEnvironment()).run(
            "task", operator_memory_key="example"
        )
    assert len(session.finalized_urls) == 1


@pytest.mark.asyncio
async def test_memory_does_not_post_when_remaining_deadline_is_gone():
    session = _RemoteDispatchFakeClientSession()
    await _CountingEnvironment()._finalize_operator_memory(
        session, {"requestId": "req-1"}, deadline=0
    )

    assert session.finalized_urls == []


@pytest.mark.asyncio
async def test_pending_receipt_keeps_updated_usage_preliminary(monkeypatch):
    import narada.environment as environment_module

    session = _RemoteDispatchFakeClientSession()
    session.finalization_response = _FakeResponse(
        {
            "outcome": "pending",
            "usageIsFinal": False,
            "usage": {"actions": 1, "credits": 11},
        }
    )
    monkeypatch.setattr(environment_module.aiohttp, "ClientSession", lambda: session)

    result = await Agent(environment=_CountingEnvironment()).run(
        "task", operator_memory_key="booking"
    )

    assert result.status == "success"
    assert result.usage.credits == 11
    assert result.operator_memory.outcome == "pending"
    assert result.operator_memory.usage_is_final is False
