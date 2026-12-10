import asyncio
import os

from narada import Agent, AgentKind, BrowserConfig, CloudBrowserEnvironment, ProxyConfig


async def main(*, auth_headers: dict[str, str] | None = None) -> None:
    """Use a configured Narada backend; the client needs no AWS credentials."""
    proxy = ProxyConfig(
        server=os.environ["NARADA_PROXY_SERVER"],
        username=os.getenv("NARADA_PROXY_USERNAME"),
        password=os.getenv("NARADA_PROXY_PASSWORD"),
        bypass=os.getenv("NARADA_PROXY_BYPASS"),
    )
    env = CloudBrowserEnvironment(
        browser_type="stealth",
        config=BrowserConfig(proxy=proxy, interactive=False),
        session_name=os.getenv("NARADA_SESSION_NAME", "SDK Stealth browser"),
        session_timeout=900,
        auth_headers=auth_headers,
    )
    workflow_id = os.getenv("NARADA_WORKFLOW_ID")
    agent = Agent(
        environment=env,
        kind=f"/$WORKFLOW/{workflow_id}" if workflow_id else AgentKind.OPERATOR,
    )
    try:
        await env.start()
        print("Cloud browser session:", env.cloud_browser_session_id)
        if app_origin := os.getenv("NARADA_APP_ORIGIN"):
            print(
                "Viewer:",
                f"{app_origin.rstrip('/')}/cloud-runs/sessions/{env.cloud_browser_session_id}",
            )
        response = await agent.run(
            prompt=""
            if workflow_id
            else "Open https://example.com and report its title.",
            timeout=900,
        )
        print("Response:", response.text)
    finally:
        await env.close()


if __name__ == "__main__":
    asyncio.run(main())
