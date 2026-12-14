"""Saga start / child spawn query budgets.

Starting a saga reads its definition, the catalog steps it uses and (when keyed) the
idempotency index once each, and writes its step rows in one INSERT — independent of how many
steps the saga has. Spawning children reads shared data once per spawn (definition, catalog
steps, idempotency keys, link rows) and hydrates the child blueprint once per spawn.
"""

from __future__ import annotations

from collections import Counter

import pytest
from common.models import (
    SagaChild,
    SagaDefinition,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepDefinition,
    WorkerDefinition,
)
from engine.api.saga_errors import StartIdempotencyConflictError
from engine.api.saga_start import start_saga
from engine.logic import process_saga_event
from tests.factories import pin_catalog_step_body, step_definition_body, worker_definition_body
from tests.postgres.engine_harness import (
    deploy_parent_child_definitions,
    ingest_pending_concurrently,
)

pytestmark = pytest.mark.postgres


async def _deploy(n_steps: int, *, name: str = "sz", distinct: int | None = None) -> None:
    """A linear saga of ``n_steps`` steps over ``distinct`` catalog step definitions."""
    distinct = distinct or n_steps
    if not await WorkerDefinition.filter(name="w").exists():
        await WorkerDefinition.create(
            namespace="default", name="w", version="1.0.0", body=worker_definition_body(name="w")
        )
    for i in range(distinct):
        if await StepDefinition.filter(name=f"s{i}").exists():
            continue
        await StepDefinition.create(
            namespace="default",
            name=f"s{i}",
            version="1.0.0",
            body=await pin_catalog_step_body(
                step_definition_body(
                    name=f"s{i}",
                    worker="w",
                    prompt="noop.j2",
                    tools={"allow": []},
                    **{"agent-adapter": "simple", "timeout_seconds": 600},
                )
            ),
        )
    steps = [
        {"id": f"st{j}", "use": f"s{j % distinct}", "version": "1.0.0", "with": {}}
        for j in range(n_steps)
    ]
    await SagaDefinition.create(
        namespace="default",
        name=name,
        version="1.0.0",
        body={
            "kind": "saga",
            "name": name,
            "namespace": "default",
            "version": "1.0.0",
            "steps": steps,
        },
    )


def _counts(rec) -> Counter:
    return Counter(
        (s.kind, s.table)
        for s in rec.statements
        if s.kind in ("SELECT", "INSERT", "UPDATE", "DELETE") and s.table != "-"
    )


# --- start_saga ----------------------------------------------------------------------------


@pytest.mark.parametrize("n_steps", [1, 12])
@pytest.mark.parametrize("keyed", [False, True])
async def test_start_cost_is_independent_of_saga_size(sql_recorder, n_steps, keyed):
    await _deploy(n_steps)

    async with sql_recorder.recording():
        result = await start_saga(
            namespace="default",
            name="sz",
            version="1.0.0",
            input={},
            idempotency_key="k-1" if keyed else None,
        )

    assert result.created
    expected = {
        ("SELECT", "saga_definitions"): 1,
        ("SELECT", "step_definitions"): 1,
        ("INSERT", "saga_instances"): 1,
        ("INSERT", "saga_step_instances"): 1,
        ("INSERT", "outbox_events"): 1,
    }
    if keyed:
        expected[("SELECT", "saga_instances")] = 1
    assert _counts(sql_recorder) == expected, sql_recorder.describe()
    assert await SagaStepInstance.filter(saga_trace_id=result.trace_id).count() == n_steps


async def test_idempotent_replay_is_two_reads_and_no_writes(sql_recorder):
    await _deploy(3)
    first = await start_saga(
        namespace="default", name="sz", version="1.0.0", input={}, idempotency_key="k-1"
    )

    async with sql_recorder.recording():
        again = await start_saga(
            namespace="default", name="sz", version="1.0.0", input={}, idempotency_key="k-1"
        )

    assert (again.trace_id, again.created) == (first.trace_id, False)
    assert _counts(sql_recorder) == {
        ("SELECT", "saga_definitions"): 1,
        ("SELECT", "saga_instances"): 1,
    }, sql_recorder.describe()
    assert await SagaInstance.all().count() == 1


async def test_key_used_by_another_definition_still_conflicts():
    await _deploy(2, name="one")
    await _deploy(2, name="two")
    await start_saga(
        namespace="default", name="one", version="1.0.0", input={}, idempotency_key="k"
    )

    with pytest.raises(StartIdempotencyConflictError):
        await start_saga(
            namespace="default", name="two", version="1.0.0", input={}, idempotency_key="k"
        )
    assert await SagaInstance.all().count() == 1


async def test_same_key_in_another_namespace_is_independent():
    await _deploy(1)
    first = await start_saga(
        namespace="default", name="sz", version="1.0.0", input={}, idempotency_key="k"
    )
    other = await SagaInstance.get(trace_id=first.trace_id)
    other.namespace = "elsewhere"  # same key, other tenant
    await other.save(update_fields=["namespace"])

    again = await start_saga(
        namespace="default", name="sz", version="1.0.0", input={}, idempotency_key="k"
    )
    assert again.created and again.trace_id != first.trace_id


async def test_missing_or_inactive_catalog_steps_are_all_reported():
    from common.catalog_errors import CatalogDefinitionNotFoundError, InactiveCatalogDefinitionError

    await _deploy(3)
    await StepDefinition.filter(name="s1").delete()
    with pytest.raises(CatalogDefinitionNotFoundError, match="s1@1.0.0"):
        await start_saga(namespace="default", name="sz", version="1.0.0", input={})

    await _deploy(3, name="sz2")  # re-creates s1
    await StepDefinition.filter(name__in=["s0", "s2"]).update(is_active=False)
    with pytest.raises(InactiveCatalogDefinitionError, match=r"s0@1\.0\.0.*s2@1\.0\.0"):
        await start_saga(namespace="default", name="sz2", version="1.0.0", input={})
    assert await SagaInstance.all().count() == 0


# --- bulk materialization keeps rows identical ------------------------------------------


async def test_bulk_materialized_rows_match_single_row_creates():
    """Rows written by the bulk INSERT equal what ``SagaStepInstance.create`` would write."""
    from engine.step_materialize import _step_create_fields

    await _deploy(4)
    trace_id = (
        await start_saga(namespace="default", name="sz", version="1.0.0", input={})
    ).trace_id
    saga = await SagaInstance.get(trace_id=trace_id)
    bulk_rows = await SagaStepInstance.filter(saga_trace_id=trace_id).order_by("forward_seq")

    ignore = {"span_id", "idempotency_key", "started_at", "saga_trace_id", "saga_id"}
    for row, spec in zip(bulk_rows, saga.frozen_steps, strict=True):
        fields = _step_create_fields(
            saga=saga, step_spec=spec, forward_seq=row.forward_seq, order_index=row.order_index
        )
        fields["idempotency_key"] += "-reference"
        reference = await SagaStepInstance.create(**fields)
        reference = await SagaStepInstance.get(span_id=reference.span_id)
        for name in SagaStepInstance._meta.fields_db_projection:
            if name in ignore:
                continue
            assert getattr(row, name) == getattr(reference, name), name
        assert row.started_at is not None
        assert row.saga_trace_id == trace_id


# --- child spawn -------------------------------------------------------------------------


async def _spawn(sql_recorder, children: int):
    await deploy_parent_child_definitions(children=children)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    await ingest_pending_concurrently()  # SAGA_STARTED → plan dispatched
    plan = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="plan")
    items = [{"id": f"item-{i}"} for i in range(children)]
    async with sql_recorder.recording():
        await process_saga_event(
            {
                "event_type": "STEP_COMPLETED",
                "saga_trace_id": parent_id,
                "namespace": "default",
                "step_span_id": plan.span_id,
                "output": {"data": {"items": items}},
            }
        )
    return parent_id


@pytest.mark.parametrize("children", [2, 8])
async def test_spawn_reads_shared_data_once_per_spawn(sql_recorder, children):
    parent_id = await _spawn(sql_recorder, children)
    counts = _counts(sql_recorder)

    assert await SagaInstance.filter(parent_trace_id=parent_id).count() == children
    # read once per spawn, whatever the number of children
    assert counts[("SELECT", "saga_definitions")] == 1, sql_recorder.describe()
    assert counts[("SELECT", "step_definitions")] == 1, sql_recorder.describe()
    # one row each per child: saga, its (bulk) step rows, SAGA_STARTED, link
    assert counts[("INSERT", "saga_instances")] == children
    assert counts[("INSERT", "saga_step_instances")] == children
    assert counts[("INSERT", "saga_children")] == children


async def test_spawn_cost_grows_only_by_per_child_writes(sql_recorder):
    await _spawn(sql_recorder, 2)
    small = _counts(sql_recorder)
    await _reset_tables()
    await _spawn(sql_recorder, 8)
    large = _counts(sql_recorder)
    reads_small = sum(v for (kind, _), v in small.items() if kind == "SELECT")
    reads_large = sum(v for (kind, _), v in large.items() if kind == "SELECT")
    assert reads_large == reads_small, (small, large)


async def test_spawn_hydrates_the_child_blueprint_once(mocker):
    import engine.api.saga_start as saga_start

    spy = mocker.spy(saga_start, "hydrate_authoring_body_to_frozen_steps")
    parent_id = await _spawn_plain(children=5)

    child_hydrations = [c for c in spy.call_args_list if c.kwargs["name"] == "conc-child"]
    assert len(child_hydrations) == 1
    frozen = await SagaInstance.filter(parent_trace_id=parent_id).values_list(
        "frozen_steps", flat=True
    )
    assert len(frozen) == 5 and all(f == frozen[0] for f in frozen)


async def test_duplicate_item_ids_reuse_one_child():
    """Same item id twice → same idempotency key → one child, listed twice (unchanged)."""
    await deploy_parent_child_definitions(children=3)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    await ingest_pending_concurrently()
    plan = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="plan")
    items = [{"id": "a"}, {"id": "a"}, {"id": "b"}]
    await process_saga_event(
        {
            "event_type": "STEP_COMPLETED",
            "saga_trace_id": parent_id,
            "namespace": "default",
            "step_span_id": plan.span_id,
            "output": {"data": {"items": items}},
        }
    )
    assert await SagaInstance.filter(parent_trace_id=parent_id).count() == 2
    assert await SagaChild.filter(parent_trace_id=parent_id).count() == 2
    spawn = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="dispatch")
    listed = spawn.output_payload["data"]["children"]
    assert [c["item_id"] for c in listed] == ["a", "a", "b"]
    assert listed[0]["child_trace_id"] == listed[1]["child_trace_id"]


async def test_respawn_reuses_existing_children_and_links():
    """Re-running a spawn (operator retry-step) creates no new children or links."""
    from engine.child_sagas import execute_spawn_sagas
    from tortoise.transactions import in_transaction

    parent_id = await _spawn_plain(children=4)
    before = sorted(
        await SagaInstance.filter(parent_trace_id=parent_id).values_list("trace_id", flat=True)
    )
    parent = await SagaInstance.get(trace_id=parent_id)
    spawn = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="dispatch")
    spawn.status = "IN_PROGRESS"
    await spawn.save(update_fields=["status"])

    async with in_transaction() as conn:
        await execute_spawn_sagas(saga=parent, step=spawn, db_conn=conn)

    after = sorted(
        await SagaInstance.filter(parent_trace_id=parent_id).values_list("trace_id", flat=True)
    )
    assert after == before
    assert await SagaChild.filter(parent_trace_id=parent_id).count() == 4
    spawn = await SagaStepInstance.get(span_id=spawn.span_id)
    assert sorted(c["child_trace_id"] for c in spawn.output_payload["data"]["children"]) == before


# --- helpers -----------------------------------------------------------------------------


async def _spawn_plain(children: int) -> str:
    await deploy_parent_child_definitions(children=children)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    await ingest_pending_concurrently()
    plan = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="plan")
    await process_saga_event(
        {
            "event_type": "STEP_COMPLETED",
            "saga_trace_id": parent_id,
            "namespace": "default",
            "step_span_id": plan.span_id,
            "output": {"data": {"items": [{"id": f"item-{i}"} for i in range(children)]}},
        }
    )
    assert (await SagaInstance.get(trace_id=parent_id)).status == SagaStatus.RUNNING
    return parent_id


async def _reset_tables() -> None:
    from tests.postgres.conftest import _TRUNCATE_SQL
    from tortoise import Tortoise

    await Tortoise.get_connection("default").execute_script(_TRUNCATE_SQL)


async def test_bulk_created_steps_can_be_saved_afterwards(sql_recorder):
    """Returned instances behave like ``create`` results: a later *full* ``save()`` (no
    ``update_fields``; used on loop / recovery paths) is an UPDATE, not a second INSERT."""
    from engine.step_materialize import materialize_executable_steps
    from tortoise.transactions import in_transaction

    await _deploy(2)
    trace_id = (
        await start_saga(namespace="default", name="sz", version="1.0.0", input={})
    ).trace_id
    saga = await SagaInstance.get(trace_id=trace_id)
    async with in_transaction() as conn:
        created = await materialize_executable_steps(
            saga=saga,
            step_specs=[dict(s, id=f"{s['id']}-again") for s in saga.frozen_steps],
            start_forward_seq=10,
            start_order_index=10,
            conn=conn,
        )
        created[0].when_cel = "true"
        async with sql_recorder.recording():
            await created[0].save(using_db=conn)

    assert sql_recorder.count("UPDATE", "saga_step_instances") == 1
    assert sql_recorder.count("INSERT") == 0
    assert (await SagaStepInstance.get(span_id=created[0].span_id)).when_cel == "true"


async def test_loop_iteration_body_is_minted_in_one_insert(sql_recorder):
    await _deploy(2)
    body = {
        "kind": "saga",
        "name": "lp",
        "namespace": "default",
        "version": "1.0.0",
        "steps": [
            {
                "id": "refine",
                "kind": "loop",
                "max_iterations": 3,
                "until": {"cel": "loop.iteration >= 2"},
                "steps": [
                    {"id": "attempt", "use": "s0", "version": "1.0.0", "with": {}},
                    {"id": "check", "use": "s1", "version": "1.0.0", "with": {}},
                ],
            }
        ],
    }
    await SagaDefinition.create(namespace="default", name="lp", version="1.0.0", body=body)
    trace_id = (
        await start_saga(namespace="default", name="lp", version="1.0.0", input={})
    ).trace_id
    await ingest_pending_concurrently()  # SAGA_STARTED → attempt dispatched
    for step_id in ("attempt", "check"):
        step = await SagaStepInstance.get(saga_trace_id=trace_id, step_id=step_id, iteration=1)
        async with sql_recorder.recording():
            await process_saga_event(
                {
                    "event_type": "STEP_COMPLETED",
                    "saga_trace_id": trace_id,
                    "namespace": "default",
                    "step_span_id": step.span_id,
                    "output": {"data": {}},
                }
            )

    # completing the last body step (check) minted iteration 2's two body rows at once
    assert sql_recorder.count("INSERT", "saga_step_instances") == 1, sql_recorder.describe()
    assert await SagaStepInstance.filter(saga_trace_id=trace_id, iteration=2).count() == 2
