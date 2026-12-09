#!/usr/bin/env python3
"""
Per-gene carrier overview, with unique totals, from aou-aggregate.

Reads ``<prefix>.aggregate_summary.tsv.gz``, ``.aggregate.tsv.gz`` (per
person allele counts) and ``.aggregate_variants.tsv.gz`` (for masking) and
writes per source set one row per gene plus a ``total`` row:

- ``<out>_genes_raw.tsv.gz``: counts, carrier frequency and allele-count
  stats over carriers; stays in the workspace.
- ``<out>_genes_masked.tsv.gz``: the same, masked (`mask_overview`); the
  only file meant to leave the workspace.

The total row counts unique carriers, with stats over each person's summed
allele count. ``--sources`` restricts the source sets before masking.

A per-variant source set (``selectedgof_<rsid>``, see
``selected_variants.py``) holds one variant, so its allele count is the
genotype: after its carrier row come a het row (``<set>_het``, count 1)
and a hom row (``<set>_hom``, count 2), and there is no total row.

Ported from rv_gen. Pandas only; copy next to ``aou_functions.py``,
``selected_variants.py`` and ``project_constants.py`` on Workbench.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
import math
from pathlib import Path

import pandas as pd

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
from selected_variants import (
    GENOTYPE_COUNTS,
    genotype_label,
    is_genotype_source,
    split_genotype,
)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "carrier_overview"
_LOG = logging.getLogger(PROG_NAME)
TOTAL_LABEL: str = "total"
GENE_COL: str = "gene"
STAT_COLUMNS: tuple[str, ...] = (
    "mean", "median", "min", "q1", "q3", "iqr", "max",
)
COUNT_COLUMNS: tuple[str, ...] = (
    "n_variants", "n_variants_read", CARRIERS_COL, "sample_size",
)
# n_carriers / sample_size, as in arrhythmarvel's variant_overview.py
FREQ_COL: str = "carrier_freq"
FREQ_SIGNIFICANT_DIGITS: int = 6
OUT_COLUMNS: tuple[str, ...] = (
    GENE_COL, SOURCES_COL, *COUNT_COLUMNS, FREQ_COL, *STAT_COLUMNS,
)
# decimals of the stats, as in aou-tools
STAT_DECIMALS: int = 3
SUMMARY_SUFFIX: str = "aggregate_summary.tsv.gz"
COUNTS_SUFFIX: str = "aggregate.tsv.gz"
# per-variant table columns the masking reads
VARIANT_COLUMNS: tuple[str, ...] = (GENE_COL, SOURCES_COL, CARRIERS_COL)
RAW_SUFFIX: str = "genes_raw.tsv.gz"
MASKED_SUFFIX: str = "genes_masked.tsv.gz"


class OverviewError(AouError):
    """An input cannot be used for the overview."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SOURCE SETS


def source_key(sources: str) -> str:
    """Return a source set in canonical form (lower case, sorted).

    Parameters
    ----------
    sources : `str`
        Comma-separated sources, e.g. ``"PTV, clinvar"``.

    Returns
    -------
    key : `str`
        E.g. ``"clinvar,ptv"``, as aou-tools writes `sources`.
    """
    parts = {s.strip().lower() for s in sources.split(SOURCE_SEP)}
    return SOURCE_SEP.join(sorted(p for p in parts if p))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _set_order(key: str) -> tuple[int, str]:
    """Sort key of a source set: single sources first, then by name."""
    return (len(key.split(SOURCE_SEP)), key)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def select_sources(
    summary: pd.DataFrame, sources: list[str] | None
) -> pd.DataFrame:
    """Keep the summary rows of the requested source sets.

    Parameters
    ----------
    summary : `pd.DataFrame`
        The `aggregate` summary.
    sources : `list` [`str`] or `None`
        Source sets, e.g. ``["clinvar", "clinvar,ptv"]``; `None` keeps all.

    Returns
    -------
    summary : `pd.DataFrame`
        The selected rows, `sources` in canonical form.

    Raises
    ------
    OverviewError
        If a requested source set is not in the summary.
    """
    summary = summary.assign(
        **{SOURCES_COL: summary[SOURCES_COL].map(source_key)}
    )
    if sources is None:
        return summary
    wanted = [source_key(s) for s in sources]
    missing = sorted(set(wanted) - set(summary[SOURCES_COL]))
    if missing:
        raise OverviewError(
            f"source set(s) not in the summary: {', '.join(missing)}; "
            f"present: {', '.join(sorted(set(summary[SOURCES_COL])))}"
        )
    return summary[summary[SOURCES_COL].isin(wanted)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# OVERVIEW (RAW)


def carrier_stats(values: pd.Series) -> dict[str, float]:
    """Allele-count stats over carriers, as aou-tools computes them.

    Parameters
    ----------
    values : `pd.Series`
        Allele count per carrier (all > 0).

    Returns
    -------
    stats : `dict` [`str`, `float`]
        `STAT_COLUMNS`, rounded to `STAT_DECIMALS`; NaN without carriers.
        Quantiles use linear interpolation.
    """
    if values.empty:
        return dict.fromkeys(STAT_COLUMNS, math.nan)
    values = values.astype(float)
    q1, q3 = values.quantile([0.25, 0.75])
    stats = {
        "mean": values.mean(),
        "median": values.median(),
        "min": values.min(),
        "q1": q1,
        "q3": q3,
        "iqr": q3 - q1,
        "max": values.max(),
    }
    return {k: round(float(v), STAT_DECIMALS) for k, v in stats.items()}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def carrier_freq(n_carriers: int, sample_size: int) -> float:
    """Carrier frequency, rounded to `FREQ_SIGNIFICANT_DIGITS`.

    Parameters
    ----------
    n_carriers : `int`
        Carriers.
    sample_size : `int`
        People in the callset (> 0).

    Returns
    -------
    freq : `float`
        ``n_carriers / sample_size``.
    """
    return float(f"{n_carriers / sample_size:.{FREQ_SIGNIFICANT_DIGITS}g}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def total_row(rows: pd.DataFrame, counts: pd.DataFrame) -> dict[str, object]:
    """The total row of one source set.

    Parameters
    ----------
    rows : `pd.DataFrame`
        Summary rows of one source set (one per gene).
    counts : `pd.DataFrame`
        Per person allele counts, one column per category; a category
        without a column has no carriers.

    Returns
    -------
    row : `dict` [`str`, `object`]
        `OUT_COLUMNS`: unique carriers, their frequency and stats over
        each person's summed allele count; n_variants and n_variants_read
        summed over genes.
    """
    columns = [c for c in rows["category"] if c in counts.columns]
    per_person = counts[columns].sum(axis=1)
    carried = per_person[per_person > 0]
    sample_size = int(rows["sample_size"].iloc[0])
    return {
        GENE_COL: TOTAL_LABEL,
        SOURCES_COL: rows[SOURCES_COL].iloc[0],
        "n_variants": int(rows["n_variants"].sum()),
        "n_variants_read": int(rows["n_variants_read"].sum()),
        CARRIERS_COL: len(carried),
        "sample_size": sample_size,
        FREQ_COL: carrier_freq(len(carried), sample_size),
        **carrier_stats(carried),
    }


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def genotype_rows(
    row: dict[str, object], category: str, counts: pd.DataFrame
) -> list[dict[str, object]]:
    """The het and hom rows of one per-variant category.

    Parameters
    ----------
    row : `dict` [`str`, `object`]
        The category's overview row (`OUT_COLUMNS`).
    category : `str`
        The category, e.g. ``CETP_selectedgof_rs5882``.
    counts : `pd.DataFrame`
        Per person allele counts; no column means no carriers.

    Returns
    -------
    rows : `list` [`dict` [`str`, `object`]]
        `OUT_COLUMNS` rows, het then hom: sources ``<sources>_het`` /
        ``_hom``, people with allele count 1 / 2, n_variants_read 1 when
        there is one, frequency and stats over those people.

    Raises
    ------
    OverviewError
        If an allele count is above 2 (more than one variant).
    """
    if category in counts.columns:
        values = counts[category]
    else:
        values = pd.Series(dtype="int64")
    if (values > max(GENOTYPE_COUNTS.values())).any():
        raise OverviewError(
            f"{category}: allele count above 2, so not one variant"
        )
    sample_size = int(row["sample_size"])
    rows = []
    for genotype, n_alleles in GENOTYPE_COUNTS.items():
        carried = values[values == n_alleles]
        rows.append({
            GENE_COL: row[GENE_COL],
            SOURCES_COL: genotype_label(str(row[SOURCES_COL]), genotype),
            "n_variants": row["n_variants"],
            "n_variants_read": int(len(carried) > 0),
            CARRIERS_COL: len(carried),
            "sample_size": sample_size,
            FREQ_COL: carrier_freq(len(carried), sample_size),
            **carrier_stats(carried),
        })
    return rows


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def build_overview(summary: pd.DataFrame, counts: pd.DataFrame) -> pd.DataFrame:
    """Gene rows plus a total row per source set (raw counts).

    Parameters
    ----------
    summary : `pd.DataFrame`
        The `aggregate` summary (optionally from `select_sources`).
    counts : `pd.DataFrame`
        Per person allele counts (`aggregate.tsv.gz`).

    Returns
    -------
    overview : `pd.DataFrame`
        `OUT_COLUMNS`; source sets single first, genes sorted, total last.
        `FREQ_COL` is ``n_carriers / sample_size``. A per-variant set
        (`is_genotype_source`) has per gene its carrier row then its
        `genotype_rows`, and no total.

    Raises
    ------
    OverviewError
        If a per-variant category has an allele count above 2.
    """
    freqs = [
        carrier_freq(n, size)
        for n, size in zip(
            summary[CARRIERS_COL], summary["sample_size"], strict=True
        )
    ]
    summary = summary.assign(
        **{SOURCES_COL: summary[SOURCES_COL].map(source_key), FREQ_COL: freqs}
    )
    rows: list[dict[str, object]] = []
    for key in sorted(summary[SOURCES_COL].unique(), key=_set_order):
        part = summary[summary[SOURCES_COL] == key].sort_values(GENE_COL)
        records = part[list(OUT_COLUMNS)].to_dict("records")
        if not is_genotype_source(key):
            rows.extend(records)
            rows.append(total_row(part, counts))
            continue
        for record, category in zip(records, part["category"], strict=True):
            rows.append(record)
            rows.extend(genotype_rows(record, category, counts))
    return pd.DataFrame(rows, columns=list(OUT_COLUMNS))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING


def _shown_variant_sum(
    variants: pd.DataFrame, gene: str, sources: frozenset[str]
) -> int:
    """Sum the shown per-variant carriers behind one overview row.

    Parameters
    ----------
    variants : `pd.DataFrame`
        Per-variant table (`VARIANT_COLUMNS`, raw counts).
    gene : `str`
        Gene of the row, or `TOTAL_LABEL` for every gene.
    sources : `frozenset` [`str`]
        Source set of the row.

    Returns
    -------
    total : `int`
        Summed n_carriers of the variants in `gene` with a source in
        `sources`, each variant once, leaving out (hidden) counts of 1-19.
    """
    total = 0
    for genes, var_sources, n in zip(
        variants[GENE_COL], variants[SOURCES_COL], variants[CARRIERS_COL],
        strict=True,
    ):
        if gene != TOTAL_LABEL and gene not in genes.split(SOURCE_SEP):
            continue
        if not set(source_key(var_sources).split(SOURCE_SEP)) & sources:
            continue
        if not is_small(n):
            total += int(n)
    return total


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _hidden_cells(
    table: pd.DataFrame, variants: pd.DataFrame | None = None
) -> dict[int, str]:
    """Return the label per row index whose n_carriers must be hidden.

    Parameters
    ----------
    table : `pd.DataFrame`
        Overview with raw counts.
    variants : `pd.DataFrame` or `None`, optional, default: `None`
        Per-variant table for rule 4 (`mask_overview`); `None` skips it.

    Returns
    -------
    hidden : `dict` [`int`, `str`]
        Row index -> `PRIMARY_LABEL` or `SECONDARY_LABEL`.
    """
    n = {i: int(v) for i, v in table[CARRIERS_COL].items()}
    hidden = {i: PRIMARY_LABEL for i, v in n.items() if is_small(v)}
    sets = {
        i: frozenset(s.split(SOURCE_SEP)) for i, s in table[SOURCES_COL].items()
    }
    carrier_rows, genotypes = _genotype_groups(table)
    if variants is not None:
        # the per-variant list does not change, so one pass is enough
        for i, gene in table[GENE_COL].items():
            if i in hidden:
                continue
            shown = _shown_variant_sum(variants, gene, sets[i])
            if is_small(n[i] - shown, absolute=True):
                hidden[i] = SECONDARY_LABEL
    changed = True
    while changed:
        changed = False
        # total vs the shown genes of its source set
        for _, part in table.groupby(SOURCES_COL):
            is_total = part[GENE_COL] == TOTAL_LABEL
            genes = part.index[~is_total]
            for t in part.index[is_total]:
                if t in hidden:
                    continue
                shown = sum(n[g] for g in genes if g not in hidden)
                if is_small(n[t] - shown, absolute=True):
                    hidden[t] = SECONDARY_LABEL
                    changed = True
        # a source set vs a set it contains, same gene (or total)
        for _, part in table.groupby(GENE_COL):
            for j in part.index:
                for i in part.index:
                    if j in hidden or i in hidden or not sets[i] < sets[j]:
                        continue
                    if is_small(n[j] - n[i], absolute=True):
                        hidden[j] = SECONDARY_LABEL
                        changed = True
        # carrier = het + hom: one hidden genotype hides the other
        for group, rows in genotypes.items():
            carrier = carrier_rows.get(group)
            if carrier is None or carrier in hidden:
                continue
            if any(i in hidden for i in rows):
                for i in rows:
                    if i not in hidden:
                        hidden[i] = SECONDARY_LABEL
                        changed = True
    return hidden


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _genotype_groups(
    table: pd.DataFrame,
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], list[int]]]:
    """Find the carrier and genotype rows of each per-variant set.

    Parameters
    ----------
    table : `pd.DataFrame`
        Overview (`GENE_COL`, `SOURCES_COL`).

    Returns
    -------
    carrier_rows, genotypes : `tuple` [`dict`, `dict`]
        Per (gene, per-variant set): the row index of its carrier row,
        and the row indices of its het and hom rows.
    """
    carrier_rows: dict[tuple[str, str], int] = {}
    genotypes: dict[tuple[str, str], list[int]] = {}
    for i, gene, sources in zip(
        table.index, table[GENE_COL], table[SOURCES_COL], strict=True
    ):
        if is_genotype_source(sources):
            carrier_rows[(gene, sources)] = i
            continue
        parts = split_genotype(sources)
        if parts is not None:
            genotypes.setdefault((gene, parts[0]), []).append(i)
    return carrier_rows, genotypes


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_overview(
    table: pd.DataFrame, variants: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Mask the overview for sharing outside the workspace.

    Parameters
    ----------
    table : `pd.DataFrame`
        Output of `build_overview` (raw counts).
    variants : `pd.DataFrame` or `None`, optional, default: `None`
        Per-variant table (`VARIANT_COLUMNS`) for rule 4; `None` skips it.

    Returns
    -------
    masked : `pd.DataFrame`
        A copy; hidden n_carriers cells hold a label, and all stats (and
        `FREQ_COL`, when present) of a hidden row hold `SECONDARY_LABEL`.

    Notes
    -----
    Rules, repeated until nothing changes:

    1. n_carriers of 1-19 -> `PRIMARY_LABEL`.
    2. A total -> `SECONDARY_LABEL` when it minus the shown gene rows of
       its source set is 1-19 either way (it would bound hidden genes, or
       give the people with variants in several genes).
    3. For one gene (or the total), a source set that contains another
       shown one (``clinvar,ptv`` vs ``ptv``) -> `SECONDARY_LABEL` when
       their difference is 1-19.
    4. A gene or total row -> `SECONDARY_LABEL` when it minus the shown
       per-variant n_carriers of its variants (`_shown_variant_sum`) is
       1-19 either way: the per-variant list (``variant_carriers.py``)
       would otherwise give away a hidden variant.

    5. A het or hom row of a per-variant set -> `SECONDARY_LABEL` when
       the other one is hidden and the carrier row is shown (carriers =
       het + hom would give it away).

    n_variants and n_variants_read are not participant counts and stay.
    Only the rows in `table` are compared, so restrict before masking.
    """
    out = table.astype(object).copy()
    derived = [*STAT_COLUMNS, *([FREQ_COL] if FREQ_COL in out.columns else [])]
    for i, label in _hidden_cells(table, variants).items():
        out.at[i, CARRIERS_COL] = label
        for col in derived:
            out.at[i, col] = SECONDARY_LABEL
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING AND WRITING


def read_aggregate(
    prefix: str,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Read the summary, per person and per variant counts of `aggregate`.

    Parameters
    ----------
    prefix : `str`
        ``-o[.<label>]`` prefix of aou-aggregate (local).

    Returns
    -------
    summary, counts, variants : `tuple` [`pd.DataFrame`, ...]
        The summary, the per person counts and the per-variant table
        (`VARIANT_COLUMNS` only).

    Raises
    ------
    OverviewError
        If a file is missing, or the per-variant table lacks a
        `VARIANT_COLUMNS` column.
    """
    for suffix in (SUMMARY_SUFFIX, COUNTS_SUFFIX, VARIANTS_SUFFIX):
        if not Path(f"{prefix}.{suffix}").is_file():
            raise OverviewError(f"not a file: {prefix}.{suffix}")
    summary = pd.read_csv(f"{prefix}.{SUMMARY_SUFFIX}", sep="\t")
    counts = pd.read_csv(f"{prefix}.{COUNTS_SUFFIX}", sep="\t")
    path = f"{prefix}.{VARIANTS_SUFFIX}"
    variants = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    missing = [c for c in VARIANT_COLUMNS if c not in variants.columns]
    if missing:
        raise OverviewError(f"{path}: missing column(s) {', '.join(missing)}")
    return summary, counts, variants[list(VARIANT_COLUMNS)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run_overview(
    prefix: str, out_prefix: str, sources: list[str] | None
) -> dict[str, Path]:
    """Build, mask and write the overview.

    Parameters
    ----------
    prefix : `str`
        ``-o`` prefix of the `aggregate` run.
    out_prefix : `str`
        Output prefix.
    sources : `list` [`str`] or `None`
        Source sets to report (`None`: all).

    Returns
    -------
    written : `dict` [`str`, `Path`]
        ``raw`` and ``masked`` paths.
    """
    summary, counts, variants = read_aggregate(prefix)
    raw = build_overview(select_sources(summary, sources), counts)
    masked = mask_overview(raw, variants)
    written = {
        "raw": Path(f"{out_prefix}_{RAW_SUFFIX}"),
        "masked": Path(f"{out_prefix}_{MASKED_SUFFIX}"),
    }
    write_all({written["raw"]: raw, written["masked"]: masked})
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
        "--sources",
        nargs="+",
        default=None,
        help="Source sets to report, e.g. clinvar clinvar,ptv (default: all).",
    )
    parser.add_argument(
        "-o", "--out-prefix", required=True,
        help="Output prefix: <prefix>_genes_{raw,masked}.tsv.gz.",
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
    """Build, mask and write the overview of the parsed arguments."""
    run_overview(args.aggregate_prefix, args.out_prefix, args.sources)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ENTRY POINT


def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
