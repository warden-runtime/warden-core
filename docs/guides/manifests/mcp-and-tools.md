---
sidebar_position: 5
pagination_prev: guides/manifests/prompts
pagination_next: guides/manifests/when-cel
---

# MCP and tools

Workers reach external systems through MCP servers declared on the worker manifest. **Step** manifests then narrow that surface with per-step allowlists (`tools.allow`). For a full stdio walkthrough on the dev stack, see [Demo: GitHub MCP](../../getting-started/demo-github-mcp.md); for manifest fields, start with [Worker manifests](worker-manifests.md) and [Step manifests](step-manifests.md).

Two layers always apply: **`tool_sources`** on the worker (what MCP endpoints the worker can open) and **`tools.allow`** on each **step** definition (what a given capability may call).

## Transport: Streamable HTTP vs stdio

| Transport | When to use | Connection cost |
|-----------|-------------|-----------------|
| **`streamable_http` (default)** | Team already hosts the MCP server (Compose service, k8s sidecar, API gateway) | HTTP connect + MCP `initialize` — no subprocess spawn |
| **`stdio`** | Worker should start the server (local binary, mock fixture, `docker run`) | New process per step connection (~150–200 ms typical) |

Keep in mind that it's your worker process that needs a clear network line to the MCP server, not the core Warden engine. You'll want to make sure your firewall rules, container networks, and DNS settings allow the worker container to talk directly to that server endpoint.

YAML examples: [Worker manifests → MCP tool sources](worker-manifests.md#mcp-tool-sources).

## Hosted MCP authentication (Streamable HTTP)

When an MCP server sits behind an API gateway or expects bearer-token auth, set `headers` on the Streamable HTTP `tool_sources` entry. **Do not** put production tokens in manifest YAML — reference worker environment variables:

```yaml
tool_sources:
  - name: company-tools
    transport: streamable_http
    url: https://mcp.internal.example.com/mcp
    headers:
      Authorization: "Bearer ${ENV:COMPANY_MCP_TOKEN}"
      X-Api-Key: "${ENV:GATEWAY_KEY}"
```

At step execution the worker resolves `${ENV:VAR}` and `${VAR}` from its process environment. Set those variables on the worker service (`.env`, k8s secrets, Compose `env_file`). Unset variables log a warning and substitute an empty string.

Literal header values (no `${…}` placeholder) work for non-secret metadata. Stdio secrets use a parallel pattern: `env_inherit` / `env` on the subprocess — see [Worker manifests](worker-manifests.md#mcp-tool-sources).

## Tool allowlists

Each reason/commit step has a `tools.allow` list (authored on the **step** manifest). Each entry may use the **raw MCP tool id** (e.g. `calendar.list_events`) **or** the **provider-safe sanitized form** (e.g. `calendar_list_events`). During execution the worker matches either form against discovered MCP tools.

LLM providers require tool names matching `^[a-zA-Z0-9_-]{1,64}$`. Warden therefore always exposes **sanitized** names on the wire (dots and other illegal characters become `_`; collisions within a step get `_2`, `_3`, …). MCP `call_tool`, governance, policy CEL `tool.name`, and `facts[].tool` keep the **original** MCP ids.

**`react`** reason steps run a multi-turn ReAct loop and can call any tool on their allowlist across multiple turns. The prompt injection `allowed_tools` lists the sanitized wire names (plus `read_resource` / `_submit` when applicable). Use optional `tools.bind` (⊆ `with`) to pin saga-resolved values onto matching MCP args and hide those keys from the model schema — see [Saga manifests → Bindings](saga-manifests.md#bindings-with). **`simple`** reason steps (`agent-adapter: simple`) use no MCP tools — only structured LLM output. Commit steps call exactly one allowed tool and don't invoke an LLM (full `with` → kwargs; no `tools.bind`). The engine requires exactly one `tools.allow` entry when scheduling a commit step. Use commit steps for deterministic, side-effecting actions where you want no agent discretion.

On **`react`** reason steps only, the virtual **`_submit`** tool is always available. It lets the agent signal structured completion without calling an external MCP server. It does not apply to **`simple`** steps. See [Saga manifests → Reason step execution](saga-manifests.md#reason-step-execution-agent-adapter).

Syntax and examples: [Worker manifests](worker-manifests.md) for `tool_sources`, [Saga manifests](saga-manifests.md) for `tools.allow`.

## Argument checks

Every tool call goes through the worker's **tool gateway**, which checks the arguments against the tool's own MCP `inputSchema` before the call leaves the worker. There is nothing to configure in the manifest.

- Missing, mistyped, or out-of-range arguments are rejected.
- **Arguments the tool does not declare are rejected** too, so a typo cannot be silently ignored. A tool that accepts extra arguments must say so in its schema (`additionalProperties`).

| Step | What happens on a rejected call |
|------|--------------------------------|
| **`react`** reason step | The tool is not called. The model gets the reason as the tool result and can correct the call. Common LLM slips (`"5"` for `5`, JSON inside a string) are repaired first. |
| Reason step on an [external agent](../external-agents.md) | Same: the agent gets the reason as an MCP tool error. |
| Commit and compensation | The step fails with `TOOL_ARGUMENTS_INVALID` before the call. Values are never repaired, because policy and reviewers saw them as they are; only `null` for an argument that does not allow it is dropped. |

A call to a tool **outside the allowlist** is refused in the same way: the agent is told, and the step continues. So is a resource URI or skill the step does not allow. The refused tool call reaches plugins through `on_input_validation_failed`.

A value from `tools.bind` that the tool's schema rejects fails the step with `TOOL_BIND_INVALID`: the model cannot fix it. An external agent sees it as a tool error instead. A step also fails before running if a tool on its allowlist cannot be found on any connected source (`MCP_UNAVAILABLE`).

The model sees the full schema, including descriptions, enums, and nested types, minus `tools.bind` keys and `warden_idempotency_key`.

## Skills (`skills.allow`)

Skills are **worker-scoped playbooks** on disk under `SKILLS_ROOT/<worker_name>/<skill_id>.md` (YAML frontmatter + markdown body). They are not MCP tools.

On **`react`** reason steps, optional `skills.allow` lists skill ids the step may load. At **step deploy**, the engine interns each allowed skill’s frontmatter + body into `catalog_artifacts` and pins `skills_artifact_ids` on the step body. At execute time the worker:

1. Loads interned skill documents by those pins
2. Unions those `allowed_tools` with the step’s `tools.allow` (**extras**) into the effective MCP allowlist (raw and sanitized MCP ids collapse to one entry; extras win for schemas)
3. Injects a virtual **`load_skill`** tool (bodies from the interned documents) and puts `allowed_skills: [{name, description}, …]` into the step prompt context (static index)

Do **not** list `load_skill` in `tools.allow` or skill `allowed_tools` — it is reserved like `_submit`. Missing, malformed, or empty-body skill files fail **step deploy** intern with `SKILL_NOT_FOUND` / `SKILL_INVALID`. Keep skill files where the **engine** can read `SKILLS_ROOT` at step deploy. Incompatible with **`agent-adapter: simple`**. Commit steps and compensation undo YAML do not use skills.

```yaml
# step catalog (reason)
kind: step
name: triage
version: "1.0.0"
step_kind: reason
worker: github-demo-worker
worker_version: "1.0.0"
prompt: triage.j2
skills:
  allow:
    - name: triage
tools:
  allow:
    - name: add_issue_comment   # extra beyond the skill's allowed_tools
inputs: {}
```

Example skill file (`config/skills/github-demo-worker/triage.md`):

```markdown
---
name: triage
description: Use when classifying GitHub issues before drafting a comment.
allowed_tools:
  - get_issue
  - list_issues
---
# Triage playbook
...
```

## Resource allowlists (`resources.allow`)

MCP **tools** are callable functions (`list_issues`, `add_issue_comment`, …). MCP **resources** are addressable documents the server exposes by URI — policy files, profile records, static context blobs. Tools and resources are governed separately: `tools.allow` controls which tools the agent may invoke; `resources.allow` controls which resource URIs it may read.

On each **step** definition, optional `resources.allow` lists URI templates the capability may fetch. Each entry needs a `uri`; `description` is optional metadata for authors.

```yaml
# step catalog
kind: step
name: review-risk
version: "1.0.0"
step_kind: reason
worker: risk-worker
worker_version: "1.0.0"
prompt: review.j2
inputs:
  customer_id:
    required: true
resources:
  allow:
    - uri: "file:///policies/fraud-v3.md"
    - uri: "postgres://risk/profiles/{customer_id}"
tools:
  allow:
    - name: score_transaction
```

When `resources.allow` is non-empty on a **`react`** reason step, the worker injects a virtual **`read_resource`** tool (same pattern as `_submit` — you do not list `read_resource` in `tools.allow`). During the ReAct loop the agent calls `read_resource` with a concrete URI; the worker checks the URI against the step allowlist, then fetches content from connected MCP servers. Incompatible with **`agent-adapter: simple`**.

| Concern | Behavior |
|---------|----------|
| **Where declared** | Step definition `resources.allow` (frozen onto the step instance at start hydrate) |
| **MCP dependency** | Worker must have `tool_sources` — resource reads use MCP `read_resource` on those sessions |
| **Parameterized URIs** | `{placeholder}` segments in the template (e.g. `{customer_id}`) must match resolved step arguments from `with` |
| **Traversal / smuggling** | `..`, encoded traversal, and ambiguous overlapping templates are rejected at runtime |
| **Typical use** | Reason steps that need read-only context before or during tool calls — not commit steps (no agent loop) |

Static templates (no placeholders) must match exactly — for example `file:///policies/fraud-v3.md`. Parameterized templates bind placeholders to saga variables: if the agent requests `postgres://risk/profiles/cust-42`, the worker verifies that URI matches `postgres://risk/profiles/{customer_id}` and that `customer_id` in resolved step arguments equals `cust-42`.

Resource reads are read-only boundaries. They do not replace `tools.allow` for side effects — use a **commit** step when the workflow must perform exactly one governed write.

## Execution boundaries

The allowlist is the primary boundary for tool access. [Policies](policies.md) add a second layer — they evaluate step outputs at fixed phases before results are committed or external writes are dispatched.

## Tool payload hygiene

Warden does **not** truncate MCP tool returns in the ReAct loop. The same string is appended to the LLM transcript and stored in `tool_results` for [facts extraction](saga-manifests.md#tool-facts-facts). If a tool returns a payload that overwhelms the context window, fix the **tool contract** — not the orchestration engine.

### Design patterns

| Pattern | When to use |
|---------|-------------|
| **Pagination** | List endpoints accept `limit`, `offset`, `cursor`, or `page_size` so callers fetch one bounded page at a time. |
| **Field projection** | Tools accept a `fields` or sparse-response flag and omit large nested blobs (issue bodies, file contents, audit trails). |
| **Summary vs detail** | Expose a lightweight summary tool (counts, flags, ids) for branching and a separate detail tool when the agent needs one record. |

### Saga authoring

- Prefer **summary tools** in `tools.allow` when the step only needs counts or ids for `when.cel` / `facts`.
- Use **`facts`** JSONPath on small stable fields (e.g. `total_count` from `list_issues`) instead of trusting `_submit` prose for branching — see the [GitHub MCP demo](../../getting-started/demo-github-mcp.md).
- Bind saga **`with`** values onto tool args via **`tools.bind`** (e.g. fixed page size, repo scope) so the model cannot request unbounded pages.
- When context is still tight after tool design, lower **`max_turns`** or split the step. Warden sends the whole conversation on every turn; one that no longer fits the model's context window fails with `CONTEXT_OVERFLOW`.
- Some local servers drop the oldest messages instead of returning an error when a conversation is too long. Configure the server's context size for your longest step.

### Third-party MCP servers

If you do not control the server and a tool returns unbounded JSON, wrap it with a bounded proxy MCP server or narrow the step allowlist to safer tools. Warden will not slice or clip tool JSON at runtime.

## Designing for at-least-once delivery

Warden delivers worker commands **at-least-once** — see [Architecture — Idempotency](../../advanced/architecture.md#idempotency) for claim reap and engine dedup. A worker that crashes *after* calling your external API but *before* emitting a result leaves a command that is delivered again when the claim is reaped.

A commit or undo call is not sent a second time unless the tool says that is safe — see [When a worker stops mid-call](compensation.md#when-a-worker-stops-mid-call). A reason step starts over. So, when you author MCP tools and commit steps:

- Tools that bill, mutate infrastructure, or send messages should be **idempotent** or keyed in your external system, and should say so (`idempotentHint` or the `warden_idempotency_key` argument). Warden can then recover from a crash by itself. Warden sends a stable key with every commit and compensation call — see [Tool idempotency](compensation.md#tool-idempotency). Calls made by a reason step carry no key and **can run twice**: put anything that must not in a commit step.
- Commit steps with side effects and compensation undo handlers share the same boundary — design handlers for safe retry.

## What's next

Next up: [Conditional branching (`when.cel`)](when-cel.md) — learn how to skip steps before they run based on prior context or extracted facts.

## Related

- [Worker manifests → MCP tool sources](worker-manifests.md#mcp-tool-sources) — Streamable HTTP vs stdio, `${ENV:…}` header placeholders, stdio secrets (`config/worker.minimal.yaml`, `config/worker.github-demo.yaml`)
- [Architecture](../../advanced/architecture.md) — transactional outbox and idempotency mechanisms
- [GitHub MCP demo](../../getting-started/demo-github-mcp.md) — Docker stdio on the dev stack (`/var/run/docker.sock`, compose env)
- [Saga manifests](saga-manifests.md) — `tools.allow` and `with` bindings per step
