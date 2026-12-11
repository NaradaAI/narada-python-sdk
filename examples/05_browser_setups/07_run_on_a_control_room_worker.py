import asyncio
import os

from narada import Agent, AgentKind, ControlRoom
from pydantic import BaseModel


class PageSummary(BaseModel):
    title: str
    heading: str


async def main() -> None:
    # Reads NARADA_CONTROL_ROOM_URL and NARADA_CONTROL_ROOM_API_KEY by default.
    control_room = ControlRoom()
    worker = control_room.worker(os.environ["NARADA_WORKER_NAME"])
    agent = Agent(environment=worker, kind=AgentKind.PRODUCTIVITY)

    current_url = (await agent.get_url()).url
    print(f"Current URL: {current_url}")

    await agent.go_to_url(url="https://example.com/", new_tab=True)
    await agent.wait_for_element(
        selectors={"tag_name": "body"}, state="visible", timeout=5000
    )

    summary = await agent.run(
        "Return the page title and main heading.",
        output_schema=PageSummary,
    )
    print("Structured summary:", summary.structured_output)

    follow_up = await agent.run(
        "Summarize what you just read in one sentence.",
        previous_request_id=summary.request_id,
    )
    print("Follow-up:", follow_up.text)

    await agent.close_tab()


if __name__ == "__main__":
    asyncio.run(main())
