"""Database/run provenance drawn in the plot scene, including exports."""

from html import escape
from pathlib import Path
from typing import cast

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from qplot.configuration.fonts import FONT_SIZE_KEY

from ._native_averaging import visible_trace
from ._plot_host import PlotHost
from ._plot_title import update_plot_title

SHOW_SOURCE_ANNOTATION_KEY = "user_preference.show_source_annotation"


def _run_ranges(run_ids):
    """Compress sequences of three or more; leave pairs as separate IDs."""
    runs = sorted(set(run_ids))
    groups = []
    start = 0
    while start < len(runs):
        end = start
        while end + 1 < len(runs) and runs[end + 1] == runs[end] + 1:
            end += 1
        if end - start >= 2:
            groups.append(f"{runs[start]}-{runs[end]}")
        else:
            groups.extend(str(run) for run in runs[start:end + 1])
        start = end + 1
    return ", ".join(groups)


def format_plot_sources(sources, *, rich_text=False):
    """Group runs only when their parameters and processing descriptions agree."""
    databases = {}
    for database, run_id, parameter, *details in sources:
        parameters = databases.setdefault(database, {})
        parameters.setdefault((parameter, *details), set()).add(run_id)
    names = [Path(database).stem for database in databases]
    lines = []
    for database, parameters in databases.items():
        name = Path(database).stem
        if names.count(name) > 1:
            name = str(database)
        groups = "; ".join(
            " · ".join((f"{_run_ranges(runs)} ({parameter})", *details))
            for (parameter, *details), runs in parameters.items()
        )
        lines.append(
            f"<b>{escape(name)}:</b> {escape(groups)}"
            if rich_text else f"{name}: {groups}"
        )
    return ("<br>" if rich_text else "\n").join(lines)


class _SelectableSourceText(QtWidgets.QGraphicsTextItem):
    """Give text selection priority over the plot's image-copy shortcut."""

    def sceneEvent(self, event):
        if event.type() == QtCore.QEvent.Type.ShortcutOverride and (
            event.matches(QtGui.QKeySequence.StandardKey.Copy)
            or event.matches(QtGui.QKeySequence.StandardKey.SelectAll)
        ):
            event.accept()
            return True
        return super().sceneEvent(event)

    def keyPressEvent(self, event):
        if event.matches(QtGui.QKeySequence.StandardKey.Copy):
            cursor = self.textCursor()
            if cursor.hasSelection():
                QtWidgets.QApplication.clipboard().setText(cursor.selectedText().replace("\u2029", "\n"))
            event.accept()
        elif event.matches(QtGui.QKeySequence.StandardKey.SelectAll):
            cursor = self.textCursor()
            cursor.select(QtGui.QTextCursor.SelectionType.Document)
            self.setTextCursor(cursor)
            event.accept()
        else:
            super().keyPressEvent(event)


class PlotSourceLabel(pg.GraphicsWidget):
    """A shaded source strip that wraps to the plot width."""

    def __init__(self):
        super().__init__()
        self.item = _SelectableSourceText(self)
        self.item.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
            | QtCore.Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.item.setCursor(QtCore.Qt.CursorShape.IBeamCursor)
        self.item.document().setDocumentMargin(0)
        self.text = ""
        self.rich_text = None
        self.background = QtGui.QColor("white")
        self._height = 0.0
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Fixed,
        )

    def set_source_text(self, text, font, color, *, rich_text, background=None):
        background = QtGui.QColor("white") if background is None else background
        if (text == self.text and font == self.item.font()
                and color == self.item.defaultTextColor()
                and rich_text == self.rich_text and background == self.background):
            return
        self.text = text
        self.rich_text = rich_text
        self.background = background
        self.item.setFont(font)
        self.item.setDefaultTextColor(color)
        self.item.setHtml(rich_text)
        self._wrap()
        self.update()

    def paint(self, painter, option, widget=None):
        if not self.text:
            return
        foreground = self.item.defaultTextColor()

        def tint(amount):
            return QtGui.QColor.fromRgbF(*(
                base * (1 - amount) + ink * amount
                for base, ink in zip(
                    self.background.getRgbF()[:3], foreground.getRgbF()[:3], strict=True,
                )
            ))

        painter.setBrush(tint(0.05))
        painter.setPen(QtGui.QPen(tint(0.10), 1))
        painter.drawRect(self.boundingRect().adjusted(0.5, 0.5, -0.5, -4.5))

    def _wrap(self):
        horizontal, vertical = 8, 5
        self.item.setPos(horizontal, vertical)
        self.item.setTextWidth(max(1.0, (self.size().width() or 600.0) - 2 * horizontal))
        height = self.item.boundingRect().height() + 2 * vertical + 4 if self.text else 0.0
        if height != self._height:
            self._height = height
            self.setMinimumHeight(height)
            self.setMaximumHeight(height)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._wrap()

    def eventFilter(self, source, event):
        # PyQtGraph keeps scene focus when interacting with its view box.
        # Clicking or panning outside the strip should restore plot shortcuts.
        if (event.type() == QtCore.QEvent.Type.GraphicsSceneMousePress
                and not self.item.contains(self.item.mapFromScene(event.scenePos()))):
            self.item.clearFocus()
            cursor = self.item.textCursor()
            if cursor.hasSelection():
                cursor.clearSelection()
                self.item.setTextCursor(cursor)
        return super().eventFilter(source, event)

    def sizeHint(self, which, constraint=None):
        width = {
            QtCore.Qt.SizeHint.MinimumSize: 0,
            QtCore.Qt.SizeHint.PreferredSize: 300,
            QtCore.Qt.SizeHint.MaximumSize: 16777215,
        }.get(which, 0)
        return QtCore.QSizeF(width, self._height)


class PlotAnnotationMixin(PlotHost):
    def _init_plot_annotation(self):
        self.source_annotation = PlotSourceLabel()
        # PlotItem reserves row zero for its title, aligned with the data axes.
        self.plot.layout.removeItem(self.plot.titleLabel)
        self.plot.titleLabel.hide()
        self.plot.layout.setRowMinimumHeight(0, 0)
        self.plot.layout.setRowMaximumHeight(0, 16777215)
        self.plot.layout.setRowPreferredHeight(0, -1)
        self.plot.layout.addItem(self.source_annotation, 0, 1)
        self.plot.scene().installEventFilter(self.source_annotation)
        self._annotation_in_layout = True
        self.plot.averageChanged.connect(self._update_plot_annotation)
        self.trace_updated.connect(self._update_plot_annotation)
        self._update_plot_annotation()

    def _set_plot_annotation_visible(self, visible):
        if visible != self._annotation_in_layout:
            if visible:
                self.plot.layout.setRowMinimumHeight(0, 0)
                self.plot.layout.setRowMaximumHeight(0, 16777215)
                self.plot.layout.setRowPreferredHeight(0, -1)
                self.plot.layout.addItem(self.source_annotation, 0, 1)
            else:
                self.plot.layout.removeItem(self.source_annotation)
                self.plot.layout.setRowFixedHeight(0, 0)
            self._annotation_in_layout = visible
        self.source_annotation.setVisible(visible)

    def _update_plot_annotation(self):
        annotation = self.__dict__.get("source_annotation")
        if annotation is None:
            return
        update_plot_title(cast(QtWidgets.QWidget, self))
        visible = self.config.get(SHOW_SOURCE_ANNOTATION_KEY)
        self._set_plot_annotation_visible(visible)
        if not visible:
            return
        sources = []
        if "lines" not in self.__dict__ and self.__dict__.get("line") is not None:
            # A standalone heatmap cut has no trace registry.
            sources.append((self, self.processing_description))
        for line in self.__dict__.get("lines", {}).values():
            if line is None or not visible_trace(line):
                continue
            source = self if line is self.__dict__.get("line") else line.from_win
            provider = self if source is self else line
            details = getattr(provider, "processing_description", "")
            if provider is not self:
                cut = getattr(provider, "cut_csv_metadata", None)
                if cut and cut.label:
                    details = " · ".join(part for part in (cut.label, details) if part)
            sources.append((source, details))
        for layer in self.__dict__.get("heatmaps", {}).values():
            if self.heatmap_contributes(layer):
                if layer is self:
                    sources.append((self, self.processing_description))
                else:
                    sources.append((layer.from_win, layer.csv_metadata.processing))
        # Order and describe the installed samples, even if an overlay has
        # retained an earlier publication from its source window.
        sources.sort(key=lambda pair: pair[0] is not self)
        source_info = []
        for source, details in sources:
            info = source._plot_source_info
            source_info.append((*info, details) if details else info)
        text = format_plot_sources(source_info)
        rich_text = format_plot_sources(source_info, rich_text=True)
        if self.plot.ctrl.averageGroup.isChecked():
            if self.plot.average_error:
                note = f"Average unavailable. {self.plot.average_error}"
            elif self.plot.avgCurves:
                count = sum(entry[0] for entry in self.plot.avgCurves.values())
                note = f"Average of {count} visible trace{'s' if count != 1 else ''}"
            else:
                note = ""
            if note:
                text += " · " + note
                rich_text += " · " + escape(note)
        font = QtGui.QFont(QtWidgets.QApplication.font())
        font.setPointSize(self.config.get(FONT_SIZE_KEY))
        annotation.set_source_text(
            text, font, pg.mkColor(self.config.theme.plot_foreground),
            rich_text=rich_text,
            background=pg.mkColor(self.config.theme.plot_background),
        )
