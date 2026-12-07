#!/usr/bin/env python3
"""
QC of the AoU condition/death phenotypes and the events file.

Inputs (``aou-phenotype``): ``<run>.conditions.tsv.gz`` (cases, first
date per person and phenotype) and ``<run>.persons.tsv.gz`` (whole CDR).

Outputs:

- reports without ``person_id`` (counts 1-19 as ``<20``, quantiles of
  groups under 20 empty): ``<prefix>_qc.tsv`` (per phenotype: rows by QC
  status, n_dates spread), ``<prefix>_outcomes.tsv`` (per outcome:
  counts by reason, age quantiles), ``<prefix>_overlap.tsv`` (persons
  valid for both phenotypes of a pair);
- ``--events-out`` (person-level, keep in the bucket): wide, or long
  with ``--long``.

Rules (constants below):

- population: ``has_ehr_data``; FH phenotypes left out; time scale age,
  birth date 1 July of ``year_of_birth``;
- a row is invalid if its date is missing, before the birth year, after
  ``--cdr-cutoff`` or over ``DEATH_GRACE_DAYS`` after death; dates
  before 1980 are only flagged;
- case: a valid component row (combined: earliest date); excluded
  (status empty): only invalid component rows, any row in a
  ``CONTROL_EXCLUSIONS`` phenotype, or no follow-up; control: exit =
  min(``ehr_last_date``, death, cutoff), the cutoff for death outcomes.

Runs on Workbench with pandas only (``gs://`` paths need ``gcsfs``).
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import itertools
import logging
import os
import re
import sys
from collections import namedtuple
from collections.abc import Iterable
from datetime import date
from pathlib import Path

import pandas as pd

try:  # only needed for gs:// paths (Workbench)
    import fsspec
except ImportError:  # pragma: no cover
    fsspec = None

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "aou_events"
_LOG = logging.getLogger(PROG_NAME)
# input columns -> dtype (aou-phenotype output contract)
_COND_DTYPES: dict[str, str] = {
    "person_id": "int64", "phenotype": "object", "first_date": "object",
    "n_records": "Int64", "n_dates": "Int64",
}
_PERSON_DTYPES: dict[str, str] = {
    "person_id": "int64", "has_ehr_data": "object",
    "sex_at_birth": "object", "year_of_birth": "Int64",
    "ehr_last_date": "object",
}
_LONG_COLUMNS = ("person_id", "outcome", "status", "date", "age", "early")
_DATE_FORMAT = "%Y-%m-%d"
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
MIN_COUNT = 20  # AoU dissemination policy: no counts 1-19
QUANTILES: tuple[float, ...] = (0.05, 0.25, 0.5, 0.75, 0.95)
# survey-based family history: the date is the survey date
EXCLUDED_PHENOTYPES = frozenset({"AD_FH", "DEM_ALL_FH"})
DEATH_PHENOTYPE = "DEATH_ALL"  # its first_date is the death date
# controls censored at the cutoff; no after-death check on their rows
DEATH_OUTCOMES = frozenset({"DEATH_ALL", "CV_DEATH"})
# combined outcome -> components; the earliest component date wins
COMBINED: dict[str, tuple[str, ...]] = {
    "MI_BROAD": ("MI", "MI_HIST"),
    "STROKE_BROAD": ("ISCH_STROKE", "ISCH_STROKE_HIST"),
    "MACE": ("MI", "ISCH_STROKE"),
}
# outcome -> phenotypes whose persons are not controls. PROPOSAL.
CONTROL_EXCLUSIONS: dict[str, tuple[str, ...]] = {
    "MI": ("MI_HIST", "MI_T2"),
    "MI_BROAD": ("MI_T2",),
    "ISCH_STROKE": ("ISCH_STROKE_HIST",),
    "MACE": ("MI_HIST", "MI_T2", "ISCH_STROKE_HIST"),
    "CHD": ("MI_T2",),
    "AD": ("DEM_ALL",),
    "DEM_FTD": ("DEM_ALL",),
    "DEM_VASC": ("DEM_ALL",),
}
EARLIEST_PLAUSIBLE = pd.Timestamp("1980-01-01")  # flag only
DEATH_GRACE_DAYS = 30
DAYS_PER_YEAR = 365.25
# row QC status, highest priority first
NO_EHR, BAD_DATE, BEFORE_BIRTH = "no_ehr", "bad_date", "before_birth"
AFTER_CUTOFF, AFTER_DEATH, VALID = "after_cutoff", "after_death", "valid"
_QC_STATUSES = (NO_EHR, BAD_DATE, BEFORE_BIRTH, AFTER_CUTOFF, AFTER_DEATH,
                VALID)
# outcome reason per person
CASE, CONTROL, CASE_QC = "case", "control", "case_qc"
CONTROL_EXCLUDED, NO_FOLLOW_UP = "control_excluded", "no_follow_up"
_REASONS = (CASE, CONTROL, CASE_QC, CONTROL_EXCLUDED, NO_FOLLOW_UP)
Outcome = namedtuple("Outcome", ["name", "components", "exclude", "is_death"])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS

class EventsError(Exception):
    """A domain error: bad input or inconsistent outcome rules."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING

def _read_tsv(
    path: str | Path, dtypes: dict[str, str], na_columns: Iterable[str],
) -> pd.DataFrame:
    """Read the dtypes columns of a TSV; empty is NA in na_columns only.

    Raises
    ------
    EventsError
        If a column is missing.
    """
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    missing = [col for col in dtypes if col not in header]
    if missing:
        raise EventsError(f"{path}: missing column(s) {', '.join(missing)}")
    data = pd.read_csv(
        path, sep="\t", usecols=list(dtypes), dtype=dtypes,
        keep_default_na=False, na_values={col: [""] for col in na_columns},
    )
    _LOG.info("read %d rows from %s", len(data), path)
    return data


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_conditions(path: str | Path) -> pd.DataFrame:
    """Read an aou-phenotype conditions file without the FH phenotypes.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL.

    Returns
    -------
    data : `pd.DataFrame`
        ``person_id, phenotype, first_date (text), n_records, n_dates``.
    """
    data = _read_tsv(path, _COND_DTYPES, ["first_date"])
    left_out = data["phenotype"].isin(EXCLUDED_PHENOTYPES)
    _LOG.info("left out %d FH rows", int(left_out.sum()))
    return data.loc[~left_out].reset_index(drop=True)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_persons(path: str | Path) -> pd.DataFrame:
    """Read the columns needed from an aou-phenotype persons file.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL.

    Returns
    -------
    data : `pd.DataFrame`
        ``person_id, has_ehr_data, sex_at_birth, year_of_birth,
        ehr_last_date (text)``.
    """
    return _read_tsv(path, _PERSON_DTYPES, ["year_of_birth", "ehr_last_date"])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def truthy(values: pd.Series) -> pd.Series:
    """Read ``has_ehr_data`` (bool, 0/1, True/False text) as bool.

    Parameters
    ----------
    values : `pd.Series`
        The raw column.

    Returns
    -------
    flags : `pd.Series`
        Plain bool; missing is False.
    """
    if pd.api.types.is_bool_dtype(values) or pd.api.types.is_numeric_dtype(
        values
    ):
        return values.fillna(0).astype(bool)
    text = values.fillna("").astype(str).str.strip().str.lower()
    return text.isin(("1", "true", "t", "yes"))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _to_dates(values: pd.Series) -> pd.Series:
    """Parse ISO date text; anything else becomes NaT."""
    return pd.to_datetime(values, format=_DATE_FORMAT, errors="coerce")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _year_dates(years: pd.Series, month_day: str) -> pd.Series:
    """Return the date month_day (MM-DD) of each year; NA -> NaT."""
    text = years.astype("Int64").astype("string") + f"-{month_day}"
    return _to_dates(text.astype("object"))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def population(persons: pd.DataFrame) -> pd.DataFrame:
    """Return the analysis population: persons with EHR data.

    Parameters
    ----------
    persons : `pd.DataFrame`
        Output of `read_persons`.

    Returns
    -------
    pop : `pd.DataFrame`
        Indexed by sorted ``person_id``: ``sex_at_birth,
        year_of_birth, birth_date`` (1 July) ``, ehr_last_date``.

    Raises
    ------
    EventsError
        If a person_id occurs twice.
    """
    if persons["person_id"].duplicated().any():
        raise EventsError("persons file: duplicated person_id")
    pop = persons.loc[truthy(persons["has_ehr_data"])].copy()
    pop["birth_date"] = _year_dates(pop["year_of_birth"], "07-01")
    pop["ehr_last_date"] = _to_dates(pop["ehr_last_date"])
    _LOG.info("population (has_ehr_data): %d of %d", len(pop), len(persons))
    return pop.set_index("person_id").sort_index().loc[
        :, ["sex_at_birth", "year_of_birth", "birth_date", "ehr_last_date"]]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# QC AND OUTCOMES

def age_years(dates: pd.Series, birth: pd.Series) -> pd.Series:
    """Age at dates: days / 365.25, 2 decimals, at least 0; NaT -> NaN.

    Parameters
    ----------
    dates, birth : `pd.Series`
        Aligned Timestamps.

    Returns
    -------
    age : `pd.Series`
        Float ages.
    """
    days = (dates - birth).dt.days
    return (days / DAYS_PER_YEAR).clip(lower=0).round(2)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def qc_conditions(
    conditions: pd.DataFrame, pop: pd.DataFrame, cutoff: pd.Timestamp,
    grace_days: int = DEATH_GRACE_DAYS,
) -> pd.DataFrame:
    """Give each condition row a QC status and the before-1980 flag.

    Parameters
    ----------
    conditions : `pd.DataFrame`
        Output of `read_conditions`.
    pop : `pd.DataFrame`
        Output of `population`.
    cutoff : `pd.Timestamp`
        CDR cutoff; later dates are invalid.
    grace_days : `int`, optional, default: `DEATH_GRACE_DAYS`
        Days after death that a date is still valid.

    Returns
    -------
    qc : `pd.DataFrame`
        ``person_id, phenotype, date, n_dates, qc, before_1980`` in input
        order; ``qc`` is the first status of `_QC_STATUSES` that applies;
        ``before_1980`` is True for valid rows only.
    """
    out = conditions.loc[:, ["person_id", "phenotype"]].copy()
    out["date"] = _to_dates(conditions["first_date"])
    out["n_dates"] = conditions["n_dates"]
    birth_start = _year_dates(
        out["person_id"].map(pop["year_of_birth"]), "01-01")
    status = pd.Series(VALID, index=out.index, dtype="object")
    # assign from the lowest priority up, so the first rule wins
    status[out["date"] > cutoff] = AFTER_CUTOFF
    status[out["date"] < birth_start] = BEFORE_BIRTH
    status[out["date"].isna()] = BAD_DATE
    status[~out["person_id"].isin(pop.index)] = NO_EHR
    is_death = (out["phenotype"] == DEATH_PHENOTYPE) & (status == VALID)
    deaths = out.loc[is_death].groupby("person_id")["date"].min()
    limit = out["person_id"].map(deaths) + pd.Timedelta(days=grace_days)
    status[(status == VALID) & ~out["phenotype"].isin(DEATH_OUTCOMES)
           & (out["date"] > limit)] = AFTER_DEATH
    out["qc"] = status
    out["before_1980"] = (status == VALID) & (
        out["date"] < EARLIEST_PLAUSIBLE)
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def death_dates(qc: pd.DataFrame) -> pd.Series:
    """Death date per person (``person_id`` index), valid DEATH_ALL rows.

    Parameters
    ----------
    qc : `pd.DataFrame`
        Output of `qc_conditions`.

    Returns
    -------
    deaths : `pd.Series`
        Timestamps named ``death_date``.
    """
    rows = qc[(qc["phenotype"] == DEATH_PHENOTYPE) & (qc["qc"] == VALID)]
    return rows.groupby("person_id")["date"].min().rename("death_date")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def censor_dates(
    pop: pd.DataFrame, deaths: pd.Series, cutoff: pd.Timestamp,
) -> pd.Series:
    """Censor date: min(ehr_last_date, death, cutoff); NaT without EHR end.

    Parameters
    ----------
    pop, deaths : `pd.DataFrame`, `pd.Series`
        Outputs of `population` and `death_dates`.
    cutoff : `pd.Timestamp`
        CDR cutoff.

    Returns
    -------
    censor : `pd.Series`
        Indexed like pop, named ``censor_date``.
    """
    last = pop["ehr_last_date"]
    censor = last.where(last.isna() | (last <= cutoff), cutoff)
    death = deaths.reindex(pop.index)
    censor = censor.where(death.isna() | (censor <= death), death)
    return censor.where(last.notna()).rename("censor_date")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def outcome_rules(
    phenotypes: Iterable[str],
    combined: dict[str, tuple[str, ...]] | None = None,
    exclusions: dict[str, tuple[str, ...]] | None = None,
) -> list[Outcome]:
    """Each phenotype (sorted), then the combined outcomes.

    Parameters
    ----------
    phenotypes : `Iterable` [`str`]
        Phenotypes in the conditions file.
    combined : `dict`, optional, default: `COMBINED`
        Combined outcome -> component phenotypes.
    exclusions : `dict`, optional, default: `CONTROL_EXCLUSIONS`
        Outcome -> phenotypes whose persons are not controls; those not
        in the file are dropped with a warning.

    Returns
    -------
    rules : `list` [`Outcome`]
        ``is_death`` marks the `DEATH_OUTCOMES`.

    Raises
    ------
    EventsError
        If a combined component is absent or a combined name is taken.
    """
    combined = COMBINED if combined is None else combined
    exclusions = CONTROL_EXCLUSIONS if exclusions is None else exclusions
    present = sorted(set(phenotypes))
    outcomes = [(name, (name,)) for name in present]
    for name, components in combined.items():
        missing = [comp for comp in components if comp not in present]
        if missing or name in present:
            raise EventsError(
                f"combined outcome {name}: name is a phenotype or "
                f"component(s) not in the file: {', '.join(missing)}")
        outcomes.append((name, tuple(components)))
    rules = []
    for name, components in outcomes:
        wanted = exclusions.get(name, ())
        absent = [phe for phe in wanted if phe not in present]
        if absent:
            _LOG.warning("%s: exclusion(s) not in the file, ignored: %s",
                         name, ", ".join(absent))
        exclude = tuple(phe for phe in wanted if phe in present)
        rules.append(
            Outcome(name, components, exclude, name in DEATH_OUTCOMES))
    return rules


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _build_outcome(
    rule: Outcome, qc_pop: pd.DataFrame, pop: pd.DataFrame,
    censor: pd.Series, cutoff: pd.Timestamp,
) -> pd.DataFrame:
    """Status, exit date, age, early flag and reason for one outcome."""
    comp = qc_pop[qc_pop["phenotype"].isin(rule.components)]
    valid = comp[comp["qc"] == VALID].groupby("person_id")["date"].min()
    idx = pop.index
    exit_control = pd.Series(cutoff, index=idx) if rule.is_death else censor
    reason = pd.Series(CONTROL, index=idx, dtype="object")
    # assign from the lowest priority up, so the strongest reason wins
    reason[exit_control.isna()] = NO_FOLLOW_UP
    reason[idx.isin(qc_pop.loc[qc_pop["phenotype"].isin(rule.exclude),
                               "person_id"])] = CONTROL_EXCLUDED
    reason[idx.isin(comp.loc[comp["qc"] != VALID, "person_id"])] = CASE_QC
    reason[idx.isin(valid.index)] = CASE
    is_case, is_control = reason == CASE, reason == CONTROL
    when = valid.reindex(idx).where(is_case, exit_control.where(is_control))
    status = pd.Series(pd.NA, index=idx, dtype="Int8")
    status[is_case], status[is_control] = 1, 0
    early = pd.Series(pd.NA, index=idx, dtype="Int8")
    early[is_case] = (when[is_case] < EARLIEST_PLAUSIBLE).astype("int8")
    return pd.DataFrame({
        "status": status, "date": when,
        "age": age_years(when, pop["birth_date"]), "early": early,
        "reason": reason,
    })


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def build_outcomes(
    qc: pd.DataFrame, pop: pd.DataFrame, censor: pd.Series,
    cutoff: pd.Timestamp, rules: list[Outcome],
) -> dict[str, pd.DataFrame]:
    """Build every outcome for every population person.

    Parameters
    ----------
    qc, pop, censor
        Outputs of `qc_conditions`, `population` and `censor_dates`.
    cutoff : `pd.Timestamp`
        CDR cutoff (exit date of death-outcome controls).
    rules : `list` [`Outcome`]
        Output of `outcome_rules`.

    Returns
    -------
    outcomes : `dict` [`str`, `pd.DataFrame`]
        Name -> frame indexed like pop: ``status`` (1 case, 0 control,
        NA excluded), ``date`` and ``age`` at exit, ``early`` (cases: 1
        if before 1980) and ``reason`` (one of `_REASONS`).
    """
    qc_pop = qc[qc["qc"] != NO_EHR]
    return {rule.name: _build_outcome(rule, qc_pop, pop, censor, cutoff)
            for rule in rules}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# EVENTS FILE

def _iso(dates: pd.Series) -> pd.Series:
    """Format Timestamps as YYYY-MM-DD; NaT stays missing."""
    return dates.dt.strftime(_DATE_FORMAT)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def wide_table(
    pop: pd.DataFrame, deaths: pd.Series, censor: pd.Series,
    outcomes: dict[str, pd.DataFrame],
) -> pd.DataFrame:
    """One row per person: person columns, then 4 columns per outcome.

    Parameters
    ----------
    pop, deaths, censor, outcomes
        Outputs of `population`, `death_dates`, `censor_dates` and
        `build_outcomes`.

    Returns
    -------
    table : `pd.DataFrame`
        ``person_id, sex_at_birth, year_of_birth, death_date,
        censor_date``, then ``<O>_status, <O>_date, <O>_age, <O>_early``.
    """
    columns = {
        "sex_at_birth": pop["sex_at_birth"],
        "year_of_birth": pop["year_of_birth"],
        "death_date": _iso(deaths.reindex(pop.index)),
        "censor_date": _iso(censor),
    }
    for name, frame in outcomes.items():
        columns[f"{name}_status"] = frame["status"]
        columns[f"{name}_date"] = _iso(frame["date"])
        columns[f"{name}_age"] = frame["age"]
        columns[f"{name}_early"] = frame["early"]
    return pd.DataFrame(columns, index=pop.index).rename_axis(
        "person_id").reset_index()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def long_table(outcomes: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """One row per outcome and person (outcome order, then person_id).

    Parameters
    ----------
    outcomes : `dict` [`str`, `pd.DataFrame`]
        Output of `build_outcomes`.

    Returns
    -------
    table : `pd.DataFrame`
        Columns `_LONG_COLUMNS`.
    """
    parts = [
        frame.assign(date=_iso(frame["date"]), outcome=name)
        .rename_axis("person_id").reset_index()
        for name, frame in outcomes.items()
    ]
    return pd.concat(parts, ignore_index=True).loc[:, list(_LONG_COLUMNS)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# REPORT TABLES

def mask_count(n: int, min_count: int = MIN_COUNT) -> str:
    """Return n as text; 1 to min_count - 1 becomes ``<min_count``."""
    n = int(n)
    return f"<{min_count}" if 0 < n < min_count else str(n)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _quantile_cells(
    values: pd.Series, min_count: int, suffix: str,
) -> dict[str, str]:
    """Quantiles as text (``p50<suffix>``); empty under min_count values."""
    names = [f"p{round(q * 100):02d}{suffix}" for q in QUANTILES]
    values = values.dropna()
    if values.empty or len(values) < min_count:
        return dict.fromkeys(names, "")
    got = values.quantile(list(QUANTILES))
    return {name: f"{val:.6g}" for name, val in zip(names, got)}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def qc_table(qc: pd.DataFrame, min_count: int = MIN_COUNT) -> pd.DataFrame:
    """Per phenotype: rows by QC status, flag, n_dates of valid rows.

    Parameters
    ----------
    qc : `pd.DataFrame`
        Output of `qc_conditions`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        Sorted by phenotype: ``n_persons``, ``n_<status>``,
        ``n_before_1980``, ``n_dates_1``, ``n_dates_2``,
        ``n_dates_ge3``; all text.
    """
    rows = []
    for phenotype, group in qc.groupby("phenotype", sort=True):
        dates = group.loc[group["qc"] == VALID, "n_dates"]
        counts = {"n_persons": group["person_id"].nunique()}
        counts.update({f"n_{status}": (group["qc"] == status).sum()
                       for status in _QC_STATUSES})
        counts.update({
            "n_before_1980": group["before_1980"].sum(),
            "n_dates_1": (dates == 1).sum(), "n_dates_2": (dates == 2).sum(),
            "n_dates_ge3": (dates >= 3).sum(),
        })
        rows.append({"phenotype": phenotype} | {
            key: mask_count(n, min_count) for key, n in counts.items()})
    return pd.DataFrame(rows)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def outcomes_table(
    outcomes: dict[str, pd.DataFrame], rules: list[Outcome],
    min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Per outcome: rules, persons by reason, age quantiles.

    Parameters
    ----------
    outcomes, rules
        Outputs of `build_outcomes` and `outcome_rules`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        Rule order: ``components`` and ``controls_exclude``
        (``;``-joined), ``n_cases``, ``n_controls``, ``n_case_qc``,
        ``n_control_excluded``, ``n_no_follow_up``,
        ``n_cases_before_1980``, then age-at-exit quantiles
        ``p05_case_age`` ... and ``p05_control_age`` ...; all text.
    """
    names = dict(zip(_REASONS, ("n_cases", "n_controls", "n_case_qc",
                                "n_control_excluded", "n_no_follow_up")))
    rows = []
    for rule in rules:
        frame = outcomes[rule.name]
        reason = frame["reason"]
        row = {"outcome": rule.name, "components": ";".join(rule.components),
               "controls_exclude": ";".join(rule.exclude)}
        row.update({col: mask_count((reason == key).sum(), min_count)
                    for key, col in names.items()})
        row["n_cases_before_1980"] = mask_count(
            (frame["early"] == 1).sum(), min_count)
        for key, suffix in ((CASE, "_case_age"), (CONTROL, "_control_age")):
            row.update(_quantile_cells(
                frame.loc[reason == key, "age"], min_count, suffix))
        rows.append(row)
    return pd.DataFrame(rows)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def overlap_table(
    qc: pd.DataFrame, phenotypes: Iterable[str],
    min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Per pair of phenotypes (a < b): persons valid for both.

    Parameters
    ----------
    qc : `pd.DataFrame`
        Output of `qc_conditions`.
    phenotypes : `Iterable` [`str`]
        The phenotypes to pair.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        ``phenotype_a, phenotype_b, n_both`` for every pair; all text.
    """
    valid = qc[qc["qc"] == VALID]
    persons = {phe: set(valid.loc[valid["phenotype"] == phe, "person_id"])
               for phe in sorted(set(phenotypes))}
    rows = [(a, b, mask_count(len(persons[a] & persons[b]), min_count))
            for a, b in itertools.combinations(sorted(persons), 2)]
    return pd.DataFrame(rows, columns=["phenotype_a", "phenotype_b",
                                       "n_both"])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# WRITING

def _exists(path: str) -> bool:
    """Return True if a local path or ``gs://`` object exists."""
    if str(path).startswith("gs://"):
        if fsspec is None:
            raise EventsError(f"{path}: gs:// needs fsspec + gcsfs")
        return fsspec.filesystem("gs").exists(path)
    return Path(path).exists()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_table(table: pd.DataFrame, path: str) -> None:
    """Write a TSV (``.gz`` gzipped); local via temp file + rename.

    A ``gs://`` object is uploaded in one piece by gcsfs.
    """
    if str(path).startswith("gs://"):
        table.to_csv(path, sep="\t", index=False)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f"{target.name}_partial")
    compression = "gzip" if target.suffix == ".gz" else None
    table.to_csv(temp, sep="\t", index=False, compression=compression)
    os.replace(temp, target)
    _LOG.info("wrote %d rows to %s", len(table), target)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _cutoff_type(text: str) -> pd.Timestamp:
    """Parse --cdr-cutoff (YYYY-MM-DD only) for argparse."""
    try:
        if not _ISO_DATE_RE.fullmatch(text):
            raise ValueError(text)
        return pd.Timestamp(date.fromisoformat(text))
    except ValueError as err:
        raise argparse.ArgumentTypeError(
            f"not a YYYY-MM-DD date: {text!r}") from err


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="QC of AoU condition/death phenotypes: masked "
        "reports and an events file (age time scale).")
    add = parser.add_argument
    add("--conditions", required=True,
        help="aou-phenotype <run>.conditions.tsv.gz (local or gs://)")
    add("--persons", required=True,
        help="aou-phenotype <run>.persons.tsv.gz (local or gs://)")
    add("--cdr-cutoff", required=True, type=_cutoff_type,
        help="CDR data cutoff, YYYY-MM-DD: end of follow-up")
    add("--out-prefix", required=True,
        help="report prefix: <prefix>_{qc,outcomes,overlap}.tsv")
    add("--events-out",
        help="person-level events file (.tsv.gz, keep in the bucket)")
    add("--long", action="store_true",
        help="events file long (outcome x person) instead of wide")
    add("--min-count", type=int, default=MIN_COUNT,
        help="mask report counts 1 to N-1 (default: %(default)s)")
    add("--force", action="store_true", help="overwrite existing outputs")
    add("-v", "--verbose", action="store_true", help="debug logging")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse and validate the arguments; refuse to overwrite outputs."""
    args = parser.parse_args(argv)
    if args.min_count < 1:
        parser.error("--min-count must be >= 1")
    if args.long and not args.events_out:
        parser.error("--long needs --events-out")
    args.report_paths = {name: f"{args.out_prefix}_{name}.tsv"
                         for name in ("qc", "outcomes", "overlap")}
    outputs = list(args.report_paths.values()) + (
        [args.events_out] if args.events_out else [])
    existing = [] if args.force else [p for p in outputs if _exists(p)]
    if existing:
        parser.error("output exists (use --force): " + ", ".join(existing))
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Read, QC, build the outcomes and write all outputs."""
    conditions = read_conditions(args.conditions)
    pop = population(read_persons(args.persons))
    cutoff, paths = args.cdr_cutoff, args.report_paths
    min_count = args.min_count
    qc = qc_conditions(conditions, pop, cutoff)
    deaths = death_dates(qc)
    censor = censor_dates(pop, deaths, cutoff)
    phenotypes = sorted(conditions["phenotype"].unique())
    rules = outcome_rules(phenotypes)
    outcomes = build_outcomes(qc, pop, censor, cutoff, rules)
    write_table(qc_table(qc, min_count), paths["qc"])
    write_table(outcomes_table(outcomes, rules, min_count),
                paths["outcomes"])
    write_table(overlap_table(qc, phenotypes, min_count), paths["overlap"])
    if args.events_out:
        table = (long_table(outcomes) if args.long
                 else wide_table(pop, deaths, censor, outcomes))
        write_table(table, args.events_out)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(levelname)s] %(message)s")
    _LOG.info("%s: %s", PROG_NAME, vars(args))
    try:
        run(args)
    except EventsError as err:
        _LOG.error("%s", err)
        sys.exit(1)
    except (BrokenPipeError, KeyboardInterrupt):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        _LOG.warning("interrupted")
        sys.exit(1)


if __name__ == "__main__":
    main()
