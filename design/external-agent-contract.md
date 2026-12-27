# External agent contract

Status: **draft for discussion**. Nothing here is implemented.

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
    "name": "assess-refund"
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
| Cannot connect, or 429 / 503 | Warden retries with backoff until the deadline: no work was accepted |
| Any other status, malformed body, or a dropped connection | Step fails with `AGENT_ERROR`. No retry, because the agent may have acted |
| Deadline passes | Token ends, connection closes, step fails with `AGENT_TIMEOUT` |

A failed step then follows its `on_failure` setting, as now.

429 and 503 are a promise from the agent that it has not started. If Warden has already
seen a tool call for the attempt, it treats them as `AGENT_ERROR`.

## Tool calls

Every call goes through `ToolGateway`, with the checks it has today. What the agent sees:

| Case | MCP response | Step continues? |
|---|---|---|
| Success | Result | Yes |
| The tool reports an error | `isError`, the tool's text | Yes |
| Arguments rejected | `isError`, the reason | Yes, the agent can correct them |
| Tool not allowed | `isError`, `TOOL_NOT_ALLOWED` | Yes |
| MCP source unavailable | `isError`, `MCP_UNAVAILABLE` | Yes |
| Attempt is over (finished, timed out, replaced) | HTTP 401 | No |

This differs from the built-in loop, where a disallowed tool or a hard tool error fails the
step. The refused call has no effect, so it is safe to let the agent react to it. A step that
must not succeed without a tool can say so with `facts` or a policy.

## Attempts, crashes, and lost claims

- Each delivery has a new `attempt_id` and token. The token is random, held only by the
  worker running the attempt, and ends when the attempt does.
- **Worker dies:** its gateway and tokens die with it. Another worker takes over the command
  and starts a new attempt from the beginning.
- **Agent dies:** the connection drops and the step fails with `AGENT_ERROR`.
- **Claim lost:** the gateway checks before each call that the worker still owns the step.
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

## What has to change in Warden

1. **The worker serves HTTP.** It has no inbound port now. It needs one, plus an address
   agents can reach it on (`WARDEN_GATEWAY_URL`, different for each replica).
2. **`timeout_seconds` gets enforced.** Nothing in the open kernel enforces it today; the
   docs suggest otherwise. The worker will, for external agents and the built-in loop.
3. **Claims get heartbeats.** A claim is treated as abandoned after a fixed 30 minutes,
   even if its worker is healthy, so a longer step would run twice. The worker should renew
   its claim and outbox row while it works. The limit could then drop to a couple of
   minutes, and crash recovery with it.
4. **The gateway records tool results.** The built-in loop collects them for `facts` now.
5. **`after_reason_step` gets a shorter transcript.** Its signature stays, but until the
   proxy exists Warden knows only the prompt, the tool calls, and the output.

Items 2 and 3 fix problems the built-in loop has already.

## First version

One `reason` step, on one external agent, with tools and no model proxy. It is done when a
small example agent, using only a stock MCP client, passes tests for: a normal run, rejected
arguments, a disallowed tool, invalid output, a timeout, a lost claim, and a worker crash.

Not included: the model proxy, a standalone gateway service, resuming an attempt halfway,
streaming progress, and per-call policy.

## Decisions to make

**1. How does the agent return its result?** Recommended: on the open request. An agent is
then a single HTTP handler. The catch is that many load balancers drop a connection that is
silent for about a minute, so agents behind one need that limit raised. The alternative is
to answer 202 and post the result back later, which survives this but asks more of every
agent. It can be added later without breaking agents that answer directly.

**2. Should a refused tool call fail the step?** Recommended: no, as in the table above. The
stricter option matches the built-in loop but lets one bad guess by a model end the step.

**3. Should Warden retry after an unclear failure?** Recommended: no, until there is an
idempotency store. The step fails and `on_failure` decides.

**4. Invent this, or adopt A2A?** Recommended: our own small contract. The Agent2Agent
protocol covers calling an agent and tracking its task, but not the parts that matter here:
governed tools, a governed model, and authority that ends with the attempt. An adapter for
A2A agents could be added on top.
