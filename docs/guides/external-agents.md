---
sidebar_position: 2
---

# Bring your own agent (experimental)

:::warning[Experimental]

External agents may change or be removed in any release, without a deprecation period. The built-in agent is the default and is not affected.

:::

A **reason** step can run on an agent that is its own service, in any language and with any framework. Warden calls it over HTTP, serves it the step's tools over MCP, and checks its answer. Everything around the step stays the same: allowlists, output schemas, facts, policies, human review, and compensation.

Commit and compensation steps don't use an agent. They call one tool, so the worker makes that call itself.

## Connect an agent

Set `agent` on the worker manifest in place of `provider` and `model_name`:

```yaml
kind: worker
namespace: default
name: refund-agent
version: 1.0.0
system_prompt: You assess refund requests.   # optional, sent as task.instructions
agent:
  url: http://refund-agent:9000/run
  auth_env: REFUND_AGENT_TOKEN               # optional
tool_sources:
  - name: orders
    url: http://orders-mcp:8765/mcp
```

`auth_env` names an environment variable **on the worker**. Its value is sent to your agent as a bearer token.

Then give the worker an address your agent can reach:

| Variable | Default | Purpose |
|----------|---------|---------|
| `WARDEN_GATEWAY_URL` | unset | Address agents use to reach **this** worker process, for example `http://worker-0:8090`. While unset, the worker opens no port and external agents fail with `GATEWAY_NOT_CONFIGURED` |
| `WARDEN_GATEWAY_HOST` | `0.0.0.0` | Interface to listen on |
| `WARDEN_GATEWAY_PORT` | `8090` | Port to listen on |

The repo's Compose file sets the URL to `http://worker:8090`, which works for agents on the same Compose network.

- **Each replica needs its own address.** An attempt lives in one worker process, so don't put a load balancer in front of several. On Kubernetes, use the pod IP or a StatefulSet's pod names.
- **Raise `WORKER_MAX_IN_FLIGHT`.** A worker spends an external step waiting, so one process can handle many. The default is `1`.
- **Use HTTPS outside a trusted network.** The worker itself serves plain HTTP, so terminate TLS in front of each replica. Requests carry tokens.

## What your agent receives

One `POST` per attempt:

```json
{
  "contract": "2026-12",
  "attempt_id": "5e0c...",
  "step": {
    "id": "assess-refund",
    "namespace": "default",
    "saga_trace_id": "...",
    "step_span_id": "..."
  },
  "timeout_seconds": 600,
  "task": {
    "instructions": "You assess refund requests.",
    "prompt": "Assess order 1234.",
    "input": {"order_id": "1234"},
    "output_schema": {"type": "object"}
  },
  "tools": {
    "url": "http://worker-0:8090/v1/attempts/5e0c.../mcp",
    "token": "wat_..."
  },
  "model": null
}
```

`prompt` is the step's rendered template and `input` the values behind it: use whichever suits you. `output_schema` is `null` when the step has none. Ignore fields you don't know. `model` is reserved for a future model proxy.

Connect any MCP client that supports Streamable HTTP to `tools.url`, with `tools.token` as a bearer token. It lists exactly the tools this step allows.

## What your agent returns

Answer the same request with HTTP 200 and one of these:

```json
{"status": "completed", "output": {"approve": true, "reason": "Under the limit"}}
```

```json
{"status": "failed", "error": {"code": "ORDER_NOT_FOUND", "message": "No order 1234"}}
```

The connection stays silent until you answer. Anything between Warden and your agent must allow that for the step's whole `timeout_seconds`.

A complete agent of about 50 lines is in `examples/external_agent/agent.py`.

## Tool calls

Every call goes through the worker's [tool gateway](manifests/mcp-and-tools.md#argument-checks). A problem comes back as a normal MCP tool error (`isError`), so your agent can react:

| Text starts with | Meaning |
|------------------|---------|
| `Error: TOOL_NOT_ALLOWED` | The step doesn't allow this tool. It was not called |
| `Error: TOOL_ARGUMENTS_INVALID` | The arguments don't fit the tool's schema. It was not called |
| `Error: TOOL_INVOKE_FAILED` | The connection to the tool failed. It may have acted |
| `Error: RESOURCE_…` or `Error: SKILL_…` | `read_resource` or `load_skill` could not serve the request, for example because the step doesn't allow it |
| Any other `Error:` | The tool's own error |

While a tool runs, Warden sends an MCP progress notification every 20 seconds to clients that ask for progress. Claude's Agent SDK does, and keeps waiting. If your client gives up on slow calls anyway, raise its limit: a call it drops **keeps running**, so calling again runs the tool twice.

HTTP 401 means the attempt is over. Stop working on it.

[Facts](manifests/saga-manifests.md) are built from the results Warden saw, not from what your agent reports.

## Failures and retries

| Error code | Cause |
|------------|-------|
| `AGENT_FAILED` | Your agent answered `failed`. Its own code is in `agent_code` |
| `AGENT_ERROR` | No connection, a dropped connection, an unexpected status, or a reply that doesn't follow the contract |
| `OUTPUT_SCHEMA_VALIDATION_FAILED` | `output` doesn't match the step's schema |
| `STEP_TIMEOUT` | No answer within `timeout_seconds` |
| `AGENT_AUTH_MISSING` | The variable named by `auth_env` isn't set on the worker |
| `GATEWAY_NOT_CONFIGURED` | `WARDEN_GATEWAY_URL` isn't set on the worker |

Warden makes up to three attempts within the deadline, but only after a dropped connection, a malformed reply, or status 408, 429, or 5xx, and only if **no tool call went through**. Otherwise it fails the step, because a retry could repeat a side effect.

If a worker crashes, another one starts the step again with a new `attempt_id`. That attempt can repeat tool calls the first one made, so prefer commit steps for writes.

## Limits

- **Warden doesn't see your model calls.** Deploy rejects `agent-adapter`, `max_turns`, `max_step_tokens`, and `max_completion_tokens` on these steps, and `WARDEN_MAX_STEP_TOKENS` and `WARDEN_MAX_COMPLETION_TOKENS` don't apply to them. `timeout_seconds` does.
- **Warden governs only what passes through it.** An agent with its own database password can still use it. For real containment, give the agent no other credentials and restrict its network.
