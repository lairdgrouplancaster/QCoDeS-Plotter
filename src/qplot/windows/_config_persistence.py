from collections.abc import Callable, Mapping
from typing import Any

from PyQt6 import QtWidgets as qtw

from qplot.diagnostics import log_exception

from ._signal_blocking import blocked_signals


def apply_numeric_bounds(
    control: qtw.QSpinBox | qtw.QDoubleSpinBox, key: str, schema: Mapping[str, Any],
) -> None:
    """Use the setting's bounds at the resolution of this numeric editor."""
    # The smallest change the control can make excludes an exclusive bound.
    resolution = 1 if isinstance(control, qtw.QSpinBox) else 10 ** -control.decimals()
    minimum = schema.get("minimum")
    if "exclusiveMinimum" in schema:
        minimum = schema["exclusiveMinimum"] + resolution
    maximum = schema.get("maximum")
    if "exclusiveMaximum" in schema:
        maximum = schema["exclusiveMaximum"] - resolution
    if minimum is None or maximum is None:
        raise ValueError(f"The settings schema must bound {key}.")
    if isinstance(control, qtw.QSpinBox):
        control.setRange(int(minimum), int(maximum))
    else:
        control.setRange(float(minimum), float(maximum))

def set_widget_value_without_signals(
        widget: Any,
        setter: Callable[[Any], None],
        value: Any,
        ) -> None:
    """Set a Qt control value while preserving its signal-blocking state."""

    with blocked_signals(widget):
        setter(value)


def persist_config_action(
        owner: Any,
        operation: Callable[[], None],
        description: str,
        rollback: Callable[[], None] | None = None,
        ) -> bool:
    """Run one config write, rolling back GUI state and reporting one error."""

    try:
        operation()
    except Exception as error:
        log_exception(
            f"Persisting {description} failed",
            error,
            __name__,
            )
        if rollback is not None:
            try:
                rollback()
            except Exception as rollback_error:
                log_exception(
                    f"Rolling back {description} controls failed",
                    rollback_error,
                    __name__,
                    )
        _show_config_error(owner, description, error)
        return False

    return True


def persist_config_value(
        owner: Any,
        config: Any,
        key: str,
        value: Any,
        description: str,
        rollback: Callable[[], None] | None = None,
        ) -> bool:
    """Persist one config value through the shared GUI failure policy."""

    return persist_config_action(
        owner,
        lambda: config.update(key, value),
        description,
        rollback,
        )


def persist_config_values(
        owner: Any,
        config: Any,
        values: Mapping[str, Any],
        description: str,
        rollback: Callable[[], None] | None = None,
        ) -> bool:
    """Persist related config values as one atomic GUI action."""

    updates = dict(values)
    return persist_config_action(
        owner,
        lambda: config.update_many(updates),
        description,
        rollback,
        )


def _show_config_error(owner: Any, description: str, error: Exception) -> None:
    title = "Settings Not Saved"
    message = (
        f"Could not save {description}. Your previous setting is still active. "
        "Check that the qPlot configuration folder is writable, then try again."
        )
    show_error = getattr(owner, "show_error", None)
    if callable(show_error):
        try:
            show_error(title, message, str(error))
        except Exception as notification_error:
            log_exception(
                "Showing the configuration error failed",
                notification_error,
                __name__,
                )
        return

    if not isinstance(owner, qtw.QWidget):
        return

    try:
        box = qtw.QMessageBox(owner)
        box.setIcon(qtw.QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setText(message)
        box.setDetailedText(str(error))
        box.exec()
    except Exception as notification_error:
        log_exception(
            "Showing the configuration error failed",
            notification_error,
            __name__,
            )
