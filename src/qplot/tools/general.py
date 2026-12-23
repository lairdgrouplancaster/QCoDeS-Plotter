from decimal import Decimal, localcontext
from fractions import Fraction
from typing import TYPE_CHECKING, Any

import numpy as np
from numpy.typing import ArrayLike

from qplot.tools.sample_statistics import finite_mean, sample_fraction

if TYPE_CHECKING:
    from qcodes import dataset


def data2matrix(indep1 : ArrayLike,
                indep2 : ArrayLike,
                depvar : ArrayLike,
                *,
                check_cancelled=lambda: None,
                ):
    """
    Converts 3 numpy.ndarry into a datagrid via pandas.DataFrame.
    This is used for producing a data grid to be passed to a heatmap, also 
    handles numpy.Nan values in depvar and duplicates

    Parameters
    ----------
    indep1 : np.array
        Array to be placed in the pandas.DataFrame index column.
    indep2 : np.array
        Array to be placed in the pandas.DataFrame header row.
    depvar : np.array
        Array to take up the .

    Returns
    -------
    matrix : pandas.DataFrame
        The data frame containing all 3 inputted arrays as a dataframe.

    """
    import pandas as pd

    values = np.asarray(depvar)
    extended_float = values.dtype.kind == "f" and values.dtype.itemsize > 8
    if values.dtype.kind in "iuO" or extended_float:
        # A floating pivot mean rounds even a cell containing a single large
        # integer. Retain those cells, including holes; repeated coordinates
        # still mean-average their acquired samples, using exact arithmetic.
        # Pandas' grouped mean cannot handle extended floating dtypes either.
        rows, row_indices = np.unique(indep1, return_inverse=True)
        columns, column_indices = np.unique(indep2, return_inverse=True)
        grid = np.full((len(rows), len(columns)), np.nan, dtype=object)
        cells: dict[tuple[int, int], list[Any]] = {}
        for index, (row, column, value) in enumerate(
            zip(row_indices, column_indices, values, strict=True)
        ):
            if index % 1024 == 0:
                check_cancelled()
            if isinstance(value, np.generic):
                value = value.item()
            if not (np.isfinite(value) if isinstance(value, np.floating)
                    else np.isfinite(float(value))):
                continue
            cells.setdefault((row, column), []).append(value)
        for index, (position, samples) in enumerate(cells.items()):
            if index % 1024 == 0:
                check_cancelled()
            if len(samples) == 1 and not isinstance(samples[0], np.floating):
                grid[position] = samples[0]
            else:
                total = Fraction()
                extended_samples = False
                for sample_index, value in enumerate(samples):
                    if sample_index % 1024 == 0:
                        check_cancelled()
                    total += sample_fraction(value)
                    extended_samples |= isinstance(value, np.floating)
                mean = total / len(samples)
                if mean.denominator == 1 and not extended_samples:
                    grid[position] = int(mean)
                else:
                    # Decimal keeps the offset and fractional detail while
                    # remaining a numeric CSV cell (Fraction writes "a/b").
                    # Extended singleton cells use Decimal too: NumPy's
                    # longdouble scalar cannot compare with Decimal means.
                    with localcontext() as context:
                        context.prec = max(34, Decimal(abs(mean.numerator)).adjusted() + 18)
                        grid[position] = Decimal(mean.numerator) / Decimal(mean.denominator)
        check_cancelled()
        return pd.DataFrame(grid, index=rows, columns=columns)

    # Widen narrow floats before pandas accumulates repeated measured cells.
    # The source array remains untouched for raw export and later operations.
    if values.dtype.kind == "f":
        values = values.astype(np.result_type(values.dtype, np.float64), copy=False)
        # Pandas means skip NaNs. Infinities are also missing readings, but
        # the recorded coordinate pair still belongs in the pivot.
        if np.isinf(values).any():
            values = np.where(np.isfinite(values), values, np.nan)

    # convert to 3 column dataframe
    df = pd.DataFrame({
        'indep1': indep1,
        'indep2': indep2,
        'depvar': values
    })
    # convert dataframe to grid
    if values.dtype.kind == "f" and (
            np.any(np.abs(values) > np.finfo(values.dtype).max / max(1, values.size))
            or (np.any(values < 0) and np.any(values > 0))):
        # The ordinary vectorized mean is fast, but an intermediate group sum
        # can overflow even when the final mean is finite. Retain failed groups
        # before pivot_table would drop their rows and columns, then repair only
        # those groups using a scaled mean of their original finite samples.
        check_cancelled()
        grouped = df.groupby(['indep1', 'indep2'])['depvar']
        means = grouped.mean()
        check_cancelled()
        mixed = (grouped.min().to_numpy() < 0) & (grouped.max().to_numpy() > 0)
        for group_position in np.flatnonzero(~np.isfinite(means.to_numpy()) | mixed):
            check_cancelled()
            samples = grouped.get_group(means.index[group_position]).to_numpy()
            samples = samples[np.isfinite(samples)]
            if not samples.size:
                continue
            means.iloc[group_position] = finite_mean(samples, check_cancelled=check_cancelled)
        check_cancelled()
        return means.unstack()
    matrix = df.pivot_table(index='indep1', columns='indep2', values='depvar', dropna=False)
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
