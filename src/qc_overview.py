#!/usr/bin/env python3
"""
Variants and carriers before and after genotype QC, from aou-aggregate.

QC as in arrhythmarvel: aou-aggregate keeps calls with ``FT == PASS`` (and
the exact input allele) and, with ``--site-filters``, drops the calls at
sites failing the AoU site filters. Reads ``<prefix>.aggregate_summary``,
``.aggregate``, ``.aggregate_variants`` and, when given,
``.aggregate_site_fail`` (all ``.tsv.gz``) and writes:

- ``<out>_genes_qc_raw.tsv.gz``: per source set one row per gene plus a
  ``total`` row: input variants, variants and carriers before QC
  (``*_called``: any call of the allele) and after QC (``*_pass``), and
  carriers lost (``called - pass``). The total row has no before-QC
  carriers (``NA``): aou-aggregate does not give them per person. The
  het and hom rows of a per-variant source set (``carrier_overview.py``)
  have no before-QC counts either (``NA``).
- ``<out>_genes_qc_masked.tsv.gz``: the same, masked (`mask_genes_qc`);
  ``n_carriers_pass`` is masked exactly as ``n_carriers`` in
  ``carrier_overview.py``'s ``_genes_masked`` table.
- ``<out>_variants_qc_raw.tsv.gz``: per input variant the site filter
  status, carriers before QC and the carriers lost per reason. Raw only:
  per-site tables stay in the workspace.

``--sources`` restricts the source sets (genes) and the variants (one of
their sources) before masking. Pandas only; copy next to
``aou_functions.py`` and ``carrier_overview.py`` on Workbench.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pandas as pd

import carrier_overview as co
from aou_functions import (
    CARRIERS_COL,
    PRIMARY_LABEL,
    SECONDARY_LABEL,
    SOURCE_SEP,
    SOURCES_COL,
    VARIANTS_SUFFIX,
    AouError,
    is_small,
    run_cli,
    write_all,
)
from selected_variants import split_genotype
from variant_carriers import restrict_sources, wanted_sources

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "qc_overview"
_LOG = logging.getLogger(PROG_NAME)
GENE_COL: str = co.GENE_COL
# aou-aggregate summary columns of the calls before QC
CALLED_VARIANTS: str = "n_variants_called"
CALLED_CARRIERS: str = "n_carriers_called"
PASS_VARIANTS: str = "n_variants_pass"
PASS_CARRIERS: str = "n_carriers_pass"
LOST_CARRIERS: str = "n_carriers_lost"
GENES_QC_COLUMNS: tuple[str, ...] = (
    GENE_COL, SOURCES_COL, "n_variants", CALLED_VARIANTS, PASS_VARIANTS,
    CALLED_CARRIERS, PASS_CARRIERS, LOST_CARRIERS, "sample_size",
)
# value of a cell that cannot be computed (before-QC carriers of a total)
NOT_AVAILABLE: str = "NA"
# per-variant table: aggregate_variants columns read, and the output
VARIANT_KEY_COLUMNS: tuple[str, ...] = (
    "key", "chr", "pos", "ref", "alt", GENE_COL, SOURCES_COL,
)
FT_COLUMNS: tuple[str, ...] = ("n_ft_fail", "n_ft_missing")
SITE_FILTERS_COL: str = "site_filters"
SITE_LOST_COL: str = "n_site_lost"
VARIANTS_QC_COLUMNS: tuple[str, ...] = (
    *VARIANT_KEY_COLUMNS, SITE_FILTERS_COL, CALLED_CARRIERS, PASS_CARRIERS,
    *FT_COLUMNS, SITE_LOST_COL,
)
# site_filters value of a variant at a passing site / without site filters
SITE_PASS: str = "PASS"
SITE_NOT_CHECKED: str = "not_checked"
# aou-aggregate site-fail table columns
SITE_FAIL_COLUMNS: tuple[str, ...] = ("key", "site_filters", "n_carriers_lost")
GENES_RAW_SUFFIX: str = "genes_qc_raw.tsv.gz"
GENES_MASKED_SUFFIX: str = "genes_qc_masked.tsv.gz"
VARIANTS_RAW_SUFFIX: str = "variants_qc_raw.tsv.gz"


class QcError(AouError):
    """An input cannot be used for the QC overview."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# GENES QC (RAW)


def _check_columns(
    table: pd.DataFrame, columns: tuple[str, ...], name: str
) -> None:
    """Raise `QcError` when ``table`` lacks one of ``columns``."""
    missing = [c for c in columns if c not in table.columns]
    if missing:
        raise QcError(
            f"{name}: missing column(s) {', '.join(missing)} (aou-aggregate"
            " too old? the before-QC columns need a recent aou_tools)"
        )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def genes_qc_table(summary: pd.DataFrame, counts: pd.DataFrame) -> pd.DataFrame:
    """Variants and carriers before and after QC, per gene and source set.

    Parameters
    ----------
    summary : `pd.DataFrame`
        The `aggregate` summary (optionally from `co.select_sources`),
        with `CALLED_VARIANTS` and `CALLED_CARRIERS`.
    counts : `pd.DataFrame`
        Per person allele counts after QC (`aggregate.tsv.gz`).

    Returns
    -------
    table : `pd.DataFrame`
        `GENES_QC_COLUMNS`, rows in the order of `co.build_overview`
        (same index). Total rows: variant counts summed over genes,
        unique carriers after QC, `NOT_AVAILABLE` before QC and lost.
        Het and hom rows of a per-variant set: after QC only,
        `NOT_AVAILABLE` before QC (variants and carriers) and lost.

    Raises
    ------
    QcError
        If the summary lacks the before-QC columns.
    """
    _check_columns(summary, (CALLED_VARIANTS, CALLED_CARRIERS), "summary")
    overview = co.build_overview(summary, counts)
    keyed = summary.assign(
        **{SOURCES_COL: summary[SOURCES_COL].map(co.source_key)}
    ).set_index([GENE_COL, SOURCES_COL])
    rows: list[dict[str, object]] = []
    for _, row in overview.iterrows():
        gene, sources = row[GENE_COL], row[SOURCES_COL]
        out: dict[str, object] = {
            GENE_COL: gene,
            SOURCES_COL: sources,
            "n_variants": int(row["n_variants"]),
            PASS_VARIANTS: int(row["n_variants_read"]),
            PASS_CARRIERS: int(row[CARRIERS_COL]),
            "sample_size": int(row["sample_size"]),
        }
        if gene == co.TOTAL_LABEL:
            part = keyed.xs(sources, level=SOURCES_COL)
            out[CALLED_VARIANTS] = int(part[CALLED_VARIANTS].sum())
            out[CALLED_CARRIERS] = NOT_AVAILABLE
            out[LOST_CARRIERS] = NOT_AVAILABLE
        elif split_genotype(sources) is not None:
            out[CALLED_VARIANTS] = NOT_AVAILABLE
            out[CALLED_CARRIERS] = NOT_AVAILABLE
            out[LOST_CARRIERS] = NOT_AVAILABLE
        else:
            called = keyed.loc[(gene, sources)]
            out[CALLED_VARIANTS] = int(called[CALLED_VARIANTS])
            out[CALLED_CARRIERS] = int(called[CALLED_CARRIERS])
            out[LOST_CARRIERS] = out[CALLED_CARRIERS] - out[PASS_CARRIERS]
        rows.append(out)
    return pd.DataFrame(rows, columns=list(GENES_QC_COLUMNS),
                        index=overview.index).astype(object)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# GENES QC (MASKED)


def _hidden_called(
    table: pd.DataFrame, pass_hidden: set[int]
) -> dict[int, str]:
    """Return the label per row index whose before-QC carriers are hidden.

    Parameters
    ----------
    table : `pd.DataFrame`
        Output of `genes_qc_table` (raw counts).
    pass_hidden : `set` [`int`]
        Row indices whose `PASS_CARRIERS` is hidden.

    Returns
    -------
    hidden : `dict` [`int`, `str`]
        Row index -> `PRIMARY_LABEL` or `SECONDARY_LABEL`; rows without
        before-QC carriers (`NOT_AVAILABLE`: totals, het and hom rows) are
        never listed. Rules in `mask_genes_qc`.
    """
    genes = table[table[CALLED_CARRIERS] != NOT_AVAILABLE]
    called = {i: int(v) for i, v in genes[CALLED_CARRIERS].items()}
    passed = {i: int(v) for i, v in genes[PASS_CARRIERS].items()}
    sets = {
        i: frozenset(s.split(SOURCE_SEP)) for i, s in genes[SOURCES_COL].items()
    }
    hidden: dict[int, str] = {}
    for i, n in called.items():
        if is_small(n):
            hidden[i] = PRIMARY_LABEL
        elif i not in pass_hidden and is_small(n - passed[i], absolute=True):
            hidden[i] = SECONDARY_LABEL
    changed = True
    while changed:
        changed = False
        for _, part in genes.groupby(GENE_COL):
            for j in part.index:
                for i in part.index:
                    if j in hidden or i in hidden or not sets[i] < sets[j]:
                        continue
                    if is_small(called[j] - called[i], absolute=True):
                        hidden[j] = SECONDARY_LABEL
                        changed = True
    return hidden


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_genes_qc(
    table: pd.DataFrame,
    summary: pd.DataFrame,
    counts: pd.DataFrame,
    variants: pd.DataFrame,
) -> pd.DataFrame:
    """Mask the genes QC table for sharing outside the workspace.

    Parameters
    ----------
    table : `pd.DataFrame`
        Output of `genes_qc_table` on ``summary`` and ``counts``.
    summary : `pd.DataFrame`
        The same summary rows the table was built from.
    counts : `pd.DataFrame`
        Per person allele counts after QC.
    variants : `pd.DataFrame`
        Per-variant table (all variants, raw), as `co.mask_overview`
        reads it.

    Returns
    -------
    masked : `pd.DataFrame`
        A copy; hidden cells hold `PRIMARY_LABEL` or `SECONDARY_LABEL`;
        the three carrier columns are strings.

    Notes
    -----
    - `PASS_CARRIERS`: the labels of `co.mask_overview` (same rows and
      rules as the genes overview, so both files agree).
    - `CALLED_CARRIERS`, repeated until nothing changes:

      1. 1-19 -> `PRIMARY_LABEL`.
      2. Shown pass carriers, and called minus pass is 1-19 (carriers
         lost to QC) -> `SECONDARY_LABEL`.
      3. For one gene, a source set that contains another shown one, and
         their called carriers differ by 1-19 -> `SECONDARY_LABEL`.

    - `LOST_CARRIERS` is shown only when both called and pass are (it
      follows from them).
    - Variant counts and the sample size are not participant counts and
      stay; `NOT_AVAILABLE` stays.
    """
    overview = co.build_overview(summary, counts)
    shown = co.mask_overview(overview, variants)[CARRIERS_COL]
    pass_hidden = {
        i for i, v in shown.items() if v in (PRIMARY_LABEL, SECONDARY_LABEL)
    }
    out = table.copy()
    out[PASS_CARRIERS] = shown.astype(object)
    called_hidden = _hidden_called(table, pass_hidden)
    for i, label in called_hidden.items():
        out.at[i, CALLED_CARRIERS] = label
    for i in out.index:
        if out.at[i, LOST_CARRIERS] == NOT_AVAILABLE:
            continue
        if i in pass_hidden or i in called_hidden:
            out.at[i, LOST_CARRIERS] = SECONDARY_LABEL
    # participant columns as text: counts and labels alike
    for column in (CALLED_CARRIERS, PASS_CARRIERS, LOST_CARRIERS):
        out[column] = out[column].astype(str)
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# VARIANTS QC


def variants_qc_table(
    variants: pd.DataFrame, site_fail: pd.DataFrame | None
) -> pd.DataFrame:
    """Carriers before QC and lost per reason, per input variant.

    Parameters
    ----------
    variants : `pd.DataFrame`
        The `aggregate` per-variant table (`VARIANT_KEY_COLUMNS`,
        ``n_carriers`` and `FT_COLUMNS`).
    site_fail : `pd.DataFrame` or `None`
        The `aggregate` site-fail table (`SITE_FAIL_COLUMNS`); `None` when
        aggregate ran without site filters.

    Returns
    -------
    table : `pd.DataFrame`
        `VARIANTS_QC_COLUMNS`, input order. `SITE_FILTERS_COL`: the failed
        filters, `SITE_PASS` or `SITE_NOT_CHECKED`; `SITE_LOST_COL`: FT
        PASS carriers dropped by the site filters; `CALLED_CARRIERS` =
        pass + FT fail + FT missing + site lost.

    Notes
    -----
    At a failed site, people whose call also fails FT are not reported by
    aou-aggregate, so there `CALLED_CARRIERS` is a lower bound.
    """
    _check_columns(variants, (*VARIANT_KEY_COLUMNS, CARRIERS_COL,
                              *FT_COLUMNS), "per-variant table")
    out = variants[list(VARIANT_KEY_COLUMNS)].copy()
    if site_fail is None:
        out[SITE_FILTERS_COL] = SITE_NOT_CHECKED
        out[SITE_LOST_COL] = 0
    else:
        _check_columns(site_fail, SITE_FAIL_COLUMNS, "site-fail table")
        reasons = dict(zip(site_fail["key"], site_fail["site_filters"],
                           strict=True))
        lost = dict(zip(site_fail["key"], site_fail["n_carriers_lost"],
                        strict=True))
        out[SITE_FILTERS_COL] = [reasons.get(k, SITE_PASS) for k in out["key"]]
        out[SITE_LOST_COL] = [int(lost.get(k, 0)) for k in out["key"]]
    out[PASS_CARRIERS] = variants[CARRIERS_COL].astype(int)
    for column in FT_COLUMNS:
        out[column] = variants[column].astype(int)
    out[CALLED_CARRIERS] = (
        out[PASS_CARRIERS] + out[list(FT_COLUMNS)].sum(axis=1)
        + out[SITE_LOST_COL]
    )
    return out[list(VARIANTS_QC_COLUMNS)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING AND WRITING


def run_qc_overview(
    prefix: str,
    out_prefix: str,
    sources: list[str] | None,
    site_fail_path: str | None,
) -> dict[str, Path]:
    """Build, mask and write the QC tables.

    Parameters
    ----------
    prefix : `str`
        ``-o[.<label>]`` prefix of the `aggregate` run (local).
    out_prefix : `str`
        Output prefix.
    sources : `list` [`str`] or `None`
        Source sets to report (`None`: all).
    site_fail_path : `str` or `None`
        The `aggregate` site-fail table; `None`: run without site filters.

    Returns
    -------
    written : `dict` [`str`, `Path`]
        ``genes_raw``, ``genes_masked`` and ``variants_raw`` paths.

    Raises
    ------
    QcError
        If an input file is missing or malformed.
    """
    summary, counts, _ = co.read_aggregate(prefix)
    path = f"{prefix}.{VARIANTS_SUFFIX}"
    variants = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    site_fail = None
    if site_fail_path is not None:
        if not Path(site_fail_path).is_file():
            raise QcError(f"not a file: {site_fail_path}")
        site_fail = pd.read_csv(site_fail_path, sep="\t", dtype=str,
                                keep_default_na=False)
    selected = co.select_sources(summary, sources)
    genes_raw = genes_qc_table(selected, counts)
    genes_masked = mask_genes_qc(genes_raw, selected, counts, variants)
    kept = restrict_sources(variants, wanted_sources(sources))
    variants_raw = variants_qc_table(kept, site_fail)
    written = {
        "genes_raw": Path(f"{out_prefix}_{GENES_RAW_SUFFIX}"),
        "genes_masked": Path(f"{out_prefix}_{GENES_MASKED_SUFFIX}"),
        "variants_raw": Path(f"{out_prefix}_{VARIANTS_RAW_SUFFIX}"),
    }
    write_all({
        written["genes_raw"]: genes_raw,
        written["genes_masked"]: genes_masked,
        written["variants_raw"]: variants_raw,
    })
    return written


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI


def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description=__doc__.strip().split("\n\n")[0]
    )
    parser.add_argument(
        "--aggregate-prefix",
        required=True,
        help="-o[.<label>] prefix of the aou-aggregate run (local).",
    )
    parser.add_argument(
        "--site-fail",
        default=None,
        help=(
            "aggregate_site_fail.tsv.gz of that run (aggregate "
            "--site-filters); default: sites reported as not checked."
        ),
    )
    parser.add_argument(
        "--sources",
        nargs="+",
        default=None,
        help="Source sets to report, e.g. clinvar clinvar,ptv (default: all).",
    )
    parser.add_argument(
        "-o", "--out-prefix", required=True,
        help="Output prefix: <prefix>_{genes,variants}_qc_*.tsv.gz.",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Debug logging.")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse arguments (`None` = ``sys.argv[1:]``)."""
    return parser.parse_args(argv)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Build, mask and write the QC tables of the parsed arguments."""
    run_qc_overview(args.aggregate_prefix, args.out_prefix, args.sources,
                    args.site_fail)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ENTRY POINT


def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
