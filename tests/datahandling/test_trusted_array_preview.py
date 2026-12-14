"""Array-valued QCoDeS runs must work without a prior writer connection."""

import io
import sqlite3
from dataclasses import replace

import numpy as np
import pytest

from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.trusted_array_preview import _decode
from qplot.datahandling.trusted_derived_rendering import (
    _UnsupportedNumericData,
    _viridis_rgba,
    render_trusted_derived_payload,
)
from qplot.datahandling.trusted_live_queries import (
    TrustedMetadataQueryAdapter,
)
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from qplot.datahandling.trusted_query_types import (
    TRUSTED_DERIVED_MAX_ARRAY_BYTES,
    TrustedSourceRevisionNamespace,
)
from qplot.datahandling.trusted_work_scheduler import RenderingOptions, TrustedWorkKind
from tests.support.datahandling.qcodes_measurement_layouts import (
    _load_basic_runs,
    _ReadOnlySqliteExecutor,
)
from tests.support.datahandling.trusted_array_preview import (
    _blob as _blob,
)
from tests.support.datahandling.trusted_derived_rendering import (
    _decode_png_rgba,
    _observation,
)
from tests.support.datahandling.trusted_plot import make_run, protected_state, work


def test_plot_initializes_converters_without_a_writer(tmp_path, monkeypatch):
    path = tmp_path / "arrays.db"
    _, guid, _ = make_run(path, arrays=True)
    before = protected_state(path)
    # Creating the fixture registers global SQLite converters, masking the
    # fresh-viewer bug unless they are removed before opening the reader.
    for name in ("ARRAY", "NUMERIC", "COMPLEX"):
        monkeypatch.delitem(sqlite3.converters, name, raising=False)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        result = work(dataset)
        np.testing.assert_array_equal(result.dataGrid, np.arange(3)[:, None] * 10 + np.arange(4))
    finally:
        service.close()
    assert protected_state(path) == before


def test_real_array_capture_and_heatmap(tmp_path):
    path = tmp_path / "preview.db"
    run_id, _, _ = make_run(path, arrays=True)
    # This test executor uses stock SQLite; put its synthetic source in DELETE
    # mode so opening it does not create WAL sidecars.
    with sqlite3.connect(path) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
    writer.close()
    before = protected_state(path)
    executor = _ReadOnlySqliteExecutor(path)
    try:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        observation = adapter.derived_source_observation(
            run_id, database_instance=database_instance(path),
            namespace=TrustedSourceRevisionNamespace.create(),
        )
        assert sum(len(value) for row in observation.sample_rows for value in row
                   if isinstance(value, bytes)) <= TRUSTED_DERIVED_MAX_ARRAY_BYTES
        payload = render_trusted_derived_payload(observation, TrustedWorkKind.THUMBNAIL)
        assert payload["status"] == "ok"
        image = dict(payload["images"][0])
        assert image["sampled_points"] == 12
        width, height, rgba = _decode_png_rgba(image["bytes"])
        # Declared first dependency is vertical, increasing upwards.
        assert tuple(rgba[:4]) == _viridis_rgba(20, 0, 23)
        assert tuple(rgba[(height - 1) * width * 4:][:4]) == _viridis_rgba(0, 0, 23)
    finally:
        executor.close()
    assert protected_state(path) == before


@pytest.mark.parametrize("version", [(1, 0), (2, 0), (3, 0)])
def test_array_line_preview_and_format_versions(version):
    observation = _observation()
    observation = replace(
        observation,
        parameters=tuple(replace(param, paramtype="array") for param in observation.parameters),
        sample_rows=((1, _blob([3., 2., 1.], version), _blob([9., 4., 1.], version)),),
    )
    payload = render_trusted_derived_payload(observation, TrustedWorkKind.PREVIEW)
    assert payload["status"] == "ok"
    assert dict(payload["images"][0])["sampled_points"] == 3


@pytest.mark.parametrize("blob", [b"invalid", _blob(np.array([object()], dtype=object)),
                                  _blob([1., 2.])[:-1]])
def test_invalid_arrays_are_rejected_without_pickle(blob):
    with pytest.raises(_UnsupportedNumericData):
        _decode(blob)


def test_missing_array_column_retains_its_coordinate_extent():
    observation = _observation(dimensions=2)
    observation = replace(
        observation,
        parameters=tuple(replace(param, paramtype="array") for param in observation.parameters),
        sample_rows=((1, _blob([1., 1., 0., 0.]), _blob([0., 1., 0., 1.]),
                      _blob([np.nan, 3., np.nan, 1.])),),
        validated_2d_layouts=(),
    )
    payload = render_trusted_derived_payload(observation, TrustedWorkKind.THUMBNAIL)
    image = dict(payload["images"][0])
    width, _, rgba = _decode_png_rgba(image["bytes"])
    assert tuple(rgba[:4]) == (230, 230, 230, 255)
    assert tuple(rgba[(width - 1) * 4:][:4]) == _viridis_rgba(3, 1, 3)
    assert image["sampled_points"] == 2


def test_array_setpoint_length_mismatch_is_not_broadcast():
    observation = _observation()
    observation = replace(
        observation,
        parameters=tuple(replace(param, paramtype="array") for param in observation.parameters),
        sample_rows=((1, _blob([1., 2., 3.]), _blob([2., 3.])),),
    )
    payload = render_trusted_derived_payload(observation, TrustedWorkKind.THUMBNAIL)
    assert payload["status"] == "unsupported"
    assert "sizes differ" in payload["description"]


def test_oversized_array_headers_rejected_before_allocation():
    stream = io.BytesIO()
    np.lib.format.write_array_header_2_0(
        stream, {"descr": "<f8", "fortran_order": False, "shape": (10**12,)},
    )
    with pytest.raises(_UnsupportedNumericData):
        _decode(stream.getvalue())


@pytest.mark.parametrize("mode", ["magnitude", "phase", "real", "imag", "imag_vs_real"])
@pytest.mark.parametrize("array_records", [False, True], ids=["scalar", "array"])
def test_complex_line_pixels_match_selected_projection(mode, array_records):
    observation = _observation()
    values = np.array([1 + 2j, -3 + 4j, -2 - 3j, 4 - 1j])
    x = np.arange(4., 8.)
    if mode == "imag_vs_real":
        projected_x, projected_y = values.real, values.imag
    else:
        projected_x = x
        projected_y = {"magnitude": np.abs, "phase": lambda z: np.angle(z, deg=True),
                       "real": np.real, "imag": np.imag}[mode](values)
    parameters = (observation.parameters[0], replace(observation.parameters[-1], paramtype="complex"))
    if array_records:
        rows = ((1, _blob(x), _blob(values)),)
        parameters = tuple(replace(param, paramtype="array") for param in parameters)
    else:
        rows = tuple((index + 1, float(coordinate), _blob(value))
                     for index, (coordinate, value) in enumerate(zip(x, values, strict=True)))
    source = replace(observation, parameters=parameters, sample_rows=rows)
    reference = replace(observation, sample_rows=tuple(
        (index + 1, float(x), float(y)) for index, (x, y)
        in enumerate(zip(projected_x, projected_y, strict=True))
    ))
    options = RenderingOptions.from_mapping({"complex_1d": mode, "width": 96, "height": 96})
    actual = render_trusted_derived_payload(source, TrustedWorkKind.THUMBNAIL, options)
    expected = render_trusted_derived_payload(reference, TrustedWorkKind.THUMBNAIL, options)
    assert actual["status"] == "ok", actual
    image = dict(actual["images"][0])
    assert image["complex_mode"] == mode
    assert image["sampled_points"] == 4
    assert image["bytes"] == dict(expected["images"][0])["bytes"]


@pytest.mark.parametrize("mode", ["magnitude", "phase", "real", "imag"])
def test_complex_heatmap_pixels_match_selected_projection(mode):
    observation = _observation(dimensions=2)
    values = np.array([1 + 2j, -3 + 4j, -2 - 3j, 4 - 1j])
    coordinates = [np.array([0., 0., 1., 1.]), np.array([0., 1., 0., 1.])]
    projected = {"magnitude": np.abs, "phase": lambda z: np.angle(z, deg=True),
                 "real": np.real, "imag": np.imag}[mode](values)
    parameters = tuple(replace(param, paramtype="array") for param in observation.parameters)
    source = replace(observation, parameters=parameters, validated_2d_layouts=(),
                     sample_rows=((1, *map(_blob, coordinates), _blob(values)),))
    reference = replace(source, sample_rows=((1, *map(_blob, coordinates), _blob(projected)),))
    options = RenderingOptions.from_mapping({"complex_nd": mode, "width": 96, "height": 96})
    actual = render_trusted_derived_payload(source, TrustedWorkKind.PREVIEW, options)
    expected = render_trusted_derived_payload(reference, TrustedWorkKind.PREVIEW, options)
    assert actual["status"] == "ok", actual
    assert dict(actual["images"][0])["complex_mode"] == mode
    assert dict(actual["images"][0])["bytes"] == dict(expected["images"][0])["bytes"]


@pytest.mark.skipif(np.finfo(np.longdouble).minexp >= np.finfo(float).minexp,
                    reason="longdouble has no additional exponent range")
@pytest.mark.parametrize("mode", ["phase", "magnitude"])
def test_complex_preview_preserves_extended_components_until_projection(mode):
    observation = _observation(dimensions=2)
    params = tuple(replace(param, paramtype="array") for param in observation.parameters)
    values = np.array([1+2j, 1, 1, 1j], dtype=np.clongdouble)
    axes = (_blob([0, 0, 0, 0]), _blob([0, 0, 1, 2]))
    source = replace(observation, parameters=params, validated_2d_layouts=(), sample_rows=(
        (1, *axes, _blob(values * np.finfo(np.longdouble).tiny)),
    ))
    reference = replace(source, sample_rows=((1, *axes, _blob(values)),))
    opts = RenderingOptions.from_mapping({"complex_nd": mode, "width": 64, "height": 64})
    actual = render_trusted_derived_payload(source, TrustedWorkKind.PREVIEW, opts)
    expected = render_trusted_derived_payload(reference, TrustedWorkKind.PREVIEW, opts)
    assert actual["status"] == expected["status"] == "ok"
    assert dict(actual["images"][0])["bytes"] == dict(expected["images"][0])["bytes"]


@pytest.mark.parametrize("mode,mean", [("phase", 180.), ("magnitude", 1.)])
def test_complex_preview_projects_repeated_cell_mean(mode, mean):
    observation = _observation(dimensions=2)
    params = tuple(replace(param, paramtype="array") for param in observation.parameters)
    data = np.array([-1 + 1j, -1 - 1j, 1j, 3j])
    source = replace(observation, parameters=params, validated_2d_layouts=(), sample_rows=(
        (1, _blob([0, 0, 1, 1]), _blob([0, 0, 0, 1]), _blob(data)),
    ))
    control = [90., 90.] if mode == "phase" else [1., 3.]
    reference = replace(source, sample_rows=(
        (1, _blob([0, 1, 1]), _blob([0, 0, 1]), _blob([mean, *control])),
    ))
    opts = RenderingOptions.from_mapping({"complex_nd": mode, "width": 64, "height": 64})
    actual = render_trusted_derived_payload(source, TrustedWorkKind.PREVIEW, opts)
    expected = render_trusted_derived_payload(reference, TrustedWorkKind.PREVIEW, opts)
    assert actual["status"] == expected["status"] == "ok"
    assert dict(actual["images"][0])["sampled_points"] == 4
    assert dict(actual["images"][0])["bytes"] == dict(expected["images"][0])["bytes"]


def test_complex_nyquist_preview_still_validates_recorded_coordinate_lengths():
    observation = _observation()
    observation = replace(
        observation,
        parameters=tuple(replace(param, paramtype="array") for param in observation.parameters),
        sample_rows=((1, _blob([1., 2., 3.]), _blob([2. + 3j, 3. + 4j])),),
    )
    options = RenderingOptions.from_mapping({"complex_1d": "imag_vs_real"})
    payload = render_trusted_derived_payload(observation, TrustedWorkKind.THUMBNAIL, options)
    assert payload["status"] == "unsupported"
    assert "sizes differ" in payload["description"]


@pytest.mark.parametrize("mode, dimensions", [
    ("imag_vs_real", 1), ("imag", 1), ("phase", 2), ("magnitude", 2), ("real", 2),
])
@pytest.mark.parametrize("reverse", [False, True], ids=["real-first", "complex-first"])
def test_mixed_packets_share_the_measurement_projection(mode, dimensions, reverse):
    observation = _observation(dimensions=dimensions)
    params = tuple(replace(param, paramtype="array") for param in observation.parameters)
    real = np.array([-9, 8, 19], dtype=np.int64)
    nonreal = np.array([3 + 4j, 1 - 6j, 5 + 15j])
    signal = np.concatenate((real, nonreal))
    x = np.array([2, 3, 5, 2, 3, 5])
    axes = [x] if dimensions == 1 else [np.repeat([7, 13], 3), x]
    if mode == "imag_vs_real":
        reference_axes, values = [signal.real], signal.imag
    else:
        reference_axes = axes
        values = {"real": signal.real, "imag": signal.imag, "magnitude": np.abs(signal),
                  "phase": np.angle(signal, deg=True)}[mode]

    def observation_for(columns, packets):
        rows = []
        for idx in ((1, 0) if reverse else (0, 1)):
            chunk = slice(3 * idx, 3 * (idx + 1))
            rows.append((len(rows) + 1, *(_blob(axis[chunk]) for axis in columns), _blob(packets[idx])))
        return replace(observation, parameters=params, sample_rows=tuple(rows), validated_2d_layouts=())

    key = "complex_1d" if dimensions == 1 else "complex_nd"
    opts = RenderingOptions.from_mapping({key: mode, "width": 64, "height": 64})
    source = observation_for(axes, (real, nonreal))
    reference = observation_for(reference_axes, (values[:3], values[3:]))
    actual = render_trusted_derived_payload(source, TrustedWorkKind.PREVIEW, opts)
    expected = render_trusted_derived_payload(reference, TrustedWorkKind.PREVIEW, opts)
    assert actual["status"] == expected["status"] == "ok"
    image = dict(actual["images"][0])
    assert image["sampled_points"] == 6 and image["complex_mode"] == mode
    assert image["bytes"] == dict(expected["images"][0])["bytes"]


def test_mixed_magnitude_distinguishes_adjacent_signed_minimum_readings():
    observation = _observation(dimensions=2)
    params = tuple(replace(param, paramtype="array") for param in observation.parameters)
    base = 2**63
    axes = (_blob([0, 1]), _blob([0, 1]))
    real = np.array([-base, 1 - base], dtype=np.int64)
    source = replace(observation, parameters=params, validated_2d_layouts=(), sample_rows=(
        (1, *axes, _blob(real)), (2, _blob([1]), _blob([0]), _blob([complex(base)])),
    ))
    reference = replace(source, sample_rows=(
        (1, *axes, _blob(np.array([base, base - 1], dtype=np.uint64))),
        (2, _blob([1]), _blob([0]), _blob(np.array([base], dtype=np.uint64))),
    ))
    actual = render_trusted_derived_payload(source, TrustedWorkKind.PREVIEW)
    expected = render_trusted_derived_payload(reference, TrustedWorkKind.PREVIEW)
    assert actual["status"] == expected["status"] == "ok"
    assert dict(actual["images"][0])["bytes"] == dict(expected["images"][0])["bytes"]
