#!/usr/bin/env python3
"""
Variants and carriers before and after genotype QC, from aou-aggregate.

Library of ``carrier_tables.py``. QC as in arrhythmarvel: aou-aggregate
keeps calls with ``FT == PASS`` (and the exact input allele) and, with
``--site-filters``, drops the calls at sites failing the AoU site
filters. Builds:

- genes QC: per source set one row per gene plus a ``total`` row: input
  variants, variants and carriers before QC (``*_called``: any call of
  the allele) and after QC (``*_pass``), and carriers lost (``called -
  pass``). The total row has no before-QC carriers (``NA``):
  aou-aggregate does not give them per person. The het and hom rows of a
  per-variant source set have no before-QC counts either (``NA``).
  `_hidden_called` holds its own masking rules (seed of the joint
  masking); ``n_carriers_pass`` is the genes table's ``n_carriers``.
- variants QC: per input variant the site filter status, carriers before
  QC and the carriers lost per reason. Raw only: per-site tables stay in
  the workspace.

Pandas only. Identical in lipid_adem and rv_gen.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import logging

import pandas as pd

import carrier_overview as co
from aou_functions import (
    CARRIERS_COL,
    PRIMARY_LABEL,
    SECONDARY_LABEL,
    SOURCE_SEP,
    SOURCES_COL,
    AouError,
    is_small,
)
from genotype_sources import split_genotype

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
