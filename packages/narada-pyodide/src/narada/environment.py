import asyncio
import builtins
import inspect
import json
import logging
import mimetypes
import os
import time
import uuid
from abc import ABC
from dataclasses import dataclass
from http import HTTPStatus
from io import IOBase
from pathlib import Path
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Literal,
    Mapping,
    NotRequired,
    TypedDict,
    TypeGuard,
    TypeVar,
    cast,
    overload,
    override,
)
from urllib.parse import urlencode

from js import AbortController, setTimeout  # type: ignore
from narada_core.actions.models import (
    AgentUsage,
    CloseWindowRequest,
    ExtensionActionRequest,
    ExtensionActionResponse,
    HitlInputMetadata,
)
from narada_core.errors import (
    NaradaAgentTimeoutError_INTERNAL_DO_NOT_USE,
    NaradaError,
    NaradaTimeoutError,
    UserAbortedError,
)
from narada_core.models import (
    AgentKind,
    AgentSpeed,
    File,
    Guardrails,
    McpServer,
    ReasoningEffort,
    RemoteDispatchChatHistoryItem,
    Response,
    UserResourceCredentials,
    VectorStore,
    _connected_vector_store_to_wire,
    _guardrails_to_wire,
    _SdkConfig,
)
from narada_core.models import _RemoteDispatchPollResponse as _CorePollResponse
from packaging.version import Version
from pydantic import BaseModel
from pyodide.ffi import JsProxy, create_once_callable
from pyodide.http import pyfetch

from . import _trace
from ._logging import log_duration
from .google_drive import GoogleDriveClient
from .responses import OperatorMemoryOutcome
from .retry import pyfetch_with_retries
from .vector_stores import VectorStoreCatalog
from .version import __version__

# Magic variable injected by the frontend runtime that stores the IDs of the current runnables
# in the stack on the frontend.

logger = logging.getLogger(__name__)


class _RemoteDispatchPollResponse(_CorePollResponse):
    operatorMemory: NotRequired[dict[str, Any]]


def _parent_run_ids() -> list[str]:
    # `_narada_parent_run_ids` is a Pyodide `JsProxy` object injected by the frontend runtime.
    # Before we can use it as a regular Python list, we need to call `.to_py()` on it.
    return list(
        cast(
            JsProxy,
            _narada_parent_run_ids,  # noqa: F821  # pyright: ignore[reportUndefinedVariable]
        ).to_py()
    )


def _parent_request_id() -> str | None:
    parent_request_id = getattr(builtins, "_narada_request_id", None)
    if isinstance(parent_request_id, str):
        return parent_request_id
    parent_request_id = globals().get("_narada_request_id")
    return parent_request_id if isinstance(parent_request_id, str) else None


def _load_execution_trace_context_from_env() -> dict[str, Any] | None:
    raw = os.environ.get("NARADA_EXECUTION_TRACE_CONTEXT")
    if not raw:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("NARADA_EXECUTION_TRACE_CONTEXT must be a JSON object")
    return value


if TYPE_CHECKING:
    # Magic function injected by the frontend runtime to get the current user's ID token.
    async def _narada_get_id_token() -> str: ...

    _narada_request_id: str | None


_StructuredOutput = TypeVar("_StructuredOutput", bound=BaseModel)

_ResponseModel = TypeVar("_ResponseModel", bound=BaseModel)

# Optional remote-dispatch context. In frontend Pyodide runs, these are generated
# by prepare-code.ts; extension-action calls forward them so the parent request
# can report HITL input-required status.
_REMOTE_DISPATCH_REQUEST_ID_ENV_VAR = "NARADA_REMOTE_DISPATCH_REQUEST_ID"
_REMOTE_DISPATCH_API_KEY_ID_ENV_VAR = "NARADA_REMOTE_DISPATCH_API_KEY_ID"

type InputRequiredCallback = Callable[[HitlInputMetadata], Awaitable[None] | None]


class _InputVariableFileReference(TypedDict):
    source: Literal["remoteDispatchUpload"]
    id: str
    filename: str
    mimeType: str


type _JsonPrimitive = str | int | float | bool | None
type _InputVariableValue = (
    _JsonPrimitive
    | IOBase
    | list["_InputVariableValue"]
    | dict[str, "_InputVariableValue"]
)
type _NormalizedInputVariableValue = (
    _JsonPrimitive
    | _InputVariableFileReference
    | list["_NormalizedInputVariableValue"]
    | dict[str, "_NormalizedInputVariableValue"]
)
type _NormalizedInputVariables = dict[str, _NormalizedInputVariableValue]


async def _notify_input_required_callback(
    callback: InputRequiredCallback | None,
    response: _RemoteDispatchPollResponse,
    seen_input_ids: set[str],
) -> None:
    if callback is None or response.get("status") != "input-required":
        return

    hitl_input_metadata_data = response.get("hitlInputMetadata")
    if hitl_input_metadata_data is None:
        return

    hitl_input_metadata = HitlInputMetadata.model_validate(hitl_input_metadata_data)
    if hitl_input_metadata.input_id in seen_input_ids:
        return

    seen_input_ids.add(hitl_input_metadata.input_id)
    callback_result = callback(hitl_input_metadata)
    if inspect.isawaitable(callback_result):
        await callback_result


def _trace_agent_type(agent: AgentKind | str) -> str:
    match agent:
        case AgentKind.PRODUCTIVITY:
            return "generalist"
        case AgentKind.OPERATOR:
            return "operator"
        case AgentKind.OPERATOR_MINI:
            return "operatorMini"
        case AgentKind.CORE_AGENT:
            return "coreAgent"
        case AgentKind.CORE_AGENT_MINI:
            return "coreAgentMini"
        case _:
            return str(agent)


def _normalize_narada_env(env: str | None) -> Literal["prod", "dev", None]:
    if env is not None and env not in ("prod", "dev"):
        raise ValueError(f"Invalid environment: {env!r}")
    return cast(Literal["prod", "dev", None], env)


async def _build_auth_headers(
    *,
    api_key: str | None,
    user_id: str | None,
    env: Literal["prod", "dev", None],
) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}

    if api_key is not None:
        headers["x-api-key"] = api_key
        return headers

    if user_id is None or env is None:
        raise ValueError(
            "Either `api_key` or all of `user_id` and `env` must be provided"
        )

    headers["Authorization"] = f"Bearer {await _narada_get_id_token()}"
    headers["X-Narada-User-ID"] = user_id
    headers["X-Narada-Env"] = env
    remote_dispatch_api_key_id = os.environ.get(_REMOTE_DISPATCH_API_KEY_ID_ENV_VAR)
    if remote_dispatch_api_key_id:
        headers["x-api-key-id"] = remote_dispatch_api_key_id
    return headers


@dataclass
class SessionDownloadItem:
    """A file downloaded during a cloud browser session (file name, size, presigned GET URL)."""

    file_name: str
    size: int
    download_url: str


class Environment(ABC):
    vector_stores: VectorStoreCatalog
    google_drive: GoogleDriveClient

    _api_key: str | None
    _base_url: str
    _user_id: str | None
    _env: Literal["prod", "dev", None]
    _initialized: bool
    _init_lock: asyncio.Lock | None

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        user_id: str | None = None,
        env: Literal["prod", "dev", None] = None,
    ) -> None:
        api_key = api_key or os.environ.get("NARADA_API_KEY")
        user_id = user_id or os.environ.get("NARADA_USER_ID")
        env = _normalize_narada_env(env or os.environ.get("NARADA_ENV"))
        if api_key is None and (user_id is None or env is None):
            raise ValueError(
                "Either `api_key` or all of `user_id`, `user_id_token`, and `env` must be provided"
            )

        self._api_key = api_key
        self._base_url = base_url or os.getenv(
            "NARADA_API_BASE_URL", "https://api.narada.ai/fast/v2"
        )
        self._user_id = user_id
        self._env = env
        self.google_drive = GoogleDriveClient(
            base_url=self._base_url,
            get_auth_headers=self._get_auth_headers,
        )
        self.vector_stores = VectorStoreCatalog(
            base_url=self._base_url,
            get_auth_headers=self._get_auth_headers,
        )
        self._initialized = False
        self._init_lock = None

    @property
    def cloud_browser_session_id(self) -> str | None:
        """Cloud browser session backing this environment, if any.

        Remote dispatch includes this value so backend observability can link a client-mode run to
        an existing SDK-owned cloud browser. Plain local environments are not cloud-backed and
        return `None`; cloud-backed subclasses override this property with their session ID.
        """
        return None

    async def start(self) -> None:
        """Initializes the environment eagerly.

        Initialization is also performed lazily by `Agent.run()` and browser actions. Reusing the
        same environment instance reuses the initialized target.
        """
        await self._ensure_initialized()

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return

        if self._init_lock is None:
            self._init_lock = asyncio.Lock()

        async with self._init_lock:
            if self._initialized:
                return

            with log_duration(
                logger, "start", "total", environment=type(self).__name__
            ):
                if self._validates_sdk_config:
                    with log_duration(logger, "start", "validate_sdk_config"):
                        await self._validate_sdk_config()
                await self._initialize()
                self._initialized = True

    @property
    def _validates_sdk_config(self) -> bool:
        return True

    async def _initialize(self) -> None:
        pass

    async def close(self, *, timeout: int | None = None) -> None:
        with log_duration(logger, "close", "total", environment=type(self).__name__):
            await self._close_impl(timeout=timeout)

    async def _close_impl(self, *, timeout: int | None = None) -> None:
        pass

    @property
    def _dispatch_browser_window_id(self) -> str | None:
        return None

    async def _fetch_sdk_config(self) -> _SdkConfig | None:
        url = f"{self._base_url}/sdk/config"
        headers = await self._get_auth_headers()

        try:
            resp = await pyfetch(url, headers=headers)
            if not resp.ok:
                logger.warning(
                    "Failed to fetch SDK config: %s %s", resp.status, await resp.text()
                )
                return None

            return _SdkConfig.model_validate(await resp.json())
        except Exception as e:
            logger.warning("Failed to fetch SDK config: %s", e)
            return None

    async def _validate_sdk_config(self) -> None:
        config = await self._fetch_sdk_config()
        if config is None:
            return

        package_config = config.packages["narada-pyodide"]
        current_version = Version(__version__)
        min_required_version = Version(package_config.min_required_version)
        if current_version < min_required_version:
            raise RuntimeError(
                f"narada-pyodide<={__version__} is not supported. Please reload the page to "
                f"upgrade to version {package_config.min_required_version} or higher."
            )

    def _current_parent_run_ids(self) -> list[str] | None:
        """Returns the runnable stack to forward with SDK requests.

        Only requests targeting the current browser window should inherit the current runnable
        stack. Remote/cloud browser windows execute in a different frontend instance with an
        independent RunnableEngine, so forwarding parent run IDs would make that frontend treat the
        request as a child runnable of a stack frame it does not have.
        """
        return None

    def _current_parent_request_id(self) -> str | None:
        """Returns the remote-dispatch request that owns the current Python execution."""
        return _parent_request_id()

    async def _get_auth_headers(self) -> dict[str, str]:
        return await _build_auth_headers(
            api_key=self._api_key,
            user_id=self._user_id,
            env=self._env,
        )

    async def _upload_file_impl(self, *, file: IO[Any]) -> File:
        # Uploading file contents is not supported in the browser: the Pyodide runtime has no
        # access to the user's filesystem, so there is no reliable local file to upload. File
        # input variables that already reference an uploaded object (e.g. `agentStudioAttachment`
        # references) are plain dicts and pass through `_normalize_input_variables` unchanged
        # without reaching this path.
        raise NotImplementedError(
            "Uploading files is not supported in the browser environment"
        )

    async def _normalize_input_variables(
        self, *, input_variables: Mapping[str, Any]
    ) -> _NormalizedInputVariables:
        normalized: _NormalizedInputVariables = {}
        for key, value in input_variables.items():
            normalized[key] = await self._normalize_input_variables_value_impl(
                input_variable_value=value
            )
        return normalized

    async def _normalize_input_variables_value_impl(
        self, *, input_variable_value: Any
    ) -> _NormalizedInputVariableValue:
        if isinstance(input_variable_value, list):
            return [
                await self._normalize_input_variables_value_impl(
                    input_variable_value=item
                )
                for item in input_variable_value
            ]

        if self._is_uploadable_file(input_variable_value):
            return await self._upload_input_variable_file(
                input_variable_value=input_variable_value
            )

        if isinstance(input_variable_value, dict):
            normalized: dict[str, _NormalizedInputVariableValue] = {}
            for key, value in input_variable_value.items():
                normalized[key] = await self._normalize_input_variables_value_impl(
                    input_variable_value=value
                )
            return normalized

        return input_variable_value

    @staticmethod
    def _is_uploadable_file(value: Any) -> TypeGuard[IO[Any]]:
        # Keep runtime eligibility aligned with the existing file-upload transport.
        return isinstance(value, IOBase) and hasattr(value, "name")

    async def _upload_input_variable_file(
        self, *, input_variable_value: IO[Any]
    ) -> _InputVariableFileReference:
        filename = Path(input_variable_value.name).name
        uploaded_file = await self._upload_file_impl(file=input_variable_value)
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return {
            "source": "remoteDispatchUpload",
            "id": uploaded_file["key"],
            "filename": filename,
            "mimeType": mime_type,
        }

    @overload
    async def _dispatch_request(
        self,
        *,
        prompt: str,
        agent: AgentKind | str = AgentKind.OPERATOR,
        reasoning: ReasoningEffort | None = None,
        speed: AgentSpeed | None = None,
        guardrails: Guardrails | None = None,
        clear_chat: bool | None = None,
        generate_gif: bool | None = None,
        output_schema: None = None,
        previous_request_id: str | None = None,
        chat_history: list[RemoteDispatchChatHistoryItem] | None = None,
        additional_context: dict[str, str] | None = None,
        attachment: File | IO[Any] | None = None,
        time_zone: str = "America/Los_Angeles",
        user_resource_credentials: UserResourceCredentials | None = None,
        mcp_servers: list[McpServer] | None = None,
        vector_stores: list[VectorStore] | None = None,
        secret_variables: dict[str, str] | None = None,
        input_variables: Mapping[str, Any] | None = None,
        critic_context: dict[str, Any] | None = None,
        callback_url: str | None = None,
        callback_secret: str | None = None,
        callback_headers: dict[str, Any] | None = None,
        on_input_required: InputRequiredCallback | None = None,
        require_execution_trace: bool = False,
        operator_memory_key: str | None = None,
        timeout: int = 1000,
    ) -> Response[None]: ...

    @overload
    async def _dispatch_request(
        self,
        *,
        prompt: str,
        agent: AgentKind | str = AgentKind.OPERATOR,
        reasoning: ReasoningEffort | None = None,
        speed: AgentSpeed | None = None,
        guardrails: Guardrails | None = None,
        clear_chat: bool | None = None,
        generate_gif: bool | None = None,
        output_schema: type[_StructuredOutput],
        previous_request_id: str | None = None,
        chat_history: list[RemoteDispatchChatHistoryItem] | None = None,
        additional_context: dict[str, str] | None = None,
        attachment: File | IO[Any] | None = None,
        time_zone: str = "America/Los_Angeles",
        user_resource_credentials: UserResourceCredentials | None = None,
        mcp_servers: list[McpServer] | None = None,
        vector_stores: list[VectorStore] | None = None,
        secret_variables: dict[str, str] | None = None,
        input_variables: Mapping[str, Any] | None = None,
        critic_context: dict[str, Any] | None = None,
        callback_url: str | None = None,
        callback_secret: str | None = None,
        callback_headers: dict[str, Any] | None = None,
        on_input_required: InputRequiredCallback | None = None,
        require_execution_trace: bool = False,
        operator_memory_key: str | None = None,
        timeout: int = 1000,
    ) -> Response[_StructuredOutput]: ...

    async def _dispatch_request(
        self,
        *,
        prompt: str,
        agent: AgentKind | str = AgentKind.OPERATOR,
        reasoning: ReasoningEffort | None = None,
        speed: AgentSpeed | None = None,
        guardrails: Guardrails | None = None,
        clear_chat: bool | None = None,
        generate_gif: bool | None = None,
        output_schema: type[BaseModel] | None = None,
        previous_request_id: str | None = None,
        chat_history: list[RemoteDispatchChatHistoryItem] | None = None,
        additional_context: dict[str, str] | None = None,
        attachment: File | IO[Any] | None = None,
        time_zone: str = "America/Los_Angeles",
        user_resource_credentials: UserResourceCredentials | None = None,
        mcp_servers: list[McpServer] | None = None,
        vector_stores: list[VectorStore] | None = None,
        secret_variables: dict[str, str] | None = None,
        input_variables: Mapping[str, Any] | None = None,
        critic_context: dict[str, Any] | None = None,
        callback_url: str | None = None,
        callback_secret: str | None = None,
        callback_headers: dict[str, Any] | None = None,
        on_input_required: InputRequiredCallback | None = None,
        require_execution_trace: bool = False,
        operator_memory_key: str | None = None,
        timeout: int = 1000,
    ) -> Response:
        """Low-level API for invoking an agent in the Narada extension side panel chat.

        The higher-level `Agent.run` method should be preferred for most use cases.
        """
        serialized_guardrails = (
            None if guardrails is None else _guardrails_to_wire(guardrails)
        )
        await self._ensure_initialized()

        # Trace instrumentation: the entire method body is wrapped so that any
        # exit (successful return, timeout, or non-timeout failure) produces a
        # ``subAgentCall`` trace event with matching status. See `_trace.py`.
        trace_start_ms = _trace.now_ms()
        agent_type_str = _trace_agent_type(agent)

        deadline = time.monotonic() + timeout

        headers = await self._get_auth_headers()

        agent_prefix = (
            agent.prompt_prefix() if isinstance(agent, AgentKind) else f"{agent} "
        )
        body: dict[str, Any] = {
            "prompt": agent_prefix + prompt,
            "timeZone": time_zone,
        }
        if operator_memory_key is not None:
            body["operatorMemoryKey"] = operator_memory_key
            require_execution_trace = True
        browser_window_id = self._dispatch_browser_window_id
        if browser_window_id is not None:
            body["browserWindowId"] = browser_window_id
        parent_run_ids = self._current_parent_run_ids()
        if parent_run_ids:
            body["parentRunIds"] = parent_run_ids
        parent_request_id = self._current_parent_request_id()
        if parent_request_id is not None:
            body["parentRequestId"] = parent_request_id
        if require_execution_trace:
            body["requireExecutionTrace"] = True
        execution_trace_context = _load_execution_trace_context_from_env()
        if execution_trace_context is not None:
            body["executionTraceContext"] = execution_trace_context
        cloud_browser_session_id = self.cloud_browser_session_id
        if cloud_browser_session_id is not None:
            body["cloudBrowserSessionId"] = cloud_browser_session_id
        if serialized_guardrails is not None:
            body["guardrails"] = serialized_guardrails
        if clear_chat is not None:
            body["clearChat"] = clear_chat
        if generate_gif is not None:
            body["saveScreenshots"] = generate_gif
        if output_schema is not None:
            body["responseFormat"] = {
                "type": "jsonSchema",
                "jsonSchema": output_schema.model_json_schema(),
            }
        if previous_request_id is not None:
            body["previousRequestId"] = previous_request_id
        if chat_history is not None:
            body["chatHistory"] = chat_history
        if additional_context is not None:
            body["additionalContext"] = additional_context
        if attachment is not None:
            if hasattr(attachment, "read") and hasattr(attachment, "name"):
                body["attachment"] = await self._upload_file_impl(file=attachment)
            else:
                body["attachment"] = attachment
        if user_resource_credentials is not None:
            body["userResourceCredentials"] = user_resource_credentials
        if mcp_servers is not None:
            body["mcpServers"] = [
                server.model_dump(mode="json") for server in mcp_servers
            ]
        if vector_stores is not None:
            body["vectorStores"] = [
                _connected_vector_store_to_wire(vector_store)
                for vector_store in vector_stores
            ]
        if secret_variables is not None:
            body["secretVariables"] = secret_variables
        if input_variables is not None:
            body["inputVariables"] = await self._normalize_input_variables(
                input_variables=input_variables
            )
        if critic_context is not None:
            body["criticContext"] = critic_context
        if callback_url is not None:
            body["callbackUrl"] = callback_url
        if callback_secret is not None:
            body["callbackSecret"] = callback_secret
        if callback_headers is not None:
            body["callbackHeaders"] = callback_headers
        if reasoning is not None:
            body["reasoningMode"] = reasoning.value
        if speed is not None:
            body["speed"] = speed.value

        try:
            seen_input_ids: set[str] = set()
            controller = AbortController.new()
            signal = controller.signal

            setTimeout(create_once_callable(controller.abort), timeout * 1000)
            with log_duration(logger, "agent_run", "submit"):
                fetch_response = await pyfetch(
                    f"{self._base_url}/remote-dispatch",
                    method="POST",
                    headers=headers,
                    body=json.dumps(body),
                    signal=signal,
                )

                if not fetch_response.ok:
                    status = fetch_response.status
                    text = await fetch_response.text()
                    raise NaradaError(f"Failed to dispatch request: {status} {text}")

                request_id = (await fetch_response.json())["requestId"]

            with log_duration(
                logger, "agent_run", "wait_for_completion", request_id=request_id
            ):
                while (now := time.monotonic()) < deadline:
                    abort_controller = AbortController.new()
                    signal = abort_controller.signal

                    setTimeout(
                        create_once_callable(abort_controller.abort),
                        (deadline - now) * 1000,
                    )
                    fetch_response = await pyfetch_with_retries(
                        f"{self._base_url}/remote-dispatch/responses/{request_id}",
                        headers=headers,
                        signal=signal,
                        retry_deadline=deadline,
                    )

                    if not fetch_response.ok:
                        status = fetch_response.status
                        text = await fetch_response.text()
                        raise NaradaError(
                            f"Failed to poll for response: {status} {text}"
                        )

                    response: _RemoteDispatchPollResponse = await fetch_response.json()
                    response["requestId"] = request_id

                    if response["completedAt"] is None:
                        await _notify_input_required_callback(
                            on_input_required,
                            response,
                            seen_input_ids,
                        )
                        # Poll every 3 seconds.
                        await asyncio.sleep(3)
                        continue

                    response_content = response["response"]
                    if response_content is not None:
                        # Populate the `structuredOutput` field. This is a client-side field
                        # that's not directly returned by the API.
                        output_data = response_content.get("output")
                        if (
                            output_schema is not None
                            and output_data is not None
                            and output_data.get("type") == "structured"
                        ):
                            response_content["structuredOutput"] = (
                                output_schema.model_validate(output_data["content"])
                            )
                        else:
                            response_content["structuredOutput"] = None

                    trace_status = cast(_trace.SubAgentCallStatus, response["status"])
                    trace_error: str | None = (
                        response_content.get("text")
                        if response["status"] == "error"
                        and response_content is not None
                        else None
                    )
                    trace_text: str | None = (
                        response_content.get("text")
                        if response["status"] in ("success", "input-required")
                        and response_content is not None
                        else None
                    )
                    _trace.emit_sub_agent_call(
                        ts_start=trace_start_ms,
                        agent_type=agent_type_str,
                        prompt=prompt,
                        status=trace_status,
                        request_id=request_id,
                        text=trace_text,
                        error_message=trace_error,
                        action_trace_raw=(
                            response_content.get("actionTrace")
                            if response_content is not None
                            else None
                        ),
                        execution_trace_context=(
                            response_content.get("executionTraceContext")
                            if response_content is not None
                            else None
                        ),
                    )
                    if operator_memory_key is not None:
                        if response["status"] == "success":
                            await self._finalize_operator_memory(
                                response, headers=headers, deadline=deadline
                            )
                        else:
                            response["operatorMemory"] = {
                                "outcome": "skipped",
                                "usageIsFinal": True,
                            }
                    return cast(Response, response)
                else:
                    raise NaradaAgentTimeoutError_INTERNAL_DO_NOT_USE(timeout)

        except NaradaAgentTimeoutError_INTERNAL_DO_NOT_USE:
            _trace.emit_sub_agent_call(
                ts_start=trace_start_ms,
                agent_type=agent_type_str,
                prompt=prompt,
                status="timeout",
                error_message=f"Timed out after {timeout}s",
            )
            raise
        except asyncio.TimeoutError:
            _trace.emit_sub_agent_call(
                ts_start=trace_start_ms,
                agent_type=agent_type_str,
                prompt=prompt,
                status="timeout",
                error_message=f"Timed out after {timeout}s",
            )
            raise NaradaAgentTimeoutError_INTERNAL_DO_NOT_USE(timeout)
        except Exception as err:
            _trace.emit_sub_agent_call(
                ts_start=trace_start_ms,
                agent_type=agent_type_str,
                prompt=prompt,
                status="error",
                error_message=str(err),
            )
            raise

    async def _finalize_operator_memory(
        self,
        response: _RemoteDispatchPollResponse,
        *,
        headers: dict[str, str],
        deadline: float,
    ) -> None:
        request_id = response["requestId"]
        controller = AbortController.new()
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            async with asyncio.timeout(remaining):
                result = await pyfetch(
                    f"{self._base_url}/remote-dispatch/responses/{request_id}"
                    "/operator-memory/finalize",
                    method="POST",
                    headers=headers,
                    signal=controller.signal,
                )
                if not result.ok:
                    raise NaradaError(
                        f"Memory finalization returned HTTP {result.status}"
                    )
                receipt = await result.json()
            outcome = OperatorMemoryOutcome.model_validate(receipt)
            if receipt.get("usage") is not None:
                usage = AgentUsage.model_validate(receipt["usage"])
                response["usage"] = {"actions": usage.actions, "credits": usage.credits}
            else:
                outcome.usage_is_final = False
            response["operatorMemory"] = outcome.model_dump(by_alias=True)
        except UserAbortedError:
            raise
        except Exception as error:
            response["operatorMemory"] = {"outcome": "unknown", "usageIsFinal": False}
            logger.warning(
                "Operator Memory finalization for request %s is uncertain (%s)",
                request_id,
                type(error).__name__,
            )
        finally:
            controller.abort()

    @overload
    async def _run_extension_action(
        self,
        request: ExtensionActionRequest,
        response_model: None = None,
        *,
        timeout: int | None = None,
    ) -> None: ...

    @overload
    async def _run_extension_action(
        self,
        request: ExtensionActionRequest,
        response_model: type[_ResponseModel],
        *,
        timeout: int | None = None,
    ) -> _ResponseModel: ...

    async def _run_extension_action(
        self,
        request: ExtensionActionRequest,
        response_model: type[_ResponseModel] | None = None,
        *,
        timeout: int | None = None,
    ) -> _ResponseModel | None:
        await self._ensure_initialized()
        browser_window_id = self._dispatch_browser_window_id
        if browser_window_id is None:
            raise NaradaError(
                f"{type(self).__name__} does not support browser extension actions"
            )

        # Trace instrumentation: every exit path emits an ``extensionAction``
        # trace event with a status matching the outcome. See `_trace.py`.
        trace_start_ms = _trace.now_ms()
        action_execution_id = f"action_{uuid.uuid4().hex}"

        try:
            headers = await self._get_auth_headers()

            body = {
                "action": request.model_dump(),
                "actionExecutionId": action_execution_id,
                "browserWindowId": browser_window_id,
            }
            remote_dispatch_request_id = os.environ.get(
                _REMOTE_DISPATCH_REQUEST_ID_ENV_VAR
            )
            remote_dispatch_api_key_id = os.environ.get(
                _REMOTE_DISPATCH_API_KEY_ID_ENV_VAR
            )
            if remote_dispatch_api_key_id is not None:
                body["apiKeyId"] = remote_dispatch_api_key_id
            parent_run_ids = self._current_parent_run_ids()
            if parent_run_ids:
                body["parentRunIds"] = parent_run_ids
            # The env-injected remote-dispatch request id identifies the request the
            # external caller is polling (and that the frontend status reporter
            # targets), so it must take precedence over the builtins parent request
            # id, which for nested runs is a separate observability dispatch id.
            request_id_for_action = (
                remote_dispatch_request_id or self._current_parent_request_id()
            )
            if request_id_for_action is not None:
                body["requestId"] = request_id_for_action
            if timeout is not None:
                body["timeout"] = timeout

            with log_duration(logger, "extension_action", request.name):
                fetch_response = await pyfetch(
                    f"{self._base_url}/extension-actions",
                    method="POST",
                    headers=headers,
                    body=json.dumps(body),
                    # Don't specify `timeout` here as the (soft) timeout is handled by the server.
                )

                if fetch_response.status == HTTPStatus.GATEWAY_TIMEOUT:
                    raise NaradaTimeoutError
                elif not fetch_response.ok:
                    status = fetch_response.status
                    text = await fetch_response.text()
                    raise NaradaError(
                        f"Failed to run extension action: {status} {text}"
                    )

                resp_json = await fetch_response.json()

                response = ExtensionActionResponse.model_validate(resp_json)
                workflow_trace = getattr(response, "workflowTrace", None)
                if workflow_trace is not None:
                    _trace.emit_sub_workflow(workflow_trace=workflow_trace)
                if response.status == "error":
                    raise NaradaError(response.error)
                if response.status == "aborted":
                    raise UserAbortedError

            if response_model is None:
                _trace.emit_extension_action(
                    ts_start=trace_start_ms,
                    action_execution_id=action_execution_id,
                    request=request,
                    status="success",
                )
                return None

            assert response.data is not None
            parsed_response = response_model.model_validate_json(response.data)
            _trace.emit_extension_action(
                ts_start=trace_start_ms,
                action_execution_id=action_execution_id,
                request=request,
                status="success",
                response=parsed_response,
            )
            return parsed_response

        except NaradaTimeoutError:
            _trace.emit_extension_action(
                ts_start=trace_start_ms,
                action_execution_id=action_execution_id,
                request=request,
                status="timeout",
                error_message="Extension action timed out",
            )
            raise
        except Exception as err:
            _trace.emit_extension_action(
                ts_start=trace_start_ms,
                action_execution_id=action_execution_id,
                request=request,
                status="error",
                error_message=str(err),
            )
            raise


class BaseBrowserEnvironment(Environment):
    _browser_window_id: str | None

    def __init__(
        self,
        *,
        api_key: str | None = None,
        user_id: str | None = None,
        env: Literal["prod", "dev", None] = None,
        browser_window_id: str | None = None,
        initialized: bool = False,
    ) -> None:
        super().__init__(
            api_key=api_key,
            user_id=user_id,
            env=env,
        )
        self._browser_window_id = browser_window_id
        self._initialized = initialized

    @property
    def browser_window_id(self) -> str:
        if self._browser_window_id is None:
            raise RuntimeError(
                "Browser environment is not initialized yet. Call `await env.start()` "
                "or run an agent action first."
            )
        return self._browser_window_id

    @property
    def _dispatch_browser_window_id(self) -> str | None:
        return self.browser_window_id

    def _mark_browser_window_closed(self) -> None:
        self._browser_window_id = None

    async def _close_browser_window(self, *, timeout: int | None = None) -> None:
        """Gracefully closes the current browser window."""
        if self._browser_window_id is None:
            return

        await self._run_extension_action(CloseWindowRequest(), timeout=timeout)
        self._mark_browser_window_closed()


class BrowserEnvironment(BaseBrowserEnvironment):
    def __init__(
        self,
        *,
        api_key: str | None = None,
        user_id: str | None = None,
        env: Literal["prod", "dev", None] = None,
        browser_window_id: str | None = None,
    ) -> None:
        super().__init__(
            api_key=api_key,
            user_id=user_id,
            env=env,
            browser_window_id=browser_window_id
            or os.environ["NARADA_BROWSER_WINDOW_ID"],
        )

    def __str__(self) -> str:
        return f"BrowserEnvironment(browser_window_id={self.browser_window_id})"

    @override
    def _current_parent_run_ids(self) -> list[str] | None:
        return _parent_run_ids()

    @override
    async def _close_impl(self, *, timeout: int | None = None) -> None:
        await self._close_browser_window(timeout=timeout)


class RemoteBrowserEnvironment(BaseBrowserEnvironment):
    def __init__(
        self,
        *,
        browser_window_id: str,
        cloud_browser_session_id: str | None = None,
        api_key: str | None = None,
        user_id: str | None = None,
        env: Literal["prod", "dev", None] = None,
    ) -> None:
        super().__init__(
            api_key=api_key,
            user_id=user_id,
            env=env,
            browser_window_id=browser_window_id,
            initialized=True,
        )
        self._cloud_browser_session_id = cloud_browser_session_id

    @property
    def _validates_sdk_config(self) -> bool:
        return False

    @property
    def cloud_browser_session_id(self) -> str | None:
        return self._cloud_browser_session_id

    @override
    async def _close_impl(self, *, timeout: int | None = None) -> None:
        """Closes the browser environment or stops the backing cloud session."""
        if self._cloud_browser_session_id is None:
            return await self._close_browser_window(timeout=timeout)

        await _stop_cloud_browser_session(
            base_url=self._base_url,
            auth_headers=await self._get_auth_headers(),
            session_id=self._cloud_browser_session_id,
            timeout=timeout,
        )

    async def get_downloaded_files(self) -> list[SessionDownloadItem]:
        """Return files downloaded during this cloud browser session (file name, size, presigned GET URL per file)."""
        if self._cloud_browser_session_id is None:
            raise ValueError(
                "Cloud browser session ID is required to get downloaded files"
            )

        return await _get_cloud_browser_downloads(
            base_url=self._base_url,
            auth_headers=await self._get_auth_headers(),
            session_id=self._cloud_browser_session_id,
        )

    def __str__(self) -> str:
        return f"RemoteBrowserEnvironment(browser_window_id={self.browser_window_id})"


class CloudBrowserEnvironment(BaseBrowserEnvironment):
    def __init__(
        self,
        *,
        session_name: str | None = None,
        session_timeout: int | None = None,
        browser_type: Literal["standard", "stealth"] = "standard",
        api_key: str | None = None,
        user_id: str | None = None,
        env: Literal["prod", "dev", None] = None,
    ) -> None:
        super().__init__(
            api_key=api_key,
            user_id=user_id,
            env=env,
        )
        if browser_type not in ("standard", "stealth"):
            raise ValueError("Unsupported cloud browser type")
        self._browser_type = browser_type
        self._session_name = session_name
        self._session_timeout = session_timeout
        self._session_id: str | None = None

    @property
    def cloud_browser_session_id(self) -> str:
        if self._session_id is None:
            raise RuntimeError(
                "Cloud browser environment is not initialized yet. Call `await env.start()` "
                "or run an agent action first."
            )
        return self._session_id

    async def _initialize(self) -> None:
        with log_duration(logger, "start", "create_session"):
            response_data = await _create_and_initialize_cloud_browser_session(
                base_url=self._base_url,
                auth_headers=await self._get_auth_headers(),
                session_name=self._session_name,
                session_timeout=self._session_timeout,
                require_extension=True,
                browser_type=self._browser_type,
            )
        self._browser_window_id = response_data["browser_window_id"]
        self._session_id = response_data["session_id"]

    @override
    async def _close_impl(self, *, timeout: int | None = None) -> None:
        """Stops the cloud browser session."""
        if self._session_id is not None:
            await _stop_cloud_browser_session(
                base_url=self._base_url,
                auth_headers=await self._get_auth_headers(),
                session_id=self._session_id,
                timeout=timeout,
            )

    async def get_downloaded_files(self) -> list[SessionDownloadItem]:
        """Return files downloaded during this cloud browser session (file name, size, presigned GET URL per file)."""
        return await _get_cloud_browser_downloads(
            base_url=self._base_url,
            auth_headers=await self._get_auth_headers(),
            session_id=self.cloud_browser_session_id,
        )

    def __str__(self) -> str:
        return (
            "CloudBrowserEnvironment("
            f"cloud_browser_session_id={self._session_id}, "
            f"browser_window_id={self.browser_window_id}"
            ")"
        )


class LambdaEnvironment(Environment):
    """Cloud execution environment without browser actions."""

    def __init__(
        self,
        *,
        session_name: str | None = None,
        session_timeout: int | None = None,
        api_key: str | None = None,
        user_id: str | None = None,
        env: Literal["prod", "dev", None] = None,
    ) -> None:
        super().__init__(api_key=api_key, user_id=user_id, env=env)
        self._session_name = session_name
        self._session_timeout = session_timeout
        self._session_id: str | None = None
        self._browser_window_id: str | None = None

    @property
    def session_id(self) -> str:
        if self._session_id is None:
            raise RuntimeError(
                "Lambda environment is not initialized yet. Call `await env.start()` "
                "or run an agent first."
            )
        return self._session_id

    @property
    def cloud_browser_session_id(self) -> str | None:
        return self._session_id

    @property
    def _dispatch_browser_window_id(self) -> str | None:
        return self._browser_window_id

    async def _initialize(self) -> None:
        with log_duration(logger, "start", "create_session"):
            response_data = await _create_and_initialize_cloud_browser_session(
                base_url=self._base_url,
                auth_headers=await self._get_auth_headers(),
                session_name=self._session_name,
                session_timeout=self._session_timeout,
                require_extension=False,
            )
        self._browser_window_id = response_data["browser_window_id"]
        self._session_id = response_data["session_id"]

    async def _close_impl(self, *, timeout: int | None = None) -> None:
        if self._session_id is not None:
            await _stop_cloud_browser_session(
                base_url=self._base_url,
                auth_headers=await self._get_auth_headers(),
                session_id=self._session_id,
                timeout=timeout,
            )

    async def get_downloaded_files(self) -> list[SessionDownloadItem]:
        """Return files downloaded during this lambda session (file name, size, presigned GET URL per file)."""
        return await _get_cloud_browser_downloads(
            base_url=self._base_url,
            auth_headers=await self._get_auth_headers(),
            session_id=self.session_id,
        )


async def _create_and_initialize_cloud_browser_session(
    *,
    base_url: str,
    auth_headers: dict[str, str],
    session_name: str | None,
    session_timeout: int | None,
    require_extension: bool,
    browser_type: Literal["standard", "stealth"] = "standard",
) -> dict[str, Any]:
    endpoint_url = (
        f"{base_url}/cloud-browser/create-and-initialize-cloud-browser-session"
    )
    request_body: dict[str, Any] = {
        "session_name": session_name,
        "session_timeout": session_timeout,
        "require_extension": require_extension,
    }
    if browser_type != "standard":
        request_body["browser_type"] = browser_type
    initiator_remote_dispatch_request_id = os.environ.get(
        "NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID", ""
    ).strip()
    if not initiator_remote_dispatch_request_id:
        raise ValueError("NARADA_INITIATOR_REMOTE_DISPATCH_REQUEST_ID is required")
    request_body["initiator_remote_dispatch_request_id"] = (
        initiator_remote_dispatch_request_id
    )

    response = None
    max_attempts = 3
    retry_backoff_seconds = (2.0, 4.0, 0.0)  # no wait after last attempt
    for attempt in range(max_attempts):
        # Due to unknown network issues, sometimes create-and-initialize-cloud-browser-session API call fails.
        try:
            response = await pyfetch(
                endpoint_url,
                method="POST",
                headers={**auth_headers, "Prefer": "respond-async"},
                body=json.dumps(request_body),
            )
            if response.ok:
                break
        except Exception:
            await asyncio.sleep(retry_backoff_seconds[attempt])
            continue

    if response is None or not response.ok:
        resp_status = response.status if response is not None else "unknown status"
        resp_text = await response.text() if response is not None else "unknown error"
        raise RuntimeError(
            "Failed to create and initialize cloud browser session after 3 attempts with backoff: "
            f"{resp_status}: {resp_text}\n"
            f"Endpoint URL: {endpoint_url}"
        )

    result = await response.json()
    if result.get("status") == "starting":
        reserved_session_id = result["session_id"]
        try:
            poll_delay = 1
            async with asyncio.timeout(660):
                while result.get("status") == "starting":
                    await asyncio.sleep(poll_delay)
                    try:
                        async with asyncio.timeout(30):
                            status_response = await pyfetch(
                                _build_cloud_browser_url(
                                    base_url,
                                    "/cloud-browser/session-connection",
                                    params={"session_id": reserved_session_id},
                                ),
                                headers=auth_headers,
                            )
                    except (OSError, TimeoutError):
                        # A backend restart must keep polling the acknowledged reservation.
                        poll_delay = min(poll_delay * 2, 5)
                        continue
                    if status_response.status >= 500 or status_response.status in (
                        408,
                        429,
                    ):
                        poll_delay = min(poll_delay * 2, 5)
                        continue
                    if not status_response.ok:
                        raise RuntimeError(
                            "Could not read cloud browser startup status"
                        )
                    next_status = await status_response.json()
                    if next_status.get("session_id") != reserved_session_id:
                        raise RuntimeError(
                            "Cloud browser startup returned a different session"
                        )
                    result = next_status
                    poll_delay = 1
                if result.get("status") == "failed":
                    raise RuntimeError("Cloud browser startup failed")
        except BaseException:
            await asyncio.shield(
                _stop_cloud_browser_session(
                    base_url=base_url,
                    auth_headers=auth_headers,
                    session_id=reserved_session_id,
                    status="failed",
                )
            )
            raise
    return result


def _build_cloud_browser_url(
    base_url: str, path: str, *, params: dict[str, str] | None = None
) -> str:
    if not params:
        return f"{base_url}{path}"
    return f"{base_url}{path}?{urlencode(params)}"


async def _fetch_presigned_download_url(
    *,
    base_url: str,
    auth_headers: dict[str, str],
    session_id: str,
    key: str,
) -> str:
    fetch_response = await pyfetch_with_retries(
        _build_cloud_browser_url(
            base_url,
            "/cloud-browser/replay/download-url",
            params={"session_id": session_id, "key": key},
        ),
        headers=auth_headers,
    )
    if not fetch_response.ok:
        raise NaradaError(
            "Failed to fetch cloud browser download URL: "
            f"{fetch_response.status} {await fetch_response.text()}"
        )
    data = await fetch_response.json()
    return data["presigned_url"]


async def _get_cloud_browser_downloads(
    *,
    base_url: str,
    auth_headers: dict[str, str],
    session_id: str,
) -> list[SessionDownloadItem]:
    fetch_response = await pyfetch_with_retries(
        _build_cloud_browser_url(
            base_url,
            "/cloud-browser/replay/downloads",
            params={"session_id": session_id},
        ),
        headers=auth_headers,
    )
    if not fetch_response.ok:
        raise NaradaError(
            "Failed to fetch cloud browser downloads: "
            f"{fetch_response.status} {await fetch_response.text()}"
        )

    data = await fetch_response.json()
    files = data.get("downloaded_files") or []
    if not files:
        return []

    presigned_urls = await asyncio.gather(
        *[
            _fetch_presigned_download_url(
                base_url=base_url,
                auth_headers=auth_headers,
                session_id=session_id,
                key=item["key"],
            )
            for item in files
        ]
    )
    return [
        SessionDownloadItem(
            file_name=item["file_name"],
            size=item["size"],
            download_url=presigned_urls[index],
        )
        for index, item in enumerate(files)
    ]


async def _stop_cloud_browser_session(
    *,
    base_url: str,
    auth_headers: dict[str, str],
    session_id: str,
    timeout: int | None = None,
    status: str | None = None,
) -> None:
    try:
        fetch_response = await pyfetch(
            f"{base_url}/cloud-browser/stop-cloud-browser-session",
            method="POST",
            headers={**auth_headers, "Content-Type": "application/json"},
            body=json.dumps(
                {"session_id": session_id, **({"status": status} if status else {})}
            ),
        )
        if not fetch_response.ok:
            logger.warning(
                "Failed to stop session %s: %s", session_id, fetch_response.status
            )
            return

        response_data = await fetch_response.json()
        if not response_data.get("success"):
            logger.warning(
                "Failed to stop session %s: %s",
                session_id,
                response_data.get("message"),
            )
    except Exception as e:
        logger.warning("Error calling stop session endpoint: %s", e)
