import asyncio
import os

from narada import Agent, AgentKind, BrowserWorkerEnvironment


async def main() -> None:
    worker = BrowserWorkerEnvironment(
        worker_name=os.environ["NARADA_WORKER_NAME"],
        api_key=os.environ["NARADA_API_KEY"],
        base_url=os.environ.get("CONTROL_ROOM_URL", "http://127.0.0.1:8768"),
    )
    agent = Agent(environment=worker, kind=AgentKind.PRODUCTIVITY)

    await agent.go_to_url(url="https://example.com/", new_tab=True)
    first = await agent.run("Summarize this page and remember the codeword sapphire.")
    if first.status != "success":
        raise RuntimeError(f"First run failed: {first.text}")
    print(f"First response: {first.text}")

    second = await agent.run(
        "What codeword did I give you?",
        previous_request_id=first.request_id,
    )
    if second.status != "success":
        raise RuntimeError(f"Follow-up failed: {second.text}")
    if "sapphire" not in second.text.lower():
        raise RuntimeError(f"Follow-up did not recall the codeword: {second.text}")
    print(f"Follow-up response: {second.text}")


if __name__ == "__main__":
    asyncio.run(main())
