#!/usr/bin/env python3
"""
Helpers shared by the AoU scripts (``aou_measurements_qc.py``,
``aou_events.py``, ``aou_carrier_events.py``, ``carrier_overview.py``,
``variant_carriers.py``): TSV reading, small-count masking, quantile
cells, atomic writes and the CLI runner.

Pandas only (``gs://`` paths need ``gcsfs``). Copy this file next to the
scripts on Workbench: they import it from their own directory.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

import pandas as pd

try:  # only needed for gs:// paths (Workbench)
    import fsspec
except ImportError:  # pragma: no cover
    fsspec = None

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

_LOG = logging.getLogger("aou_functions")
MIN_COUNT = 20  # AoU dissemination policy: no counts 1-19
# label of a count of 1-19, and of a value a hidden count follows from
PRIMARY_LABEL = f"<{MIN_COUNT}"
SECONDARY_LABEL = "masked"
# aou-aggregate columns and file names (carrier_overview, variant_carriers)
SOURCES_COL = "sources"
CARRIERS_COL = "n_carriers"
SOURCE_SEP = ","  # between the sources of one source set
VARIANTS_SUFFIX = "aggregate_variants.tsv.gz"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS

class AouError(Exception):
    """Base domain error; the scripts' own errors subclass it."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING

def read_tsv(
    path: str | Path, dtypes: dict[str, str], na_columns: Iterable[str],
    error: type[Exception] = AouError,
) -> pd.DataFrame:
    """Read the dtypes columns of a TSV; empty is NA in na_columns only.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL (TSV, gzipped or not).
    dtypes : `dict` [`str`, `str`]
        Columns to read and their dtypes; other columns are skipped.
    na_columns : `Iterable` [`str`]
        Columns where an empty cell is NA; elsewhere it stays ``""``.
    error : `type`, optional, default: `AouError`
        Exception class raised for a missing column.

    Returns
    -------
    data : `pd.DataFrame`
        The columns in ``dtypes`` order.

    Raises
    ------
    error
        If a column in ``dtypes`` is missing.
    """
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    missing = [col for col in dtypes if col not in header]
    if missing:
        raise error(f"{path}: missing column(s) {', '.join(missing)}")
    data = pd.read_csv(
        path, sep="\t", usecols=list(dtypes), dtype=dtypes,
        keep_default_na=False, na_values={col: [""] for col in na_columns},
    )
    _LOG.info("read %d rows from %s", len(data), path)
    return data.loc[:, list(dtypes)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING AND QUANTILES

def mask_count(n: int, min_count: int = MIN_COUNT) -> str:
    """Write a count, masking 1 to min_count - 1 as ``<min_count``.

    Parameters
    ----------
    n : `int`
        The count.
    min_count : `int`, optional, default: `MIN_COUNT`
        Counts from 1 to ``min_count - 1`` are masked; 0 is kept.

    Returns
    -------
    text : `str`
        The count, or e.g. ``<20``.
    """
    n = int(n)
    return f"<{min_count}" if 0 < n < min_count else str(n)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def is_small(value: int | float | str, absolute: bool = False) -> bool:
    """Return whether a participant count must be hidden (1-19).

    Parameters
    ----------
    value : `int`, `float` or `str`
        A count, or the difference of two counts.
    absolute : `bool`, optional, default: `False`
        Test the absolute value, so a difference of -1 to -19 is hidden
        too.

    Returns
    -------
    small : `bool`
        True if the (absolute) value is from 1 to ``MIN_COUNT - 1``.
    """
    number = int(float(value))
    if absolute:
        number = abs(number)
    return 0 < number < MIN_COUNT


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def quantile_cells(
    values: pd.Series, quantiles: Iterable[float], n: int, min_count: int,
    prefix: str = "p", suffix: str = "",
) -> dict[str, str]:
    """Quantiles as text (6 significant digits), empty for small groups.

    Parameters
    ----------
    values : `pd.Series`
        The values; NaN is dropped.
    quantiles : `Iterable` [`float`]
        Quantiles in [0, 1], e.g. ``(0.25, 0.5)``.
    n : `int`
        Group size compared with ``min_count`` (e.g. persons).
    min_count : `int`
        All cells are empty if ``n < min_count`` or there are no values.
    prefix, suffix : `str`, optional
        Cell names are ``<prefix><percent, 2 digits><suffix>``.

    Returns
    -------
    cells : `dict` [`str`, `str`]
        E.g. ``{"p25": "2", "p50": "3"}``.
    """
    quantiles = list(quantiles)
    names = [f"{prefix}{round(q * 100):02d}{suffix}" for q in quantiles]
    values = values.dropna()
    if n < min_count or values.empty:
        return dict.fromkeys(names, "")
    got = values.quantile(quantiles)
    return {name: f"{val:.6g}" for name, val in zip(names, got, strict=True)}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# PATHS AND WRITING

def is_remote(path: str | Path) -> bool:
    """Return True for a ``gs://`` URL."""
    return str(path).startswith("gs://")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def exists(path: str) -> bool:
    """Return True if a local path or ``gs://`` object exists.

    Raises
    ------
    AouError
        For a ``gs://`` URL when fsspec is not installed.
    """
    if is_remote(path):
        if fsspec is None:
            raise AouError(f"{path}: gs:// needs fsspec + gcsfs")
        return fsspec.filesystem("gs").exists(path)
    return Path(path).exists()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_table(table: pd.DataFrame, path: str) -> None:
    """Write a TSV atomically (local: temp file + rename).

    Parameters
    ----------
    table : `pd.DataFrame`
        The table to write.
    path : `str`
        Local path or ``gs://`` URL; ``.gz`` is gzipped. A ``gs://``
        object is uploaded in one piece by gcsfs.
    """
    if is_remote(path):
        table.to_csv(path, sep="\t", index=False)
        _LOG.info("wrote %d rows to %s", len(table), path)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f"{target.name}_partial")
    compression = "gzip" if target.suffix == ".gz" else None
    table.to_csv(temp, sep="\t", index=False, compression=compression)
    os.replace(temp, target)
    _LOG.info("wrote %d rows to %s", len(table), target)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_all(tables: dict[Path, pd.DataFrame]) -> None:
    """Write gzipped TSVs to temp files, then move them all in place.

    All or nothing: if one table fails, no table is moved in place and the
    temp files are removed. Local paths only.

    Parameters
    ----------
    tables : `dict` [`pathlib.Path`, `pd.DataFrame`]
        Target path per table; directories are created.
    """
    staged: dict[Path, Path] = {}
    try:
        for path, table in tables.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temp = tempfile.mkstemp(
                dir=path.parent, prefix=f".{path.name}_", suffix="_partial")
            os.close(handle)
            staged[path] = Path(temp)
            table.to_csv(temp, sep="\t", index=False, compression="gzip")
    except BaseException:
        for temp in staged.values():
            temp.unlink(missing_ok=True)
        raise
    for path, temp in staged.items():
        os.chmod(temp, 0o644)
        os.replace(temp, path)
        _LOG.info("wrote %d rows to %s", len(tables[path]), path)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def run_cli(
    prog: str, args: argparse.Namespace,
    run: Callable[[argparse.Namespace], None],
) -> None:
    """Set up logging, log the arguments and call ``run(args)``.

    Parameters
    ----------
    prog : `str`
        Program name, logged with the arguments.
    args : `argparse.Namespace`
        Parsed arguments; ``args.verbose`` turns on debug logging.
    run : `Callable`
        The script's work. An `AouError` (or subclass) is logged as one
        line and exits with code 1; other errors propagate.
    """
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(levelname)s] %(message)s")
    _LOG.info("%s: %s", prog, vars(args))
    try:
        run(args)
    except AouError as err:
        _LOG.error("%s", err)
        sys.exit(1)
    except (BrokenPipeError, KeyboardInterrupt):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        _LOG.warning("interrupted")
        sys.exit(1)
