"""Strict generic JSON-boundary tests for trusted live-reader IPC."""

from __future__ import annotations

import base64
import json
import math
import struct

import pytest
from qcodes import Station
from qcodes.parameters import ManualParameter
from qcodes.utils.json_utils import NumpyJSONEncoder

from qplot.datahandling import _trusted_live_protocol as protocol
from qplot.datahandling import trusted_live
from qplot.datahandling._trusted_live_protocol import (
    MAX_REPLY_BYTES,
    TrustedLiveProtocolValidationError,
    decode_query_results,
    decode_reply_frame,
    decode_reply_payload,
    decode_request_frame,
    encode_query_results,
    encode_success_reply,
    validate_job_success,
)
from qplot.datahandling.trusted_live import TrustedQueryResult
from qplot.datahandling.trusted_snapshot import normalize_trusted_snapshot

_SESSION = "1" * 32


def _request_frame(payload: bytes) -> bytes:
    return (
        b'{"generation":1,"operation":"query","payload":'
        + payload
        + b',"protocol_version":'
        + str(protocol.PROTOCOL_VERSION).encode("ascii")
        + b',"session":"'
        + _SESSION.encode("ascii")
        + b'"}'
    )


@pytest.mark.parametrize("number", [b"1e9999", b"-1e9999"])
def test_generic_decoder_rejects_exponent_overflow(number: bytes) -> None:
    with pytest.raises(
        TrustedLiveProtocolValidationError,
        match="non-finite JSON number",
    ):
        decode_request_frame(_request_frame(b'{"value":' + number + b"}"))


def test_generic_decoder_rejects_duplicate_json_keys() -> None:
    with pytest.raises(
        TrustedLiveProtocolValidationError,
        match="Duplicate JSON object key 'value'",
    ):
        decode_request_frame(_request_frame(b'{"value":1,"value":2}'))


def test_generic_decoder_enforces_aggregate_collection_item_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Five envelope fields, one payload field, and one list item are exactly
    # seven aggregate collection items.  The next list item must fail closed.
    monkeypatch.setattr(protocol, "MAX_JSON_COLLECTION_ITEMS", 7)

    assert decode_request_frame(_request_frame(b'{"values":[0]}')).payload == {
        "values": [0]
    }
    with pytest.raises(
        TrustedLiveProtocolValidationError,
        match="too many collection items",
    ):
        decode_request_frame(_request_frame(b'{"values":[0,1]}'))


@pytest.mark.parametrize("mode", [None, [], "delete", "WAL"])
def test_unknown_journal_mode_rejected_on_job_success(mode):
    with pytest.raises(TrustedLiveProtocolValidationError, match="journal mode"):
        validate_job_success("data_version", {"status": "ok", "value": 1, "journal_mode": mode})


def test_tagged_sqlite_reals_preserve_supported_canonical_values() -> None:
    values = (
        0.0,
        -0.0,
        float.fromhex("0x0.0000000000001p-1022"),
        float("inf"),
        float("-inf"),
        float("nan"),
    )
    # A late NaN requires the tagged spelling even on an otherwise
    # packable result. Check the preceding values survive the fallback.
    values = values[:-1] * 64 + values[-1:]
    result = TrustedQueryResult(("value",), tuple((value,) for value in values))
    encoded = encode_query_results((result,))
    assert "rows" in encoded[0]
    frame = encode_success_reply(
        _SESSION,
        1,
        "query",
        {"results": encoded, "journal_mode": "wal"},
    )
    assert len(frame) <= MAX_REPLY_BYTES

    envelope = decode_reply_frame(frame)
    status, payload = decode_reply_payload(envelope)
    decoded = validate_job_success(envelope.operation, payload)

    assert status == "ok"
    assert isinstance(decoded, TrustedQueryResult)
    for expected, row in zip(values, decoded.rows, strict=True):
        actual = row[0]
        assert isinstance(actual, float)
        if math.isnan(expected):
            assert math.isnan(actual)
        else:
            assert actual.hex() == expected.hex()


def test_numeric_page_preserves_sqlite_types_and_mixed_batch_results() -> None:
    rows = (
        (-(2**63), -0.0, None),
        (2**63 - 1, float.fromhex("0x0.0000000000001p-1022"), 0),
        (float("inf"), 2**53 + 1, float("-inf")),
        (None, 1.0, float.fromhex("0x1.fffffffffffffp+1023")),
    ) * 512
    page = TrustedQueryResult(("id", "x", "y"), rows)
    mixed = TrustedQueryResult(page.columns, rows + ((1, b"", "late text"),))
    empty = TrustedQueryResult(page.columns, ())
    encoded = encode_query_results((mixed, page, empty))
    frame = encode_success_reply(_SESSION, 1, "query_batch", {"results": encoded, "journal_mode": "rollback"})
    envelope = decode_reply_frame(frame)
    _, payload = decode_reply_payload(envelope)
    decoded = validate_job_success(envelope.operation, payload)
    assert decoded == (mixed, page, empty)
    for expected, actual in zip(rows, decoded[1].rows, strict=True):
        for value, restored in zip(expected, actual, strict=True):
            assert type(value) is type(restored)
            if isinstance(value, float):
                assert value.hex() == restored.hex()
    # One fixed-width field per cell, with no strings or lists per scalar.
    assert len(encoded[1]["numeric"]) == 12 * 3 * len(rows)
    assert "rows" in encoded[0] and "rows" in encoded[2]


def test_numeric_layout_is_little_endian_and_independent_of_column_affinity():
    raw = struct.pack("<BqBdBq", 1, -(2**63), 2, -0.5, 0, 0)
    encoded = [{"columns": ["x"], "numeric": base64.b64encode(raw).decode("ascii")}]
    assert decode_query_results(encoded) == (
        TrustedQueryResult(("x",), ((-(2**63),), (-0.5,), (None,))),
    )


def test_packing_never_turns_an_overstated_length_into_null_rows():
    class OverstatedRows(tuple):
        def __len__(self):
            return 256

    result = TrustedQueryResult(("x",), OverstatedRows(((17,),)))
    decoded = decode_query_results(encode_query_results((result,)))
    assert decoded[0].rows == ((17,),)


@pytest.mark.parametrize("data", [
    b"\x03" + bytes(8),  # Unknown cell type.
    b"\x00" + bytes(7) + b"\x01",  # Non-zero NULL payload.
    struct.pack("<Bd", 2, float("nan")),  # NaNs use the canonical text form.
    bytes(8),  # Legal base64 padding, incomplete cell.
])
def test_invalid_numeric_cells_are_rejected(data):
    with pytest.raises(TrustedLiveProtocolValidationError):
        decode_query_results([{"columns": ["x"], "numeric": base64.b64encode(data).decode("ascii")}])


@pytest.mark.parametrize("item", [
    {"columns": [], "numeric": "A" * 12},
    {"columns": ["x"], "numeric": ""},
    {"columns": ["x"], "numeric": ["A" * 12]},
    {"columns": ["x"], "numeric": "A" * 12, "rows": []},
    {"columns": ["x", "y"], "numeric": "A" * 12},
    {"columns": ["x"], "numeric": "!" * 12},
    {"columns": ["x"], "numeric": "\u00e9" * 12},
])
def test_invalid_numeric_result_shape_or_encoding_is_rejected(item):
    with pytest.raises(TrustedLiveProtocolValidationError):
        decode_query_results([item])


def test_packed_and_tagged_results_share_limits_before_unpacking(monkeypatch):
    page = {"columns": ["x"], "numeric": "A" * 24}
    tagged = {"columns": ["y"], "rows": [[["integer", 1]]]}
    monkeypatch.setattr(protocol, "MAX_CELLS_PER_REPLY", 2)
    assert decode_query_results([page])[0].rows == ((None,), (None,))
    with pytest.raises(TrustedLiveProtocolValidationError, match="cells"):
        decode_query_results([page, tagged])

    def unexpected(*args, **kwargs):
        pytest.fail("The over-limit page reached base64 decoding")

    monkeypatch.setattr(protocol.base64, "b64decode", unexpected)
    with pytest.raises(TrustedLiveProtocolValidationError, match="cells"):
        decode_query_results([tagged, page])
    monkeypatch.setattr(protocol, "MAX_ROWS_PER_RESULT", 1)
    with pytest.raises(TrustedLiveProtocolValidationError, match="rows"):
        decode_query_results([page])


def test_numeric_packing_preserves_the_conservative_result_budget(monkeypatch):
    result = TrustedQueryResult(("x",), ((2**63 - 1,),) * 1024)
    packed = encode_query_results((result,))
    # Below the original conservative row charges but above the packed size.
    monkeypatch.setattr(trusted_live, "TRUSTED_LIVE_MAX_REPLY_BYTES", 32 * 1024)
    with pytest.raises(TrustedLiveProtocolValidationError, match="wire budget"):
        encode_query_results((result,))
    with pytest.raises(TrustedLiveProtocolValidationError, match="wire budget"):
        decode_query_results(packed)


@pytest.mark.parametrize(
    ("value", "token"),
    [(float("nan"), "NaN"), (float("inf"), "Infinity"), (float("-inf"), "-Infinity")],
)
def test_qcodes_snapshot_text_survives_live_query_transport(
    value: float, token: str
) -> None:
    station = Station(ManualParameter("sensor", initial_value=value))
    snapshot_json = json.dumps(
        {"station": station.snapshot(update=False)}, cls=NumpyJSONEncoder
    )
    result = TrustedQueryResult(("snapshot",), ((snapshot_json,),))
    frame = encode_success_reply(
        _SESSION, 1, "query", {"results": encode_query_results((result,)), "journal_mode": "wal"}
    )
    envelope = decode_reply_frame(frame)
    status, payload = decode_reply_payload(envelope)
    decoded = validate_job_success(envelope.operation, payload)

    assert status == "ok"
    assert isinstance(decoded, TrustedQueryResult)
    assert decoded.rows == ((snapshot_json,),)
    view = normalize_trusted_snapshot(decoded.rows[0][0])
    assert view.status == "available"
    assert dict(view.parameters[0].fields)["value"] == token
