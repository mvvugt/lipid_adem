#!/usr/bin/env python3
"""
Carriers x outcomes in AoU: per carrier category and outcome the persons
with outcome and genotype data, the cases, and how they split over
carriers and non-carriers. The categories are ``<GENE>_<source>`` for the
sources in ``project_constants.CarrierOutcome.SOURCES`` (edit there).
Every per-variant category ``<GENE>_selectedgof_<rsid>``
(``genotype_sources.py``: one variant, so the allele count is the
genotype) is added too, each followed by a ``_het`` row (count 1) and a
``_hom`` row (count 2).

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
  (logged). Per outcome only persons with a status (case or control)
  count: ``n_samples`` = ``n_carriers`` + ``n_noncarriers``;
- carrier: allele count >= 1 in the category, non-carrier: 0; het / hom:
  count 1 / 2 in a per-variant category (a count above 2 is an error).
  Genotype rows give only ``n_carriers`` and ``n_carrier_cases``: the
  other columns are those of their category row (left empty);
- outcomes: the AoU outcomes of ``CarrierOutcome.OUTCOMES`` (``--outcome``
  overrides); ``CV_DEATH`` is never used (too few recorded causes of
  death).

Masking (``<prefix>_counts.tsv``, the only file meant to leave the
workspace): every category of the carriers file is masked together
(`count_masking.py`), then only the selected categories are written, so
a cell does not depend on ``CarrierOutcome.SOURCES``. Counts 1-19 show
``<20``; a count that would give one away shows an upper limit ``<L``
built from shown values and 20s. The old rules are the seed:

- carrier and non-carrier cases, if any of carrier cases, carrier
  controls, non-carrier cases or non-carrier controls is small;
- carriers and non-carriers, if one of them is small;
- het and hom carriers, if one of them is small or the category row
  hides its carriers; het and hom cases, if any het / hom case or
  control is small or the category row hides its carrier cases.

Relations used on top: samples and cases are the same for every category
of one outcome, a category holds the categories of the same gene with
fewer sources, and carriers = het + hom. Not checked: differences between
outcomes (``n_carriers`` of two outcomes differ by the carriers excluded
from one of them).

``<prefix>_counts_raw.tsv`` holds the unmasked counts: keep it in the
workspace. No ``person_id`` in either.

``<prefix>_samples.tsv`` (one row, may leave the workspace: only the
three large totals) holds the samples file name, ``n_wgs_samples`` (its
rows: the denominator of the aou-aggregate carrier counts),
``n_events`` and ``n_population`` (events persons in the samples file).
A total below ``--min-count`` is an error. Pandas only (``gs://`` paths need
``gcsfs``); copy next to ``aou_functions.py``, ``aou_events.py``,
``count_masking.py``, ``genotype_sources.py`` and ``project_constants.py``.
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
    SECONDARY_LABEL,
    AouError,
    exists,
    mask_count,
    read_tsv,
    run_cli,
    write_table,
)
from count_masking import CountSystem, mask_counts
from genotype_sources import (
    GENOTYPE_COUNTS,
    HET,
    HOM,
    genotype_label,
    is_genotype_source,
)
from project_constants import CarrierOutcome

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "aou_carrier_events"
_LOG = logging.getLogger(PROG_NAME)
_STATUS_SUFFIX = "_status"
EXCLUDED_OUTCOMES = frozenset({"CV_DEATH"})
_SAMPLE_DTYPES: dict[str, str] = {"person_id": "int64"}
# output columns (the same in ukb_carrier_events.py)
CATEGORY_COL: str = "category"
OUTCOME_COL: str = "outcome"
N_SAMPLES: str = "n_samples"
N_CASES: str = "n_cases"
N_CARRIERS: str = "n_carriers"
N_CARRIER_CASES: str = "n_carrier_cases"
N_NONCARRIERS: str = "n_noncarriers"
N_NONCARRIER_CASES: str = "n_noncarrier_cases"
COUNT_COLUMNS: tuple[str, ...] = (
    N_SAMPLES, N_CASES, N_CARRIERS, N_CARRIER_CASES, N_NONCARRIERS,
    N_NONCARRIER_CASES,
)
OUT_COLUMNS: tuple[str, ...] = (CATEGORY_COL, OUTCOME_COL, *COUNT_COLUMNS)
# <prefix>_samples.tsv columns
SAMPLES_FILE_COL: str = "samples_file"
N_WGS_SAMPLES: str = "n_wgs_samples"
N_EVENTS: str = "n_events"
N_POPULATION: str = "n_population"
SAMPLES_COLUMNS: tuple[str, ...] = (
    SAMPLES_FILE_COL, N_WGS_SAMPLES, N_EVENTS, N_POPULATION,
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
        Sources to keep, e.g. `CarrierOutcome.SOURCES`.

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
    outcomes: Sequence[str], wanted: Sequence[str],
) -> list[str]:
    """Keep the wanted outcomes, in the order of ``wanted``.

    Parameters
    ----------
    outcomes : `Sequence` [`str`]
        Outcomes of the events file (`EXCLUDED_OUTCOMES` already out).
    wanted : `Sequence` [`str`]
        Outcome names, e.g. the AoU outcomes of `CarrierOutcome.OUTCOMES`.

    Returns
    -------
    kept : `list` [`str`]
        The selected outcomes.

    Raises
    ------
    CarrierEventsError
        If a wanted outcome is excluded or not in the events file.
    """
    banned = sorted(set(wanted) & EXCLUDED_OUTCOMES)
    if banned:
        raise CarrierEventsError("outcome not used: " + ", ".join(banned))
    unknown = sorted(set(wanted) - set(outcomes))
    if unknown:
        raise CarrierEventsError(
            "outcome not in the events file: " + ", ".join(unknown))
    return list(dict.fromkeys(wanted))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COUNTS

def outcome_counts(
    status: pd.Series, carrier: pd.Series, noncarrier: pd.Series,
) -> dict[str, int]:
    """Count samples and cases of one outcome by carrier status.

    Parameters
    ----------
    status : `pd.Series`
        Outcome status of the population (1 case, 0 control, NA
        excluded).
    carrier, noncarrier : `pd.Series` [`bool`]
        Carrier and non-carrier flags, aligned to ``status``. A person in
        neither (e.g. a hom carrier on the het row) is left out.

    Returns
    -------
    counts : `dict` [`str`, `int`]
        `COUNT_COLUMNS` -> count.
    """
    valid = status.notna().to_numpy()
    case = (status == 1).fillna(False).to_numpy(dtype=bool)
    car = carrier.to_numpy(dtype=bool) & valid
    non = noncarrier.to_numpy(dtype=bool) & valid
    n_car, n_non = int(car.sum()), int(non.sum())
    car_cases, non_cases = int((car & case).sum()), int((non & case).sum())
    return {
        N_SAMPLES: n_car + n_non, N_CASES: car_cases + non_cases,
        N_CARRIERS: n_car, N_CARRIER_CASES: car_cases,
        N_NONCARRIERS: n_non, N_NONCARRIER_CASES: non_cases,
    }


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def counts_table(
    events: pd.DataFrame, carriers: pd.DataFrame,
    genotype_categories: Sequence[str] = (),
) -> pd.DataFrame:
    """Samples, cases, carriers and their cases per category and outcome.

    Parameters
    ----------
    events : `pd.DataFrame`
        Outcome statuses of the population (output of `read_events`,
        restricted to the samples file and the outcomes), indexed by
        ``person_id``.
    carriers : `pd.DataFrame`
        Allele counts per category (output of `read_carriers`, selected
        columns); persons outside ``events`` are ignored.
    genotype_categories : `Sequence` [`str`], optional, default: ``()``
        Columns of ``carriers`` holding one variant: each also gets a
        ``_het`` (count 1) and a ``_hom`` (count 2) row per outcome, with
        only `N_CARRIERS` and `N_CARRIER_CASES` (others NA).

    Returns
    -------
    table : `pd.DataFrame`
        `OUT_COLUMNS`, unmasked (nullable integers); per category
        (carriers order) its outcomes (events order), then the genotype
        rows of that category.

    Raises
    ------
    CarrierEventsError
        If a genotype category has an allele count above 2.
    """
    counts = carriers.reindex(events.index, fill_value=0)
    rows: list[dict[str, object]] = []
    for category in counts.columns:
        values = counts[category]
        for outcome in events.columns:
            rows.append({CATEGORY_COL: category, OUTCOME_COL: outcome,
                         **outcome_counts(events[outcome], values >= 1,
                                          values == 0)})
        if category not in genotype_categories:
            continue
        if (values > max(GENOTYPE_COUNTS.values())).any():
            raise CarrierEventsError(
                f"{category}: allele count above 2, so not one variant")
        for genotype, n_alleles in GENOTYPE_COUNTS.items():
            for outcome in events.columns:
                full = outcome_counts(events[outcome], values == n_alleles,
                                      values == 0)
                rows.append({
                    CATEGORY_COL: genotype_label(category, genotype),
                    OUTCOME_COL: outcome,
                    N_CARRIERS: full[N_CARRIERS],
                    N_CARRIER_CASES: full[N_CARRIER_CASES],
                })
    table = pd.DataFrame(rows, columns=list(OUT_COLUMNS))
    table[list(COUNT_COLUMNS)] = table[list(COUNT_COLUMNS)].astype("Int64")
    return table


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING

def _small(n: int, min_count: int) -> bool:
    """Whether a count is 1 to min_count - 1 (0 is not small)."""
    return 0 < n < min_count


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _cell(n: int, hide: bool, min_count: int) -> str:
    """A masked count: primary if small, else secondary if hidden."""
    if _small(n, min_count):
        return f"<{min_count}"
    return SECONDARY_LABEL if hide and n > 0 else str(n)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _mask_category_row(
    row: dict[str, int], min_count: int,
) -> tuple[dict[str, str], bool, bool]:
    """Mask a category row; also return whether it hides carriers/cases.

    The 2 x 2 cells are carrier cases / controls and non-carrier cases /
    controls; the totals ``n_samples`` and ``n_cases`` are always shown
    (primary masking only).
    """
    car_ctrl = row[N_CARRIERS] - row[N_CARRIER_CASES]
    non_ctrl = row[N_NONCARRIERS] - row[N_NONCARRIER_CASES]
    hide_cases = any(_small(n, min_count) for n in (
        row[N_CARRIER_CASES], car_ctrl, row[N_NONCARRIER_CASES], non_ctrl))
    hide_people = any(_small(row[col], min_count)
                      for col in (N_CARRIERS, N_NONCARRIERS))
    masked = {
        N_SAMPLES: mask_count(row[N_SAMPLES], min_count),
        N_CASES: mask_count(row[N_CASES], min_count),
        N_CARRIERS: _cell(row[N_CARRIERS], hide_people, min_count),
        N_CARRIER_CASES: _cell(row[N_CARRIER_CASES], hide_cases, min_count),
        N_NONCARRIERS: _cell(row[N_NONCARRIERS], hide_people, min_count),
        N_NONCARRIER_CASES: _cell(row[N_NONCARRIER_CASES], hide_cases,
                                  min_count),
    }
    return masked, hide_people, hide_cases


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _mask_genotype_rows(
    het: dict[str, int], hom: dict[str, int], hide_people: bool,
    hide_cases: bool, min_count: int,
) -> tuple[dict[str, str], dict[str, str]]:
    """Mask the het and hom rows of one per-variant category and outcome.

    het + hom = the category's carriers (and carrier cases): both rows
    hide their carriers if one of them is small or the category row hides
    its carriers, and their cases if any het / hom case or control is
    small or the category row hides its carrier cases.
    """
    hide_n = hide_people or any(_small(row[N_CARRIERS], min_count)
                                for row in (het, hom))
    cells = [row[N_CARRIER_CASES] for row in (het, hom)]
    cells += [row[N_CARRIERS] - row[N_CARRIER_CASES] for row in (het, hom)]
    hide_c = hide_cases or any(_small(n, min_count) for n in cells)
    out = []
    for row in (het, hom):
        masked = dict.fromkeys(COUNT_COLUMNS, "")
        masked[N_CARRIERS] = _cell(row[N_CARRIERS], hide_n, min_count)
        masked[N_CARRIER_CASES] = _cell(row[N_CARRIER_CASES], hide_c,
                                        min_count)
        out.append(masked)
    return out[0], out[1]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _sources_of(category: str) -> tuple[str, frozenset[str]]:
    """Gene and source set of ``<GENE>_<src>[_<src>...]``."""
    gene, _, sources = category.partition("_")
    return gene, frozenset(sources.split("_"))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def event_system(
    table: pd.DataFrame, genotype_categories: Sequence[str] = (),
) -> CountSystem:
    """Counts of a `counts_table` and the relations between them.

    Parameters
    ----------
    table : `pd.DataFrame`
        Output of `counts_table` (every category of the run).
    genotype_categories : `Sequence` [`str`], optional, default: ``()``
        The per-variant categories (their het and hom rows follow them).

    Returns
    -------
    system : `CountSystem`
        Keys ``(category, outcome, column)``. Per row: samples = carriers
        + non-carriers, cases = carrier + non-carrier cases, controls
        (implicit) = carriers - cases; per outcome every category has the
        same samples and cases; a category holds the categories of the
        same gene whose sources it contains; per-variant carriers (and
        cases) = het + hom.
    """
    system = CountSystem()
    rows = table.to_dict("records")
    outcomes: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        cat, out = row[CATEGORY_COL], row[OUTCOME_COL]
        for col in COUNT_COLUMNS:
            if pd.notna(row[col]):
                system.add((cat, out, col), int(row[col]))
        if pd.isna(row[N_SAMPLES]):
            continue
        outcomes.setdefault(out, []).append((cat, out))
        system.sum_of((cat, out, N_SAMPLES), [(cat, out, N_CARRIERS),
                                              (cat, out, N_NONCARRIERS)])
        system.sum_of((cat, out, N_CASES), [(cat, out, N_CARRIER_CASES),
                                            (cat, out, N_NONCARRIER_CASES)])
        for people, cases in ((N_CARRIERS, N_CARRIER_CASES),
                              (N_NONCARRIERS, N_NONCARRIER_CASES)):
            system.contains((cat, out, people), (cat, out, cases),
                            (cat, out, f"{people}_controls"))
    for keys in outcomes.values():
        first = keys[0]
        for other in keys[1:]:
            for col in (N_SAMPLES, N_CASES):
                system.sum_of((*other, col), [(*first, col)])
        by_gene: dict[str, list[tuple[str, frozenset[str]]]] = {}
        for cat, _ in keys:
            gene, sources = _sources_of(cat)
            by_gene.setdefault(gene, []).append((cat, sources))
        for cats in by_gene.values():
            for big, big_set in cats:
                for small, small_set in cats:
                    if small_set < big_set:
                        _contains(system, big, small, keys[0][1])
    for cat in genotype_categories:
        for out in {o for c, o in (k for ks in outcomes.values()
                                   for k in ks) if c == cat}:
            for col in (N_CARRIERS, N_CARRIER_CASES):
                system.sum_of((cat, out, col), [
                    (genotype_label(cat, g), out, col) for g in (HET, HOM)
                ])
    return system


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _contains(
    system: CountSystem, big: str, small: str, outcome: str
) -> None:
    """Category ``big`` holds ``small`` (one outcome): add the relations."""
    for col in (N_CARRIERS, N_CARRIER_CASES):
        system.contains((big, outcome, col), (small, outcome, col),
                        (big, small, outcome, col))
    system.contains((small, outcome, N_NONCARRIERS),
                    (big, outcome, N_NONCARRIERS),
                    (small, big, outcome, N_NONCARRIERS))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_table(
    table: pd.DataFrame, min_count: int = MIN_COUNT,
    genotype_categories: Sequence[str] = (),
) -> pd.DataFrame:
    """Mask a `counts_table` with upper limits (see module docs).

    Parameters
    ----------
    table : `pd.DataFrame`
        Output of `counts_table`; mask every category of the run, then
        keep rows (`mask_table` labels do not depend on that choice).
    min_count : `int`, optional, default: `MIN_COUNT`
        Counts 1 to ``min_count - 1`` are hidden (the policy: 20).
    genotype_categories : `Sequence` [`str`], optional, default: ``()``
        The per-variant categories of ``table``.

    Returns
    -------
    masked : `pd.DataFrame`
        `OUT_COLUMNS`, all text, same row order; genotype rows have
        empty cells for the columns they do not hold.
    """

    def counts(category: str, outcome: str) -> dict[str, int]:
        """The unmasked counts of one row (NA as 0)."""
        row = indexed.loc[(category, outcome)]
        return {col: int(row[col]) if pd.notna(row[col]) else 0
                for col in COUNT_COLUMNS}

    indexed = table.set_index([CATEGORY_COL, OUTCOME_COL])
    genotype_rows = {genotype_label(cat, gen)
                     for cat in genotype_categories
                     for gen in GENOTYPE_COUNTS}
    seed: list[tuple[str, str, str]] = []
    hidden: dict[tuple[str, str], tuple[bool, bool]] = {}
    for category, outcome in indexed.index:
        if category in genotype_rows:
            continue
        cells, hide_people, hide_cases = _mask_category_row(
            counts(category, outcome), min_count)
        hidden[(category, outcome)] = (hide_people, hide_cases)
        seed += [(category, outcome, c) for c, v in cells.items()
                 if v == SECONDARY_LABEL]
    for category in genotype_categories:
        for outcome in indexed.loc[category].index:
            labels = [genotype_label(category, g) for g in (HET, HOM)]
            rows = _mask_genotype_rows(
                counts(labels[0], outcome), counts(labels[1], outcome),
                *hidden[(category, outcome)], min_count)
            for label, cells in zip(labels, rows, strict=True):
                seed += [(label, outcome, c) for c, v in cells.items()
                         if v == SECONDARY_LABEL]
    labels = mask_counts(event_system(table, genotype_categories), seed,
                         min_count)
    out = table.astype(object).copy()
    for i, row in table.iterrows():
        for col in COUNT_COLUMNS:
            if pd.isna(row[col]):
                out.at[i, col] = ""
                continue
            key = (row[CATEGORY_COL], row[OUTCOME_COL], col)
            out.at[i, col] = labels.get(key, str(int(row[col])))
    return out[list(OUT_COLUMNS)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def samples_table(
    samples_path: str, n_wgs: int, n_events: int, n_population: int,
    min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """One-row table of the sample totals behind the counts.

    Parameters
    ----------
    samples_path : `str`
        The ``--samples`` file (local or ``gs://``); only its file name is
        written.
    n_wgs : `int`
        Rows of the samples file (WGS samples of the release).
    n_events : `int`
        Persons in the events file.
    n_population : `int`
        Events persons in the samples file.
    min_count : `int`, optional, default: `MIN_COUNT`
        Smallest total allowed out of the workspace.

    Returns
    -------
    table : `pd.DataFrame`
        `SAMPLES_COLUMNS`, one row.

    Raises
    ------
    CarrierEventsError
        If a total is below ``min_count``.
    """
    totals = {N_WGS_SAMPLES: n_wgs, N_EVENTS: n_events,
              N_POPULATION: n_population}
    small = [name for name, n in totals.items() if n < min_count]
    if small:
        raise CarrierEventsError(
            f"sample totals below {min_count}: {', '.join(small)}")
    row = {SAMPLES_FILE_COL: samples_path.rstrip("/").rsplit("/", 1)[-1],
           **totals}
    return pd.DataFrame([row], columns=list(SAMPLES_COLUMNS))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="AoU samples and cases by carrier status per outcome "
        "(masked).")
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
        help="report prefix: <prefix>_counts.tsv (masked), "
        "<prefix>_samples.tsv (totals) and <prefix>_counts_raw.tsv "
        "(workspace only)")
    add("--outcome", nargs="+",
        help="outcomes to keep (default: the AoU outcomes of "
        "project_constants.CarrierOutcome.OUTCOMES)")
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
    if not args.outcome:
        args.outcome = [aou for _, aou in CarrierOutcome.OUTCOMES.values()]
    args.counts_path = f"{args.out_prefix}_counts.tsv"
    args.raw_path = f"{args.out_prefix}_counts_raw.tsv"
    args.samples_path = f"{args.out_prefix}_samples.tsv"
    for path in (args.counts_path, args.raw_path, args.samples_path):
        if not args.force and exists(path):
            parser.error(f"output exists (use --force): {path}")
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Read the inputs, count and write the raw and masked tables."""
    events = read_events(args.events)
    outcomes = select_outcomes(list(events.columns), args.outcome)
    carriers = read_carriers(args.carriers)
    categories = select_categories(list(carriers.columns),
                                   CarrierOutcome.SOURCES)
    genotypes = select_genotype_categories(list(carriers.columns))
    _LOG.info("sources (project_constants.CarrierOutcome.SOURCES): %s",
              ", ".join(CarrierOutcome.SOURCES))
    _LOG.info("per-variant categories (het and hom rows added): %s",
              ", ".join(genotypes) or "none")
    _LOG.info("outcomes: %s", ", ".join(outcomes))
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
    # mask every category of the run, then keep the selected ones: a
    # cell then does not depend on CarrierOutcome.SOURCES
    raw = counts_table(pop, carriers, genotypes)
    masked = mask_table(raw, args.min_count, genotypes)
    kept = raw[CATEGORY_COL].isin(
        set(columns) | {genotype_label(c, g) for c in genotypes
                        for g in GENOTYPE_COUNTS}).to_numpy()
    write_table(raw[kept], args.raw_path)
    write_table(masked[kept], args.counts_path)
    write_table(samples_table(args.samples, len(wgs), len(events),
                              len(pop), args.min_count),
                args.samples_path)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
