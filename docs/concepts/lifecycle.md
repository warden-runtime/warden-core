---
sidebar_position: 3
pagination_prev: concepts/durable-execution
pagination_next: getting-started/prerequisites
---

# Lifecycle

When you start a saga, the engine walks it through a fixed state machine—scheduling steps, pausing for human review, and unwinding completed work on failure. This page maps that path from deployed definition to a terminal outcome (`COMPLETED`, `FAILED`, or `COMPENSATED`). Read [Terminology](terminology.md) and [Durable execution boundaries](durable-execution.md) first if those concepts are new.

## From definition to instance

Deploying a saga manifest registers the workflow definition—nothing runs yet. When you call `warden start saga` (or `POST /v1/sagas/start`), the engine materializes an isolated execution instance from that blueprint: one saga run with a durable step row for every step in the manifest. The instance enters `PENDING`, then `RUNNING` as the engine begins scheduling.

Every state transition is driven by outbox events—the engine processes worker results and advances the FSM in one place.

## Saga state map

The diagram below traces a saga instance from start request through HITL pauses to terminal outcomes. For undo-window behavior at the compensation branch, see [Durable execution boundaries → Failure and LIFO compensation](durable-execution.md#failure-and-lifo-compensation).

```mermaid
graph TD
    Init((( ))):::endpoint --> |POST /v1/sagas/start| Pending[PENDING]
    Pending --> Running[RUNNING]

    Running --> |HITL gate| Human[AWAITING_HUMAN]:::pause
    Human --> |approved| Running
    Human --> |rejected| Compensating[COMPENSATING]

    Running --> |all forward steps finish| Completed[COMPLETED]
    Running --> |"forward step fails (auto_compensate)"| Compensating
    Running --> |"forward step fails (await_operator)"| Recovery[AWAITING_RECOVERY]:::pause
    Recovery --> |retry-forward| Running
    Recovery --> |start-compensation| Compensating
    Recovery --> |start-compensation, nothing to unwind| Failed[FAILED]:::alertState
    Running --> |first step fails auto_compensate, nothing to unwind| Failed

    Compensating --> |all compensations succeed| Compensated[COMPENSATED]
    Compensating --> |compensation fails| Failed
    Compensating --> |"undo lacks a value, or needs approval"| Recovery

    Completed --> End((( ))):::endpoint
    Compensated --> End
    Failed --> End
```

## The execution sequence

For each step, the engine and worker exchange commands through the outbox:

1. Engine writes a `DO_STEP` or `DO_COMMIT` command to `worker-commands`.
2. Worker picks it up, runs the reason step (`react` or `simple`) or executes the tool call (commit).
3. Worker reports `STEP_COMPLETED` or `STEP_FAILED` via `engine-events`.
4. Engine updates step and saga state, then schedules the next step.

```mermaid
sequenceDiagram
    autonumber
    participant Eng as Engine
    participant OB as Outbox
    participant W as Worker

    Eng->>OB: Write DO_STEP or DO_COMMIT
    OB->>W: Deliver worker-commands message
    W->>W: Execute reason step or commit tool
    W->>OB: STEP_COMPLETED or STEP_FAILED
    OB->>Eng: Ingest event, update state, schedule next
```

## Policy gates

After a reason step, the engine evaluates `after_reason` policies against the worker's structured output. A violation fails the step before any commit step runs.

Before a commit step executes its tool call, the engine evaluates `before_commit` policies. A violation fails the step cleanly and can trigger compensation for anything already completed.

## HITL pauses

Steps with a human-in-the-loop gate pause the saga at `AWAITING_HUMAN` before proceeding. The engine will not schedule the next step until a reviewer approves or rejects. On rejection, the saga transitions to compensation.

`AWAITING_HUMAN` and `AWAITING_RECOVERY` are two of five in-flight saga states you will see with `warden list sagas --in-flight`, alongside `PENDING`, `RUNNING`, and `COMPENSATING`.

## Compensation

When a forward step fails and prior work may need undoing, the default strategy (`on_failure.strategy: auto_compensate`) transitions the saga to `COMPENSATING` and dispatches `EXECUTE_COMPENSATION` commands in LIFO order for each step in the undo window. With `await_operator`, the saga holds at `AWAITING_RECOVERY` until an operator runs `warden saga retry-forward` or `warden saga start-compensation` (including when the first step fails with nothing behind it — so retry is still possible). From hold, `start-compensation` with an empty undo window marks the saga `FAILED` without entering `COMPENSATING`. Under `auto_compensate`, an empty undo window goes straight to `FAILED`. If an undo needs a value its step never saved, or its own policy or `hitl` holds it back, the saga also holds at `AWAITING_RECOVERY`. The saga settles at `COMPENSATED` when every scheduled undo succeeds, or `FAILED` when any undo fails.

For undo-window rules, missing undo values, and authoring `compensation:` blocks, see [Durable execution boundaries → Failure and LIFO compensation](durable-execution.md#failure-and-lifo-compensation) and [Compensation](../guides/manifests/compensation.md).

## Saga terminal states

| Status | Meaning |
|--------|---------|
| `COMPLETED` | All forward steps finished successfully. |
| `FAILED` | Forward path halted and unwind could not complete cleanly. |
| `COMPENSATED` | Forward path halted, unwind ran, and every scheduled compensation succeeded. |

## Step `SKIPPED`

A step shows `SKIPPED` when it never ran. That happens in two cases:

1. **Conditional bypass:** A forward step's `when.cel` evaluates to `false` before scheduling—the engine skips it and continues to the next blueprint step, or completes the saga if none remain.
2. **Path never reached:** The saga reaches a terminal state before execution would have scheduled that step.

If a `when.cel` condition errors at runtime — usually a typo or a missing context variable — the engine won't skip the step. It flags the step as `FAILED` and records `WHEN_EVALUATION_FAILED` in status tracking. Invalid `when.cel` syntax is caught when you deploy the saga. See [Conditional branching (`when.cel`)](../guides/manifests/when-cel.md).

:::tip[Defensive `when.cel`]
Use `has()` before reading optional paths—especially `steps.<id>.facts.<into>` when the tool may not have run. That turns a missing bucket into `false` (skip) instead of an evaluation error (fail).
:::

## What's next

You have the mental model—definitions, instances, states, and outbox handoffs. Continue to [Prerequisites](../getting-started/prerequisites.md) to map the local stack, or jump to [Installation](../getting-started/installation.md) if you are ready to run Warden.

## Related

- [Terminology](terminology.md)
- [Durable execution boundaries](durable-execution.md)
- [Compensation](../guides/manifests/compensation.md)
- [Architecture](../advanced/architecture.md)
