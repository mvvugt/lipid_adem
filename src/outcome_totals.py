#!/usr/bin/env python3
"""
Events and sample size per outcome: UKB, AoU and both together (local).

Reads the carriers x outcomes overview (`FileNames.CARRIER_OUTCOME_OVERVIEW`,
from ``carrier_outcome_overview.py``) and writes one row per outcome
(`CarrierOutcome.OUTCOMES` order) with, per cohort and for the total:
the number of cases (``<cohort>_n_cases``) and of samples with outcome and
genotype data (``<cohort>_n_samples``), and their ratio
(``<cohort>_prevalence``).

Per cohort and outcome, the overview row with the largest sample count is
taken: the whole cohort. Some sources are counted in a subset (UKB APOB and
APOA1; samples missing a per-variant genotype). A masked AoU count
(``<20``, ``masked``) is kept as is and makes the total ``masked``.
"""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info
from log_tools.setup import runlog_setup

from project_constants import CarrierOutcome, FileNames, Paths, RunlogOrder

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

OUTCOME_COL: str = "outcome"
COHORTS: tuple[str, ...] = ("ukb", "aou")
COUNTS: tuple[str, ...] = ("n_cases", "n_samples")
TOTAL: str = "total"
MASKED: str = "masked"
PREVALENCE: str = "prevalence"
PREVALENCE_DECIMALS: int = 6


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# TOTALS

def to_count(value: str) -> int | None:
    """Return a count as `int`, or `None` if empty or masked.

    Parameters
    ----------
    value : `str`
        A cell of the overview, e.g. ``"4876"``, ``"<20"`` or ``""``.

    Returns
    -------
    count : `int` or `None`
        The number, or `None` if `value` is not a plain integer.
    """
    return int(value) if value.isdigit() else None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def prevalence(cases: str, samples: str) -> str:
    """Return cases / samples as text, or ``masked`` if a count is not known.

    Parameters
    ----------
    cases : `str`
        Number of cases, e.g. ``"4876"`` or ``"<20"``.
    samples : `str`
        Number of samples, e.g. ``"469587"``.

    Returns
    -------
    prevalence : `str`
        The proportion with `PREVALENCE_DECIMALS` decimals, e.g.
        ``"0.010384"``; ``masked`` if either count is not a plain integer
        or samples is 0.
    """
    n_cases, n_samples = to_count(cases), to_count(samples)
    if n_cases is None or not n_samples:
        return MASKED
    return f"{n_cases / n_samples:.{PREVALENCE_DECIMALS}f}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def cohort_counts(table: pd.DataFrame, cohort: str) -> pd.DataFrame:
    """Cases and samples per outcome of one cohort: the largest sample.

    Parameters
    ----------
    table : `pd.DataFrame`
        The overview, all text.
    cohort : `str`
        ``"ukb"`` or ``"aou"``: the prefix of the count columns.

    Returns
    -------
    counts : `pd.DataFrame`
        Index outcome; columns ``<cohort>_n_cases``, ``<cohort>_n_samples``
        (text, as in the overview).

    Raises
    ------
    ValueError
        If an outcome has no row with a sample count for `cohort`.
    """
    samples_col = f"{cohort}_n_samples"
    columns = [f"{cohort}_{count}" for count in COUNTS]
    rows = table[[OUTCOME_COL, *columns]].copy()
    rows["_n"] = rows[samples_col].map(to_count)
    rows = rows.dropna(subset="_n")
    missing = [out for out in CarrierOutcome.OUTCOMES
               if out not in set(rows[OUTCOME_COL])]
    if missing:
        raise ValueError(f"{cohort}: no sample count for "
                         + ", ".join(missing))
    largest = rows.loc[rows.groupby(OUTCOME_COL)["_n"].idxmax()]
    return largest.set_index(OUTCOME_COL)[columns]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def outcome_totals(table: pd.DataFrame) -> pd.DataFrame:
    """Cases and samples per outcome per cohort, plus the total.

    Parameters
    ----------
    table : `pd.DataFrame`
        The overview, all text.

    Returns
    -------
    totals : `pd.DataFrame`
        One row per outcome of `CarrierOutcome.OUTCOMES`, in that order;
        columns outcome, then ``<cohort>_n_cases``, ``_n_samples`` and
        ``_prevalence`` for UKB, AoU and total.
    """
    totals = pd.concat([cohort_counts(table, cohort) for cohort in COHORTS],
                       axis=1)
    totals = totals.loc[list(CarrierOutcome.OUTCOMES)]
    for count in COUNTS:
        values = totals[[f"{cohort}_{count}" for cohort in COHORTS]]
        totals[f"{TOTAL}_{count}"] = [
            MASKED if None in (parts := [to_count(v) for v in row])
            else str(sum(parts))
            for row in values.itertuples(index=False)
        ]
    columns = []
    for group in (*COHORTS, TOTAL):
        cases, samples = (f"{group}_{count}" for count in COUNTS)
        totals[f"{group}_{PREVALENCE}"] = [
            prevalence(case, sample)
            for case, sample in zip(totals[cases], totals[samples],
                                    strict=True)
        ]
        columns += [cases, samples, f"{group}_{PREVALENCE}"]
    return totals[columns].rename_axis(OUTCOME_COL).reset_index()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_totals(overview_path: Path, out: Path) -> None:
    """Read the overview and write the totals table atomically.

    Parameters
    ----------
    overview_path : `Path`
        ``carrier_outcome_overview.py`` output.
    out : `Path`
        Output TSV.

    Raises
    ------
    FileNotFoundError
        If `overview_path` does not exist.
    """
    if not overview_path.exists():
        raise FileNotFoundError(f"{overview_path} not found")
    table = pd.read_csv(overview_path, sep="\t", dtype=str,
                        keep_default_na=False)
    totals = outcome_totals(table)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".tmp_{out.name}")
    totals.to_csv(tmp, sep="\t", index=False)
    tmp.replace(out)
    log_info(f"wrote {len(totals)} outcomes to {out}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description="Events and sample size per outcome for UKB, AoU and "
        "both together.")
    parser.add_argument(
        "--overview", type=Path, default=FileNames.CARRIER_OUTCOME_OVERVIEW,
        help="carrier_outcome_overview.py output (default: %(default)s)")
    parser.add_argument(
        "--out", type=Path, default=FileNames.OUTCOME_TOTALS,
        help="table to write (default: %(default)s)")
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
    with runlog_setup(root=Paths.HERE, order=RunlogOrder.OUTCOME_TOTALS):
        write_totals(args.overview, args.out)


if __name__ == "__main__":
    main()
