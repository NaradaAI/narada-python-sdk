from __future__ import annotations

import json
from http import HTTPStatus
from io import BytesIO
from typing import Any
from uuid import UUID

import pytest
from narada import Agent, AgentKind, RemoteBrowserEnvironment
from narada_core.actions.models import (
    DEFAULT_HITL_TIMEOUT_SECONDS,
    AgenticSelectorBatchResponse,
    AgenticSelectorResponse,
    AgenticSelectors,
    PromptForUserInputVariable,
)


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        self._payload = payload
        self.status = status

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = iter(responses)
        self.post_bodies: list[dict[str, Any]] = []

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def post(self, _url: str, **kwargs: Any) -> _FakeResponse:
        self.post_bodies.append(kwargs["json"])
        return _FakeResponse(next(self._responses))


def _assert_hitl_action(
    action: dict[str, Any], expected_without_step_id: dict[str, Any]
) -> None:
    step_id = action.get("step_id")
    assert isinstance(step_id, str)
    parsed_step_id = UUID(step_id)
    assert parsed_step_id.version == 4
    assert parsed_step_id.hex == step_id
    assert action == {**expected_without_step_id, "step_id": step_id}


@pytest.mark.asyncio
async def test_prompt_for_user_input_uses_hitl_default_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": '{"values_by_name":{"name":"Narada"}}',
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    values = await agent.prompt_for_user_input(
        variables=[
            PromptForUserInputVariable(name="name", type="string", required=True),
        ],
    )

    assert values == {"name": "Narada"}
    assert fake_session.post_bodies[0]["timeout"] == DEFAULT_HITL_TIMEOUT_SECONDS
    _assert_hitl_action(
        fake_session.post_bodies[0]["action"],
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
async def test_prompt_for_user_file_dispatches_extension_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_value = {
        "source": "inMemoryFile",
        "filename": "invoice.pdf",
        "mimeType": "application/pdf",
        "base64": "JVBERi0=",
    }
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": json.dumps({"file": file_value}),
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.prompt_for_user_file(
        variable_name="invoice_file",
        prompt_message="Upload the invoice",
    )

    assert result == file_value
    assert fake_session.post_bodies[0]["timeout"] == DEFAULT_HITL_TIMEOUT_SECONDS
    _assert_hitl_action(
        fake_session.post_bodies[0]["action"],
        {
            "name": "prompt_for_user_file",
            "variable_name": "invoice_file",
            "prompt_message": "Upload the invoice",
        },
    )


@pytest.mark.asyncio
async def test_user_approval_respects_explicit_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": '{"approved":true}',
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    approved = await agent.user_approval(
        prompt_message="Proceed?",
        approve_label="Approve",
        reject_label="Reject",
        timeout=600,
    )

    assert approved is True
    assert fake_session.post_bodies[0]["timeout"] == 600
    _assert_hitl_action(
        fake_session.post_bodies[0]["action"],
        {
            "name": "user_approval",
            "prompt_message": "Proceed?",
            "approve_label": "Approve",
            "reject_label": "Reject",
        },
    )


@pytest.mark.asyncio
async def test_execute_javascript_on_page_dispatches_extension_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": '{"result":{"title":"Example Domain","count":3}}',
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.execute_javascript_on_page(
        code="(() => ({ title: document.title, count: 3 }))()",
    )

    assert result == {"title": "Example Domain", "count": 3}
    assert fake_session.post_bodies[0]["action"] == {
        "name": "execute_javascript_on_page",
        "code": "(() => ({ title: document.title, count: 3 }))()",
    }


@pytest.mark.asyncio
async def test_agentic_mouse_action_returns_verification_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": '{"verified":false}',
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    verified = await agent.agentic_mouse_action(
        action={"type": "click"},
        recorded_click={
            "x": 500,
            "y": 300,
            "viewport": {"width": 1280, "height": 720},
        },
        fallback_operator_query="click the target",
        verification_description="The target was clicked.",
        verification_delay_ms=750,
    )

    assert verified is False
    assert fake_session.post_bodies[0]["action"] == {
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
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": '{"verified":false}',
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.agentic_selector(
        action={"type": "click"},
        selectors={"tag_name": "button", "aria_label": "Submit"},
        fallback_operator_query="Click the submit button",
        verification_description="A confirmation dialog is visible.",
        verification_delay_ms=750,
    )

    assert isinstance(result, AgenticSelectorResponse)
    assert result.value is None
    assert result.verified is False
    assert fake_session.post_bodies[0]["action"] == {
        "name": "agentic_selector",
        "actions": [
            {
                "action": {"type": "click"},
                "selectors": {
                    "ariaLabel": {"value": "Submit"},
                    "tagName": {"value": "button"},
                },
            }
        ],
        "fallback_operator_query": "Click the submit button",
        "fallback_agent_type": "operator",
        "fallback_speed": "standard",
        "verification_description": "A confirmation dialog is visible.",
        "verification_delay_ms": 750,
    }


@pytest.mark.asyncio
async def test_agentic_selector_uploads_local_file_for_select_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": None}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    environment = RemoteBrowserEnvironment(
        browser_window_id="bw-1",
        api_key="test-key",
    )
    uploaded_files = []

    async def fake_upload_file_impl(*, file):
        uploaded_files.append(file)
        return {"key": "user-123/uploads/invoice.pdf"}

    monkeypatch.setattr(environment, "_upload_file_impl", fake_upload_file_impl)
    invoice = BytesIO(b"invoice contents")
    invoice.name = "/tmp/invoice.pdf"

    await Agent(environment=environment).agentic_selector(
        action={"type": "select_file", "file": invoice},
        selectors={"tag_name": "input", "type": "file"},
        fallback_operator_query="Select the invoice file",
    )

    assert uploaded_files == [invoice]
    assert fake_session.post_bodies[0]["action"] == {
        "name": "agentic_selector",
        "actions": [
            {
                "action": {
                    "type": "selectFile",
                    "file": {
                        "source": "remoteDispatchUpload",
                        "id": "user-123/uploads/invoice.pdf",
                        "filename": "invoice.pdf",
                        "mimeType": "application/pdf",
                    },
                },
                "selectors": {
                    "type": {"value": "file"},
                    "tagName": {"value": "input"},
                },
            },
        ],
        "fallback_operator_query": "Select the invoice file",
        "fallback_agent_type": "operator",
        "fallback_speed": "standard",
    }


@pytest.mark.asyncio
async def test_agentic_selector_serializes_fallback_model_and_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": None}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    await agent.agentic_selector(
        action={"type": "click"},
        selectors={"tag_name": "button"},
        fallback_operator_query="Click the submit button",
        fallback_agent=AgentKind.OPERATOR_MINI,
        fallback_speed="fast",
    )

    assert fake_session.post_bodies[0]["action"] == {
        "name": "agentic_selector",
        "actions": [
            {
                "action": {"type": "click"},
                "selectors": {"tagName": {"value": "button"}},
            }
        ],
        "fallback_operator_query": "Click the submit button",
        "fallback_agent_type": "operatorMini",
        "fallback_speed": "fast",
    }


@pytest.mark.asyncio
async def test_agentic_selector_serializes_press_enter_for_fill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": None}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    await agent.agentic_selector(
        action={"type": "fill", "value": "Narada AI", "press_enter": True},
        selectors={"name": "q"},
        fallback_operator_query="Fill the search box and press Enter",
    )

    assert fake_session.post_bodies[0]["action"]["actions"][0]["action"] == {
        "type": "fill",
        "value": "Narada AI",
        "pressEnter": True,
    }


@pytest.mark.asyncio
async def test_agentic_selector_omits_blank_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": None}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.agentic_selector(
        action={"type": "click"},
        selectors={"tag_name": "button"},
        fallback_operator_query="Click the button",
        verification_description="   ",
        verification_delay_ms=750,
    )

    assert isinstance(result, AgenticSelectorResponse)
    assert result.verified is None
    assert "verification_description" not in fake_session.post_bodies[0]["action"]
    assert "verification_delay_ms" not in fake_session.post_bodies[0]["action"]


@pytest.mark.asyncio
async def test_agentic_selector_batch_returns_values_in_action_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession(
        [{"status": "success", "data": '{"values":[null,"Done"],"verified":true}'}]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.agentic_selector(
        actions=[
            {"action": {"type": "click"}, "selectors": {"tag_name": "button"}},
            {
                "action": {"type": "get_text"},
                "selectors": {"data_testid": "message"},
                "nth_match": "2",
            },
        ],
        fallback_operator_query="Click the button and read the message",
        verification_description="The message is visible.",
    )

    assert isinstance(result, AgenticSelectorBatchResponse)
    assert result.values == [None, "Done"]
    assert result.verified is True
    assert fake_session.post_bodies[0]["action"] == {
        "name": "agentic_selector",
        "actions": [
            {
                "action": {"type": "click"},
                "selectors": {"tagName": {"value": "button"}},
            },
            {
                "action": {"type": "getText"},
                "selectors": {"dataTestId": {"value": "message"}},
                "nth_match": "2",
            },
        ],
        "fallback_operator_query": "Click the button and read the message",
        "fallback_agent_type": "operator",
        "fallback_speed": "standard",
        "verification_description": "The message is visible.",
        "verification_delay_ms": 500,
    }


@pytest.mark.asyncio
async def test_agentic_selector_batch_with_one_action_normalizes_value_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": '{"value":"Hello"}'}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.agentic_selector(
        actions=[{"action": {"type": "get_text"}, "selectors": {"id": "title"}}],
        fallback_operator_query="Read the title",
    )

    assert isinstance(result, AgenticSelectorBatchResponse)
    assert result.values == ["Hello"]
    assert result.verified is None


@pytest.mark.asyncio
async def test_agentic_selector_batch_with_one_mutation_returns_batch_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": '{"value":null}'}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.agentic_selector(
        actions=[{"action": {"type": "click"}, "selectors": {"id": "submit"}}],
        fallback_operator_query="Click submit",
    )

    assert isinstance(result, AgenticSelectorBatchResponse)
    assert result.values == [None]
    assert result.verified is None


@pytest.mark.asyncio
async def test_agentic_selector_rejects_mixed_and_empty_modes() -> None:
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    with pytest.raises(ValueError, match="either action and selectors"):
        await agent.agentic_selector(
            action={"type": "click"},
            selectors={"id": "button"},
            actions=[{"action": {"type": "click"}, "selectors": {"id": "button"}}],
            fallback_operator_query="Click",
        )

    with pytest.raises(ValueError, match="non-empty actions list"):
        await agent.agentic_selector(actions=[], fallback_operator_query="Click")


@pytest.mark.asyncio
async def test_save_pdf_file_dispatches_extension_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession(
        [
            {
                "status": "success",
                "data": '{"base64_content":"JVBERi0xLjQ=","name":"invoice.pdf","mime_type":"application/pdf","timestamp":"2026-06-22T00:00:00.000Z"}',
            }
        ]
    )
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )

    result = await agent.save_pdf_file()

    assert result.name == "invoice.pdf"
    assert result.mime_type == "application/pdf"
    assert result.base64_content == "JVBERi0xLjQ="
    assert "base64_content" not in result.model_dump()
    assert fake_session.post_bodies[0]["action"] == {"name": "save_pdf_file"}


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
    expected: dict[str, Any],
    method: str,
) -> None:
    fake_session = _FakeSession([{"status": "success", "data": '{"found":true}'}])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )
    if method == "agentic_selector":
        await agent.agentic_selector(
            action={"type": "click"},
            selectors=selectors,
            fallback_operator_query="Click Save",
        )
    else:
        await agent.wait_for_element(selectors=selectors, state="visible", timeout=1000)
    action = fake_session.post_bodies[0]["action"]
    if method == "agentic_selector":
        dispatched_selectors = action["actions"][0]["selectors"]
    else:
        dispatched_selectors = action["selectors"]
    assert dispatched_selectors == expected
    assert "selectorMode" not in dispatched_selectors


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
    fake_session = _FakeSession([])
    monkeypatch.setattr(
        "narada.environment.aiohttp.ClientSession", lambda: fake_session
    )
    agent = Agent(
        environment=RemoteBrowserEnvironment(
            browser_window_id="bw-1", api_key="test-key"
        )
    )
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
    assert fake_session.post_bodies == []
