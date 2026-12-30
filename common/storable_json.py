"""Make JSON values acceptable to Postgres ``jsonb``."""

from __future__ import annotations

import math
import re
from typing import Any

# A Python string holds real characters above U+FFFF as one code point, so any surrogate is a stray.
_UNSTORABLE_RE = re.compile("[\x00\ud800-\udfff]")
_REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


def storable_json(value: Any) -> Any:
    """Copy ``value`` with everything ``jsonb`` rejects replaced.

    Models and tools can return NUL characters, lone surrogates, NaN and infinities. Text
    gets U+FFFD in their place, and such numbers become null.
    """
    if isinstance(value, str):
        return _UNSTORABLE_RE.sub(_REPLACEMENT, value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {storable_json(key): storable_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [storable_json(item) for item in value]
    return value
