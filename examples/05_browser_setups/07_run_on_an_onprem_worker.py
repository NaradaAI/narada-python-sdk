import asyncio
import os

from narada import Agent, AgentKind, BrowserWorkerEnvironment


async def main() -> None:
    control_room = BrowserWorkerEnvironment(
        worker_name=os.environ["NARADA_WORKER_NAME"],
        api_key=os.environ["NARADA_API_KEY"],
        base_url="http://127.0.0.1:8768",
    )
    agent = Agent(environment=control_room, kind=AgentKind.PRODUCTIVITY)

    current_url = (await agent.get_url()).url
    print(f"get_url: {current_url}", flush=True)

    await agent.go_to_url(url="https://example.com/", new_tab=True)
    print("go_to_url: opened Example Domain in a new tab", flush=True)

    found = await agent.wait_for_element(
        selectors={"tag_name": "body"}, state="visible", timeout=5000
    )
    if not found:
        raise RuntimeError("wait_for_element did not find the page body")
    print("wait_for_element: page body is visible", flush=True)

    full_html = await agent.get_full_html()
    print(f"get_full_html: {len(full_html.html)} characters", flush=True)

    simplified_html = await agent.get_simplified_html()
    print(f"get_simplified_html: {len(simplified_html.html)} characters", flush=True)

    title = await agent.execute_javascript_on_page(code="document.title")
    print(f"execute_javascript_on_page: title={title!r}", flush=True)

    selected = await agent.agentic_selector(
        action={"type": "get_text"},
        selectors={"tag_name": "body"},
        fallback_operator_query="Read the page text",
    )
    print(f"agentic_selector: {selected.value!r}", flush=True)

    screenshot = await agent.get_screenshot()
    print(
        f"get_screenshot: {screenshot.name} ({screenshot.mime_type}, "
        f"{len(screenshot.base64_content)} base64 characters)",
        flush=True,
    )

    result = await agent.run("Summarize the current page")
    print(f"Agent.run: {result.text}", flush=True)

    await agent.close_tab()
    restored_url = (await agent.get_url()).url
    if restored_url != current_url:
        raise RuntimeError(
            f"close_tab did not restore the original tab: {restored_url}"
        )
    print(f"close_tab: returned to {restored_url}", flush=True)

    await agent.go_to_url(url="https://the-internet.herokuapp.com/key_presses")
    print("go_to_url: opened the public keyboard check page", flush=True)

    await agent.agentic_selector(
        action={"type": "click"},
        selectors={"id": "target"},
        fallback_operator_query="Focus the keyboard check input",
    )
    await agent.press_key(
        events=[
            {"type": "keyDown", "code": "KeyA", "key": "a"},
            {"type": "keyUp", "code": "KeyA", "key": "a"},
        ]
    )
    await agent.press_key(events=[{"type": "press", "code": "b"}])
    typed = await agent.execute_javascript_on_page(
        code="document.getElementById('target').value"
    )
    if typed != "ab":
        raise RuntimeError(f"press_key did not type into the input: {typed!r}")
    print(f"press_key: typed {typed!r} into the keyboard check input", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
