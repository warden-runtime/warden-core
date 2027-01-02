---
sidebar_position: 8
pagination_prev: guides/manifests/policies
pagination_next: guides/observability
---

# Compensation

If a saga fails halfway through, Warden rolls back completed steps in reverse order (last completed first). For each step that declared an undo path, the engine creates a child compensation row and dispatches one deterministic MCP tool call — the same shape as a commit step.

Reason and commit steps share that contract. On a mutating **reason** step, declare a single-tool net-effect undo (reset sandbox, cancel payment, …). Omit `compensation:` on read-only reason steps.

## Declaring compensation

Deploy order is workers, then **undo commit steps**, then forward steps that pin them, then sagas.

Add a `compensation` pin on the forward **step** definition. The pin names a catalog **commit** step in the same namespace (`use` / `version`) and binds that undo step's input ports with the same `with` rules as saga `use:` refs.

```yaml
# undo commit step
kind: step
name: cancel-payment
version: "1.0.0"
step_kind: commit
worker: payments-worker
worker_version: "1.0.0"
inputs:
  payment_id:
    required: true
tools:
  allow:
    - name: cancel_payment
```

```yaml
# forward step
kind: step
name: disburse
version: "1.0.0"
step_kind: reason
worker: payments-worker
worker_version: "1.0.0"
prompt: disburse.j2
inputs: {}
compensation:
  use: cancel-payment
  version: "1.0.0"
  with:
    payment_id:
      from: "$.steps.disburse.output.data.payment_id"
```

```yaml
# saga composition
steps:
  - id: disburse
    use: disburse
    version: "1.0.0"
    with: {}
```

The undo step is a normal commit capability: exactly one tool, declared `inputs`, worker pin. Compensation `with` JSONPaths may read `$.input`, the forward step's output, and `_compensation` metadata. Deploy rejects a string path (`compensation: foo.yaml`), a reason undo target, missing/inactive undo steps, and `with` keys that are not declared on the undo step.

`worker_version` on the undo step must match a deployed worker row in the saga's namespace. The worker invokes that MCP tool once with the resolved `with` arguments — no LLM.

Warden link-checks the pin when you deploy the forward step (and again when a saga hydrates that step). At saga **start**, the engine freezes the pin plus the hydrated undo commit capability onto each forward step row. Later catalog edits do not change **running sagas**.

## Mock compensation walkthrough

The mock stack can finish a live LIFO undo without API keys. The mock MCP `ack` tool returns a JSON object, which commit and undo steps require for `output.data`.

Deploy order:

```bash
warden deploy -f config/worker.mock-mcp.yaml
warden deploy -f config/step.mock-undo-ack.yaml
warden deploy -f config/step.mock-greet-undo.yaml
warden deploy -f config/step.mock-policy-deny.yaml
warden deploy -f config/saga.mock-compensate.yaml
```

Start:

```bash
warden start saga -n mock-compensate-saga -v 0.1.0 --input '{"name":"Ada"}'
```

Expect `greet` `COMPLETED`, `deny` `FAILED` with `POLICY_REASON_DENIED`, a compensation child row for `greet` (`compensates_span_id` set) `COMPENSATED`, and the saga `COMPENSATED`.

Related mock policy smokes: `config/saga.mock-policy-allow.yaml` completes after interned `always-allow.yaml`; `config/saga.smoke-hold.yaml` holds at `AWAITING_RECOVERY` after interned `always-deny.yaml`.

## Which steps get undone

When a forward step fails, Warden walks back from that step to the first one and undoes each step that meets both conditions:

1. It declares `compensation:`.
2. It **sent at least one tool call**. Warden records this on the step (`call_sent_at`) just before the first call leaves, and sends no call it could not record.

How a step ended plays no part. A failed step that sent a call is undone too, whether the tool answered with an error, the connection dropped, or the step ran out of time: in each case the call may have taken effect. A step that never sent one has nothing to undo.

So your undo tool must cope with **nothing to undo**, for example when the forward tool refused the call.

Steps **without** a `compensation:` field are **skipped** during the walk — no undo child row, no worker call. Warden won't guess an undo path from the forward worker; you must declare compensation on each step that needs one.

If the first step fails and needs no undo, the saga goes straight to `FAILED` without entering `COMPENSATING`. If every in-scope step is skipped because none declare compensation, the saga can still enter `COMPENSATING` and finish as `COMPENSATED` in the same transaction. While `COMPENSATING`, the saga stays there until all scheduled undos succeed (`COMPENSATED`) or any undo fails (`FAILED`). See [Lifecycle → Compensation](../../concepts/lifecycle.md#compensation) for the state map.

The record covers calls made through Warden's tool gateway. That includes the built-in agent, external agents, and commit steps.

## Execution metadata (`_compensation`)

Right before Warden figures out the arguments for your cleanup step, it injects a `_compensation` block into saga context for JSONPath resolution. This data is tied to the original forward step you're rolling back — useful when your undo logic needs span IDs or idempotency keys from that run:

| Field | Meaning |
|-------|---------|
| `blind_cleanup` | Forward step has no usable output (it failed before output was written). |
| `forward_idempotency_key` | The key a forward commit call carried (`fwd-{trace}-{span}`). Use it to look up what the call did. |
| `has_forward_output` | Structured output exists for JSONPath. |
| `idempotency_key` | Command key (`comp-{trace}-{undo_span}`). |
| `undo_span_id` / `forward_span_id` | Child and forward span IDs. |

### When a value is missing

A failed step has no output, so an undo that reads `$.steps.<id>.output` of its own step has nothing to work with. Warden does not guess: it sends no undo, holds the saga at `AWAITING_RECOVERY`, and lists the missing values under `undo_values_missing` in the step's `error_details`. Only inputs the undo step requires count: an input declared with `required: false` is left out of the call when it has no value.

`warden list steps --trace-id TRACE_ID --errors` names the step. Settle it by hand, then continue the rollback without it:

```bash
warden saga start-compensation TRACE_ID STEP_SPAN_ID --skip-undo
```

To avoid the stop, bind undo values to what exists however the step ends: `$.input`, outputs of earlier steps, literals, or `$._compensation.forward_idempotency_key`.

## Policy and review on an undo

An undo step's own `policy:` and `hitl: true` apply when it runs as an undo, with the arguments that are about to be sent. Use them when a wrong undo is costly: a large refund, a deletion, or an ID that came out of an agent's output.

```yaml
# undo commit step
kind: step
name: refund-payment
version: "1.0.0"
step_kind: commit
worker: payments-worker
worker_version: "1.0.0"
policy: refund-limit.yaml   # cel: "arguments.amount <= 100"
inputs:
  payment_id:
    required: true
  amount:
    required: true
tools:
  allow:
    - name: refund_payment
```

| The undo step has | Warden |
|-------------------|--------|
| a policy that passes | sends the undo |
| a policy that says no or cannot be evaluated | holds the saga at `AWAITING_RECOVERY` |
| `hitl: true` (checked after the policy) | holds the saga at `AWAITING_RECOVERY` |

A refused undo is never dropped: it waits for a person. `warden list steps --trace-id TRACE_ID --errors` shows why it waits and the exact call. Then either send it, or go on without it because you settled the step by hand:

```bash
warden saga start-compensation TRACE_ID STEP_SPAN_ID --approve-undo
warden saga start-compensation TRACE_ID STEP_SPAN_ID --skip-undo
```

Undos run one at a time, last step first, so the steps before this one wait too. Prefer a policy for the risky cases over `hitl: true` for all of them. These holds do not show up under `warden review`; look for sagas at `AWAITING_RECOVERY`.

If the same step is used both forward and as an undo, its policy applies to both. `saga.status` is `'COMPENSATING'` during an undo, and `step.id` is the step being undone.

## Tool idempotency

Your cleanup workers talk to external APIs over the network, so make your undo logic idempotent wherever you can. It also has to cope with a step that never took effect.

### When a worker stops mid-call

If a worker dies after it sent a commit or undo call and before it reported the result, nobody knows whether the tool ran. Warden records each call before it leaves, so the next worker sees this. What it does depends on the tool:

| The tool | Warden |
|----------|--------|
| declares `warden_idempotency_key` in its `inputSchema`, or has the MCP annotation `idempotentHint` or `readOnlyHint` | sends the call again, with the same key |
| says nothing | does **not** call it again; the step fails with `CALL_OUTCOME_UNKNOWN` |

A commit step that fails this way follows the normal rules: its `compensation` runs, or `on_failure: await_operator` holds the saga. If it declares neither, earlier steps are undone and this call is left as it is, so set one of the two on commits that matter. An undo step that fails this way fails the saga: check the external system, then run `warden saga retry-compensation` if the undo still has to happen (this always sends the call), or `warden saga start-compensation TRACE_ID FORWARD_STEP_SPAN_ID --skip-undo` if it already did.

The same happens when a worker is stopped for a deploy and a call outlasts `WORKER_SHUTDOWN_GRACE_SECONDS`. Set that longer than your slowest commit or undo call, and the container's stop timeout longer still.

:::warning[Tools in a reason step can run twice]
A redelivered reason step starts over, whichever agent runs it, and the agent may call the same tools again. Put anything that must not happen twice (payments, messages, deletions) in a commit step.
:::

### The key

Every commit and compensation call carries an idempotency key that stays the same when the command is retried or redelivered:

| Step | Key |
|------|-----|
| Compensation | `comp-{trace_id}-{undo_span_id}` |
| Commit | `fwd-{trace_id}-{span_id}` (ledger step `span_id`, not the rotating command/outbox `idempotency_key`) |

The key reaches the MCP server in two places:

- **Always** in the request's `_meta`, under `org.warden-runtime/idempotency-key`.
- As the argument `warden_idempotency_key`, when the tool's `inputSchema` declares it.

The key only helps if the server reads it and passes it to the downstream API as a deduplication token. Declare the argument or `idempotentHint` only if it does: Warden trusts both. A tool that reads the key from `_meta` should set `idempotentHint`.

## Worker snapshot

Warden freezes the worker **version** on the compensation command when it schedules the undo. The worker checks that version at execute time so a redeployed worker definition cannot silently change undo identity mid-rollback.

## Failure modes

| Event | Saga outcome |
|-------|-------------|
| `STEP_COMPENSATED` | LIFO continues: previous step compensation, or `SAGA_COMPENSATED` if done. |
| `COMPENSATION_FAILED` | `SAGA_FAILED` — stops until an operator [retries or skips the undo](../cli/saga-recovery.md). |
| Reaper `COMPENSATION_TIMEOUT` | Same as `COMPENSATION_FAILED` (enterprise governance worker). |
| The undo needs a value the step never saved | `AWAITING_RECOVERY`: an operator [continues the rollback](#when-a-value-is-missing). |
| Compensation schedule/build error | `SAGA_FAILED` — saga does not remain stuck in `COMPENSATING` without an outbox command. |

## Stuck `COMPENSATING`

| Symptom | Likely cause |
|---------|------------|
| Saga `COMPENSATING`, compensation row `COMPENSATING`, no `STEP_COMPENSATED` | Worker crash, outbox consumer marked command `FAILED`, or slow compensation. |
| Same + outbox `EXECUTE_COMPENSATION` `FAILED` | Handler exception; message won't auto-retry. |

If the compensation is safe to retry:

1. Wait for automatic claim + outbox reap (see [Configuration — recovery timeouts](../../getting-started/configuration.md#recovery-timeouts)), or fix the environment and run **`warden saga retry-compensation TRACE_ID STEP_SPAN_ID`**.
2. Confirm the MCP server uses the [idempotency key](#tool-idempotency) for the external undo.
3. Use `--force` only when a live worker may still hold the claim (same cautions as forward-step retry).

Do not schedule a second compensation child row for the same forward span. The engine deduplicates compensation rows that are already running or finished.

## Execution timing on undo rows

Compensation undo rows use the same `execution_timing` column as forward steps. Timing is stored on the **child** row (`compensates_span_id` set), not the forward row.

Worker buckets: `worker_init_ms`, `setup_ms`, `tool_ms`; `llm_ms` is `0`. Engine buckets: `schedule_ms` (child create + `EXECUTE_COMPENSATION` emit) and `dispatch_to_ingest_ms`. Inspect via `GET /v1/sagas/{trace_id}/steps` or SQL filtered on `compensates_span_id IS NOT NULL` — see [Observability](../observability.md).

## What's next

Next up: [Observability](../observability.md) — inspect runs in Postgres and Jaeger (`execution_timing`, trace correlation). Then [CLI overview](../cli/overview.md) for day-to-day operator commands.

## Related

- [Architecture](../../advanced/architecture.md)
- [Saga recovery](../cli/saga-recovery.md)
