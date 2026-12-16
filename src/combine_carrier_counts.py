#!/usr/bin/env python3
"""
AoU and UKB carrier counts side by side for the am / ptv / am+ptv masks.

Reads `FileNames.AOU_PTV_AM_CARRIER_COUNTS` (aou-tools aggregate) and
`FileNames.UKB_CARRIER_COUNTS` (ukb_carrier_counts.py) and writes one row
per gene and source set (``am``, ``ptv``, ``am,ptv``) for every gene in
either table. The masks are matched on their sources, not their name
(AoU ``am_ptv`` = UKB ``ptv_am``).

Both cohorts get the same columns, with an ``aou_`` / ``ukb_`` prefix:

- ``n_variants``: sites listed in the mask.
- ``n_people``: carriers of at least one listed site.
- ``n_samples``: people the carriers are counted in.
  - UKB: ``sample_size`` - ``n_missing`` (APOA1/APOB are EUR only).
  - AoU: the aou-tools table has no sample size, so the WGS sample
    count `CarrierOutcome.AOU_WGS_N_SAMPLES` is used.
- ``prevalence``: ``n_people`` / ``n_samples``.

A mask missing from a table has NA in that table's columns. Masked
counts (``<20``) are kept as text and give a ``masked`` prevalence.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info, log_stage
from log_tools.setup import runlog_setup

from project_constants import CarrierOutcome, FileNames, Paths, RunlogOrder

_GENE = "gene"
_SOURCES = "sources"
# source sets to keep, as normalised by `_norm_sources`, in output order
_KEEP_SOURCES: tuple[str, ...] = ("am", "ptv", "am,ptv")
_AOU_PREFIX = "aou_"
_UKB_PREFIX = "ukb_"
# shared value columns, in output order per cohort
_N_VARIANTS = "n_variants"
_N_PEOPLE = "n_people"
_N_SAMPLES = "n_samples"
_PREVALENCE = "prevalence"
_VALUE_COLS: tuple[str, ...] = (
    _N_VARIANTS, _N_PEOPLE, _N_SAMPLES, _PREVALENCE,
)
# UKB-only input columns used to derive n_samples
_UKB_SAMPLE_SIZE = "sample_size"
_UKB_MISSING = "n_missing"
_MASKED = "masked"
_PREVALENCE_DECIMALS: int = 6
_COUNT_RE = re.compile(r"\d+")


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
def _to_count(value: object) -> int | None:
    """Read a count cell as an integer.

    Parameters
    ----------
    value : `object`
        A cell, e.g. ``493``, ``<20`` or NA.

    Returns
    -------
    count : `int` or `None`
        The count, or `None` if the cell is not a plain integer.
    """
    text = str(value).strip()
    return int(text) if _COUNT_RE.fullmatch(text) else None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _prevalence(people: object, samples: object) -> str:
    """Carrier prevalence as a fixed-decimal proportion.

    Parameters
    ----------
    people : `object`
        Carrier count cell (may be ``<20``).
    samples : `object`
        Sample count cell (may be ``masked``).

    Returns
    -------
    prevalence : `str`
        ``people / samples`` with `_PREVALENCE_DECIMALS` decimals, or
        `_MASKED` if either count is not a plain integer or samples is 0.
    """
    n_people, n_samples = _to_count(people), _to_count(samples)
    if n_people is None or not n_samples:
        return _MASKED
    return f"{n_people / n_samples:.{_PREVALENCE_DECIMALS}f}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _keep_and_prefix(
    table: pd.DataFrame, prefix: str, name: str
) -> pd.DataFrame:
    """Keep the am / ptv / am+ptv rows and the shared, prefixed columns.

    Parameters
    ----------
    table : `pd.DataFrame`
        Carrier counts with `gene`, `sources`, `n_variants`, `n_people`
        and `n_samples` columns.
    prefix : `str`
        Prefix for the value columns.
    name : `str`
        Table name for error messages.

    Returns
    -------
    kept : `pd.DataFrame`
        Rows with a source set in `_KEEP_SOURCES`: `gene`, normalised
        `sources`, then `_VALUE_COLS` with `prefix`.

    Raises
    ------
    ValueError
        If a gene has more than one row for the same source set.
    """
    table = table.copy()
    table[_SOURCES] = _norm_sources(table[_SOURCES])
    kept = table[table[_SOURCES].isin(_KEEP_SOURCES)].copy()
    dup = kept.duplicated([_GENE, _SOURCES], keep=False)
    if dup.any():
        raise ValueError(
            f"{name}: more than one row per gene and sources: "
            + ", ".join(kept.loc[dup, "category"])
        )
    kept[_PREVALENCE] = [
        _prevalence(p, s)
        for p, s in zip(kept[_N_PEOPLE], kept[_N_SAMPLES], strict=True)
    ]
    kept = kept[[_GENE, _SOURCES, *_VALUE_COLS]]
    return kept.rename(columns={c: f"{prefix}{c}" for c in _VALUE_COLS})


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _ukb_samples(sample_size: object, n_missing: object) -> str:
    """UKB people a mask was called in: sample size minus missing calls.

    Parameters
    ----------
    sample_size : `object`
        UKB `sample_size` cell.
    n_missing : `object`
        UKB `n_missing` cell (may be ``<20``).

    Returns
    -------
    n_samples : `str`
        The difference, or `_MASKED` if either cell is not a count.
    """
    size, missing = _to_count(sample_size), _to_count(n_missing)
    if size is None or missing is None:
        return _MASKED
    return str(size - missing)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COMBINE

def combine_carrier_counts(
    aou: pd.DataFrame, ukb: pd.DataFrame, aou_n_samples: int
) -> pd.DataFrame:
    """Put the AoU and UKB am / ptv / am+ptv carrier counts side by side.

    Parameters
    ----------
    aou : `pd.DataFrame`
        `FileNames.AOU_PTV_AM_CARRIER_COUNTS`, read as text.
    ukb : `pd.DataFrame`
        `FileNames.UKB_CARRIER_COUNTS`, read as text.
    aou_n_samples : `int`
        AoU WGS sample count.

    Returns
    -------
    combined : `pd.DataFrame`
        One row per gene (either table) and source set in
        `_KEEP_SOURCES`: `gene`, `sources`, then `_VALUE_COLS` with the
        ``aou_`` and the ``ukb_`` prefix; NA where a table has no such
        mask.
    """
    aou = aou.assign(**{_N_SAMPLES: str(aou_n_samples)})
    ukb = ukb.assign(**{
        _N_SAMPLES: [
            _ukb_samples(size, missing)
            for size, missing in zip(
                ukb[_UKB_SAMPLE_SIZE], ukb[_UKB_MISSING], strict=True
            )
        ]
    })
    aou_kept = _keep_and_prefix(aou, _AOU_PREFIX, "AoU")
    ukb_kept = _keep_and_prefix(ukb, _UKB_PREFIX, "UKB")
    genes = sorted(set(aou[_GENE]) | set(ukb[_GENE]))
    grid = pd.DataFrame(
        [(g, s) for g in genes for s in _KEEP_SOURCES],
        columns=[_GENE, _SOURCES],
    )
    combined = grid.merge(aou_kept, on=[_GENE, _SOURCES], how="left")
    return combined.merge(ukb_kept, on=[_GENE, _SOURCES], how="left")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_combined(
    aou_path: Path, ukb_path: Path, aou_n_samples: int, out: Path
) -> None:
    """Read both carrier-count tables and write the combined table.

    Parameters
    ----------
    aou_path : `Path`
        `FileNames.AOU_PTV_AM_CARRIER_COUNTS`.
    ukb_path : `Path`
        `FileNames.UKB_CARRIER_COUNTS` (plain or gzipped).
    aou_n_samples : `int`
        AoU WGS sample count.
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
    # read as text so masked cells (``<20``) stay as they are
    read = {"sep": "\t", "keep_default_na": False, "dtype": str}
    aou = pd.read_csv(aou_path, **read)
    ukb = pd.read_csv(ukb_path, **read)
    log_info(f"AoU WGS sample size: {aou_n_samples}")
    combined = combine_carrier_counts(aou, ukb, aou_n_samples)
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
        "--aou-n-samples",
        type=int,
        default=CarrierOutcome.AOU_WGS_N_SAMPLES,
        help="AoU WGS sample count (default: %(default)s)",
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
        write_combined(args.aou, args.ukb, args.aou_n_samples, args.out)


if __name__ == "__main__":
    main()
