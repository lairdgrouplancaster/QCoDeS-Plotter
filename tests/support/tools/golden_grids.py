"""Strict, type-preserving golden records for heatmap gridding characterisation.

Numeric arrays are recorded as their raw bytes with an explicit dtype, so a
comparison distinguishes NaN payloads, signed zeros and dtype changes. Object
arrays and scalars record each value's Python type. Dictionaries are compared
without regard to key order; lists and tuples are compared in order.
"""

from __future__ import annotations

import json
import platform
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

GOLDEN_DIRECTORY = Path(__file__).with_name("golden")

# np.interp may be compiled with fused multiply-add on other architectures.
# The goldens were recorded on x86-64, where every comparison is bit-exact.
EXACT_INTERPOLATION = platform.machine().lower() in {"amd64", "x86_64", "x64", "i386", "i686"}


def encode(value: Any) -> Any:
    """Return a JSON value that identifies ``value`` exactly, including its type."""
    if value is None:
        return None
    if isinstance(value, np.ndarray):
        return _encode_array(value)
    if isinstance(value, dict):
        return {"dict": {str(key): encode(item) for key, item in value.items()}}
    if isinstance(value, tuple):
        return {"tuple": [encode(item) for item in value]}
    if isinstance(value, list):
        return {"list": [encode(item) for item in value]}
    if isinstance(value, np.generic):
        return f"{type(value).__name__}:{np.asarray(value).tobytes().hex()}"
    if isinstance(value, bool):
        return f"bool:{value}"
    if isinstance(value, int):
        return f"int:{value}"
    if isinstance(value, float):
        return f"float:{struct.pack('<d', value).hex()}"
    if isinstance(value, complex):
        return f"complex:{struct.pack('<dd', value.real, value.imag).hex()}"
    if isinstance(value, Fraction):
        return f"Fraction:{value.numerator}/{value.denominator}"
    if isinstance(value, str):
        return f"str:{value}"
    raise TypeError(f"Cannot record {type(value).__name__} in a golden grid.")


def _encode_array(array: np.ndarray) -> dict[str, Any]:
    if array.dtype.kind == "O":
        return {
            "array": "object",
            "shape": list(array.shape),
            "items": [encode(item) for item in array.ravel(order="C")],
        }
    contiguous = np.ascontiguousarray(array)
    return {
        "array": contiguous.dtype.str,
        "shape": list(contiguous.shape),
        "bytes": contiguous.tobytes().hex(),
    }


def _decode_numeric(record: dict[str, Any]) -> np.ndarray:
    data = bytes.fromhex(record["bytes"])
    return np.frombuffer(data, dtype=np.dtype(record["array"])).reshape(record["shape"])


def load_golden(name: str) -> dict[str, Any]:
    with (GOLDEN_DIRECTORY / name).open(encoding="utf-8") as stream:
        return json.load(stream)


def write_golden(name: str, records: dict[str, Any]) -> Path:
    """Record characterisation output. Only run deliberately, never from a test."""
    GOLDEN_DIRECTORY.mkdir(exist_ok=True)
    path = GOLDEN_DIRECTORY / name
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(records, stream, indent=1, sort_keys=True)
        stream.write("\n")
    return path


def assert_golden(actual: Any, expected: Any, *, interpolated: bool = False, where: str = "") -> None:
    """Require an exact match; interpolated float cells may differ by a few ULP off x86-64."""
    if actual == expected:
        return
    if interpolated and not EXACT_INTERPOLATION:
        _assert_close_structure(actual, expected, where)
        return
    raise AssertionError(f"Golden mismatch at {where or '<root>'}:\n actual={actual!r}\n expected={expected!r}")


def _assert_close_structure(actual: Any, expected: Any, where: str) -> None:
    if isinstance(expected, dict) and "bytes" in expected and isinstance(actual, dict):
        assert actual.get("array") == expected["array"], where
        assert actual.get("shape") == expected["shape"], where
        left, right = _decode_numeric(actual), _decode_numeric(expected)
        if left.dtype.kind in "fc":
            np.testing.assert_array_equal(np.isnan(left), np.isnan(right), err_msg=where)
            finite = ~np.isnan(right)
            np.testing.assert_array_max_ulp(left[finite], right[finite], maxulp=4)
        else:
            np.testing.assert_array_equal(left, right, err_msg=where)
        return
    if isinstance(expected, dict) and isinstance(actual, dict):
        assert actual.keys() == expected.keys(), where
        for key in expected:
            _assert_close_structure(actual[key], expected[key], f"{where}/{key}")
        return
    if isinstance(expected, list) and isinstance(actual, list):
        assert len(actual) == len(expected), where
        for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
            _assert_close_structure(left, right, f"{where}[{index}]")
        return
    assert actual == expected, f"{where}: {actual!r} != {expected!r}"
