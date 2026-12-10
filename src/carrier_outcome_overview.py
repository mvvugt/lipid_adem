#!/usr/bin/env python3
"""
Carriers x outcomes overview, UKB and AoU side by side (local).

Reads the long tables of ``ukb_carrier_events.py``
(`FileNames.UKB_CARRIER_EVENTS`, unmasked) and ``aou_carrier_events.py``
(`FileNames.AOU_CARRIER_EVENTS`: the masked ``<prefix>_counts.tsv``,
copied from the Workbench) and writes one row per category and outcome:

- ``gene``, ``source`` (AoU names, e.g. ``am_ptv``,
  ``selectedgof_rs5880``), ``genotype`` (``het`` / ``hom`` for the
  genotype rows of a per-variant source, else empty) and ``outcome``
  (the overview name, `CarrierOutcome.OUTCOMES` key);
- per cohort (``ukb_`` / ``aou_``) the counts: samples with outcome and
  genotype data, cases, carriers, carrier cases, non-carriers and
  non-carrier cases. AoU keeps its masking (``<20``, ``masked``).

Only the sources of `CarrierOutcome.SOURCES` and the per-variant
SelectedGoF sources are kept, and only the outcomes of
`CarrierOutcome.OUTCOMES`; a row missing in one cohort has empty cells
there (logged).
"""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info, log_warn
from log_tools.setup import runlog_setup

from aou_carrier_events import CATEGORY_COL, COUNT_COLUMNS, OUTCOME_COL
from project_constants import CarrierOutcome, FileNames, Paths, RunlogOrder
from selected_variants import is_genotype_source, split_genotype

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

GENE_COL: str = "gene"
SOURCE_COL: str = "source"
GENOTYPE_COL: str = "genotype"
KEY_COLUMNS: tuple[str, ...] = (GENE_COL, SOURCE_COL, GENOTYPE_COL,
                                OUTCOME_COL)
COHORTS: tuple[str, ...] = ("ukb", "aou")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING

def split_category(category: str) -> tuple[str, str, str]:
    """Split ``<GENE>_<source>[_<genotype>]`` into its three parts.

    Parameters
    ----------
    category : `str`
        E.g. ``"PCSK9_am_ptv"`` or ``"CETP_selectedgof_rs5880_het"``.

    Returns
    -------
    parts : `tuple` [`str`, `str`, `str`]
        Gene, source and genotype (``""`` if none).
    """
    gene, _, source = category.partition("_")
    genotype_parts = split_genotype(source)
    if genotype_parts is None:
        return gene, source, ""
    return gene, genotype_parts[0], genotype_parts[1]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_cohort(path: Path, cohort: str) -> pd.DataFrame:
    """Read one cohort's long table, keep the overview rows, rename.

    Parameters
    ----------
    path : `Path`
        Output of ``ukb_carrier_events.py`` or ``aou_carrier_events.py``.
    cohort : `str`
        ``"ukb"`` or ``"aou"``: which name of `CarrierOutcome.OUTCOMES`
        the table uses, and the prefix of the count columns.

    Returns
    -------
    table : `pd.DataFrame`
        `KEY_COLUMNS` plus ``<cohort>_<count>`` per `COUNT_COLUMNS`, all
        text; outcomes renamed to the overview names.

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    ValueError
        If a column is missing.
    """
    if not path.exists():
        raise FileNotFoundError(f"{path} not found")
    table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    missing = [col for col in (CATEGORY_COL, OUTCOME_COL, *COUNT_COLUMNS)
               if col not in table.columns]
    if missing:
        raise ValueError(f"{path}: no column " + ", ".join(missing))
    index = COHORTS.index(cohort)
    names = {pair[index]: name
             for name, pair in CarrierOutcome.OUTCOMES.items()}
    table = table[table[OUTCOME_COL].isin(names)].copy()
    table[OUTCOME_COL] = table[OUTCOME_COL].map(names)
    parts = table[CATEGORY_COL].map(split_category)
    table[GENE_COL] = [part[0] for part in parts]
    table[SOURCE_COL] = [part[1] for part in parts]
    table[GENOTYPE_COL] = [part[2] for part in parts]
    keep = (table[SOURCE_COL].isin(CarrierOutcome.SOURCES)
            | table[SOURCE_COL].map(is_genotype_source))
    table = table[keep]
    log_info(f"{path.name}: {len(table)} rows, sources "
             + ", ".join(sorted(table[SOURCE_COL].unique())))
    renamed = {col: f"{cohort}_{col}" for col in COUNT_COLUMNS}
    return table[[*KEY_COLUMNS, *COUNT_COLUMNS]].rename(columns=renamed)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# OVERVIEW

def overview(ukb: pd.DataFrame, aou: pd.DataFrame) -> pd.DataFrame:
    """Join the two cohorts on gene, source, genotype and outcome.

    Parameters
    ----------
    ukb, aou : `pd.DataFrame`
        `read_cohort` outputs.

    Returns
    -------
    table : `pd.DataFrame`
        Outer join; rows sorted by gene, source (`CarrierOutcome.SOURCES`
        first, then per-variant), genotype and outcome
        (`CarrierOutcome.OUTCOMES` order).
    """
    table = ukb.merge(aou, on=list(KEY_COLUMNS), how="outer", indicator=True)
    for side, cohort in (("left_only", "AoU"), ("right_only", "UKB")):
        only = table[table["_merge"] == side]
        groups = only.groupby([GENE_COL, SOURCE_COL, GENOTYPE_COL])
        for (gene, source, genotype), rows in groups[OUTCOME_COL]:
            log_warn(f"not in {cohort}: {gene} {source} {genotype} "
                     f"({', '.join(rows)})")
    table = table.drop(columns="_merge").fillna("")
    sources = list(CarrierOutcome.SOURCES)
    outcomes = list(CarrierOutcome.OUTCOMES)
    table["_src"] = table[SOURCE_COL].map(
        lambda src: (sources.index(src), "") if src in sources
        else (len(sources), src))
    table["_out"] = table[OUTCOME_COL].map(outcomes.index)
    table = table.sort_values([GENE_COL, "_src", GENOTYPE_COL, "_out"])
    return table.drop(columns=["_src", "_out"]).reset_index(drop=True)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_overview(ukb_path: Path, aou_path: Path, out: Path) -> None:
    """Read both cohorts and write the overview atomically.

    Parameters
    ----------
    ukb_path, aou_path : `Path`
        The cohort tables.
    out : `Path`
        Output TSV.
    """
    log_info("sources (project_constants.CarrierOutcome.SOURCES): "
             + ", ".join(CarrierOutcome.SOURCES))
    table = overview(read_cohort(ukb_path, "ukb"),
                     read_cohort(aou_path, "aou"))
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".tmp_{out.name}")
    table.to_csv(tmp, sep="\t", index=False)
    tmp.replace(out)
    log_info(f"wrote {len(table)} rows to {out}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description="UKB and AoU samples and cases by carrier status per "
        "gene and outcome, side by side.")
    parser.add_argument(
        "--ukb", type=Path, default=FileNames.UKB_CARRIER_EVENTS,
        help="ukb_carrier_events.py output (default: %(default)s)")
    parser.add_argument(
        "--aou", type=Path, default=FileNames.AOU_CARRIER_EVENTS,
        help="aou_carrier_events.py masked output (default: %(default)s)")
    parser.add_argument(
        "--out", type=Path, default=FileNames.CARRIER_OUTCOME_OVERVIEW,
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
    with runlog_setup(root=Paths.HERE,
                      order=RunlogOrder.CARRIER_OUTCOME_OVERVIEW):
        write_overview(args.ukb, args.aou, args.out)


if __name__ == "__main__":
    main()
