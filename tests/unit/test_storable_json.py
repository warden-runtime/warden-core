from __future__ import annotations

from common.storable_json import storable_json


def test_replaces_only_what_postgres_rejects() -> None:
    value = {
        "nul\x00key": ["a\x00b", "half \ud83d emoji", "whole \U0001f600 emoji", "tab\t"],
        "numbers": (float("nan"), float("-inf"), 1.5, 3, True, None),
    }
    assert storable_json(value) == {
        "nul\ufffdkey": ["a\ufffdb", "half \ufffd emoji", "whole \U0001f600 emoji", "tab\t"],
        "numbers": [None, None, 1.5, 3, True, None],
    }
