---
sidebar_position: 8
pagination_prev: getting-started/demo-github-mcp
pagination_next: getting-started/troubleshooting
---

# Configuration

Reference and diagnostic hub for environment variables and on-disk paths: database URLs, `ENGINE_URL`, LLM credentials, `*_ROOT` artifact directories, worker tuning, recovery timeouts, and OpenTelemetry. Use it after the demo arc when wiring production-like settings, and when a demo fails because `.env`, `*_ROOT`, or host vs container paths do not line up — symptom tables on each demo page and [Troubleshooting](troubleshooting.md) are the first stop; this page is the full env catalog and path map.

Copy `.env.example` to `.env` at the repo root and set the variables in the tables below. Process environment variables override `.env` values.

## Runtime context

Warden splits work across processes that may not share the same filesystem view. Under `make up`, engine and worker run in containers while you typically run the CLI on the host.

**Rule of thumb:** The **CLI** needs access to **manifest YAML** (paths you pass to `warden deploy -f …`). The **engine** needs access to **prompts, policies, schemas, and skills** via `*_ROOT` inside its process environment at **step deploy intern**—not your host `./config/...` paths unless Compose mounts those files at the container roots below. Saga start copies artifact pins from Postgres. Workers load those interned documents and do not need those roots at runtime.

### Dev stack (`make up`)

Engine and worker run in containers; you run `warden` on the host.

| Setting | Host (CLI) | Engine / worker (containers) |
|---------|------------|------------------------------|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `.env` — read by Compose `postgres` service | same values bootstrap the DB on first volume init |
| `DB_URL` | `postgres://...@127.0.0.1:5432/engine_db` (host CLI, `make migrate`) | Built by Compose → `...@postgres:5432/...` (**engine + worker**) |
| `ENGINE_URL` | `http://127.0.0.1:8000` (**host CLI + control-plane MCP**) | not set — engine/worker use Postgres, not HTTP to each other |
| `PROMPTS_ROOT` | **Leave unset** in `.env` | `/app/prompts` (engine; set in `docker-compose.yml`) |
| `SKILLS_ROOT` | **Leave unset** in `.env` | `/app/skills` (engine) |
| `POLICIES_ROOT` | **Leave unset** in `.env` | `/app/policies` |
| `SCHEMAS_ROOT` | **Leave unset** in `.env` | `/app/schemas` |

Compose mounts your repo's `./config/` tree into the **engine** container. The host path and container path are different names for the same files:

| Repo path (host disk) | Mount inside container | Read by |
|-----------------------|------------------------|---------|
| `./config/prompts/` | `/app/prompts` | engine (step deploy intern) |
| `./config/skills/` | `/app/skills` | engine (step deploy intern) |
| `./config/policies/` | `/app/policies` | engine |
| `./config/schemas/` | `/app/schemas` | engine |

:::warning[Do not mix host paths into `.env` for Compose]
If you set `PROMPTS_ROOT=./config/prompts` in `.env`, Compose injects that value into containers via `env_file` — but `./config/prompts` does not exist *inside* the container filesystem. The compose file already sets `PROMPTS_ROOT=/app/prompts` (and the other `*_ROOT`s) on the **engine** and mounts `./config/…` there. **Leave `PROMPTS_ROOT`, `SKILLS_ROOT`, `POLICIES_ROOT`, and `SCHEMAS_ROOT` unset in `.env` for standard `make up` workflows** so the engine uses those compose-defined paths instead of a host-relative path that does not resolve inside the image.
:::

`warden deploy -f config/saga.minimal.yaml` reads YAML from your host working tree. After deploy, manifest bodies and interned prompt/skill/policy/schema documents live in Postgres; the engine still reads `*_ROOT` files at **step deploy**. Compensation is a catalog commit-step pin, not a disk file.

### Minimal template (`docker-compose.example.yml`)

Same host `DB_URL`, in-compose `postgres:5432`, and container `*_ROOT` paths as the dev stack. See [Installation → Local development stack](installation.md#local-development-stack).

### Variable quick reference

| Variable | Host CLI | In containers |
|----------|----------|---------------|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `.env` for Compose substitution | `postgres` service bootstrap |
| `DB_URL` | `127.0.0.1:5432` | `postgres:5432` (**engine + worker**) |
| `PROMPTS_ROOT` | leave unset in `.env` | `/app/prompts` (engine) |
| `SKILLS_ROOT` | leave unset in `.env` | `/app/skills` (engine) |
| `POLICIES_ROOT` | leave unset in `.env` | `/app/policies` |
| `SCHEMAS_ROOT` | leave unset in `.env` | `/app/schemas` |
| `ENGINE_URL` | `http://127.0.0.1:8000` (host CLI + control-plane MCP) | not set |

### Database (Compose)

Docker Compose uses two related sets of database variables:

| Variables | Read by | Purpose |
|-----------|---------|---------|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `postgres` service | Bootstrap the database and role on first container start |
| `DB_URL` in `.env` | Host CLI; optional `make migrate` on the host | Reach Postgres via the published port `127.0.0.1:5432` |

Compose **overrides** `DB_URL` for engine, worker, and migrate — those containers connect to `postgres:5432` on the internal network. You do not set their `DB_URL` in `.env`.

**Both the engine and the worker require `DB_URL`.** The outbox is Postgres-native: the engine writes commands and ingests results; the worker claims work and reports `STEP_COMPLETED` / `STEP_FAILED`. Each process must reach the same database—host CLI tools use `127.0.0.1:5432`; in Compose, engine and worker use the internal `postgres:5432` hostname.

Keep `POSTGRES_*` and host `DB_URL` aligned (same user, password, and database name). You can use any values — `admin` / `password` / `engine_db` are the repo defaults, not a hard requirement:

```bash
POSTGRES_DB=engine_db
POSTGRES_USER=admin
POSTGRES_PASSWORD=password
DB_URL=postgres://admin:password@127.0.0.1:5432/engine_db
```

`POSTGRES_*` is applied only when the Postgres data volume is created. Changing credentials in `.env` later does not update an existing volume — run `make reset` or alter the role manually.

Use `127.0.0.1` in host `DB_URL`, not `postgres` — the service hostname resolves only inside Compose.

## Dev stack (Makefile and ports)

When you use `make up`, Postgres data persists in the Docker named volume `engine_db_data`. Stopping containers keeps that volume; deleting it gives you an empty database on the next start.

### Make targets

| Target | Effect |
|--------|--------|
| `make up` | Start dev compose (db, migrate, engine, worker, jaeger, adminer) |
| `make up-db` | Postgres only |
| `make stop` | Stop containers; keep `engine_db_data` |
| `make clean` | Stop and delete `engine_db_data` |
| `make reset` | `make clean` then `make up` |
| `make migrate` | Apply migrations from the host (`DB_URL` → `127.0.0.1:5432`) |
| `make doctor` | Service status + recent migrate, engine, and worker logs |

You normally do not run `make migrate` for a first boot — the one-shot **migrate** service runs before engine and worker start. Use host-side `make migrate` when Postgres is up but you are not using the full compose migrate container. If the engine or worker exits with `Database schema is not initialized`, migrations did not complete — see [Troubleshooting](troubleshooting.md).

### Default ports (dev stack)

| Service | URL |
|---------|-----|
| Engine | http://127.0.0.1:8000 |
| Postgres (from host) | 127.0.0.1:5432 |
| Adminer | http://127.0.0.1:8080 |
| Jaeger | http://127.0.0.1:16686 |

## Environment variables

| Variable | Consumer | Notes |
|----------|----------|-------|
| `DB_URL` | **engine**, **worker**, migrations | **Both engine and worker** need Postgres for the outbox loop. Host: `127.0.0.1:5432`. Compose containers: built from `POSTGRES_*` → `postgres:5432` |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `postgres` service (Compose) | Must match credentials in host `DB_URL` |
| `ENGINE_URL` | **host CLI**, **control-plane MCP** (`warden-mcp`) | `http://127.0.0.1:8000` from your machine (published port). Engine and worker containers do **not** use this variable—they coordinate through Postgres. If you run the CLI or MCP adapter inside the Compose network, use `http://engine:8000` instead of loopback. Optional MCP-only overrides: `WARDEN_MCP_ENGINE_URL`, `WARDEN_MCP_TRANSPORT`, `WARDEN_MCP_HOST`, `WARDEN_MCP_PORT` (see in-repo `mcp/README.md`) |
| `ENGINE_API_HOST` | **engine** | Defaults to `127.0.0.1` when running the engine on the host. Docker Compose sets `0.0.0.0` inside the container and publishes port `8000` on `127.0.0.1` only. The API has no authentication, so put your own access control in front before exposing it |
| `ENGINE_OPENAPI_ENABLED` | **engine** | When `false`, disables `/docs` OpenAPI UI (default `true`) |
| `MANIFEST_MAX_BODY_BYTES` | **engine** | Max `POST /v1/manifests` body size (default 2 MiB) |
| `ENGINE_MAX_IN_FLIGHT` | **engine** | Engine events ingested concurrently per engine process (default `4`). Concurrency is across sagas; one saga's events are still applied one at a time, in order. See [Throughput and parallelism](#throughput-and-parallelism) |
| `OPENAI_API_KEY` | worker | when `provider: openai` — not required for `provider: local` or `provider: mock`. Checked at **step runtime**, not at deploy |
| `ANTHROPIC_API_KEY` | worker | when `provider: anthropic` — Claude models. Checked at **step runtime**, not at deploy |
| `AZURE_OPENAI_API_KEY` | worker | when `provider: azure` — Azure OpenAI / Foundry API key. Checked at **step runtime**, not at deploy |
| `AZURE_OPENAI_ENDPOINT` | worker | when `provider: azure` — Foundry / Azure OpenAI host from the deployment Code sample (e.g. `https://YOUR-RESOURCE.services.ai.azure.com` or `https://YOUR-RESOURCE.openai.azure.com/`). Project portal URLs (`…/api/projects/…`) are normalized. Warden uses `/openai/v1/`. Required at step runtime |
| `WARDEN_AZURE_USE_RESPONSES_API` | worker | when `provider: azure` — set `1`/`true` to use the Responses API; default is Chat Completions (preferred for Azure prompt-cache hits) |
| `WARDEN_AZURE_PROMPT_CACHE_RETENTION` | worker | when `provider: azure` — optional `in_memory` or `24h` passed as `prompt_cache_retention` (Azure has no Anthropic-style cache breakpoints) |
| `LOGGING_LEVEL` | engine, worker | Root JSON log level (`INFO` default; use `DEBUG` for ReAct transcript lines on `warden.react.transcript`) |
| `WARDEN_LOCAL_LLM_BASE_URL` | worker | OpenAI-compatible local endpoint (optional; defaults to `http://localhost:11434/v1`) |
| `GITHUB_PERSONAL_ACCESS_TOKEN` | worker | GitHub MCP demo only (stdio `env_inherit`) |
| `${ENV:…}` in worker manifest | worker | Streamable HTTP MCP auth — names like `COMPANY_MCP_TOKEN` referenced in `tool_sources[].headers`; set on worker, not in YAML |

Under Compose, `.env` is injected when a container **starts**. After you add or change worker-scoped variables (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT`, `WARDEN_LOCAL_LLM_BASE_URL`, MCP tokens), restart the worker — not the engine: `docker compose up -d worker`. A step that already failed with missing credentials stays failed until you retry it or start a new saga instance.

For **hosted Streamable HTTP MCP**, declare headers in the worker manifest with `${ENV:VAR}` placeholders and set `VAR` on the worker process. Example worker manifest:

```yaml
headers:
  Authorization: "Bearer ${ENV:COMPANY_MCP_TOKEN}"
```

```bash
# .env (worker container via env_file)
COMPANY_MCP_TOKEN=your-bearer-token
```

See [MCP and tools → Hosted MCP authentication](../guides/manifests/mcp-and-tools.md#hosted-mcp-authentication-streamable-http) and [Worker manifests](../guides/manifests/worker-manifests.md#mcp-tool-sources).

A minimal `.env` for Compose + host CLI / control-plane MCP:

```bash
POSTGRES_DB=engine_db
POSTGRES_USER=admin
POSTGRES_PASSWORD=password
DB_URL=postgres://admin:password@127.0.0.1:5432/engine_db
ENGINE_URL=http://127.0.0.1:8000
OPENAI_API_KEY=sk-...
```

For the **local Quickstart path**, set `WARDEN_LOCAL_LLM_BASE_URL` and deploy `config/worker.local-minimal.yaml`:

```bash
WARDEN_LOCAL_LLM_BASE_URL=http://host.docker.internal:11434/v1
```

For the **mock demo**, omit both — use `provider: mock` manifests.

### Local LLM under Docker (Ollama)

Warden does **not** run Ollama in Compose. You install and start Ollama on the **host** (`systemctl start ollama` or the desktop app), pull the model named in your worker manifest (`ollama pull llama3.2`), then point the **worker container** at that HTTP API.

Two common gotchas when the worker runs in Docker but Ollama runs on the host:

1. **Ollama binds to loopback only** — default is `127.0.0.1:11434`, which containers cannot reach. Set `OLLAMA_HOST` on the Ollama service so it accepts traffic from the Docker bridge, then restart Ollama:

   ```bash
   sudo mkdir -p /etc/systemd/system/ollama.service.d
   sudo tee /etc/systemd/system/ollama.service.d/override.conf <<'EOF'
   [Service]
   Environment="OLLAMA_HOST=0.0.0.0:11434"
   EOF
   sudo systemctl daemon-reload
   sudo systemctl restart ollama
   ```

   Confirm with `ss -tlnp | grep 11434` — you want `0.0.0.0:11434`, not only `127.0.0.1`. Binding to all interfaces is fine for local dev; restrict port `11434` with a firewall if the machine is on an untrusted network.

2. **`host.docker.internal` on Linux** — Docker Desktop defines this hostname automatically; native Linux Docker often does not. The repo's `docker-compose.yml` (and `docker-compose.example.yml`) add `extra_hosts` on the **worker** service:

   ```yaml
   extra_hosts:
     - "host.docker.internal:host-gateway"
   ```

   Recreate the worker after adding it: `docker compose up -d worker`. If you use a custom Compose file without `extra_hosts`, set `WARDEN_LOCAL_LLM_BASE_URL` to your Docker bridge gateway instead (for example `http://172.18.0.1:11434/v1` — inspect with `docker inspect <worker-container> --format '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}'`).

**Worker manifest:** `provider: local` and `model_name` matching `ollama list` — see `config/worker.local-minimal.yaml`.

**Smoke tests:**

```bash
# Host — Ollama API up
curl http://127.0.0.1:11434/v1/models

# Worker container — DNS + HTTP to host Ollama
docker compose exec worker python -c "
import socket, urllib.request
print(socket.gethostbyname('host.docker.internal'))
print(urllib.request.urlopen('http://host.docker.internal:11434/v1/models', timeout=5).read()[:200])
"
```

After changing `.env` or Compose networking, restart the worker (`docker compose up -d worker`). Failed saga steps stay `FAILED` until you retry or start a new instance — see [Demo: Quickstart → When a step shows `FAILED`](demo-quickstart.md#when-a-step-shows-failed).

## Disk artifact roots

Worker, step, and saga **manifest YAML** is stored in Postgres when you `warden deploy`. Prompts, policies, output schemas, and skills are authoring files the engine reads at **step deploy**, then interns into `catalog_artifacts`. Step bodies keep readable refs plus artifact IDs. Saga start copies those pins onto the instance; runtime gates and workers load documents by pin.

| Variable | Resolves | Consumer |
|----------|----------|----------|
| `PROMPTS_ROOT` | `prompt: foo.j2` → `{root}/foo.j2` | engine (step deploy intern) |
| `SKILLS_ROOT` | `skills.allow: [{name: triage}]` → `{root}/<worker>/triage.md` | engine (step deploy intern) |
| `POLICIES_ROOT` | `policy: gate.yaml` → `{root}/gate.yaml` | engine (step deploy intern) |
| `SCHEMAS_ROOT` | `output_schema: triage.json` → `{root}/triage.json` | engine (step deploy intern) |

Each value is a path relative to the root — subdirectories are allowed (e.g. `policy: teams/marketing/gate.yaml`). Use paths **with file extensions**.

Repo defaults under `./config/` are `prompts`, `skills`, `policies`, and `schemas`.

## Worker tuning

Adjust these for your workload and model context window. Large MCP tool returns are governed at the **tool contract** layer (pagination, field projection) — see [MCP and tools → Tool payload hygiene](../guides/manifests/mcp-and-tools.md#tool-payload-hygiene). Warden does not truncate tool payloads or shorten the ReAct transcript: every turn sends the whole conversation, which keeps prompt caching effective. A step that outgrows the model's context window fails with `CONTEXT_OVERFLOW`.

| Variable | Default | Purpose |
|----------|---------|---------|
| `WORKER_MAX_IN_FLIGHT` | `1` | Max concurrent step commands handled by **one worker process** (outbox consumer semaphore) |
| `WARDEN_GATEWAY_URL` | unset | Address at which [external agents](../guides/external-agents.md) reach this worker process. Unset: no port is opened |
| `WARDEN_GATEWAY_HOST` | `0.0.0.0` | Interface the worker listens on for external agents |
| `WARDEN_GATEWAY_PORT` | `8090` | Port the worker listens on for external agents |
| `WARDEN_REACT_SUBMIT_TEXT_RETRIES` | `1` | On `react` submit steps, how many soft recoveries to attempt when the model exits with prose instead of `_submit` (`0` = fail immediately) |
| `WARDEN_MAX_STEP_TOKENS` | unset / `0` | Process-wide fallback token budget for reason steps that omit `max_step_tokens`; `0` or unset = no fallback |
| `WARDEN_MAX_COMPLETION_TOKENS` | unset / `0` | Process-wide fallback per-call generation cap for reason steps that omit `max_completion_tokens`; `0` or unset = no Warden override |

On **`react` submit** steps, tool return text that matches failure heuristics normally raises `TOOL_OUTPUT_ERROR` and fails the step. A narrow set of **recoverable** mismatches (default: `old_text` miss/ambiguous/empty, write “file exists”, missing path, patch-apply text failures, directory/file-type mistakes, and Pydantic tool-arg validation messages) are instead appended as tool-role messages — with a one-line recovery hint — so the model can re-read and retry within `max_turns`. MCP `CallToolResult.isError` payloads are normalized to `Error:` and follow the same path. Recoverable **invoke exceptions** (e.g. `IsADirectoryError`) are converted to `Error:` strings instead of aborting with `TOOL_INVOKE_FAILED`; infrastructure failures (MCP transport, connection/timeout, docker/container death — including when nested inside an `ExceptionGroup`) still hard-fail the step. `apply_patch_sandbox` JSON rejects (`{"ok": false, "phase": ...}`) already stay in-transcript; they get the same hint. `MCP error` / invalid-argument style failures stay hard. Enterprise plugins may override via `ToolLifecycleHooks.tool_output_is_recoverable`.

### LLM JSON admission

Before strict JSON Schema validation, the worker **admits** sloppy LLM-authored JSON against the declared schema. This is always on (no env var) and helps local OpenAI-compatible models (Ollama, vLLM) that often emit stringified JSON where the schema expects typed values — for example `commands: '["echo ok"]'` when a tool declares `commands` as an `array`, or `feasible: "false"` when `output_schema` requires a boolean.

Applies to:

- MCP tool arguments (against each tool's `inputSchema`) on **`react`** steps
- Reason-step **`output_schema`** for `_submit` payloads (**`react`**) and structured completion (**`simple`**)

Does **not** apply to commit-step tool `output.data` (MCP/server JSON) or non-LLM governance tool inputs.

| Behavior | Detail |
|----------|--------|
| Depth | Two levels: top-level fields, plus one nested level inside arrays and objects |
| Coercions | Stringified JSON arrays/objects; scalar strings → `integer`, `number`, or `boolean` when unambiguous |
| Nullable unions | Union `type` arrays (e.g. `["string", "null"]`) and simple `anyOf`/`oneOf` `[T, null]` supported; string `"null"` / `"none"` (case-insensitive, trimmed) coerces to JSON `null` when the schema allows it |
| Omit nulls | Present JSON `null` on a field whose schema does **not** allow null is dropped (treated as absent) before validation; intentional nulls on nullable fields are kept |
| `string` fields | Never JSON-parsed (a string value that looks like JSON stays a string) |
| Best-effort | Values that cannot be coerced are left unchanged; validation may still fail downstream |
| Limitation | Schemas deeper than two levels are not recursively coerced; deeply nested mistakes may still fail |

Governance audit hashes for MCP tool calls record the **raw** LLM tool args, not the admitted values passed to MCP. Admitted reason-step payloads are what land in saga `output.data`.

### Throughput and parallelism

Parallelism happens **across** saga instances, never inside one. The engine still schedules **one forward step at a time** per saga instance—steps in the same workflow do not run concurrently. Throughput across **many** saga instances comes from how many worker commands your fleet can execute at once, and how many engine events each engine process ingests at once.

Both processes consume the outbox the same way: each poll claims (flips to `IN_PROGRESS`) **only as many rows as it has free handler slots**, so unstarted work stays `PENDING`—visible to other replicas, and never stranded in a crashed process's memory.

| Process | Setting | Default | What runs concurrently |
|---------|---------|---------|------------------------|
| Worker | `WORKER_MAX_IN_FLIGHT` | `1` | Step commands (LLM / MCP work) in one worker process |
| Engine | `ENGINE_MAX_IN_FLIGHT` | `4` | Engine events (`STEP_COMPLETED`, HITL decisions, …) of **different** sagas in one engine process |

**Engine ordering guarantee.** The engine consumer claims an event only when no earlier event of the same saga is still pending or in progress, so each saga's events are applied one at a time in the order they were written—exactly as with a serial engine, and across engine replicas too. Each ingest transaction also locks its saga row, so a saga is never advanced by two transactions at once. A saga whose event is stuck `IN_PROGRESS` (e.g. the engine crashed mid-event) waits for outbox reap; other sagas are unaffected.

| Scale lever | Effect |
|-------------|--------|
| Raise `WORKER_MAX_IN_FLIGHT` on one process | That process may execute multiple step commands concurrently (different sagas, or different steps that are already queued) |
| Run more worker replicas | More processes compete for outbox rows—each replica usually keeps `WORKER_MAX_IN_FLIGHT=1` unless you have a reason to combine both |
| Raise `ENGINE_MAX_IN_FLIGHT` | More sagas advance at once when many worker results / HITL decisions arrive together |

Example: four worker containers with default `WORKER_MAX_IN_FLIGHT=1` can execute up to four step commands at once, usually for four different saga instances. One container with `WORKER_MAX_IN_FLIGHT=4` can do the same from a single process, at the cost of more concurrent LLM/MCP load and DB connections in that process.

**Connection pool sizing.** Every in-flight handler holds one Postgres connection for its transaction, and each process also needs connections for its own API / reap loops. Keep `*_MAX_IN_FLIGHT` **below** the process's pool size—Tortoise defaults to `maxsize=5`; raise it with a `DB_URL` query parameter, e.g. `postgres://…/engine_db?maxsize=12`. Engine and worker log a warning at startup when the pool is too small for the configured concurrency.

## Stopping a worker {/* #stopping-a-worker */}

On SIGTERM or Ctrl-C a worker stops taking steps and lets the running ones finish for `WORKER_SHUTDOWN_GRACE_SECONDS` (default `20`). It then stops the rest and puts them back in the queue, so another worker starts them again right away. A second signal skips the wait.

A step that is started again can repeat tool calls it already made. To avoid that on deploys, set the grace period to the length of your longest steps. Your platform must wait longer than the grace period before it kills the process, with about 15 seconds to spare: `stop_grace_period` in Compose, `terminationGracePeriodSeconds` on Kubernetes (30 by default). A worker that is killed outright recovers through the timeouts below.

The **engine** stops in the same way, within 10 seconds and with nothing to configure: it takes no more events, finishes or hands back the running ones, then stops its API.

## Recovery timeouts {/* #recovery-timeouts */}

Background loops in the worker and engine processes recover from worker crashes and outbox consumer stalls. A worker renews its claim and outbox row while a step runs, so these windows do **not** need to exceed step duration. They set how soon another worker takes over after a crash. How long a step may run is its manifest's [`timeout_seconds`](../guides/manifests/saga-manifests.md).

| Variable | Default | Consumer | Purpose |
|----------|---------|----------|---------|
| `WORKER_STALE_CLAIM_SECONDS` | `120` | worker | Reap unfinished `processed_commands` claims not renewed for this long. Renewal runs every quarter of the smaller of this and `OUTBOX_STALE_IN_PROGRESS_SECONDS` |
| `WORKER_CLAIM_REAP_INTERVAL_SECONDS` | `60` | worker | Claim reap tick interval |
| `OUTBOX_STALE_IN_PROGRESS_SECONDS` | `120` | engine, worker | Reap outbox rows `IN_PROGRESS` and not updated for this long |
| `OUTBOX_REAP_INTERVAL_SECONDS` | `60` | engine, worker | Outbox reap tick interval |
| `OUTBOX_REAP_BATCH_SIZE` | `20` | engine, worker | Max rows reaped per tick per topic |
| `OUTBOX_POLL_INTERVAL_S` | `1.0` | engine, worker | Idle wait / safety-poll interval for the Postgres outbox consumer |
| `OUTBOX_WAKE_ENABLED` | `false` | engine, worker | When `true`, wake on topic-scoped `LISTEN/NOTIFY` after empty polls (payload still in `outbox_events`) |

A worker that loses its claim (or cannot renew it before the window ends) cancels the step, logs `claim_superseded`, and reports nothing. Frequent supersession means workers are stalling or losing the database for longer than the window; raise it. Keep worker clocks in sync: staleness compares timestamps written by different hosts.

Operator recovery (after automation): `warden saga retry-step` / `warden saga retry-compensation`. **`--force` on commit steps requires `--allow-destructive`** (duplicate side-effect risk). See [Saga recovery](../guides/cli/saga-recovery.md).

## Observability (OpenTelemetry)

Engine and worker export **traces** over OTLP gRPC at startup. Warden reads these settings from the environment:

| Variable | Default | Consumer | Purpose |
|----------|---------|----------|---------|
| `OTLP_ENDPOINT` | unset | engine, worker | Collector URL (for example `http://127.0.0.1:4317` or `http://jaeger:4317` in Compose) |
| `OTLP_INSECURE` | `true` | engine, worker | Plaintext gRPC when `true`; set `false` for TLS |

When `OTLP_ENDPOINT` is unset, the OpenTelemetry SDK may still honor `OTEL_EXPORTER_OTLP_ENDPOINT` and other standard `OTEL_EXPORTER_OTLP_*` variables on the process.

With **`make up`**, Compose already points engine and worker at Jaeger (`OTLP_ENDPOINT=http://jaeger:4317`). Open the UI at [http://127.0.0.1:16686](http://127.0.0.1:16686) and filter traces on attribute `saga.id` (your Warden `trace_id` from `warden start saga`).

For correlation fields, TLS, vendor headers, and debugging workflows, see [Observability](../guides/observability.md).

:::info[Enterprise tier]
The open-core kernel ships engine, workers, CEL policies, HITL gates, compensation, and Postgres-backed saga state—enough to build and run governed workflows in your own infrastructure.

For compliance-grade capabilities—forensic audit history, extended operational enforcement, and related enterprise features—see [Open Core vs Enterprise](open-core-vs-enterprise.md).
:::

## LLM retries (automated backoff)

`WARDEN_LLM_RETRY_*` variables configure **transient LLM API resilience** inside the worker — network blips, rate limits, and short provider outages on each `ainvoke` call (ReAct turns on **`react`** steps, the single call on **`simple`** steps). The worker retries with exponential backoff and jitter; when the provider suggests a wait (`Retry-After` or “Please try again in Xs”), the sleep is **at least** that duration (still capped by `WARDEN_LLM_RETRY_MAX_DELAY_S`). It does **not** restart a failed saga step, re-run compensation, or replace operator actions.

| Variable | Default | Purpose |
|----------|---------|---------|
| `WARDEN_LLM_RETRY_ENABLED` | `true` | Toggle backoff wrapper around LLM calls |
| `WARDEN_LLM_RETRY_MAX_ATTEMPTS` | `3` | Max attempts per LLM call (including the first) |
| `WARDEN_LLM_RETRY_BASE_DELAY_S` | `1.0` | Initial backoff delay (seconds) |
| `WARDEN_LLM_RETRY_MAX_DELAY_S` | `60.0` | Hard cap on sleep (backoff and provider wait hints) |

## LLM schema soft-retries (validation feedback)

`WARDEN_LLM_SCHEMA_RETRY_*` configures a **separate attempt counter** for validation recovery: when reason-step structured output or `_submit` fails `output_schema` validation, the worker re-invokes the LLM with the validation error in the transcript (up to N attempts, including the first). This is not the same as transient HTTP backoff above — schema soft-retries only apply to `OUTPUT_SCHEMA_VALIDATION_FAILED`, not parse failures, missing `_submit`, or MCP tool errors. Soft-retry usage still accumulates toward `max_step_tokens`.

On **`react`** steps, each soft-retry continues the same transcript and draws remaining iterations from the step’s `max_turns` budget (`remaining = max_turns − assistant turns already used`). A late invalid `_submit` can leave little room to recover — size `max_turns` with a bad-submit retry in mind. **`simple`** ignores `max_turns`; each soft-retry is a fresh structured completion with feedback in the message list.

| Variable | Default | Purpose |
|----------|---------|---------|
| `WARDEN_LLM_SCHEMA_RETRY_ENABLED` | `true` | Toggle schema soft-retries on reason steps |
| `WARDEN_LLM_SCHEMA_RETRY_MAX_ATTEMPTS` | `3` | Max validation attempts per step (including the first) |

| If you need… | Use… |
|--------------|------|
| Backoff on a transient provider error during execution | `WARDEN_LLM_RETRY_*` (above) |
| Re-invoke after bad JSON shape / schema mismatch | `WARDEN_LLM_SCHEMA_RETRY_*` (above) |
| An operator to re-run a paused human-gated step | `warden review retry` — see [HITL review](../guides/cli/hitl-review.md) |
| Recovery after a forward step is stuck `IN_PROGRESS` | `warden saga retry-step` — see [Saga recovery](../guides/cli/saga-recovery.md) |
| Recovery after compensation failed or stalled | `warden saga retry-compensation` |
| Recovery after the step has already failed (normal path) | Saga FSM and compensation — no env var auto-restarts the step |

## What's next

Path mismatches between host and container are the most common deploy failure—start with [Runtime context](#runtime-context) when `./config/...` works on the host but registration or execution fails inside Docker. For active errors, see [Troubleshooting](troubleshooting.md).

For saga authoring, MCP wiring, and policy design, continue to [Guides → Manifests and artifacts](../guides/manifests/overview.md). For a lean deployment layout without dev-only services, start from `docker-compose.example.yml` in the repo root.

## Related

- [Installation](installation.md)
- [Troubleshooting](troubleshooting.md)
- [Observability](../guides/observability.md)
