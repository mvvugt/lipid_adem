#!/usr/bin/env python3
"""
Outcome counts by carrier status in AoU: one row per carrier category
and outcome, with cases, controls and excluded persons for carriers and
noncarriers.

Inputs:

- ``--events``: the wide events file of ``aou_events.py`` (columns
  ``<O>_status``: 1 case, 0 control, empty excluded);
- ``--persons``: ``aou-phenotype`` ``<run>.persons.tsv.gz``
  (``has_whole_genome_variant``);
- ``--carriers``: ``aou-aggregate`` ``<run>.<label>.aggregate.tsv.gz``
  (``person_id`` plus one allele-count column per category, persons
  with at least one allele).

Rules:

- population: persons in the events file with WGS; carriers outside
  it are ignored (logged);
- carrier: allele count >= 1 in the category; everyone else in the
  population is a noncarrier;
- ``CV_DEATH`` is never used (too few recorded causes of death);
- masking: counts 1 to ``--min-count`` - 1 as ``<N``; then the
  complementary rule (`mask_grid`) so no masked count can be derived
  from a total or from the other group; pct empty if cases or controls
  are masked.

Output ``<prefix>_counts.tsv`` has no ``person_id``. Pandas only
(``gs://`` paths need ``gcsfs``); copy next to ``aou_functions.py`` and
``aou_events.py``.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
import re
from collections.abc import Sequence
from pathlib import Path

import pandas as pd

from aou_events import truthy
from aou_functions import (
    MIN_COUNT,
    AouError,
    exists,
    mask_count,
    read_tsv,
    run_cli,
    write_table,
)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "aou_carrier_events"
_LOG = logging.getLogger(PROG_NAME)
_STATUS_SUFFIX = "_status"
EXCLUDED_OUTCOMES = frozenset({"CV_DEATH"})
COMPLEMENTARY_MASK = "masked"  # as aou_tools
_PERSON_DTYPES: dict[str, str] = {
    "person_id": "int64", "has_whole_genome_variant": "object",
}
COLUMNS: tuple[str, ...] = (
    "category", "outcome",
    "n_carriers", "n_carrier_cases", "n_carrier_controls",
    "n_carrier_excluded", "pct_carrier_cases",
    "n_noncarriers", "n_noncarrier_cases", "n_noncarrier_controls",
    "n_noncarrier_excluded", "pct_noncarrier_cases",
)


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
def read_wgs_ids(path: str | Path) -> pd.Index:
    """Return the person_ids with ``has_whole_genome_variant`` true.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL of the ``aou-phenotype`` persons file.

    Returns
    -------
    ids : `pd.Index`
        The WGS person_ids.
    """
    persons = read_tsv(path, _PERSON_DTYPES, [], CarrierEventsError)
    _check_unique(persons["person_id"], str(path))
    flags = truthy(persons["has_whole_genome_variant"])
    return pd.Index(persons.loc[flags, "person_id"])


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
    categories: Sequence[str], patterns: Sequence[str] | None,
) -> list[str]:
    """Keep the categories that fully match any pattern (file order).

    Parameters
    ----------
    categories : `Sequence` [`str`]
        Category names of the carriers file.
    patterns : `Sequence` [`str`] or `None`
        Regular expressions; `None` keeps every category.

    Returns
    -------
    kept : `list` [`str`]
        The selected categories.

    Raises
    ------
    CarrierEventsError
        If a pattern matches no category.
    """
    if not patterns:
        return list(categories)
    compiled = {pat: re.compile(pat) for pat in patterns}
    unmatched = [pat for pat, rx in compiled.items()
                 if not any(rx.fullmatch(cat) for cat in categories)]
    if unmatched:
        raise CarrierEventsError(
            "no category matches: " + ", ".join(unmatched))
    return [cat for cat in categories
            if any(rx.fullmatch(cat) for rx in compiled.values())]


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
# MASKING

def mask_grid(
    carrier: Sequence[int], noncarrier: Sequence[int], min_count: int,
) -> tuple[list[str], list[str]]:
    """Mask the counts of carriers and noncarriers for one outcome.

    Parameters
    ----------
    carrier, noncarrier : `Sequence` [`int`]
        ``(cases, controls, excluded, total)`` of each group.
    min_count : `int`
        Counts 1 to ``min_count - 1`` are written as ``<min_count``.

    Returns
    -------
    carrier_text, noncarrier_text : `list` [`str`]
        The four cells of each group as text: the count, ``<N`` or
        `COMPLEMENTARY_MASK`.

    Notes
    -----
    The parts of a group add up to its total, and each column adds up
    over the two groups to a population count that other rows (or the
    whole table) give away. Until nothing changes:

    - a group with exactly one masked cell also masks its smallest other
      non-zero part (ties: cases, controls, excluded);
    - a column with exactly one masked cell also masks the other group's
      cell, even a 0.

    A masked count is then never alone in its group or column.
    """
    counts = [list(carrier), list(noncarrier)]
    text = [[mask_count(n, min_count) for n in row] for row in counts]
    masked = [[cell != str(n) for cell, n in zip(t_row, c_row, strict=True)]
              for t_row, c_row in zip(text, counts, strict=True)]
    changed = True
    while changed:
        changed = False
        for row in range(2):
            if sum(masked[row]) != 1:
                continue
            others = [i for i in range(3)
                      if not masked[row][i] and counts[row][i] > 0]
            if others:
                pick = min(others, key=lambda i: (counts[row][i], i))
                masked[row][pick] = changed = True
        for col in range(4):
            if masked[0][col] != masked[1][col]:
                masked[0][col] = masked[1][col] = changed = True
    out = [[COMPLEMENTARY_MASK if masked[r][c] and text[r][c] ==
            str(counts[r][c]) else text[r][c] for c in range(4)]
           for r in range(2)]
    return out[0], out[1]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _pct(cases: int, controls: int, texts: Sequence[str]) -> str:
    """100 * cases / (cases + controls), 1 decimal; empty if masked/0."""
    if texts[0] != str(cases) or texts[1] != str(controls):
        return ""
    if cases + controls == 0:
        return ""
    return f"{100 * cases / (cases + controls):.1f}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COUNTS

def _group_counts(status: pd.Series) -> list[int]:
    """``[cases, controls, excluded, total]`` of one group's statuses."""
    cases = int((status == 1).sum())
    controls = int((status == 0).sum())
    total = len(status)
    return [cases, controls, total - cases - controls, total]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def counts_table(
    events: pd.DataFrame, carriers: pd.DataFrame,
    min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Masked outcome counts by carrier status.

    Parameters
    ----------
    events : `pd.DataFrame`
        Outcome statuses of the population (output of `read_events`,
        restricted to persons with WGS), indexed by ``person_id``.
    carriers : `pd.DataFrame`
        Allele counts per category (output of `read_carriers`, selected
        columns); persons outside ``events`` are ignored.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_grid`.

    Returns
    -------
    table : `pd.DataFrame`
        `COLUMNS`, one row per category (carriers order) and outcome
        (events order); all text.
    """
    counts = carriers.reindex(events.index, fill_value=0)
    rows = []
    for category in counts.columns:
        is_carrier = counts[category] >= 1
        for outcome in events.columns:
            status = events[outcome]
            raw = (_group_counts(status[is_carrier]),
                   _group_counts(status[~is_carrier]))
            texts = mask_grid(raw[0], raw[1], min_count)
            row = [category, outcome]
            for grp_raw, grp_text in zip(raw, texts, strict=True):
                row += [grp_text[3], *grp_text[:3],
                        _pct(grp_raw[0], grp_raw[1], grp_text)]
            rows.append(row)
    return pd.DataFrame(rows, columns=list(COLUMNS))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="AoU outcome counts by carrier status (masked).")
    add = parser.add_argument
    add("--events", required=True,
        help="aou_events.py wide events file (local or gs://)")
    add("--persons", required=True,
        help="aou-phenotype <run>.persons.tsv.gz (local or gs://)")
    add("--carriers", required=True,
        help="aou-aggregate <run>.<label>.aggregate.tsv.gz "
        "(local or gs://)")
    add("--out-prefix", required=True,
        help="report prefix: <prefix>_counts.tsv")
    add("--category", nargs="+", metavar="REGEX",
        help="categories to keep (full match; default: all)")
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
    categories = select_categories(list(carriers.columns), args.category)
    wgs = read_wgs_ids(args.persons)
    pop = events.loc[events.index.isin(wgs), outcomes]
    outside = (~carriers.index.isin(pop.index)).sum()
    _LOG.info("population (events and WGS): %d of %d in the events file",
              len(pop), len(events))
    _LOG.info("carriers file: %d persons, %d outside the population "
              "(ignored)", len(carriers), outside)
    write_table(counts_table(pop, carriers[categories], args.min_count),
                args.counts_path)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
