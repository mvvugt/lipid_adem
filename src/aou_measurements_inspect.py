#!/usr/bin/env python3
"""
Follow-up checks of odd lipid values found by ``aou_measurements_qc.py``.

Reads the same aou-phenotype measurements file, applies the same unit and
range rules, and writes three masked tables for the chosen phenotypes
(no person_id):

- ``<prefix>_values.tsv``: per code + unit key, the most frequent raw
  values (only values seen in at least ``--min-count`` persons). A value
  that covers a large share of rows (e.g. a guideline cut-off such as
  130 or 160 mg/dL for LDL) points to reference limits or placeholders,
  not measurements.
- ``<prefix>_same_day.tsv``: per pair of codes measured on the same
  person and date (median per code), the share of equal values
  (difference <= 0.5 mg/dL) and quantiles of ``value_b / value_a``. Real
  duplicates give ratio ~1; a constant code gives a wide spread.
- ``<prefix>_low.tsv``: per code + unit key, the below-range rows: raw
  value quantiles and quantiles of ``person's median kept value / low
  value``. A narrow ratio (e.g. ~25) means a scale or unit error; a wide
  ratio means placeholders or errors.

Copy ``aou_functions.py`` and ``aou_measurements_qc.py`` next to this
script on Workbench. Pandas only (``gs://`` paths need ``gcsfs``).
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging

import numpy as np
import pandas as pd

from aou_functions import (
    MIN_COUNT,
    exists,
    mask_count,
    quantile_cells,
    run_cli,
    write_table,
)
from aou_measurements_qc import (
    BELOW,
    DROP_UNIT,
    KEPT,
    MeasurementQCError,
    classify,
    read_measurements,
)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "aou_measurements_inspect"
_LOG = logging.getLogger(PROG_NAME)
QUANTILES: tuple[float, ...] = (0.05, 0.25, 0.5, 0.75, 0.95)
EQUAL_TOLERANCE = 0.5  # mg/dL: same-day values this close count as equal
TOP_VALUES = 20
_VALUE_COLUMNS = ["phenotype", "code", "unit_key", "value", "n_rows",
                  "n_persons", "pct_rows"]
_SAME_DAY_COLUMNS = (
    ["phenotype", "code_a", "code_b", "n_person_dates", "n_persons",
     "pct_equal"]
    + [f"ratio_p{round(q * 100):02d}" for q in QUANTILES]
)
_LOW_COLUMNS = (
    ["phenotype", "code", "unit_key", "n_rows", "n_zero", "n_persons_ratio"]
    + [f"value_p{round(q * 100):02d}" for q in QUANTILES]
    + [f"ratio_p{round(q * 100):02d}" for q in QUANTILES]
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# TABLES

def _select(data: pd.DataFrame, phenotypes: list[str]) -> pd.DataFrame:
    """Return the rows of the given phenotypes, codes as plain text."""
    out = data[data["phenotype"].isin(phenotypes)].copy()
    for col in ("phenotype", "code", "unit_key"):
        out[col] = out[col].astype(str)
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def value_table(
    data: pd.DataFrame, phenotypes: list[str], top: int = TOP_VALUES,
    min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Most frequent raw values per phenotype + code + unit key.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `aou_measurements_qc.classify`.
    phenotypes : `list` [`str`]
        Phenotypes to report.
    top : `int`, optional, default: `TOP_VALUES`
        Values listed per code + unit key (most rows first, ties by
        value).
    min_count : `int`, optional, default: `MIN_COUNT`
        Values seen in fewer persons are not listed.

    Returns
    -------
    table : `pd.DataFrame`
        Columns `_VALUE_COLUMNS`, all text; ``pct_rows`` is the share of
        the code + unit key rows (all rows, dropped units included).
    """
    keys = ["phenotype", "code", "unit_key"]
    rows = _select(data, phenotypes)
    rows = rows[rows["value"].notna()]
    counts = rows.groupby([*keys, "value"]).agg(
        n_rows=("person_id", "size"), n_persons=("person_id", "nunique"),
    ).reset_index()
    totals = rows.groupby(keys).size().rename("_total").reset_index()
    counts = counts.merge(totals, on=keys, validate="m:1")
    counts = counts[counts["n_persons"] >= min_count]
    counts = counts.sort_values(
        [*keys, "n_rows", "value"], ascending=[True, True, True, False, True])
    counts = counts.groupby(keys).head(top)
    table = pd.DataFrame({
        "phenotype": counts["phenotype"],
        "code": counts["code"],
        "unit_key": counts["unit_key"],
        "value": [f"{val:.6g}" for val in counts["value"]],
        "n_rows": [mask_count(n, min_count) for n in counts["n_rows"]],
        "n_persons": [mask_count(n, min_count) for n in counts["n_persons"]],
        "pct_rows": [f"{100 * n / t:.1f}" for n, t in
                     zip(counts["n_rows"], counts["_total"], strict=True)],
    }, columns=_VALUE_COLUMNS)
    return table.reset_index(drop=True)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def same_day_table(
    data: pd.DataFrame, phenotypes: list[str], min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Compare codes measured on the same person and date.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `aou_measurements_qc.classify`.
    phenotypes : `list` [`str`]
        Phenotypes to report.
    min_count : `int`, optional, default: `MIN_COUNT`
        Code pairs seen in fewer persons are not listed.

    Returns
    -------
    table : `pd.DataFrame`
        Columns `_SAME_DAY_COLUMNS`, all text. Values are mg/dL (dropped
        units left out, out-of-range rows kept), median per person,
        date and code; ``code_a`` sorts before ``code_b``; the ratio is
        ``value_b / value_a`` (non-finite ratios left out).
    """
    rows = _select(data, phenotypes)
    rows = rows[(rows["status"] != DROP_UNIT) & rows["value_mg_dl"].notna()]
    keys = ["phenotype", "person_id", "date"]
    per_code = rows.groupby([*keys, "code"])["value_mg_dl"].median()
    per_code = per_code.reset_index()
    pairs = per_code.merge(per_code, on=keys, suffixes=("_a", "_b"))
    pairs = pairs[pairs["code_a"] < pairs["code_b"]]
    out = []
    groups = pairs.groupby(["phenotype", "code_a", "code_b"])
    for (phenotype, code_a, code_b), group in groups:
        n_persons = group["person_id"].nunique()
        if n_persons < min_count:
            continue
        diff = (group["value_mg_dl_b"] - group["value_mg_dl_a"]).abs()
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = group["value_mg_dl_b"] / group["value_mg_dl_a"]
        ratio = ratio[np.isfinite(ratio)]
        row = {
            "phenotype": phenotype, "code_a": code_a, "code_b": code_b,
            "n_person_dates": mask_count(len(group), min_count),
            "n_persons": mask_count(n_persons, min_count),
            "pct_equal": f"{100 * (diff <= EQUAL_TOLERANCE).mean():.1f}",
        }
        row.update(quantile_cells(ratio, QUANTILES, n_persons, min_count,
                                  prefix="ratio_p"))
        out.append(row)
    return pd.DataFrame(out, columns=_SAME_DAY_COLUMNS)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def low_table(
    data: pd.DataFrame, phenotypes: list[str], min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Describe below-range rows and compare them with kept values.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `aou_measurements_qc.classify`.
    phenotypes : `list` [`str`]
        Phenotypes to report.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold for counts; quantiles are empty for fewer
        persons.

    Returns
    -------
    table : `pd.DataFrame`
        Columns `_LOW_COLUMNS`, one row per phenotype + code + unit key
        with below-range rows, all text. ``value_p*`` are raw values;
        ``ratio_p*`` are the person's median kept value (all codes of
        the phenotype, mg/dL) over the low value (mg/dL), for persons
        with kept values and a non-zero low value.
    """
    rows = _select(data, phenotypes)
    kept = rows[rows["status"] == KEPT]
    medians = kept.groupby(["phenotype", "person_id"])["value_mg_dl"]
    medians = medians.median().rename("kept_median").reset_index()
    low = rows[rows["status"] == BELOW].merge(
        medians, on=["phenotype", "person_id"], how="left", validate="m:1")
    with np.errstate(divide="ignore", invalid="ignore"):
        low["ratio"] = low["kept_median"] / low["value_mg_dl"]
    out = []
    for (phenotype, code, key), group in low.groupby(
            ["phenotype", "code", "unit_key"]):
        with_ratio = group[np.isfinite(group["ratio"])]
        n_ratio = with_ratio["person_id"].nunique()
        row = {
            "phenotype": phenotype, "code": code, "unit_key": key,
            "n_rows": mask_count(len(group), min_count),
            "n_zero": mask_count((group["value"] == 0).sum(), min_count),
            "n_persons_ratio": mask_count(n_ratio, min_count),
        }
        row.update(quantile_cells(group["value"], QUANTILES,
                                  group["person_id"].nunique(), min_count,
                                  prefix="value_p"))
        row.update(quantile_cells(with_ratio["ratio"], QUANTILES, n_ratio,
                                  min_count, prefix="ratio_p"))
        out.append(row)
    return pd.DataFrame(out, columns=_LOW_COLUMNS)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="Follow-up checks of odd AoU lipid values: frequent "
        "values, same-day code pairs and below-range rows (masked).",
    )
    parser.add_argument(
        "--measurements", required=True,
        help="aou-phenotype <run>.measurements.tsv.gz (local or gs://)")
    parser.add_argument(
        "--phenotype", nargs="+", required=True,
        help="phenotypes to inspect, e.g. LDL_C APOA1")
    parser.add_argument(
        "--out-prefix", required=True,
        help="prefix of <prefix>_{values,same_day,low}.tsv (masked, no "
        "person_id)")
    parser.add_argument(
        "--top", type=int, default=TOP_VALUES,
        help="values listed per code + unit (default: %(default)s)")
    parser.add_argument(
        "--min-count", type=int, default=MIN_COUNT,
        help="mask counts 1 to N-1 (default: %(default)s)")
    parser.add_argument(
        "--force", action="store_true", help="overwrite existing outputs")
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="debug logging")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse and validate the arguments; refuse to overwrite outputs."""
    args = parser.parse_args(argv)
    if args.min_count < 1:
        parser.error("--min-count must be >= 1")
    if args.top < 1:
        parser.error("--top must be >= 1")
    args.report_paths = {
        name: f"{args.out_prefix}_{name}.tsv"
        for name in ("values", "same_day", "low")
    }
    if not args.force:
        existing = [p for p in args.report_paths.values() if exists(p)]
        if existing:
            parser.error(
                "output exists (use --force): " + ", ".join(existing))
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Read, classify and write the three tables."""
    data = classify(read_measurements(args.measurements))
    found = set(data["phenotype"].astype(str))
    missing = [p for p in args.phenotype if p not in found]
    if missing:
        raise MeasurementQCError(
            f"no rows for phenotype(s) {', '.join(missing)}; in the file: "
            f"{', '.join(sorted(found))}")
    tables = {
        "values": value_table(data, args.phenotype, args.top,
                              args.min_count),
        "same_day": same_day_table(data, args.phenotype, args.min_count),
        "low": low_table(data, args.phenotype, args.min_count),
    }
    for name, table in tables.items():
        write_table(table, args.report_paths[name])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
