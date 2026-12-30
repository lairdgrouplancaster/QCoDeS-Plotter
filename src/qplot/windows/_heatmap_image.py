"""Display policy for primary and overlay heatmaps."""

import numpy as np
import pyqtgraph as pg

from qplot.datahandling.complex_data import Quantity
from qplot.tools.preview_raster import display_grid


def _paint_buffers(data, levels, colours):
    """Keep the palette multiplier finite without changing physical levels."""
    if data is None or levels is None:
        return data, levels
    span = float(levels[1]) - float(levels[0])
    if 0 < span <= colours / float(np.finfo(float).max):
        shift = -int(np.frexp(span)[1])
    elif np.isinf(span) and np.isfinite(levels).all():
        shift = -1
    else:
        return data, levels
    return np.ldexp(np.clip(data, *levels), shift), np.ldexp(np.asarray(levels, dtype=float), shift)


class HeatmapMesh(pg.PColorMeshItem):
    """Keep colour controls, picking and export in measured units."""

    z: np.ndarray | None
    levels: tuple[float, float] | None

    def paint(self, painter, opt, widget=None):
        original = self.z, self.levels
        try:
            self.z, self.levels = _paint_buffers(*original, len(self.lut_qcolor))
            super().paint(painter, opt, widget)
        finally:
            self.z, self.levels = original



class HeatmapImage(pg.ImageItem):
    """Retain finite contributors when Qt needs a smaller overview raster."""

    autoDownsample: bool
    image: np.ndarray | None
    levels: np.ndarray | None

    def __init__(self):
        self._reduction: tuple[tuple[int, int], np.ndarray] | None = None
        self._quantity = Quantity.SCALAR
        super().__init__(axisOrder="row-major")

    def setImage(self, image=None, *args, quantity=Quantity.SCALAR, **kwargs):
        # PyQtGraph also calls setImage without pixels for palette updates.
        if image is not None:
            self._quantity = quantity
            self._reduction = None
        return super().setImage(image, *args, **kwargs)

    def clear(self):
        self._reduction = None
        super().clear()

    def render(self):
        image = self.image
        if image is None or not self.autoDownsample:
            return self._render_pixels()
        # ImageItem ordinarily discards the last incomplete block and reduces
        # each dimension separately. Use its device scale and zoom invalidation,
        # but cover every original cell once, with one mean per footprint.
        x_factor, y_factor = self._computeDownsampleFactors()
        if x_factor is None or (x_factor == 1 and y_factor == 1):
            return self._render_pixels()
        rows, columns = image.shape
        shape = (max(1, rows // y_factor), max(1, columns // x_factor))
        if self._reduction is None or self._reduction[0] != shape:
            self._reduction = shape, display_grid(image, shape, quantity=self._quantity)
        raster = self._reduction[1]
        try:
            self._lastDownsample = (x_factor, y_factor)
            self.autoDownsample = False
            self.image = raster
            self._imageHasNans = None
            self._render_pixels()
        finally:
            self.autoDownsample = True
            self.image = image
            # The next zoom may use a different shape and transparency mask.
            self._imageHasNans = None

    def _render_pixels(self):
        image, levels = self.image, self.levels
        colours = self.lut.shape[0] if isinstance(self.lut, np.ndarray) else 256
        try:
            self.image, self.levels = _paint_buffers(image, levels, colours)
            super().render()
        finally:
            self.image, self.levels = image, levels
