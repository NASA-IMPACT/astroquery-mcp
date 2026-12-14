"""Utilities for converting Astropy Tables to JSON-serializable formats."""

from typing import Any
import math

from astropy.table import Table
import numpy as np

from limits import Limits


def _make_serializable(value: Any) -> Any:
    """Convert a value to a JSON-serializable format.

    Args:
        value: Value to convert.

    Returns:
        JSON-serializable value.
    """
    if value is None:
        return None

    # Handle numpy types
    if isinstance(value, (np.integer, np.floating)):
        val = value.item()
        # Handle NaN and Inf
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        return val

    if isinstance(value, np.ndarray):
        return value.tolist()

    if isinstance(value, np.bool_):
        return bool(value)

    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")

    # Handle astropy masked values
    if hasattr(value, "mask") and value.mask:
        return None

    # Handle float NaN/Inf
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None

    return value


def _cap_cell(value: Any, column: str, limits: Limits, cut: dict[str, dict[str, int]]) -> Any:
    """Shorten a list or text cell to the limits; note the column and its longest value in `cut`."""
    if isinstance(value, list):
        kind, cap = "max_items", limits.max_items
    elif isinstance(value, str):
        kind, cap = "max_chars", limits.max_chars
    else:
        return value
    if cap is None or len(value) <= cap:
        return value
    note = cut.setdefault(column, {kind: cap, "longest": 0})
    note["longest"] = max(note["longest"], len(value))
    return value[:cap] + "..." if isinstance(value, str) else value[:cap]


def table_to_records(
    table: Table | None,
    limits: Limits | None = None,
    cut: dict[str, dict[str, int]] | None = None,
) -> list[dict[str, Any]]:
    """Convert an Astropy Table to a list of dictionaries (records).

    Args:
        table: Astropy Table to convert.
        limits: If set, list cells are cut to max_items elements and text cells to max_chars.
        cut: Filled with {column: {"max_items" or "max_chars": cap, "longest": size}} for every
            column that had a cell shortened.

    Returns:
        List of dictionaries, one per row.
    """
    if table is None or len(table) == 0:
        return []

    limits = limits or Limits()
    cut = {} if cut is None else cut
    records = []
    columns = table.colnames

    for row in table:
        record = {}
        for col in columns:
            record[col] = _cap_cell(_make_serializable(row[col]), col, limits, cut)
        records.append(record)

    return records


def _describe_columns(table: Table) -> list[dict[str, Any]]:
    """Name, dtype and, when set, unit and description of every column."""
    columns = []
    for col in table.colnames:
        col_info = {
            "name": col,
            "dtype": str(table[col].dtype),
        }
        if table[col].unit:
            col_info["unit"] = str(table[col].unit)
        if table[col].description:
            col_info["description"] = table[col].description
        columns.append(col_info)
    return columns


def table_to_dict(
    table: Table | None,
    limits: Limits | None = None,
    fetch_rows: int | None = None,
) -> dict[str, Any]:
    """Convert an Astropy Table to a dictionary with metadata, applying size limits.

    Args:
        table: Astropy Table to convert.
        limits: Rows, list cells and text cells are cut to these. With max_rows set, the
            result also has 'total_rows' and 'truncated' so callers can tell rows were dropped.
        fetch_rows: Row limit that was put into the query itself. A table with exactly that
            many rows was cut by the archive, so its real size is unknown (total_rows None).

    Returns:
        Dictionary with 'columns', 'data', 'meta' and 'row_count' (rows in 'data') keys, plus
        'truncated_columns' when cells were shortened.
    """
    if table is None:
        return {"columns": [], "data": [], "meta": {}, "row_count": 0}

    limits = limits or Limits()
    max_rows = limits.max_rows

    columns = _describe_columns(table)

    # Convert data (truncate first so huge tables are never fully converted)
    total_rows = len(table)
    cut: dict[str, dict[str, int]] = {}
    data = table_to_records(table[:max_rows] if max_rows is not None else table, limits, cut)

    # Extract metadata
    meta = {}
    if table.meta:
        for key, value in table.meta.items():
            meta[key] = _make_serializable(value)

    result = {
        "columns": columns,
        "data": data,
        "meta": meta,
        "row_count": len(data),
    }
    if max_rows is not None:
        result["total_rows"] = None if total_rows == fetch_rows else total_rows
        result["truncated"] = total_rows > len(data)
    if cut:
        result["truncated_columns"] = cut
    return result


def select_columns(
    table: Table,
    columns: list[str] | None = None,
    exclude: list[str] | None = None,
) -> Table:
    """Select specific columns from a table.

    Args:
        table: Input table.
        columns: List of columns to include. If None, include all.
        exclude: List of columns to exclude.

    Returns:
        Table with selected columns.
    """
    if columns is None:
        columns = list(table.colnames)

    if exclude:
        columns = [c for c in columns if c not in exclude]

    # Filter to only existing columns
    existing = [c for c in columns if c in table.colnames]

    if not existing:
        return table

    return table[existing]


def limit_table(table: Table, limit: int | None = None) -> Table:
    """Limit the number of rows in a table.

    Args:
        table: Input table.
        limit: Maximum number of rows.

    Returns:
        Table with limited rows.
    """
    if limit is None or limit <= 0:
        return table

    return table[:limit]


def sort_by_separation(
    table: Table,
    target_ra: float,
    target_dec: float,
    ra_col: str = "RA",
    dec_col: str = "DEC",
) -> Table:
    """Sort a table by angular separation from a target position.

    Args:
        table: Input table with coordinate columns.
        target_ra: Target RA in degrees.
        target_dec: Target Dec in degrees.
        ra_col: Name of the RA column.
        dec_col: Name of the Dec column.

    Returns:
        Table sorted by separation (closest first).
    """
    from utils.coord_utils import angular_separation

    if ra_col not in table.colnames or dec_col not in table.colnames:
        return table

    # Calculate separations
    separations = []
    for row in table:
        try:
            sep = angular_separation(
                target_ra, target_dec, float(row[ra_col]), float(row[dec_col])
            )
            separations.append(sep)
        except (ValueError, TypeError):
            separations.append(float("inf"))

    # Add separation column and sort
    table["_separation_deg"] = separations
    table.sort("_separation_deg")

    return table
