<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/NaradaAI/narada-python-sdk/main/static/Narada-logo-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/NaradaAI/narada-python-sdk/main/static/Narada-logo.png">
  <img alt="NARADA AI Logo." src="https://raw.githubusercontent.com/NaradaAI/narada-python-sdk/main/static/Narada-logo.png" width="300">
</picture>
</p>

<h1 align="center">Computer Use for Agentic Process Automation!</h1>

<p align="center">
  <a href="https://narada.ai"><img src="https://img.shields.io/badge/Sign%20Up-Cloud-blue?logo=cloud" alt="Sign Up"></a>
  <a href="https://docs.narada.ai"><img src="https://img.shields.io/badge/Documentation-Docs-blue?logo=gitbook" alt="Documentation"></a>
  <a href="https://x.com/intent/user?screen_name=Narada_AI"><img src="https://img.shields.io/badge/Follow-Twitter-1DA1F2?logo=twitter&logoColor=white" alt="Twitter Follow"></a>
  <a href="https://www.linkedin.com/company/97417492/"><img src="https://img.shields.io/badge/Follow-LinkedIn-0077B5?logo=linkedin&logoColor=white" alt="LinkedIn Follow"></a>
</p>

The official Narada Python SDK that helps you launch browsers and run tasks with Narada UI agents.

## Installation

```bash
pip install narada
```

## Quick Start

**Important**: The first time Narada opens the automated browser, you will need to manually install the [Narada Enterprise extension](https://chromewebstore.google.com/detail/enterprise-narada-ai-assi/bhioaidlggjdkheaajakomifblpjmokn) and log in to your Narada account.

After installation and login, create a Narada API Key (see [this link](https://docs.narada.ai/documentation/authentication#api-key) for instructions) and set the following environment variable:

```bash
export NARADA_API_KEY=<YOUR KEY>
```

That's it. Now you can run the following code to create a browser environment and ask an
agent to download a file for you from arxiv:

```python
import asyncio

from narada import Agent, AgentKind, BrowserEnvironment


async def main() -> None:
    # Create the browser environment. It initializes lazily on the first action.
    env = BrowserEnvironment()
    agent = Agent(environment=env)
    mini_agent = Agent(environment=env, kind=AgentKind.OPERATOR_MINI)

    try:
        # Run a task in this browser environment.
        response = await agent.run(
            prompt='Search for "LLM Compiler" on Google and open the first arXiv paper on the results page, then open the PDF. Then download the PDF of the paper.',
            # Optionally generate a GIF of the agent's actions.
            generate_gif=True,
        )

        print("Response:", response.model_dump_json(indent=2))

        # Use the product's lower-cost tier when appropriate.
        mini_response = await mini_agent.run(prompt="Summarize the completed task.")
        print("Mini response:", mini_response.model_dump_json(indent=2))
    finally:
        await env.close()


if __name__ == "__main__":
    asyncio.run(main())
```

`AgentKind.OPERATOR_MINI` and `AgentKind.CORE_AGENT_MINI` select the lower-cost Mini variants of
their respective product agents. Named Agent Studio workflows continue to use their persisted Agent
steps.

This would then result in the following trajectory:

<p align="center">
  <a href="https://youtu.be/bpy-xnSeboY">
    <img src="https://i.imgur.com/TyEuD5d.gif" alt="File Download Example" width="600">
  </a>
</p>

You can use the SDK to launch browsers and run automated tasks using natural language instructions. For more examples and code samples, please explore the [`examples/`](examples/) folder in this repository.

## Acknowledge a completed run

If your organization uses zero data retention (ZDR), call `acknowledge` when
you have finished using the result. Download any files and complete follow-up
runs that use `previous_request_id` first. Acknowledgement expires the stored
result and its download links.

```python
result = await agent.run("Summarize today's alerts")
print(result.text)
if result.status in ("success", "error"):
    await agent.acknowledge(result.request_id)
```

If you passed `critic=...` to `run()`, the critic made a separate request
that can contain the original prompt, output, and action trace. Acknowledging
the main run leaves that request intact. Check the critic’s own status before
acknowledging it. The API returns HTTP 409 for `input-required`.

```python
critic = result.critic_result
if critic and critic.request_id and critic.status in ("success", "error"):
    await agent.acknowledge(critic.request_id)
```

Each acknowledgement has a 30-second timeout. To change it, pass a positive
number of seconds, as in `await agent.acknowledge(result.request_id, timeout=60)`.
If you catch `NaradaTimeoutError`, cleanup may already have succeeded. You can
safely retry the acknowledgement with the same request ID.

`run()` never acknowledges automatically. Organizations without ZDR keep their
usual retention.

## Operator Memory

Give a repeatable Operator or Operator Mini step a stable key. Use it on
standalone browser dispatches. Inherited execution traces and the `critic`
argument cannot be combined with Memory.

```python
result = await agent.run(
    "Open the booking details and read the current rates.",
    operator_memory_key="7c29b6b5-e094-4bd4-8d3a-376b01851d00",
)
if result.operator_memory and not result.operator_memory.usage_is_final:
    print("Usage may still change", result.request_id)
```

Keep one key per logical step. Eligible members of the same Narada organization
can reuse and update the policy with their own successfully completed runs.
DEV and PROD each have their own policies. Use a UUID or another unique key and
keep customer data out of the key. An organization administrator can clear the
policy with `DELETE /remote-dispatch/operator-memory/{memory_key}`. A future run
can learn it again.

Opting in retains an execution trace. The organization's retention settings
apply. Shared policies hold observation hints, so each run uses its own inputs.
An initial navigation can be followed by a learned browser step. The policy
does not save its URL. If the run has no verified control, Memory skips review.
A review may add a fixed charge and metered model usage. Exact reuse skips review.
Review uses the time left in `run()`. If the outcome is pending or unknown,
the successful Operator result is still available and usage may still change.
The usage flag concerns charges from that Memory attempt and does not change
ordinary Operator metering. Use `GET /remote-dispatch/responses/{requestId}` to
check again without starting another review. An interrupted finalization may
remain pending, and repeating the finalize request does not resume it.

## Text selectors

Use `text_content` with `agent.agentic_selector(...)` in both CPython and Pyodide.
No tag or search mode is required:

```python
await agent.agentic_selector(
    action={"type": "click"},
    selectors={"text_content": "Save"},
    fallback_operator_query="Click Save",
)
```

Text alone matches the innermost element containing it. For
`<button><span>Save</span></button>`, it targets the span. Add a tag to target the
containing button instead:

```python
await agent.agentic_selector(
    action={"type": "click"},
    selectors={"tag_name": "button", "text_content": "Save"},
    fallback_operator_query="Click the Save button",
)
```

`role`, `class_name`, and other attribute constraints can also combine with text.
ID, test ID, DOM path, and XPath keep their independent fallback priority; omit
them when text must determine the target. A missing or ambiguous match invokes
the configured Operator fallback.

`agent.wait_for_element(...)` accepts the same selector combinations. Pass Python
variables as ordinary string values, such as `{"text_content": worker_id}`.
Explicit empty or whitespace-only `text_content` raises `ValueError` before
sending a browser action, including when other fields are present. Omit the field
when you intend to match without a text constraint.

## Migration note

This version introduces a non-backward-compatible, agent-centered API:

- Create an execution target with an environment, such as `BrowserEnvironment`,
  `CloudBrowserEnvironment`, `RemoteBrowserEnvironment`, `LambdaEnvironment`, or
  `ControlRoom(...).worker(...)`.
- Create an `Agent(environment=env, kind=...)` and call `await agent.run(prompt=...)`.
- Browser actions such as `go_to_url`, `agentic_selector`, and sheet operations are now methods on
  `Agent`.
- Environments keep lifecycle/bookkeeping APIs such as `start()`, `close()`,
  `browser_window_id`, and `cloud_browser_session_id`.

## Control Room worker

`ControlRoom` connects to a self-hosted Control Room server and `.worker(name)` returns a
`ControlRoomWorkerEnvironment` that sends Operator, Productivity, saved GUI/Python agent runs, and
supported direct browser actions to one enrolled worker. The Python process does not launch Chrome;
the worker uses its current website tab.

```python
from narada import Agent, AgentKind, ControlRoom

control_room = ControlRoom(
    url="http://<control-room-host>:8768",
    api_key="<local Control Room SDK key>",
)
worker = control_room.worker("<worker name>")

result = await Agent(environment=worker).run("Summarize the page")
print(result.text)

answer = await Agent(
    environment=worker, kind=AgentKind.PRODUCTIVITY
).run("What is on the current page?")
print(answer.text)

agent = Agent(environment=worker)
print((await agent.get_url()).url)
await agent.go_to_url(url="https://example.com")
print(await agent.wait_for_element(
    selectors={"tag_name": "body"}, state="visible", timeout=5000
))
```

When omitted, `ControlRoom()` reads `NARADA_CONTROL_ROOM_URL` and `NARADA_CONTROL_ROOM_API_KEY`
(it never falls back to the cloud `NARADA_API_KEY`). The default `Agent` kind runs Operator.
`AgentKind.PRODUCTIVITY` runs MainAgent; pass `previous_request_id` from a completed Productivity
result to continue that SDK conversation on the same worker. Saved GUI and Python agents can be run
by name with `Agent(kind="/AgentName", environment=worker)`. They accept string, number, and boolean
`input_variables` and return their output variables as structured data. Direct SDK browser actions
support `get_url()`, `go_to_url()`, `close_tab()`, `get_full_html()`, `get_simplified_html()`,
`get_screenshot()`, `execute_javascript_on_page()`, `press_key()`, `wait_for_element()`, and
`agentic_selector()`. `wait_for_element()` supports visible and hidden states and returns `False`
when its timeout expires. A signed-in Control Room user can create their own local SDK key in
**Settings → Security**; see that installation's Python SDK access guide for setup.
By default, onprem `go_to_url()` updates the current tab; `new_tab=True` opens a
new active tab. `close_tab()` closes the current tab when another tab remains in
its window; closing the last tab returns an error so the worker stays connected.
Onprem Agentic Selector supports standard Operator fallback and GUI selector
actions except file selection. Operator Mini, other fallback speeds, and
selector verification are not supported yet.

## Features

- **Natural Language Control**: Send instructions in plain English to control browser actions
- **Parallel Execution**: Run multiple browser tasks simultaneously across different windows
- **Error Handling**: Built-in timeout handling and retry mechanisms
- **Action Recording**: Generate GIFs of agent actions for debugging and documentation
- **Async Support**: Full async/await support for efficient operations

## Key Capabilities

- **Web Search & Navigation**: Automatically search, click links, and navigate websites
- **Data Extraction**: Extract information from web pages using AI understanding
- **Form Interaction**: Fill out forms and interact with web elements
- **File Operations**: Download files and handle web-based documents
- **Vector Stores**: Discover managed Agent Studio stores or attach an Amazon Bedrock Knowledge Base
- **Multi-window Management**: Coordinate tasks across multiple browser instances

## Vector Stores

Attach a managed Agent Studio vector store to an agent run without copying its provider-side ID:

Managed vector-store paths are canonical and owner-qualified, using the format
`/owner@email.com/path/to/store`.

```python
env = BrowserEnvironment()
store = await env.vector_stores.get(
    path="/owner@example.com/Knowledge/Product documentation"
)
response = await Agent(environment=env, kind=AgentKind.PRODUCTIVITY).run(
    "Answer from the attached knowledge base and cite source filenames.",
    vector_stores=[store],
)
```

See the managed and external examples in
[`examples/04_extending_the_agent/`](examples/04_extending_the_agent/).

## Guardrails overrides

Pass a URL allowlist, URL blocklist, or no restrictions for one agent invocation, including its nested GUI workflows and critic:

```python
from narada import Guardrails

# Restrict the run to matching URLs:
response = await agent.run(
    "Run the workflow",
    guardrails=Guardrails(url_allowlist=["https://example.com/*"]),
)

# Or block matching URLs while allowing everything else:
response = await agent.run(
    "Run the workflow",
    guardrails=Guardrails(url_blocklist=["https://example.com/private/*"]),
)
```

`url_allowlist` and `url_blocklist` are mutually exclusive: specify at most one, or pass `Guardrails()` to clear any saved guardrails for the current invocation. Passing both non-empty lists raises a validation error.

Both desktop and Pyodide SDKs expose the same API. Omit `guardrails` or pass `None` to use each GUI workflow's saved settings. Built-in agents and workflows without saved settings default to no URL restrictions. Overrides never update the saved workflow. Saved Python workflows do not support overrides; direct deterministic actions are unchanged.

For browser-agent runs, the Narada Enterprise Chrome extension applies the policy to document navigations in the workflow's Chrome window. A regular Chrome Web Store installation is supported.

## Logging

The SDK logs through standard `logging` loggers named after its modules, such as
`narada.environment`, all under the `narada` logger. It installs no handlers and leaves levels and
propagation alone, so Narada records go wherever your application's logging configuration sends
them. Without any configuration, Python prints warnings and errors to stderr.

To print Narada logs as `[narada.<module>.<function>:<line>] <message>`, call `enable_logging`:

```python
import logging

import narada

narada.enable_logging(logging.DEBUG)
```

If your application configures logging itself, Narada records propagate to its handlers. Pass
`narada.LOG_FORMAT` to your formatter to use the same format there:

```python
logging.basicConfig(level=logging.INFO, format=narada.LOG_FORMAT)
logging.getLogger("narada").setLevel(logging.DEBUG)
```

Use one approach or the other: `enable_logging` adds its own handler, so combining it with root
handlers prints each Narada record twice.

### Time profiling

At `DEBUG` level, the SDK logs how long each high-level step took, such as launching Chrome,
connecting over CDP, waiting for the Narada extension, submitting an agent request, and waiting for
its result:

```text
[narada.environment._launch_browser_once:1515] Time profile: action=start phase=launch_chrome outcome=ok elapsed_ms=412
[narada.environment._initialize_launched_browser:1585] Time profile: action=start phase=connect_cdp attempt=1 outcome=ok elapsed_ms=96
[narada.environment._ensure_initialized:697] Time profile: action=start phase=total environment=BrowserEnvironment outcome=ok elapsed_ms=6184
[narada.environment._dispatch_request:1035] Time profile: action=agent_run phase=wait_for_completion request_id=... outcome=ok elapsed_ms=41230
```

`action` is the SDK operation (`start`, `agent_run`, `extension_action`, or `close`), `phase` is
the step within it, and `outcome` is `ok` or the name of the exception that ended the step. Each
record also carries these values as a `narada_time_profile` dictionary attribute for structured log
handlers.

## License

This project is licensed under the Apache 2.0 License.

## Support

For questions, issues, or support, please contact: support@narada.ai

## Citation

We appreciate it if you could cite Narada if you found it useful for your project.

```bibtex
@software{narada_ai2025,
  author = {Narada AI},
  title = {Narada AI: Agentic Process Automation for Enterprise},
  year = {2025},
  publisher = {GitHub},
  url = {https://github.com/NaradaAI/narada-python-sdk}
}
```

<div align="center">
Made with ❤️ in Berkeley, CA.
</div>
