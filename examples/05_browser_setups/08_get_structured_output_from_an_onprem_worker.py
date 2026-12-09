import asyncio
import os

from narada import Agent, AgentKind, BrowserWorkerEnvironment
from pydantic import BaseModel


class PageSummary(BaseModel):
    title: str
    summary: str


async def main() -> None:
    worker = BrowserWorkerEnvironment(
        worker_name=os.environ["NARADA_WORKER_NAME"],
        api_key=os.environ["NARADA_API_KEY"],
        base_url=os.environ.get("CONTROL_ROOM_URL", "http://127.0.0.1:8768"),
    )
    agent = Agent(environment=worker, kind=AgentKind.PRODUCTIVITY)

    await agent.go_to_url(url="https://example.com/", new_tab=True)
    result = await agent.run(
        "Return the title and a one-sentence summary of the current page.",
        output_schema=PageSummary,
    )
    if result.status != "success":
        raise RuntimeError(f"Agent run failed: {result.text}")
    if result.structured_output is None:
        raise RuntimeError(f"Agent did not return structured output: {result.text}")

    print(result.structured_output.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
