This is a Pyodide-compatible slim implementation for the [actual Narada Python SDK](https://github.com/NaradaAI/narada-python-sdk/narada), intended for internal use only.

## Acknowledge a completed run

For zero data retention, finish downloads and follow-up runs before calling
`acknowledge`. A critic has its own request ID and status. Check each status
separately because the API returns HTTP 409 for `input-required`.

```python
if result.status in ("success", "error"):
    await agent.acknowledge(result.request_id)
critic = result.critic_result
if critic and critic.request_id and critic.status in ("success", "error"):
    await agent.acknowledge(critic.request_id)
```

Each call times out after 30 seconds by default. Set `timeout` in seconds
to override it. After `NaradaTimeoutError`, you can safely retry the same ID.

## Operator Memory

Use the same optional key as the native SDK when a saved Agent Studio Python
workflow calls Operator or Operator Mini:

```python
result = await operator.run(prompt, operator_memory_key="booking-rates")
```

Keep the key stable for one logical step and share it only within the intended
organization. DEV and PROD use separate policies. Check
`result.operator_memory` for the review outcome and whether its charges are
included in the result's usage. Review uses the remaining call deadline. Omit
the key for ordinary Operator calls, including calls with a critic.
