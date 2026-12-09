import asyncio
import os

from narada import Agent, BrowserWorkerEnvironment


async def main() -> None:
    worker = BrowserWorkerEnvironment(
        worker_name=os.environ["NARADA_WORKER_NAME"],
        api_key=os.environ["NARADA_API_KEY"],
        base_url=os.environ.get("CONTROL_ROOM_URL", "http://127.0.0.1:8768"),
    )

    # The prompt is used when the saved agent declares chat_input or
    # input_as_text. Otherwise, its saved workflow runs without that input.
    agent = Agent(
        environment=worker,
        kind=f"/{os.environ['NARADA_AGENT_NAME']}",
    )
    result = await agent.run(
        os.environ.get("NARADA_AGENT_PROMPT", "Summarize the current page")
    )
    if result.status != "success":
        raise RuntimeError(f"Saved agent run failed: {result.text}")

    print(f"RESULT: {result.text}")

    print("END")


if __name__ == "__main__":
    asyncio.run(main())
