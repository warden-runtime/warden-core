"""Compensation pin schema (forward step ``compensation: {use, version, with}``)."""

import pytest
from common.schemas.saga import CompensationPin
from common.schemas.step import parse_step_blueprint
from pydantic import ValidationError
from tests.factories import step_definition_body


def test_compensation_pin_requires_use_and_version() -> None:
    pin = CompensationPin.model_validate(
        {"use": "cancel-payment", "version": "1.0.0", "with": {"id": {"value": "p1"}}}
    )
    assert pin.use == "cancel-payment"
    assert pin.version == "1.0.0"
    assert "id" in pin.with_spec


def test_compensation_pin_rejects_blank_use() -> None:
    with pytest.raises(ValidationError):
        CompensationPin.model_validate({"use": "  ", "version": "1.0.0"})


def test_step_blueprint_accepts_compensation_pin() -> None:
    step = parse_step_blueprint(
        step_definition_body(
            step_kind="commit",
            compensation={
                "use": "cancel-payment",
                "version": "1.0.0",
                "with": {"payment_id": {"from": "$.input.payment_id"}},
            },
        )
    )
    assert step.compensation is not None
    assert step.compensation.use == "cancel-payment"


def test_step_blueprint_rejects_compensation_yaml_path() -> None:
    with pytest.raises(ValidationError):
        parse_step_blueprint(step_definition_body(compensation="disburse_undo.yaml"))
