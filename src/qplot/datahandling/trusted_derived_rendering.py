"""Deterministic, bounded, Qt-independent Stage 5C derived rendering."""

from __future__ import annotations

import binascii
import math
import struct
import zlib
from bisect import bisect_left
from collections.abc import Callable
from fractions import Fraction
from typing import Any, TypeAlias, cast

from qplot.datahandling._trusted_preview_raster import (
    _MISSING_CELL_RGBA,
    TrustedDerivedRenderingError,
    _finite_number,
    _render_1d,
    _render_cells,
    _spans,
    _UnsupportedNumericData,
)
from qplot.datahandling._trusted_preview_raster import (
    _viridis_rgba as _viridis_rgba,
)
from qplot.datahandling.trusted_query_types import (
    Trusted2DGridLayout,
    TrustedDerivedSourceObservation,
    band_index,
)
from qplot.datahandling.trusted_work_scheduler import (
    RenderingOptions,
    TrustedWorkKind,
)
from qplot.tools.preview_raster import nearest_coordinate_bins, normalised_position

TRUSTED_DERIVED_RENDERER_VERSION = "trusted-derived-renderer-v14"
TRUSTED_DERIVED_MAX_IMAGES = 8
TRUSTED_DERIVED_MAX_IMAGE_WIDTH = 2_048
TRUSTED_DERIVED_MAX_IMAGE_HEIGHT = 2_048
TRUSTED_DERIVED_MAX_DECODED_IMAGE_BYTES = 16 * 1024 * 1024
TRUSTED_DERIVED_MAX_ENCODED_IMAGE_BYTES = 8 * 1024 * 1024
TRUSTED_DERIVED_MAX_RETAINED_PAYLOAD_BYTES = 16 * 1024 * 1024
TRUSTED_DERIVED_MAX_PAYLOAD_DEPTH = 32
TRUSTED_DERIVED_MAX_PAYLOAD_NODES = 131_072
TRUSTED_DERIVED_MAX_PAYLOAD_ITEMS = 65_536
TRUSTED_DERIVED_MAX_TEXT_BYTES = 1024 * 1024

DerivedScalar: TypeAlias = None | bool | int | float | str | bytes
DerivedValue: TypeAlias = DerivedScalar | tuple["DerivedValue", ...]
DerivedPayload: TypeAlias = dict[str, DerivedValue]
CancelCheck: TypeAlias = Callable[[], None]
_DEFAULT_RENDERING_OPTIONS = RenderingOptions()


def _option_integer(
    options: RenderingOptions,
    name: str,
    default: int,
    maximum: int,
) -> int:
    value = dict(options.values).get(name, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"Rendering option {name!r} must be from 1 through {maximum}.")
    return value


def _source_identity(observation: TrustedDerivedSourceObservation) -> DerivedValue:
    return (
        ("run_id", observation.run_id),
        ("run_guid", observation.run_guid),
        ("result_table", observation.result_table_name),
        ("result_watermark", observation.result_watermark),
        ("helper_incarnation", observation.helper_incarnation),
        ("data_version", observation.data_version),
        ("schema_sha256", observation.result_schema_sha256),
    )


def _base_payload(
    observation: TrustedDerivedSourceObservation,
    kind: TrustedWorkKind,
    *,
    status: str,
    description: str,
) -> DerivedPayload:
    return {
        "format": "qplot-trusted-derived-payload-v1",
        "kind": kind.name.lower(),
        "status": status,
        "description": description,
        "source": _source_identity(observation),
        "images": (),
    }


def _metadata_payload(
    observation: TrustedDerivedSourceObservation,
) -> DerivedPayload:
    payload = _base_payload(
        observation,
        TrustedWorkKind.METADATA,
        status="ok",
        description="Bounded trusted run metadata.",
    )
    payload["metadata"] = (
        ("run_id", observation.run_id),
        ("guid", observation.run_guid),
        ("result_table_name", observation.result_table_name),
        ("result_count", observation.result_watermark),
        ("planned_shape", cast(DerivedValue, observation.planned_shape)),
        ("sampled_rows", len(observation.sample_rows)),
        ("sampled_columns", len(observation.sample_columns)),
        (
            "run_fields",
            cast(
                DerivedValue,
                observation.run_fields
                or (
                    ("run_id", observation.run_id),
                    ("guid", observation.run_guid),
                    ("result_table_name", observation.result_table_name),
                    ("result_count", observation.result_watermark),
                ),
            ),
        ),
        (
            "parameters",
            tuple(
                (
                    parameter.name,
                    parameter.label,
                    parameter.unit,
                    parameter.depends_on,
                    parameter.paramtype,
                )
                for parameter in observation.parameters
            ),
        ),
        (
            "setpoint_summaries",
            tuple(
                (summary.name, summary.first, summary.last, summary.steps)
                for summary in observation.setpoint_summaries
            ),
        ),
    )
    return payload


def render_trusted_derived_payload(
    observation: TrustedDerivedSourceObservation,
    kind: TrustedWorkKind,
    options: RenderingOptions = _DEFAULT_RENDERING_OPTIONS,
    *,
    cancel_check: CancelCheck = lambda: None,
) -> DerivedPayload:
    """Render one bounded observation into versioned primitive/PNG payloads."""

    if not isinstance(observation, TrustedDerivedSourceObservation):
        raise TypeError("observation must be TrustedDerivedSourceObservation.")
    if not isinstance(kind, TrustedWorkKind):
        raise TypeError("kind must be TrustedWorkKind.")
    if not isinstance(options, RenderingOptions):
        raise TypeError("options must be RenderingOptions.")
    cancel_check()
    if kind is TrustedWorkKind.METADATA:
        return _metadata_payload(observation)
    if observation.unsupported_reason:
        return _base_payload(
            observation,
            kind,
            status="unsupported",
            description=observation.unsupported_reason,
        )
    if observation.result_watermark == 0 or not observation.sample_rows:
        return _base_payload(
            observation,
            kind,
            status="empty",
            description="The captured result prefix is empty.",
        )

    default_width, default_height = (
        (160, 96) if kind is TrustedWorkKind.THUMBNAIL else (800, 500)
    )
    width = _option_integer(
        options, "width", default_width, TRUSTED_DERIVED_MAX_IMAGE_WIDTH
    )
    height = _option_integer(
        options, "height", default_height, TRUSTED_DERIVED_MAX_IMAGE_HEIGHT
    )
    if width * height * 4 > TRUSTED_DERIVED_MAX_DECODED_IMAGE_BYTES:
        raise TrustedDerivedRenderingError("The decoded image budget was exceeded.")

    column_indexes = {
        name: index for index, name in enumerate(observation.sample_columns)
    }
    parameter_by_name = {
        parameter.name: parameter for parameter in observation.parameters
    }
    dependents = observation.dependent_parameters
    dependents = dependents[:TRUSTED_DERIVED_MAX_IMAGES]
    images: list[DerivedValue] = []
    unavailable_descriptions: list[str] = []
    encoded_total = 0
    for dependent_index, dependent in enumerate(dependents):
        cancel_check()
        parameter = parameter_by_name.get(dependent)
        dependencies = parameter.depends_on if parameter is not None else ()
        complex_mode = None
        try:
            if len(dependencies) > 2:
                raise _UnsupportedNumericData(
                    "Results with more than two sweep dimensions are unsupported."
                )
            if (
                not dependencies
                or dependent not in column_indexes
                or any(name not in column_indexes for name in dependencies)
            ):
                raise _UnsupportedNumericData(
                    "The dependent or one of its sweep parameters is unavailable."
                )
            array_tree = any(
                parameter_by_name[name].paramtype in ("array", "complex")
                for name in (*dependencies, dependent)
                if name in parameter_by_name
            )
            if array_tree:
                from .trusted_array_preview import render_array_preview

                mode = dict(options.values).get("complex_1d" if len(dependencies) == 1 else "complex_nd", "magnitude")
                allowed = {"magnitude", "phase", "real", "imag"}
                if len(dependencies) == 1:
                    allowed.add("imag_vs_real")
                if mode not in allowed:
                    raise ValueError("Invalid complex preview display mode.")
                rgba, points, complex_mode = render_array_preview(
                    observation, dependencies, dependent, width, height, cancel_check,
                    complex_mode=mode,
                )
                dimensionality = len(dependencies)
            elif len(dependencies) == 1:
                rgba, points = _render_1d(
                    observation,
                    dependencies[0],
                    dependent,
                    width,
                    height,
                    cancel_check,
                )
                dimensionality = 1
            elif len(dependencies) == 2:
                layout = next(
                    (
                        candidate
                        for candidate in observation.validated_2d_layouts
                        if candidate.dependent == dependent
                        and candidate.dependencies == dependencies
                    ),
                    None,
                )
                if layout is None:
                    raise _UnsupportedNumericData(
                        "A validated rectangular 2D layout is not yet available."
                    )
                rgba, points = _render_2d(
                    observation,
                    layout,
                    width,
                    height,
                    cancel_check,
                )
                dimensionality = 2
        except _UnsupportedNumericData as error:
            unavailable_descriptions.append(str(error))
            continue
        cancel_check()
        if points == 0:
            continue
        encoded = _encode_png_rgba(width, height, rgba, cancel_check)
        encoded_total += len(encoded)
        if encoded_total > TRUSTED_DERIVED_MAX_ENCODED_IMAGE_BYTES:
            raise TrustedDerivedRenderingError("The encoded image budget was exceeded.")
        images.append(
            (
                ("encoding", "png"),
                ("width", width),
                ("height", height),
                ("dependent", dependent),
                ("dimensions", dimensionality),
                ("sampled_points", points),
                ("bytes", encoded),
                *((("complex_mode", complex_mode),) if complex_mode is not None else ()),
            )
        )
        if dependent_index + 1 >= TRUSTED_DERIVED_MAX_IMAGES:
            break
    if not images:
        return _base_payload(
            observation,
            kind,
            status="unsupported",
            description=(
                unavailable_descriptions[0]
                if unavailable_descriptions
                else "No bounded numeric 1D or 2D dependent data was available."
            ),
        )
    payload = _base_payload(
        observation,
        kind,
        status="ok",
        description=(
            "Bounded trusted result-domain rendering; some dependents remain "
            f"unavailable: {unavailable_descriptions[0]}"
            if unavailable_descriptions
            else "Bounded trusted result-domain rendering."
        ),
    )
    payload["images"] = tuple(images)
    return payload


def _render_2d(
    observation: TrustedDerivedSourceObservation,
    layout: Trusted2DGridLayout,
    width: int,
    height: int,
    cancel_check: CancelCheck,
) -> tuple[bytearray, int]:
    indexes = {name: index for index, name in enumerate(observation.sample_columns)}
    fast_name = layout.dependencies[layout.fast_axis_index]
    slow_name = layout.dependencies[1 - layout.fast_axis_index]
    z_name = layout.dependent
    if any(name not in indexes for name in (slow_name, fast_name, z_name)):
        raise _UnsupportedNumericData(
            "The validated 2D layout is absent from the bounded numeric sample."
        )
    slow_count = layout.shape[1 - layout.fast_axis_index]
    fast_count = layout.shape[layout.fast_axis_index]
    sampled_slow = layout.sample_slow_indexes
    sampled_fast = layout.sample_fast_indexes
    slow_bins = {value: index for index, value in enumerate(sampled_slow)}
    fast_bins = {value: index for index, value in enumerate(sampled_fast)}
    if layout.fast_axis_index == 0:
        sampled_vertical = sampled_fast
        sampled_horizontal = sampled_slow
        vertical_count = fast_count
        horizontal_count = slow_count
    else:
        sampled_vertical = sampled_slow
        sampled_horizontal = sampled_fast
        vertical_count = slow_count
        horizontal_count = fast_count
    grid_width = len(sampled_horizontal)
    grid_size = len(sampled_vertical) * grid_width
    grid_sum: list[int | float | Fraction] = [0] * grid_size
    grid_count = [0] * grid_size
    # Recorded setpoints of exactly sampled bins, by scientific bin.
    vertical_coordinates: dict[int, int | float | Fraction] = {}
    horizontal_coordinates: dict[int, int | float | Fraction] = {}
    points = 0
    for index, row in enumerate(observation.sample_rows):
        if index % 128 == 0:
            cancel_check()
        if len(row) != len(observation.sample_columns):
            raise _UnsupportedNumericData(
                "The bounded numeric sample has inconsistent vector lengths."
            )
        row_id = row[0]
        if type(row_id) is not int:
            raise _UnsupportedNumericData(
                "The bounded grid sample has an invalid result id."
            )
        grid_index = _layout_grid_index(
            layout,
            row_id,
            slow_count=slow_count,
            fast_count=fast_count,
        )
        if grid_index is None:
            continue
        slow = _finite_number(row[indexes[slow_name]])
        fast = _finite_number(row[indexes[fast_name]])
        z = _finite_number(row[indexes[z_name]])
        if slow is None or fast is None:
            raise _UnsupportedNumericData(
                "The validated grid sample has a non-numeric dependency."
            )
        slow_index, fast_index = grid_index
        slow_sampled = slow_index in slow_bins
        fast_sampled = fast_index in fast_bins
        if z is None and not (slow_sampled and fast_sampled):
            continue
        slow_bin = slow_bins.get(slow_index)
        if slow_bin is None:
            slow_bin = _scaled_grid_index(
                slow_index,
                slow_count,
                len(sampled_slow),
            )
        fast_bin = fast_bins.get(fast_index)
        if fast_bin is None:
            fast_bin = _scaled_grid_index(
                fast_index,
                fast_count,
                len(sampled_fast),
            )
        scientific_slow_bin = (
            len(sampled_slow) - 1 - slow_bin if layout.slow_reversed else slow_bin
        )
        row_fast_reversed = layout.fast_reversed ^ (
            layout.serpentine and bool(slow_index % 2)
        )
        scientific_fast_bin = (
            len(sampled_fast) - 1 - fast_bin if row_fast_reversed else fast_bin
        )
        if layout.fast_axis_index == 0:
            vertical_bin, vertical_value, vertical_sampled = scientific_fast_bin, fast, fast_sampled
            horizontal_bin, horizontal_value, horizontal_sampled = scientific_slow_bin, slow, slow_sampled
        else:
            vertical_bin, vertical_value, vertical_sampled = scientific_slow_bin, slow, slow_sampled
            horizontal_bin, horizontal_value, horizontal_sampled = scientific_fast_bin, fast, fast_sampled
        if vertical_sampled:
            vertical_coordinates.setdefault(vertical_bin, vertical_value)
        if horizontal_sampled:
            horizontal_coordinates.setdefault(horizontal_bin, horizontal_value)
        if z is None:
            continue
        display_row = len(sampled_vertical) - 1 - vertical_bin
        target = display_row * grid_width + horizontal_bin
        # Preserve SQLite integers until colour normalisation. Extra rows
        # sharing a representative bin can also have a fractional mean at
        # a baseline too large for binary64 to distinguish adjacent counts.
        if grid_count[target]:
            grid_sum[target] = Fraction(grid_sum[target]) + Fraction(z)
        else:
            grid_sum[target] = z
        grid_count[target] += 1
        points += 1
    if points == 0:
        return bytearray(bytes(_MISSING_CELL_RGBA) * (width * height)), 0
    grid = tuple(
        total / count if count > 1 else total if count else None
        for total, count in zip(grid_sum, grid_count, strict=True)
    )
    # Non-uniform axes map pixels by recorded coordinate; any other axis
    # keeps the source-index mapping.
    source_rows = _coordinate_sample_bins(
        height, vertical_count, sampled_vertical, vertical_coordinates, top_down=True,
    ) or _nearest_sample_bins(
        height,
        vertical_count,
        sampled_vertical,
    )
    source_columns = _coordinate_sample_bins(
        width, horizontal_count, sampled_horizontal, horizontal_coordinates, top_down=False,
    ) or _nearest_sample_bins(
        width,
        horizontal_count,
        sampled_horizontal,
    )
    # Only dense axes have contiguous source cells. For sparse captures,
    # retain the spacing of the representative edge anchors above.
    def intervals(nearest, samples, count, coordinates, top_down):
        if len(samples) != count:
            return tuple(range(index, index + 1) for index in nearest)
        centres = [coordinates[i] for i in range(count)] if len(coordinates) == count else None
        return _spans(nearest, count, centres, top_down=top_down)

    rows = intervals(source_rows, sampled_vertical, vertical_count, vertical_coordinates, True)
    columns = intervals(source_columns, sampled_horizontal, horizontal_count, horizontal_coordinates, False)
    rgba = _render_cells(grid, grid_width, rows, columns, cancel_check)
    return rgba, points


def _layout_grid_index(
    layout: Trusted2DGridLayout,
    row_id: int,
    *,
    slow_count: int,
    fast_count: int,
) -> tuple[int, int] | None:
    relative = row_id - layout.first_row_id
    if relative < 0:
        return None
    slow_index, remainder = divmod(relative, layout.slow_id_stride)
    if remainder % layout.fast_id_stride:
        return None
    fast_index = remainder // layout.fast_id_stride
    if slow_index >= slow_count or fast_index >= fast_count:
        return None
    return slow_index, band_index(fast_index, fast_count, layout.band_size)


def _scaled_grid_index(index: int, source_count: int, target_count: int) -> int:
    if source_count <= 1 or target_count <= 1:
        return 0
    return min(target_count - 1, index * (target_count - 1) // (source_count - 1))


_UNIFORM_POSITION_TOLERANCE = 1e-9


def _coordinate_sample_bins(
    pixel_count: int,
    source_count: int,
    sampled_indexes: tuple[int, ...],
    coordinates: dict[int, int | float | Fraction],
    *,
    top_down: bool,
) -> tuple[int, ...] | None:
    """Map pixels to displayed bins by recorded coordinate, when that differs.

    Only the bounded sample's own setpoints are used. ``coordinates`` holds
    the value of each scientific bin, in increasing order of coordinate.
    Returns ``None``, keeping the source-index mapping, unless every sampled
    bin has a coordinate, both axis ends were sampled, the coordinates
    strictly increase, and they are not evenly spaced in source index. An
    interrupted run's unmeasured bins have no coordinate, so such an axis
    stays in index space.
    """
    bin_count = len(sampled_indexes)
    if (
        bin_count < 3
        or len(coordinates) != bin_count
        or sampled_indexes[0] != 0
        or sampled_indexes[-1] != source_count - 1
    ):
        return None
    values = [coordinates[index] for index in range(bin_count)]
    if any(right <= left for left, right in zip(values, values[1:], strict=False)):
        return None
    low, high = values[0], values[-1]
    positions = [float(normalised_position(value, low, high)) for value in values]
    if not all(math.isfinite(position) for position in positions):
        return None
    # Display order runs from the first pixel: top-down rows show the highest
    # coordinate first, matching the index mapping's display rows.
    display = [1.0 - position for position in reversed(positions)] if top_down else positions
    index_positions = [index / (source_count - 1) for index in sampled_indexes]
    if all(
        abs(position - index_position) <= _UNIFORM_POSITION_TOLERANCE
        for position, index_position in zip(display, index_positions, strict=True)
    ):
        return None
    return nearest_coordinate_bins(pixel_count, display)


def _nearest_sample_bins(
    pixel_count: int,
    source_count: int,
    sampled_indexes: tuple[int, ...],
) -> tuple[int, ...]:
    """Map display pixels to their nearest sampled source-domain coordinate.

    Representative samples are almost uniform, but they also contain adjacent
    edge anchors used to prove acquisition direction.  Treating every sample
    rank as equally wide would make a single edge cell occupy the same image
    width as a sample representing thousands of source cells.  Integer-scaled
    nearest-neighbour lookup preserves the true source-index spacing without
    losing either endpoint or using imprecise large-axis floats.
    """

    if pixel_count <= 0 or source_count <= 0 or not sampled_indexes:
        raise ValueError("Source-domain sampling requires positive dimensions.")
    targets: tuple[int, ...]
    if pixel_count == 1:
        denominator = 2
        targets = (source_count - 1,)
    else:
        denominator = pixel_count - 1
        targets = tuple(pixel * (source_count - 1) for pixel in range(pixel_count))
    scaled_samples = tuple(index * denominator for index in sampled_indexes)
    output: list[int] = []
    for target in targets:
        upper = bisect_left(scaled_samples, target)
        if upper == 0:
            output.append(0)
        elif upper == len(scaled_samples):
            output.append(len(scaled_samples) - 1)
        else:
            lower = upper - 1
            output.append(
                lower
                if target - scaled_samples[lower] <= scaled_samples[upper] - target
                else upper
            )
    return tuple(output)


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    checksum = binascii.crc32(kind)
    checksum = binascii.crc32(data, checksum) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def _encode_png_rgba(
    width: int,
    height: int,
    rgba: bytearray,
    cancel_check: CancelCheck,
) -> bytes:
    expected = width * height * 4
    if len(rgba) != expected or expected > TRUSTED_DERIVED_MAX_DECODED_IMAGE_BYTES:
        raise TrustedDerivedRenderingError("The decoded image has invalid bounds.")
    rows = bytearray(height * (width * 4 + 1))
    source_stride = width * 4
    target_stride = source_stride + 1
    for y in range(height):
        if y % 32 == 0:
            cancel_check()
        source = y * source_stride
        target = y * target_stride
        rows[target] = 0
        rows[target + 1 : target + target_stride] = rgba[
            source : source + source_stride
        ]
    cancel_check()
    compressed = zlib.compress(bytes(rows), level=9)
    result = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    if len(result) > TRUSTED_DERIVED_MAX_ENCODED_IMAGE_BYTES:
        raise TrustedDerivedRenderingError("The encoded image is too large.")
    return result


def trusted_derived_payload_size(payload: DerivedPayload) -> int:
    """Conservatively size the retained primitive graph without serialising it."""

    total = 0
    nodes = 0
    active_containers: set[int] = set()
    stack: list[tuple[bool, Any, int]] = [(False, payload, 0)]
    while stack:
        leaving, value, depth = stack.pop()
        if leaving:
            active_containers.discard(cast(int, value))
            continue
        if depth > TRUSTED_DERIVED_MAX_PAYLOAD_DEPTH:
            raise TrustedDerivedRenderingError(
                "A derived payload is too deeply nested."
            )
        nodes += 1
        if nodes > TRUSTED_DERIVED_MAX_PAYLOAD_NODES:
            raise TrustedDerivedRenderingError("A derived payload has too many nodes.")
        if value is None or isinstance(value, bool):
            total += 8
        elif isinstance(value, (int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                raise TrustedDerivedRenderingError(
                    "A derived payload contains a non-finite scalar."
                )
            total += 32
        elif isinstance(value, str):
            encoded = value.encode("utf-8")
            if len(encoded) > TRUSTED_DERIVED_MAX_TEXT_BYTES:
                raise TrustedDerivedRenderingError(
                    "A derived payload text value is oversized."
                )
            total += len(encoded) + 32
        elif isinstance(value, bytes):
            if len(value) > TRUSTED_DERIVED_MAX_RETAINED_PAYLOAD_BYTES:
                raise TrustedDerivedRenderingError(
                    "A derived payload byte value is oversized."
                )
            total += len(value) + 32
        elif isinstance(value, tuple):
            if len(value) > TRUSTED_DERIVED_MAX_PAYLOAD_ITEMS:
                raise TrustedDerivedRenderingError(
                    "A derived payload tuple has too many items."
                )
            identity = id(value)
            if identity in active_containers:
                raise TrustedDerivedRenderingError("A derived payload is cyclic.")
            active_containers.add(identity)
            total += 32 + len(value) * 8
            stack.append((True, identity, depth))
            stack.extend((False, item, depth + 1) for item in value)
        elif isinstance(value, dict):
            if len(value) > TRUSTED_DERIVED_MAX_PAYLOAD_ITEMS:
                raise TrustedDerivedRenderingError(
                    "A derived payload dictionary has too many items."
                )
            identity = id(value)
            if identity in active_containers:
                raise TrustedDerivedRenderingError("A derived payload is cyclic.")
            active_containers.add(identity)
            total += 64 + len(value) * 16
            stack.append((True, identity, depth))
            stack.extend((False, item, depth + 1) for item in value.keys())
            stack.extend((False, item, depth + 1) for item in value.values())
        else:
            raise TrustedDerivedRenderingError("A derived payload is not primitive.")
        if total > TRUSTED_DERIVED_MAX_RETAINED_PAYLOAD_BYTES:
            raise TrustedDerivedRenderingError(
                "The retained payload budget was exceeded."
            )
    return total


def _pair_mapping(value: object, *, name: str, maximum: int) -> dict[str, object]:
    if not isinstance(value, tuple) or len(value) > maximum:
        raise TrustedDerivedRenderingError(f"The derived {name} structure is invalid.")
    output: dict[str, object] = {}
    for item in value:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], str)
            or item[0] in output
        ):
            raise TrustedDerivedRenderingError(
                f"The derived {name} structure is invalid."
            )
        output[item[0]] = item[1]
    return output


def validate_trusted_derived_payload(payload: DerivedPayload) -> int:
    """Validate the retained/cache schema and return its conservative size."""

    if not isinstance(payload, dict) or any(
        not isinstance(name, str) for name in payload
    ):
        raise TrustedDerivedRenderingError("A derived payload root is invalid.")
    allowed = {
        "format",
        "kind",
        "status",
        "description",
        "source",
        "images",
        "metadata",
    }
    required = {"format", "kind", "status", "description", "source", "images"}
    if set(payload) - allowed or not required.issubset(payload):
        raise TrustedDerivedRenderingError("A derived payload field is invalid.")
    if payload["format"] != "qplot-trusted-derived-payload-v1":
        raise TrustedDerivedRenderingError("A derived payload format is unsupported.")
    if payload["kind"] not in {"thumbnail", "preview", "metadata"}:
        raise TrustedDerivedRenderingError("A derived payload kind is invalid.")
    if payload["status"] not in {"ok", "empty", "unsupported", "error"}:
        raise TrustedDerivedRenderingError("A derived payload status is invalid.")
    if not isinstance(payload["description"], str):
        raise TrustedDerivedRenderingError("A derived payload description is invalid.")
    _pair_mapping(payload["source"], name="source", maximum=32)
    images = payload["images"]
    if not isinstance(images, tuple) or len(images) > TRUSTED_DERIVED_MAX_IMAGES:
        raise TrustedDerivedRenderingError("The derived image collection is invalid.")
    encoded_total = 0
    for image in images:
        fields = _pair_mapping(image, name="image", maximum=16)
        required_image_fields = {
            "encoding",
            "width",
            "height",
            "dependent",
            "dimensions",
            "sampled_points",
            "bytes",
        }
        if set(fields) - {"complex_mode"} != required_image_fields:
            raise TrustedDerivedRenderingError("A derived image field is invalid.")
        if "complex_mode" in fields and fields["complex_mode"] not in (
            ("magnitude", "phase", "real", "imag", "imag_vs_real")
            if fields["dimensions"] == 1 else ("magnitude", "phase", "real", "imag")
        ):
            raise TrustedDerivedRenderingError("A derived complex display mode is invalid.")
        width, height = fields["width"], fields["height"]
        encoded = fields["bytes"]
        if (
            fields["encoding"] != "png"
            or type(width) is not int
            or type(height) is not int
            or not 1 <= width <= TRUSTED_DERIVED_MAX_IMAGE_WIDTH
            or not 1 <= height <= TRUSTED_DERIVED_MAX_IMAGE_HEIGHT
            or width * height * 4 > TRUSTED_DERIVED_MAX_DECODED_IMAGE_BYTES
            or not isinstance(fields["dependent"], str)
            or fields["dimensions"] not in (1, 2)
            or type(fields["sampled_points"]) is not int
            or fields["sampled_points"] < 0
            or not isinstance(encoded, bytes)
            or not encoded.startswith(b"\x89PNG\r\n\x1a\n")
        ):
            raise TrustedDerivedRenderingError("A derived image value is invalid.")
        encoded_total += len(encoded)
        if encoded_total > TRUSTED_DERIVED_MAX_ENCODED_IMAGE_BYTES:
            raise TrustedDerivedRenderingError("The encoded image budget was exceeded.")
    metadata = payload.get("metadata")
    if metadata is not None:
        if payload["kind"] != "metadata":
            raise TrustedDerivedRenderingError("Derived metadata has the wrong kind.")
        _pair_mapping(metadata, name="metadata", maximum=64)
    return trusted_derived_payload_size(payload)
