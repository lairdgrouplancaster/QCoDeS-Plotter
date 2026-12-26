from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import ArrayLike

from qplot.tools.heatmap_gridding import unique_coordinate_grid

if TYPE_CHECKING:
    from qcodes import dataset


def data2matrix(
    indep1: ArrayLike, indep2: ArrayLike, depvar: ArrayLike, *, check_cancelled=lambda: None,
):
    """Return a DataFrame with row and column coordinates and finite cell means."""
    import pandas as pd

    y, x, values = np.asarray(indep1), np.asarray(indep2), np.asarray(depvar)
    if values.ndim != 1 or x.shape != values.shape or y.shape != values.shape:
        raise ValueError("Heatmap coordinates and readings must be one-dimensional arrays of equal length.")
    grid = unique_coordinate_grid(
        x, y, values, check_cancelled=check_cancelled, full_resolution=True, complex_mode=None,
    )
    matrix = pd.DataFrame(grid.values, index=grid.y, columns=grid.x)
    if grid.values.dtype.kind != "O":
        matrix.index.name, matrix.columns.name = "indep1", "indep2"
    return matrix


def unpack_param(dataset : "dataset.data_set.DataSet", paramName : str):
    """
    Gets specified parameter from list all parameters in a dataset.

    Parameters
    ----------
    dataset : qcodes.dataset.data_set.DataSet
        Dataset to ook through.
    paramName : str
        Name of parameter.

    Returns
    -------
    ParamSpec : qcodes.dataset.descriptions.param_spec.ParamSpec
        The desired parameter data.

    """
    for ParamSpec in dataset.get_parameters():
        if ParamSpec.name == paramName:
            return ParamSpec
    return None
