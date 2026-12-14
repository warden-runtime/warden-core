from unittest.mock import MagicMock

from common.compensation import forward_eligible_for_compensation, forward_step_has_compensation
from common.models import StepStatus


def _forward_stub(**kwargs):
    stub = MagicMock()
    stub.compensation_definition = kwargs.get("compensation_definition")
    stub.compensation_definition_name = kwargs.get("compensation_definition_name")
    stub.status = kwargs.get("status", StepStatus.COMPLETED)
    stub.step_kind = kwargs.get("step_kind", "reason")
    return stub


def test_forward_step_has_compensation_false_when_none() -> None:
    assert forward_step_has_compensation(_forward_stub(compensation_definition=None)) is False


def test_forward_step_has_compensation_true_when_declared() -> None:
    assert (
        forward_step_has_compensation(
            _forward_stub(compensation_definition={"worker": "w", "worker_version": "1"})
        )
        is True
    )


def test_forward_step_has_compensation_true_when_pin_set() -> None:
    assert (
        forward_step_has_compensation(
            _forward_stub(
                compensation_definition=None, compensation_definition_name="cancel-payment"
            )
        )
        is True
    )


def test_spawn_always_has_compensation() -> None:
    assert (
        forward_step_has_compensation(
            _forward_stub(step_kind="spawn_sagas", compensation_definition=None)
        )
        is True
    )


def test_join_skips_compensation() -> None:
    assert (
        forward_step_has_compensation(
            _forward_stub(step_kind="join_sagas", compensation_definition={"worker": "w"})
        )
        is False
    )


def test_forward_eligible_for_compensation_includes_in_progress() -> None:
    assert forward_eligible_for_compensation(_forward_stub(status=StepStatus.IN_PROGRESS)) is True


def test_forward_eligible_for_compensation_excludes_pending() -> None:
    assert forward_eligible_for_compensation(_forward_stub(status=StepStatus.PENDING)) is False


async def test_compensation_candidate_q_matches_python_predicates() -> None:
    """The SQL filter used by the LIFO walk selects exactly the rows the Python predicates do."""
    import itertools

    from common.compensation import compensation_candidate_q
    from common.models import SagaStepInstance
    from tests.factories import TEST_COMPENSATION_DEF, create_saga_with_steps

    combos = list(
        itertools.product(
            ["reason", "commit", "spawn_sagas", "join_sagas"],
            [None, TEST_COMPENSATION_DEF, {}],
            list(StepStatus),
        )
    )
    saga, steps = await create_saga_with_steps(step_count=len(combos))
    expected = set()
    for step, (kind, comp_def, status) in zip(steps, combos, strict=True):
        step.step_kind, step.compensation_definition, step.status = kind, comp_def, status
        await step.save(update_fields=["step_kind", "compensation_definition", "status"])
        if forward_step_has_compensation(step) and forward_eligible_for_compensation(step):
            expected.add(step.span_id)

    selected = await SagaStepInstance.filter(
        compensation_candidate_q(), saga_trace_id=saga.trace_id
    ).values_list("span_id", flat=True)
    assert set(selected) == expected
    assert expected  # sanity: the matrix includes candidates
