from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from qplot.windows._dataset_handle import DatasetKey
from qplot.windows._plot_actions import PlotActionsMixin
from qplot.windows._plot_refresh import PlotRefreshMixin
from qplot.windows._widgets import preview as preview_module
from qplot.windows._widgets.preview import (
    PreviewTab,
    render_displayed_plot_preview,
    render_heatmap_grid_preview,
    render_sparkline_preview,
)
from tests._plot_results import capture_fake_plot_result
from tests.support.plot_refresh import set_plot_worker
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.sql_heatmap import idle, sql_heatmap


def _preview(parameter):
    return render_displayed_plot_preview(
        SimpleNamespace(axis_data={"x": [0, 1], "y": [2, 3]}),
        SimpleNamespace(name=parameter, depends_on_=("x",)),
        64,
    )


@pytest.mark.parametrize("offset", [32., float(2**51)])
def test_averaged_counts_make_a_thumbnail_with_the_fractional_step(offset):
    grid = np.array([[offset, Decimal(offset) + Decimal(".25"), offset + .5]])
    result = render_displayed_plot_preview(
        SimpleNamespace(axis_data={"x": [0, 1, 2], "y": [0]}, dataGrid=grid, colour_grid=grid.astype(float)),
        SimpleNamespace(name="counts", depends_on_=("y", "x")), 30,
    )
    assert result["image"] == render_heatmap_grid_preview([[0, .5, 1]], size=30)


def test_plot_thumbnail_protects_steps_revealed_by_pixel_averaging():
    # The projected cells span 131,072 floating steps. After reducing the
    # two pairs, the means differ by just 1/6,000 of a count.
    low = Decimal(2**42)
    grid = np.array([[low, low + 128, low + Decimal(1) / 3000, low + 128]])
    projected = grid.astype(float)
    assert projected[0, 0] == projected[0, 2]
    result = render_displayed_plot_preview(
        SimpleNamespace(axis_data={}, dataGrid=grid, colour_grid=projected),
        SimpleNamespace(name="counts", depends_on_=("y", "x")), 2,
    )
    assert result["image"] == render_heatmap_grid_preview([[0., 1.]], size=2)


def test_completed_plot_preview_uses_loaded_line_and_grid():
    line = _preview("signal")
    assert line["parameter"] == "signal"
    assert line["axes"] == ["x"]
    assert line["image"].size().width() == 64

    grid = render_displayed_plot_preview(
        SimpleNamespace(
            axis_data={"x": [0, 1], "y": [0, 1]},
            dataGrid=np.array([[1.0, 2.0], [3.0, np.nan]]),
        ),
        SimpleNamespace(name="heat", depends_on_=("y", "x")),
        64,
    )
    assert grid["parameter"] == "heat"
    assert grid["axes"] == ["y", "x"]
    assert grid["image"].size().width() == 64


@pytest.mark.parametrize("offset, expected", [(False, 180.), (True, 0.)])
def test_complex_preview_reuse_averages_the_installed_quantity(offset, expected):
    from qplot.datahandling.complex_data import complex_parameter
    from qplot.tools.operation_registry import operated_parameter, operation_specs_for

    # Cardinal anchors avoid a palette boundary moving by one last bit
    # when converting the directional mean back from radians.
    grid = np.array([[179., -179., 90., 90.], [0., 0., -90., -90.]])
    parameter = SimpleNamespace(name="phase", depends_on_=("slow", "fast"))
    displayed = complex_parameter(parameter, "phase")
    if offset:
        mean = next(spec for spec in operation_specs_for("plot2d") if spec.key == "row_mean")
        displayed = operated_parameter(displayed, {}, [mean.bind(None, label=mean.name)])
    worker = SimpleNamespace(
        axis_data={}, dataGrid=grid, complex_samples=SimpleNamespace(mode="phase"), display_param=displayed,
    )
    preview = render_displayed_plot_preview(worker, parameter, 2)
    assert preview["image"] == render_heatmap_grid_preview([[expected, 90.], [0., -90.]], size=2)


def test_swapped_heatmap_preview_keeps_acquisition_axes():
    field = SimpleNamespace(name="field")
    gate = SimpleNamespace(name="gate")
    current = SimpleNamespace(name="current", depends_on_=("field", "gate"))
    acquired = np.array([[2., 8., 11.], [17., 3., 4.]])
    displayed = SimpleNamespace(
        axis_data={"x": [5., 10.], "y": [-2., 0., 4.]},
        axis_param={"x": field, "y": gate},
        dataGrid=acquired.T,
    )
    preview = render_displayed_plot_preview(displayed, current, 64)
    assert preview["axes"] == ["field", "gate"]
    # The swapped plot's coordinates follow its grid: the non-uniform gate
    # axis is horizontal and drawn at physical widths.
    expected = render_heatmap_grid_preview(acquired, size=64, x=np.array([-2., 0., 4.]), y=np.array([5., 10.]))
    assert preview["image"] == expected
    assert expected != render_heatmap_grid_preview(acquired, size=64)


@pytest.mark.parametrize("complex_mode", [None, "phase"])
def test_swapped_line_preview_uses_setpoint_horizontally(complex_mode):
    field = SimpleNamespace(name="field")
    signal = SimpleNamespace(name="signal", depends_on_=("field",))
    setpoints = np.array([-4., -3., 6., 8.])
    readings = np.array([2., 15., 4., -16.])
    displayed = SimpleNamespace(
        axis_data={"x": readings, "y": setpoints},
        axis_param={"x": signal, "y": field},
        complex_samples=SimpleNamespace(mode=complex_mode) if complex_mode else None,
    )
    preview = render_displayed_plot_preview(displayed, signal, 64)
    assert preview["axes"] == ["field"]
    assert preview["complex_mode"] == complex_mode
    assert preview["image"] == render_sparkline_preview(setpoints, readings, size=64)


def test_complex_plane_preview_keeps_real_and_imaginary_axes():
    signal = SimpleNamespace(name="signal", depends_on_=("field",))
    values = np.array([4+1j, 0-9j, 3+8j, -6+2j])
    displayed = SimpleNamespace(
        axis_data={"x": values.real, "y": values.imag},
        axis_param={"x": signal, "y": signal},
        complex_samples=SimpleNamespace(mode="imag_vs_real"),
    )
    preview = render_displayed_plot_preview(displayed, signal, 64)
    assert preview["complex_mode"] == "imag_vs_real"
    assert preview["image"] == render_sparkline_preview(values.real, values.imag, size=64)


def test_partial_plot_previews_fill_selected_run_then_yield_to_full_result(qapplication):
    tab = PreviewTab(preview_size=64)
    tab.set_trusted_derived_runs({1: {"guid": "run", "measure_parameters": ["a", "b"]}})
    tab.set_current_guid("run")
    ready = []
    tab.previewsReady.connect(lambda guid, previews: ready.append((guid, previews)))
    try:
        tab.publish_plot_preview("run", _preview("b"))
        assert [item["parameter"] for item in ready[-1][1]] == ["b"]
        assert "run" in tab._plot_previews

        tab.publish_plot_preview("run", _preview("a"))
        assert {item["parameter"] for item in ready[-1][1]} == {"a", "b"}

        tab.publish_trusted_previews("run", [_preview("a"), _preview("b")])
        assert "run" not in tab._plot_previews
        assert len(tab.cache["run"]) == 2
    finally:
        tab.shutdown()
        tab.deleteLater()


@pytest.mark.parametrize("plot_first", [False, True])
def test_completed_grid_replaces_only_its_unavailable_preview(qapplication, plot_first):
    tab = PreviewTab(preview_size=64)
    run = {"guid": "run", "is_completed": True, "measure_parameters": ["a", "b"]}
    tab.set_trusted_derived_runs({1: run})
    tab.set_current_guid("run")
    ready = []
    tab.previewsReady.connect(lambda guid, previews: ready.append(previews))
    grid = render_displayed_plot_preview(
        SimpleNamespace(
            axis_data={"x": [0, 1], "y": [0, 1]},
            dataGrid=np.array([[1., 2.], [3., np.nan]]),
        ),
        SimpleNamespace(name="b", depends_on_=("y", "x")),
        64,
    )
    grid["_completed_result_count"] = 3
    sibling = _preview("a")
    missing = {"parameter": "b", "axes": ["y", "x"], "unsupported": True}
    try:
        if plot_first:
            tab.publish_plot_preview("run", grid)
        tab.add_trusted_derived_runs({1: {**run, "result_count": 3}})
        tab.publish_trusted_previews("run", [sibling, missing])
        if not plot_first:
            tab.publish_plot_preview("run", grid)
        assert ready[-1][-1]["image"] == grid["image"]
        assert tab.fill_plot_placeholders("run", [missing])[0]["image"] == grid["image"]
        assert tab.cache["run"][0] is sibling
        assert tab.cache["run"][1]["image"] == grid["image"]
        assert tab.cache_bytes == tab._preview_bytes([sibling, grid])
        assert "run" not in tab._plot_previews
        tab.clear_current_run()
        tab.set_current_guid("run")
        card = tab.content_layout.itemAt(1).widget()
        assert card.parameter == "b"
        assert card.layout().itemAt(0).widget().objectName() == "previewImage"
        assert tab.discard_plot_previews("run")
        assert "run" not in tab.cache
        assert tab.cache_bytes == 0
    finally:
        tab.shutdown()
        tab.deleteLater()


def test_stale_plot_cannot_fill_a_different_result_prefix(qapplication):
    tab = PreviewTab(preview_size=64)
    run = {"guid": "run", "is_completed": True, "measure_parameters": ["a"]}
    tab.set_trusted_derived_runs({1: run})
    try:
        tab.publish_plot_preview("run", dict(_preview("a"), _completed_result_count=12))
        tab.add_trusted_derived_runs({1: {**run, "result_count": 13}})
        missing = {"parameter": "a", "axes": ["x"], "unsupported": True}
        tab.publish_trusted_previews("run", [missing])
        assert tab.cache["run"] == [missing]
        assert not tab._plot_previews
        assert tab.cache_bytes == 0
    finally:
        tab.shutdown()
        tab.deleteLater()


def test_refresh_skips_rendering_when_background_preview_is_available(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=4) as (window, plot):
        guid = window.run_selection.guid
        tab = window.infoBox.preview
        wait_for(lambda: guid in tab.cache)
        previews = tab.cache[guid]
        assert any(p["parameter"] == plot.param.name and "image" in p for p in previews)
        renders = []

        def observe_render(result, parameter, size):
            renders.append(parameter.name)
            return render_displayed_plot_preview(result, parameter, size)

        monkeypatch.setattr(preview_module, "render_displayed_plot_preview", observe_render)
        assert plot.load_data(force_sql_heatmap=True)
        idle(plot)
        assert renders == []
        assert tab.cache[guid] is previews

        # Once the cache is unavailable, the next committed plot supplies a
        # provisional image again.
        tab.discard_trusted_previews()
        assert guid not in tab.cache
        assert plot.load_data(force_sql_heatmap=True)
        idle(plot)
        assert renders == [plot.param.name]


@pytest.mark.parametrize("ready, modified, expected", [
    (True, False, 1), (True, True, 0), (False, False, 0),
])
def test_completed_plot_publishes_only_unmodified_committed_data(ready, modified, expected):
    published = []

    class Plot(PlotRefreshMixin):
        def preview_sink(self, result):
            published.append(result)

    plot = Plot()
    worker = SimpleNamespace(
        dataset_completed=True,
        axis_data={"x": np.array([0, 1]), "y": np.array([2, 3])},
        axis_param={"x": object(), "y": object()},
        read_data=False,
        operations={"differentiate": object()} if modified else {},
        is_cancelled=lambda: False,
    )
    worker.result = capture_fake_plot_result(worker)
    set_plot_worker(plot, worker)
    plot._publication_owner().begin(worker, plot.__dict__, cache=None, parameter_name="signal")
    plot._commit_refresh_publication(worker, preview_ready=ready)
    assert published == [worker.result] * expected
    assert plot._refresh_publication is None
    plot._commit_refresh_publication(worker, preview_ready=True)
    assert published == [worker.result] * expected


@pytest.mark.parametrize("plot_mode", ["phase", "magnitude"])
def test_complex_plot_preview_reuse_requires_current_display_preference(plot_mode):
    published = []
    key = DatasetKey("unopened.db", "run")
    preview = SimpleNamespace(
        run_metadata={"run": {}}, preview_size=64, generation=1,
        database_instance=SimpleNamespace(logical_path=key.database_path,
                                         resolved_path=key.resolved_database_path,
                                         identity=key.database_identity),
        uses_trusted_previews=False,
        accepts_plot_preview=lambda guid, parameter: True,
        publish_plot_preview=lambda guid, image: published.append((guid, image)),
    )
    window = SimpleNamespace(infoBox=SimpleNamespace(preview=preview),
                             config={"user_preference.complex_1d": "phase"})
    plot = SimpleNamespace(dataset_key=key, param=SimpleNamespace(name="S11", depends_on_=("frequency",)))
    result = SimpleNamespace(axis_data={"x": [0., 1.], "y": [3., 2.]}, dataset_completed=True, dataset_length_at_start=2,
                             complex_samples=SimpleNamespace(mode=plot_mode))
    with patch("qplot.windows._plot_actions.dataset_key_matches_current_source", return_value=True):
        PlotActionsMixin.publish_displayed_plot_preview(window, plot.dataset_key, plot.param, result)
    if plot_mode == "phase":
        assert len(published) == 1
        assert published[0][1]["complex"]
        assert published[0][1]["complex_mode"] == "phase"
    else:
        assert not published


def test_plot_preview_rechecks_source_before_publishing():
    published = []
    key = DatasetKey("unopened.db", "run")
    preview = SimpleNamespace(
        run_metadata={"run": {}},
        preview_size=64,
        generation=1,
        database_instance=SimpleNamespace(
            logical_path=key.database_path,
            resolved_path=key.resolved_database_path,
            identity=key.database_identity,
        ),
        uses_trusted_previews=False,
        accepts_plot_preview=lambda guid, parameter: True,
        publish_plot_preview=lambda guid, image: published.append((guid, image)),
    )
    window = SimpleNamespace(infoBox=SimpleNamespace(preview=preview))
    plot = SimpleNamespace(
        dataset_key=key,
        param=SimpleNamespace(name="signal", depends_on_=("x",)),
    )
    worker = SimpleNamespace(
        axis_data={"x": [0, 1], "y": [2, 3]},
        dataset_completed=True, dataset_length_at_start=2,
    )
    with (
        patch(
            "qplot.windows._plot_actions.dataset_key_matches_current_source",
            side_effect=[True, False],
        ),
    ):
        PlotActionsMixin.publish_displayed_plot_preview(window, plot.dataset_key, plot.param, worker)
    assert published == []

    with patch(
        "qplot.windows._plot_actions.dataset_key_matches_current_source",
        return_value=True,
    ):
        PlotActionsMixin.publish_displayed_plot_preview(window, plot.dataset_key, plot.param, worker)
    assert published[0][0] == "run"
    assert published[0][1]["parameter"] == "signal"

    worker.dataset_completed = False
    worker.dataset_length_at_start = 2
    preview.run_metadata["run"]["result_count"] = 1
    with patch(
        "qplot.windows._plot_actions.dataset_key_matches_current_source",
        return_value=True,
    ):
        PlotActionsMixin.publish_displayed_plot_preview(window, plot.dataset_key, plot.param, worker)
    assert len(published) == 1

    preview.run_metadata["run"]["result_count"] = 2
    with patch(
        "qplot.windows._plot_actions.dataset_key_matches_current_source",
        return_value=True,
    ):
        PlotActionsMixin.publish_displayed_plot_preview(window, plot.dataset_key, plot.param, worker)
    assert len(published) == 2


def test_reused_plot_preview_keeps_even_a_single_skipped_gap():
    x = np.r_[np.arange(500.), 750., np.arange(1000., 1500.)]
    y = x.copy()
    y[500] = np.nan
    preview = render_displayed_plot_preview(
        SimpleNamespace(axis_data={"x": x, "y": y}),
        SimpleNamespace(name="signal", depends_on_=("x",)),
        64,
    )
    image = preview["image"]
    assert image.pixelColor(32, 32) == image.pixelColor(0, 0)
