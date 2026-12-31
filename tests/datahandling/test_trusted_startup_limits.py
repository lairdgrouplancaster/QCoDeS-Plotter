"""The direct reader, supervisor and both ends of startup must agree."""

from dataclasses import replace
from inspect import signature

import pytest

from qplot.datahandling._trusted_live_protocol import (
    TrustedLiveProtocolValidationError,
    decode_request_frame,
    decode_startup_request,
    encode_startup_request,
)
from qplot.datahandling.trusted_live import TrustedLiveReader
from qplot.datahandling.trusted_live_supervisor import TrustedLiveReaderSupervisor

SESSION = "a" * 32


@pytest.mark.parametrize("reader", [TrustedLiveReader, TrustedLiveReaderSupervisor])
def test_busy_timeout_default_and_rejection_before_source_access(reader, tmp_path):
    for entry in (reader, reader.open):
        assert signature(entry).parameters["busy_timeout_ms"].default == 5_000
        for value in (-1, 2**31, True, 1.0):
            with pytest.raises(ValueError) as error:
                entry(tmp_path / "missing.db", busy_timeout_ms=value)
            assert str(error.value) == "busy_timeout_ms must be an integer from 0 through 2147483647."
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("timeouts", [(0, 1, 1), (2**31 - 1, 300_000, 300_000)])
def test_startup_preserves_timeout_boundaries(timeouts):
    request = (1, "sample.db", None, *timeouts)
    frame = encode_startup_request(SESSION, *request)
    assert decode_startup_request(decode_request_frame(frame)) == request


@pytest.mark.parametrize(("field", "minimum", "maximum", "label"), [
    ("busy_timeout_ms", 0, 2**31 - 1, "busy timeout"),
    ("operation_timeout_ms", 1, 300_000, "operation timeout"),
    ("orphan_grace_ms", 1, 300_000, "orphan grace period"),
])
def test_startup_rejects_bad_timeouts_on_both_sides(field, minimum, maximum, label):
    arguments = dict(busy_timeout_ms=0, operation_timeout_ms=1, orphan_grace_ms=1)
    prefix = (SESSION, 1, "sample.db", None)
    envelope = decode_request_frame(encode_startup_request(*prefix, **arguments))
    for value in (minimum - 1, maximum + 1, True, 1.0):
        with pytest.raises(TrustedLiveProtocolValidationError) as encoded:
            encode_startup_request(*prefix, **{**arguments, field: value})
        malformed = replace(envelope, payload={**envelope.payload, field: value})
        with pytest.raises(TrustedLiveProtocolValidationError) as decoded:
            decode_startup_request(malformed)
        assert str(encoded.value) == str(decoded.value) == (
            f"The startup {label} must be an integer from {minimum} through {maximum}."
        )


def test_supervisor_and_startup_limit_utf8_bytes_before_opening():
    path = "é" * 16_385
    with pytest.raises(ValueError, match="bounded helper path limit"):
        TrustedLiveReaderSupervisor.open(path)
    with pytest.raises(TrustedLiveProtocolValidationError):
        encode_startup_request(SESSION, 1, path, None, 0, 1, 1)
