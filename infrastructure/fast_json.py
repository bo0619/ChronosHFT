"""Optional orjson-backed JSON decoding with transparent stdlib fallback."""

from __future__ import annotations

import json
from typing import Any

try:
    import orjson as _orjson
except ImportError:
    _orjson = None

USING_ORJSON = _orjson is not None


def loads(raw: str | bytes | bytearray | memoryview) -> Any:
    """Decode JSON payload using ``orjson`` when installed, else stdlib ``json``."""
    if _orjson is not None:
        return _orjson.loads(raw)
    return json.loads(raw)


__all__ = ["USING_ORJSON", "loads"]
