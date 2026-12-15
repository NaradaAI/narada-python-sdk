import asyncio

from narada import Agent, AgentKind, BrowserEnvironment


async def main() -> None:
    # Set NARADA_API_KEY before running this example.
    env = BrowserEnvironment()
    agent = Agent(environment=env, kind=AgentKind.OPERATOR)

    try:
        # Reuse this stable key whenever you run the same step again.
        response = await agent.run(
            prompt=(
                "Open https://docs.python.org/3/, click Tutorial, "
                "and report the heading on the tutorial page."
            ),
            operator_memory_key="python-docs-tutorial-heading",
        )
        print(response.text)
    finally:
        await env.close()


if __name__ == "__main__":
    asyncio.run(main())
