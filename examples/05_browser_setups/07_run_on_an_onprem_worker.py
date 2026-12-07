import asyncio
import os

from narada import Agent, WorkerEnvironment


async def main() -> None:
    worker = WorkerEnvironment(
        worker_id=os.environ["NARADA_WORKER_ID"],
        api_key=os.environ["NARADA_API_KEY"],
        base_url="http://127.0.0.1:8768",
    )
    result = await Agent(environment=worker).run("Summarize the current page")
    print(result.text)


if __name__ == "__main__":
    asyncio.run(main())
