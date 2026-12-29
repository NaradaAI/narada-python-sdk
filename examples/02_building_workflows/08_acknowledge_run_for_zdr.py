"""Acknowledge a completed run in a zero data retention (ZDR) organization."""

import asyncio

from narada import Agent, BrowserEnvironment, CriticConfig


async def main() -> None:
    # Set NARADA_API_KEY to a key for your ZDR organization.
    env = BrowserEnvironment()
    agent = Agent(environment=env)

    try:
        result = await agent.run(
            "Open https://example.com and report the main heading.",
            critic=CriticConfig(prompt="Verify that the reported heading is correct."),
        )
        print(result.text)

        critic_result = result.critic_result
        if critic_result is not None:
            print(f"Critic passed? {critic_result.validation_passed}")

        # Acknowledgement triggers immediate deletion of stored run data for ZDR
        # organizations. For other organizations, the call is a no-op.
        # Finish using each result, including downloads and follow-up runs,
        # before acknowledging it.
        if result.status in ("success", "error"):
            await agent.acknowledge(result.request_id)

        # The critic is a separate request.
        if critic_result is not None and critic_result.request_id is not None:
            await agent.acknowledge(critic_result.request_id)
    finally:
        await env.close()


if __name__ == "__main__":
    asyncio.run(main())
