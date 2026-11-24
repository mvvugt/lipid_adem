#!/usr/bin/env python3
"""
AoU and UKB carrier counts side by side for the am / ptv / am+ptv masks.

Reads `FileNames.AOU_PTV_AM_CARRIER_COUNTS` (aou-tools aggregate) and
`FileNames.UKB_CARRIER_COUNTS` (ukb_carrier_counts.py) and writes one row
per gene and source set (``am``, ``ptv``, ``am,ptv``) for every gene in
either table. The masks are matched on their sources, not their name
(AoU ``am_ptv`` = UKB ``ptv_am``). Columns get an ``aou_`` / ``ukb_``
prefix; a mask missing from a table has NA in that table's columns.
Masked UKB counts (``<20``) are kept as text.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info, log_stage
from log_tools.setup import runlog_setup

from project_constants import FileNames, Paths, RunlogOrder

_GENE = "gene"
_SOURCES = "sources"
# source sets to keep, as normalised by `_norm_sources`, in output order
_KEEP_SOURCES: tuple[str, ...] = ("am", "ptv", "am,ptv")
_AOU_PREFIX = "aou_"
_UKB_PREFIX = "ukb_"
# UKB columns already shared or not useful next to AoU
_UKB_DROP: tuple[str, ...] = ("mask",)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# HELPERS

def _norm_sources(sources: pd.Series) -> pd.Series:
    """Normalise a sources column to sorted, comma-joined lowercase sets.

    Parameters
    ----------
    sources : `pd.Series`
        Strings like ``ptv,am``.

    Returns
    -------
    norm : `pd.Series`
        The same sets in a fixed order, e.g. ``am,ptv``.
    """
    return sources.map(
        lambda s: ",".join(sorted(p.strip().lower() for p in s.split(",")))
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _keep_and_prefix(
    table: pd.DataFrame, prefix: str, name: str
) -> pd.DataFrame:
    """Keep the am / ptv / am+ptv rows and prefix the value columns.

    Parameters
    ----------
    table : `pd.DataFrame`
        Carrier counts with `gene` and `sources` columns.
    prefix : `str`
        Prefix for every column except `gene` and `sources`.
    name : `str`
        Table name for error messages.

    Returns
    -------
    kept : `pd.DataFrame`
        Rows with a source set in `_KEEP_SOURCES`, normalised `sources`.

    Raises
    ------
    ValueError
        If a gene has more than one row for the same source set.
    """
    table = table.copy()
    table[_SOURCES] = _norm_sources(table[_SOURCES])
    kept = table[table[_SOURCES].isin(_KEEP_SOURCES)]
    dup = kept.duplicated([_GENE, _SOURCES], keep=False)
    if dup.any():
        raise ValueError(
            f"{name}: more than one row per gene and sources: "
            + ", ".join(kept.loc[dup, "category"])
        )
    return kept.rename(
        columns={
            c: f"{prefix}{c}" for c in kept.columns
            if c not in (_GENE, _SOURCES)
        }
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COMBINE

def combine_carrier_counts(
    aou: pd.DataFrame, ukb: pd.DataFrame
) -> pd.DataFrame:
    """Put the AoU and UKB am / ptv / am+ptv carrier counts side by side.

    Parameters
    ----------
    aou : `pd.DataFrame`
        `FileNames.AOU_PTV_AM_CARRIER_COUNTS`.
    ukb : `pd.DataFrame`
        `FileNames.UKB_CARRIER_COUNTS`.

    Returns
    -------
    combined : `pd.DataFrame`
        One row per gene (either table) and source set in
        `_KEEP_SOURCES`: `gene`, `sources`, then the ``aou_`` and the
        ``ukb_`` columns; NA where a table has no such mask.
    """
    aou_kept = _keep_and_prefix(aou, _AOU_PREFIX, "AoU")
    ukb_kept = _keep_and_prefix(
        ukb.drop(columns=list(_UKB_DROP)), _UKB_PREFIX, "UKB"
    )
    genes = sorted(set(aou[_GENE]) | set(ukb[_GENE]))
    grid = pd.DataFrame(
        [(g, s) for g in genes for s in _KEEP_SOURCES],
        columns=[_GENE, _SOURCES],
    )
    combined = grid.merge(aou_kept, on=[_GENE, _SOURCES], how="left")
    combined = combined.merge(ukb_kept, on=[_GENE, _SOURCES], how="left")
    # counts stay integers next to the NAs, unless a column has masked
    # (``<20``) cells, which stay text
    count_cols = [
        c for c in combined.columns
        if c.startswith((f"{_AOU_PREFIX}n_", f"{_UKB_PREFIX}n_"))
        or c == f"{_UKB_PREFIX}sample_size"
    ]
    for col in count_cols:
        values = combined[col].dropna().astype(str)
        if values.str.fullmatch(r"\d+(\.0)?").all():
            combined[col] = pd.to_numeric(combined[col]).astype("Int64")
    return combined


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_combined(aou_path: Path, ukb_path: Path, out: Path) -> None:
    """Read both carrier-count tables and write the combined table.

    Parameters
    ----------
    aou_path : `Path`
        `FileNames.AOU_PTV_AM_CARRIER_COUNTS`.
    ukb_path : `Path`
        `FileNames.UKB_CARRIER_COUNTS` (plain or gzipped).
    out : `Path`
        Table to write (gzipped when it ends in ``.gz``).

    Returns
    -------
    `None`

    Raises
    ------
    FileNotFoundError
        If an input table does not exist.
    """
    log_stage("AoU + UKB carrier counts (am / ptv / am+ptv)")
    # no functions.require_file: functions.py needs biomed_api, which is
    # not in the local envs
    for path in (aou_path, ukb_path):
        if not path.exists():
            raise FileNotFoundError(f"carrier counts {path} not found")
    aou = pd.read_csv(aou_path, sep="\t", keep_default_na=False)
    ukb = pd.read_csv(ukb_path, sep="\t", keep_default_na=False)
    combined = combine_carrier_counts(aou, ukb)
    out.parent.mkdir(parents=True, exist_ok=True)
    # stage-then-move; the tmp name keeps the suffix so pandas gzips
    tmp = out.with_name(f".tmp_{out.name}")
    combined.to_csv(tmp, sep="\t", index=False, na_rep="NA")
    tmp.replace(out)
    log_info(f"wrote {len(combined)} rows to {out}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "AoU and UKB carrier counts side by side for the am / ptv / "
            "am+ptv masks."
        )
    )
    parser.add_argument(
        "--aou",
        type=Path,
        default=FileNames.AOU_PTV_AM_CARRIER_COUNTS,
        help="AoU carrier counts (default: %(default)s)",
    )
    parser.add_argument(
        "--ukb",
        type=Path,
        default=FileNames.UKB_CARRIER_COUNTS,
        help="UKB carrier counts (default: %(default)s)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=FileNames.CARRIER_COUNTS_PTV_AM,
        help="table to write (default: %(default)s)",
    )
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    return parser.parse_args()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ENTRY POINT

def main() -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser)

    with runlog_setup(
        root=Paths.HERE, order=RunlogOrder.CARRIER_COUNTS_PTV_AM
    ):
        write_combined(args.aou, args.ukb, args.out)


if __name__ == "__main__":
    main()
