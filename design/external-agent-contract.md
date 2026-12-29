# External agent contract

Status: **first version built** (see [First version](#first-version)). The model proxy is not.
The user guide is `docs/guides/external-agents.md`; this file records the reasoning.

This describes how Warden runs a `reason` step on an agent that is its own service, written
in any language with any framework. Commit and compensation steps are not affected: they
call one tool and have no agent.

## The idea

Warden calls the agent. The request carries everything the agent needs for one attempt at
one step: the task, a deadline, and a short-lived token for the two things Warden governs,
tools and the model. The agent answers with the step's output.

```mermaid
sequenceDiagram
    participant E as Engine
    participant W as Worker
    participant A as Agent (yours)
    participant T as MCP tools
    participant M as Model provider
    E->>W: DO_STEP (outbox)
    W->>A: POST /  task + token
    A->>W: MCP tools/call
    W->>T: checked call
    T-->>A: result
    A->>W: model request (once the proxy exists)
    W->>M: forwarded, tokens counted
    M-->>A: response
    A-->>W: 200 output
    W->>E: STEP_COMPLETED (outbox)
```

One rule explains most of the choices below: **an agent has no authority except its token.**
Warden never has to trust an agent to stop, to report honestly, or to run only once. It
ends the token instead.

## Declaring an agent

```yaml
kind: worker
name: refund-agent
version: "1.0.0"
agent:
  url: https://refund-agent.internal/run
  auth_env: REFUND_AGENT_TOKEN   # read by the worker, sent as a bearer token
tool_sources:
  - name: payments
    url: https://payments.internal/mcp
```

Step manifests do not change: the allowlist, `tools.bind`, `output_schema`, `facts`,
policy, and human review work as they do now. `agent-adapter` is rejected, because how the
agent reasons is its own business. Without `agent`, the worker runs the built-in loop.

## The request

```http
POST /run
Authorization: Bearer <REFUND_AGENT_TOKEN>
traceparent: 00-...
Content-Type: application/json
```

```json
{
  "contract": "2026-12",
  "attempt_id": "5e0c...",
  "step": {
    "namespace": "default",
    "saga_trace_id": "...",
    "step_span_id": "...",
    "id": "assess-refund"
  },
  "timeout_seconds": 600,
  "task": {
    "instructions": "You assess refund requests.",
    "prompt": "Assess order 1234 ...",
    "input": {"order_id": "1234"},
    "output_schema": {"type": "object", "properties": {}}
  },
  "tools": {
    "url": "https://worker-3.internal/v1/attempts/5e0c.../mcp",
    "token": "wat_..."
  },
  "model": null
}
```

- `prompt` is the step's rendered template and `input` the values behind it. An agent uses
  whichever suits it. Feedback from a human review arrives in them, as it does today.
- `timeout_seconds` is the time left, so the two clocks need not agree.
- `tools.url` is a normal MCP server (Streamable HTTP). `tools/list` returns exactly what
  the step allows, with bound arguments hidden. Any MCP client works.
- `model` is null until the proxy exists. See [Model access](#model-access).
- Agents must use the URLs they are given and ignore fields they do not know. That lets the
  gateway move out of the worker later without changing any agent.

## The response

```json
{"status": "completed", "output": {"approve": true, "reason": "..."}}
```

```json
{"status": "failed", "error": {"code": "ORDER_NOT_FOUND", "message": "..."}}
```

Both are HTTP 200: the agent did its job and is reporting the outcome. Warden validates
`output` against the schema and builds `facts` from the tool results **it** saw, never from
what the agent says they were.

| What Warden sees | What happens |
|---|---|
| `completed`, valid output | Step completes, then policy and human review as usual |
| `completed`, invalid output | Step fails with `OUTPUT_SCHEMA_VALIDATION_FAILED` |
| `failed` | Step fails with `AGENT_FAILED`, carrying the agent's code and message |
| Cannot connect, a dropped connection, a malformed body, or status 408, 429, or 5xx | Retried if no tool call went through, otherwise the step fails with `AGENT_ERROR` |
| Any other status | Step fails with `AGENT_ERROR` |
| Deadline passes | Token ends, connection closes, step fails with `STEP_TIMEOUT` |

A failed step then follows its `on_failure` setting, as now.

**Retries.** Warden knows whether it forwarded a tool call for an attempt. If it did not, a
new attempt is safe, so it makes up to three in total, with backoff, within the deadline.
If it did, the step fails. This covers only what passes through Warden: an agent that acts
with its own credentials can repeat that work on a retry.

**Long connections.** The agent answers on the open request. Anything between Warden and
the agent, such as a load balancer, must allow a connection to stay silent for the step's
whole `timeout_seconds`.

## Tool calls

Every call goes through `ToolGateway`, with the checks it has today. What the agent sees:

| Case | MCP response | Step continues? |
|---|---|---|
| Success | Result | Yes |
| The tool reports an error | `isError`, the tool's text | Yes |
| Arguments rejected | `isError`, the reason | Yes, the agent can correct them |
| Tool not allowed | `isError`, `TOOL_NOT_ALLOWED` | Yes |
| The connection to the tool fails during a call | `isError`, `TOOL_INVOKE_FAILED` | Yes, but the tool may have acted |
| Attempt is over (finished, timed out, replaced) | HTTP 401 | No |

A refused call has no effect, so the agent may react to it. Every refusal is recorded through
the tool hooks. A step that must not succeed without a tool can say so with `facts` or a
policy, which use the results Warden saw.

An MCP source that cannot be reached when the step starts is skipped. If the step allows a
tool that only that source has, the step fails before the agent is called.

While a call runs, the gateway sends an MCP progress notification every 20 seconds, because
clients take silence for a dead server and call again. MCP's Tasks extension (answer with a
ticket, collect the result later) would also survive a dropped connection, but in December
2026 few clients support it and Claude's Agent SDK has it off by default.

The built-in loop follows the same rule for refused calls, including resources and skills. It still fails the step on a hard
tool error; that goes away when it moves onto this contract.

## Attempts, crashes, and lost claims

- Each delivery has a new `attempt_id` and token. The token is random, held only by the
  worker running the attempt, and ends when the attempt does.
- **Worker dies:** its gateway and tokens die with it. Another worker takes over the command
  and starts a new attempt from the beginning.
- **Agent dies:** the connection drops, and the retry rule above applies.
- **Claim lost:** the worker notices at its next renewal and cancels the attempt. Until then,
  the gateway checks before each call that the worker still owns the step.
  An old attempt can keep thinking, but it can no longer act.

A new attempt may repeat tool calls the previous one made. That is true of the built-in loop
today, and is the problem the parked idempotency store would solve. The contract leaves room
for it: calls already pass through one place that knows the step.

## Model access

A budget is only real if Warden counts the tokens. Once the proxy exists, `model` becomes:

```json
{"provider": "anthropic", "name": "...", "base_url": "https://worker-3.internal/v1/attempts/5e0c.../llm", "token": "wat_..."}
```

The agent points its usual OpenAI or Anthropic SDK at `base_url`. Warden adds the real key,
counts usage, and refuses calls over budget.

Until then an external agent uses its own key and Warden cannot see its usage. So deploy
**rejects** `max_step_tokens`, `max_completion_tokens`, and an explicit `max_turns` on its
steps, rather than accept a limit nobody enforces.

## What this does not protect against

Warden governs what passes through it. An agent with its own database password or API key
can still use them. For real containment, give the agent no other credentials and restrict
its network to the two URLs.

## What changed in Warden

1. **The worker serves HTTP** when `WARDEN_GATEWAY_URL` is set (`workers/gateway/server.py`).
   The address is different for each replica.
2. **`timeout_seconds` is enforced** by the worker, for every kind of step.
3. **Workers renew their claims** while a step runs, so a long step is not started
   twice, and a crashed worker is replaced after about two minutes instead of thirty. The
   gateway also checks the claim before each call, for the built-in loop too.
4. **Each attempt records its tool results** for `facts`.
5. **`after_reason_step` gets a shorter transcript** for external agents. Its signature stays,
   but until the proxy exists Warden knows only the prompt, the tool calls, and the output.
6. **Refused tool calls are recorded** and no longer fail the step in the built-in loop.

## First version

One `reason` step, on one external agent, with tools and no model proxy.
`tests/integration/test_external_agent.py` runs agents that use only a stock MCP client
(one is `examples/external_agent`) through: a normal run, rejected
arguments, a disallowed tool, invalid output, a timeout, a lost claim, and a worker crash.

Not included: the model proxy, a standalone gateway service, resuming an attempt halfway,
streaming progress, and per-call policy.

## Decisions

1. **The agent answers on the open request.** The worker must stay up for the whole step
   anyway, because it serves the tools, and a dropped connection reveals a crash at once.
2. **A refused tool call does not fail the step.** It is recorded.
3. **Warden retries only when no tool call went through.**
4. **Our own contract, not A2A.** A2A covers calling an agent, but not governed tools, a
   governed model, or authority that ends with the attempt. It could be an adapter later.
