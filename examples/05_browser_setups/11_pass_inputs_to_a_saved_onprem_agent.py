import asyncio
import os

from narada import Agent, BrowserWorkerEnvironment


async def main() -> None:
    worker = BrowserWorkerEnvironment(
        worker_name=os.environ["NARADA_WORKER_NAME"],
        api_key=os.environ["NARADA_API_KEY"],
        base_url=os.environ.get("CONTROL_ROOM_URL", "http://127.0.0.1:8768"),
    )
    # Inputs missing from the saved agent are added to this run's workflow snapshot.
    agent = Agent(
        environment=worker,
        kind=f"/{os.environ['NARADA_AGENT_NAME']}",
    )
    result = await agent.run(
        "",
        input_variables={
            "customer": "Acme",
            "max_pages": 2,
            "include_links": True,
        },
    )
    if result.status != "success":
        raise RuntimeError(f"Saved agent run failed: {result.text}")

    print(result.text)


if __name__ == "__main__":
    asyncio.run(main())
