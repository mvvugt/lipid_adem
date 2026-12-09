#!/usr/bin/env python3
"""
Number of cases per outcome among carriers in AoU: one row per carrier
category ``<GENE>_<source>`` for the sources in
``project_constants.Aou.CARRIER_SOURCES`` (edit there), ``n_carriers``,
then one column per outcome with the carrier cases. Every per-variant
category ``<GENE>_selectedgof_<rsid>`` (``selected_variants.py``: one
variant, so the allele count is the genotype) is added too, each followed
by a ``_het`` row (count 1) and a ``_hom`` row (count 2).

Inputs:

- ``--events``: the wide events file of ``aou_events.py`` (columns
  ``<O>_status``: 1 case, 0 control, empty excluded);
- ``--samples`` (required): the ``aou-samples`` file of the release
  (default ``$WORKSPACE_BUCKET/genetics/aou_v9_wgs_samples.tsv.gz``)
  (``person_id`` of every WGS sample of the release; the CDR flag
  ``has_whole_genome_variant`` is not usable);
- ``--carriers``: ``aou-aggregate`` ``<run>.<label>.aggregate.tsv.gz``
  (``person_id`` plus one allele-count column per category, persons
  with at least one allele).

Rules:

- population: persons in the events file (``has_ehr_data``) and in the
  samples file (WGS); none is an error. Carriers outside it are ignored
  (logged);
- carrier: allele count >= 1 in the category; het / hom: count 1 / 2 in
  a per-variant category (a count above 2 is an error);
- ``CV_DEATH`` is never used (too few recorded causes of death);
- counts 1 to ``--min-count`` - 1 are written as ``<N``.

Output ``<prefix>_counts.tsv`` has no ``person_id``. Pandas only
(``gs://`` paths need ``gcsfs``); copy next to ``aou_functions.py``,
``aou_events.py``, ``selected_variants.py`` and ``project_constants.py``.
"""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from pathlib import Path

import pandas as pd

from aou_functions import (
    MIN_COUNT,
    AouError,
    exists,
    mask_count,
    read_tsv,
    run_cli,
    write_table,
)
from project_constants import Aou
from selected_variants import (
    GENOTYPE_COUNTS,
    genotype_label,
    is_genotype_source,
)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "aou_carrier_events"
_LOG = logging.getLogger(PROG_NAME)
_STATUS_SUFFIX = "_status"
EXCLUDED_OUTCOMES = frozenset({"CV_DEATH"})
_SAMPLE_DTYPES: dict[str, str] = {"person_id": "int64"}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS

class CarrierEventsError(AouError):
    """Bad input or selection for the carrier-event counts."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING

def _check_unique(ids: pd.Series, name: str) -> None:
    """Raise if a person_id occurs twice in a file."""
    if ids.duplicated().any():
        raise CarrierEventsError(f"{name}: duplicated person_id")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_events(path: str | Path) -> pd.DataFrame:
    """Read the outcome statuses of a wide events file.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL of the ``aou_events.py`` events file.

    Returns
    -------
    status : `pd.DataFrame`
        Indexed by ``person_id``; one ``Int8`` column per outcome (name
        without ``_status``, file order), `EXCLUDED_OUTCOMES` left out.

    Raises
    ------
    CarrierEventsError
        If there is no ``person_id`` / ``<O>_status`` column, or a
        person_id occurs twice.
    """
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    status_cols = [col for col in header if col.endswith(_STATUS_SUFFIX)]
    if "person_id" not in header or not status_cols:
        raise CarrierEventsError(
            f"{path}: needs person_id and <outcome>_status columns")
    dtypes = {"person_id": "int64", **dict.fromkeys(status_cols, "Int8")}
    data = read_tsv(path, dtypes, status_cols, CarrierEventsError)
    _check_unique(data["person_id"], str(path))
    data = data.set_index("person_id")
    data.columns = [col[: -len(_STATUS_SUFFIX)] for col in data.columns]
    return data.drop(columns=[col for col in data.columns
                              if col in EXCLUDED_OUTCOMES])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_sample_ids(path: str | Path) -> pd.Index:
    """Return the person_ids of an ``aou-samples`` samples file.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL of ``<release>_wgs_samples.tsv.gz``.

    Returns
    -------
    ids : `pd.Index`
        The WGS person_ids, in file order.

    Raises
    ------
    CarrierEventsError
        If there is no ``person_id`` column, or a person_id occurs twice.
    """
    samples = read_tsv(path, _SAMPLE_DTYPES, [], CarrierEventsError)
    _check_unique(samples["person_id"], str(path))
    return pd.Index(samples["person_id"])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_carriers(path: str | Path) -> pd.DataFrame:
    """Read an ``aou-aggregate`` per-person allele-count file.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL.

    Returns
    -------
    counts : `pd.DataFrame`
        Indexed by ``person_id``; one integer column per category (file
        order), missing counts as 0.

    Raises
    ------
    CarrierEventsError
        If there is no ``person_id`` or category column, or a person_id
        occurs twice.
    """
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    categories = [col for col in header if col != "person_id"]
    if "person_id" not in header or not categories:
        raise CarrierEventsError(
            f"{path}: needs person_id and category columns")
    dtypes = {"person_id": "int64", **dict.fromkeys(categories, "Int64")}
    data = read_tsv(path, dtypes, categories, CarrierEventsError)
    _check_unique(data["person_id"], str(path))
    return data.set_index("person_id").fillna(0).astype("int64")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SELECTION

def select_categories(
    categories: Sequence[str], sources: Sequence[str],
) -> list[str]:
    """Keep the ``<GENE>_<source>`` categories of the sources (file order).

    Parameters
    ----------
    categories : `Sequence` [`str`]
        Category names of the carriers file, ``<GENE>_<source>`` (the
        gene has no ``_``; the source may, e.g. ``am_ptv``).
    sources : `Sequence` [`str`]
        Sources to keep, e.g. `Aou.CARRIER_SOURCES`.

    Returns
    -------
    kept : `list` [`str`]
        The selected categories.

    Raises
    ------
    CarrierEventsError
        If a source has no category.
    """
    def source_of(category: str) -> str:
        """The part after the gene: ``GENEA_am_ptv`` -> ``am_ptv``."""
        return category.partition("_")[2]

    found = {source_of(cat) for cat in categories}
    missing = [src for src in sources if src not in found]
    if missing:
        raise CarrierEventsError(
            "no <GENE>_<source> category for source: " + ", ".join(missing))
    return [cat for cat in categories if source_of(cat) in set(sources)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def select_genotype_categories(categories: Sequence[str]) -> list[str]:
    """Keep the per-variant ``<GENE>_selectedgof_<rsid>`` categories.

    Parameters
    ----------
    categories : `Sequence` [`str`]
        Category names of the carriers file, ``<GENE>_<source>``.

    Returns
    -------
    kept : `list` [`str`]
        The categories whose source `is_genotype_source`, file order.
    """
    return [cat for cat in categories
            if is_genotype_source(cat.partition("_")[2])]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def select_outcomes(
    outcomes: Sequence[str], wanted: Sequence[str] | None,
) -> list[str]:
    """Keep the wanted outcomes (events-file order).

    Parameters
    ----------
    outcomes : `Sequence` [`str`]
        Outcomes of the events file (`EXCLUDED_OUTCOMES` already out).
    wanted : `Sequence` [`str`] or `None`
        Outcome names; `None` keeps every outcome.

    Returns
    -------
    kept : `list` [`str`]
        The selected outcomes.

    Raises
    ------
    CarrierEventsError
        If a wanted outcome is excluded or not in the events file.
    """
    if not wanted:
        return list(outcomes)
    banned = sorted(set(wanted) & EXCLUDED_OUTCOMES)
    if banned:
        raise CarrierEventsError("outcome not used: " + ", ".join(banned))
    unknown = sorted(set(wanted) - set(outcomes))
    if unknown:
        raise CarrierEventsError(
            "outcome not in the events file: " + ", ".join(unknown))
    return [name for name in outcomes if name in set(wanted)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COUNTS

def _count_row(
    name: str, status: pd.DataFrame, outcomes: Sequence[str],
    min_count: int,
) -> list[str]:
    """One masked row: name, persons and cases per outcome among them."""
    row = [name, mask_count(len(status), min_count)]
    row += [mask_count((status[outcome] == 1).sum(), min_count)
            for outcome in outcomes]
    return row


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def counts_table(
    events: pd.DataFrame, carriers: pd.DataFrame,
    min_count: int = MIN_COUNT,
    genotype_categories: Sequence[str] = (),
) -> pd.DataFrame:
    """Carriers and carrier cases per outcome, masked.

    Parameters
    ----------
    events : `pd.DataFrame`
        Outcome statuses of the population (output of `read_events`,
        restricted to the samples file), indexed by ``person_id``.
    carriers : `pd.DataFrame`
        Allele counts per category (output of `read_carriers`, selected
        columns); persons outside ``events`` are ignored.
    min_count : `int`, optional, default: `MIN_COUNT`
        Counts 1 to ``min_count - 1`` are written as ``<min_count``.
    genotype_categories : `Sequence` [`str`], optional, default: ``()``
        Columns of ``carriers`` holding one variant: each also gets a
        ``_het`` (count 1) and a ``_hom`` (count 2) row.

    Returns
    -------
    table : `pd.DataFrame`
        ``category, n_carriers``, then one column per outcome (events
        order) with the carrier cases; one row per category (carriers
        order), genotype rows right after their category; all text.

    Raises
    ------
    CarrierEventsError
        If a genotype category has an allele count above 2.
    """
    counts = carriers.reindex(events.index, fill_value=0)
    rows = []
    for category in counts.columns:
        values = counts[category]
        rows.append(_count_row(category, events.loc[values >= 1],
                               events.columns, min_count))
        if category not in genotype_categories:
            continue
        if (values > max(GENOTYPE_COUNTS.values())).any():
            raise CarrierEventsError(
                f"{category}: allele count above 2, so not one variant")
        for genotype, n_alleles in GENOTYPE_COUNTS.items():
            rows.append(_count_row(genotype_label(category, genotype),
                                   events.loc[values == n_alleles],
                                   events.columns, min_count))
    return pd.DataFrame(rows,
                        columns=["category", "n_carriers", *events.columns])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="AoU carrier cases per outcome (masked).")
    add = parser.add_argument
    add("--events", required=True,
        help="aou_events.py wide events file (local or gs://)")
    add("--samples", required=True,
        help="aou-samples <release>_wgs_samples.tsv.gz (local or gs://): "
        "the population is the events persons in it (WGS)")
    add("--carriers", required=True,
        help="aou-aggregate <run>.<label>.aggregate.tsv.gz "
        "(local or gs://)")
    add("--out-prefix", required=True,
        help="report prefix: <prefix>_counts.tsv")
    add("--outcome", nargs="+",
        help="outcomes to keep (default: all but CV_DEATH)")
    add("--min-count", type=int, default=MIN_COUNT,
        help="mask counts 1 to N-1 (default: %(default)s)")
    add("--force", action="store_true", help="overwrite existing output")
    add("-v", "--verbose", action="store_true", help="debug logging")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse and validate the arguments; refuse to overwrite output."""
    args = parser.parse_args(argv)
    if args.min_count < 1:
        parser.error("--min-count must be >= 1")
    args.counts_path = f"{args.out_prefix}_counts.tsv"
    if not args.force and exists(args.counts_path):
        parser.error(f"output exists (use --force): {args.counts_path}")
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Read the inputs, count and write the masked table."""
    events = read_events(args.events)
    outcomes = select_outcomes(list(events.columns), args.outcome)
    carriers = read_carriers(args.carriers)
    categories = select_categories(list(carriers.columns),
                                   Aou.CARRIER_SOURCES)
    genotypes = select_genotype_categories(list(carriers.columns))
    _LOG.info("sources (project_constants.Aou.CARRIER_SOURCES): %s",
              ", ".join(Aou.CARRIER_SOURCES))
    _LOG.info("per-variant categories (het and hom rows added): %s",
              ", ".join(genotypes) or "none")
    keep = set(categories) | set(genotypes)
    columns = [cat for cat in carriers.columns if cat in keep]
    wgs = read_sample_ids(args.samples)
    pop = events.loc[events.index.isin(wgs), outcomes]
    _LOG.info("population (events and WGS samples): %d of %d in the "
              "events file, %d samples", len(pop), len(events), len(wgs))
    if pop.empty:
        raise CarrierEventsError(
            f"{args.samples}: no events person is in the samples file")
    outside = (~carriers.index.isin(pop.index)).sum()
    _LOG.info("carriers file: %d persons, %d outside the population "
              "(ignored)", len(carriers), outside)
    write_table(counts_table(pop, carriers[columns], args.min_count,
                             genotypes),
                args.counts_path)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
