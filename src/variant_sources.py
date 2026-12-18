#!/usr/bin/env python3
"""Rules for the variant sources and the gene list.

The choices are in `project_constants.Sources`; this module applies the
rules, so a change of `EXTRACT` or `ANALYSE` needs no change of code:

- `ANALYSE` missing or empty: the same as `EXTRACT`;
- a source in `ANALYSE` that is not in `EXTRACT`: error;
- GoF is never combined with another source.

Only needs the standard library and `project_constants`, so it can be
imported in every environment. The same file is used in lipid_adem,
rv_gen and arrhythmarvel: change it in all three.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import csv
from collections.abc import Sequence
from itertools import combinations
from pathlib import Path

from project_constants import Sources

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

# every source the annotation can make
KNOWN_SOURCES: tuple[str, ...] = ("clinvar", "ptv", "am", "gof")
# `source` label of the annotated list (var_annot) -> source name; var_annot
# runs the PTV source as its `vep` step and labels it with the VEP set name
SOURCE_LABELS: dict[str, str] = {
    "ClinVar": "clinvar",
    "PTV": "ptv",
    "AM": "am",
    "GoF": "gof",
}
# sources that are only analysed alone
NEVER_COMBINED: frozenset[str] = frozenset({"gof"})
# gene list columns every project has; `mechanism`, `phenotype` and other
# columns may follow
GENE_LIST_COLUMNS: tuple[str, ...] = (
    "gene",
    "chr",
    "start",
    "end",
    "ensemblid",
    "uniprot",
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS


class SourceError(ValueError):
    """`Sources.EXTRACT` or `Sources.ANALYSE` cannot be used."""


class GeneListError(ValueError):
    """The gene list does not have the shared format."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SOURCES


def _check_sources(
    name: str, sources: Sequence[str], allowed: Sequence[str]
) -> None:
    """Raise `SourceError` if `sources` is not a clean subset of `allowed`.

    Parameters
    ----------
    name : `str`
        Constant name for the message, e.g. ``"Sources.ANALYSE"``.
    sources : `Sequence` [`str`]
        The value of the constant.
    allowed : `Sequence` [`str`]
        Sources that may occur.

    Raises
    ------
    SourceError
        If `sources` is a string, or holds a source twice or a source that
        is not in `allowed`.
    """
    if isinstance(sources, str):
        raise SourceError(
            f"{name} is the text '{sources}', not a tuple; write "
            f"('{sources}',) with a comma"
        )
    unknown = [s for s in sources if s not in allowed]
    if unknown:
        raise SourceError(
            f"{name}: {', '.join(unknown)} not in {', '.join(allowed)}"
        )
    if len(set(sources)) != len(sources):
        raise SourceError(f"{name}: a source occurs twice: {sources}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def resolve_sources(
    extract: Sequence[str], analyse: Sequence[str] | None = None
) -> tuple[str, ...]:
    """Return the sources to analyse.

    Parameters
    ----------
    extract : `Sequence` [`str`]
        Annotated and extracted sources.
    analyse : `Sequence` [`str`] or `None`, optional, default: `None`
        Sources of the later steps; missing or empty means `extract`.

    Returns
    -------
    sources : `tuple` [`str`, ...]
        The sources to analyse, in `extract` order.

    Raises
    ------
    SourceError
        If `extract` is empty or either holds a source it cannot hold.
    """
    if not extract:
        raise SourceError("Sources.EXTRACT is empty")
    _check_sources("Sources.EXTRACT", extract, KNOWN_SOURCES)
    if not analyse:
        return tuple(extract)
    _check_sources("Sources.ANALYSE", analyse, extract)
    return tuple(s for s in extract if s in analyse)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def analyse_sources() -> tuple[str, ...]:
    """Return the sources to analyse, from `project_constants.Sources`.

    Returns
    -------
    sources : `tuple` [`str`, ...]
        See `resolve_sources`; `Sources.ANALYSE` may be left out.

    Raises
    ------
    SourceError
        If the constants break a rule.
    """
    return resolve_sources(Sources.EXTRACT, getattr(Sources, "ANALYSE", None))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def source_groups(sources: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    """Return every group of sources to analyse.

    Parameters
    ----------
    sources : `Sequence` [`str`]
        Output of `analyse_sources`.

    Returns
    -------
    groups : `tuple` [`tuple` [`str`, ...], ...]
        The single sources in the given order, then every combination of
        two or more, without `NEVER_COMBINED`. Names within a group are
        sorted, as in the AoU source sets (``am,ptv``).
    """
    mixable = [s for s in sources if s not in NEVER_COMBINED]
    groups = [(s,) for s in sources]
    for size in range(2, len(mixable) + 1):
        groups += [tuple(sorted(g)) for g in combinations(mixable, size)]
    return tuple(groups)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def group_names() -> tuple[str, ...]:
    """Return the names of the groups to analyse, as aou-aggregate's.

    Returns
    -------
    names : `tuple` [`str`, ...]
        The groups of `analyse_sources`, joined by ``_``: the part after
        ``<GENE>_`` of the AoU categories, e.g. ``"am_ptv"``.

    Raises
    ------
    SourceError
        If the constants break a rule.
    """
    return tuple("_".join(g) for g in source_groups(analyse_sources()))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def label_source(label: str) -> str:
    """Return the source name of a `source` label of the annotated list.

    Parameters
    ----------
    label : `str`
        Value of the `source` column, e.g. ``"PTV"``.

    Returns
    -------
    source : `str`
        The name used in `project_constants.Sources`, e.g. ``"ptv"``.

    Raises
    ------
    SourceError
        If the label is not in `SOURCE_LABELS`.
    """
    try:
        return SOURCE_LABELS[label]
    except KeyError:
        raise SourceError(
            f"unknown source label '{label}'; known: "
            f"{', '.join(SOURCE_LABELS)}"
        ) from None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# GENE LIST


def _row_problem(row: dict[str, str | None]) -> str | None:
    """Return what is wrong with a gene-list row, or `None` if it is fine.

    Parameters
    ----------
    row : `dict` [`str`, `str` or `None`]
        Column name -> value; `None` where the line is too short.

    Returns
    -------
    problem : `str` or `None`
        Short description for the error message.
    """
    for col in ("gene", "chr"):
        if not (row[col] or "").strip():
            return f"no {col}"
    start, end = row["start"] or "", row["end"] or ""
    if not (start.isdecimal() and end.isdecimal()):
        return f"start and end must be whole numbers, got '{start}', '{end}'"
    if int(end) < int(start):
        return f"end {end} is before start {start}"
    return None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def check_gene_list(path: Path) -> None:
    """Check that a gene list has the format shared by the projects.

    Parameters
    ----------
    path : `Path`
        Gene list TSV with at least `GENE_LIST_COLUMNS`; `ensemblid` and
        `uniprot` may be empty, as not every gene has one.

    Raises
    ------
    GeneListError
        If a column is missing, there are no genes, or a row has no gene,
        no chromosome or no usable start and end.
    FileNotFoundError
        If the file does not exist.
    """
    with open(path, encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        header = reader.fieldnames or []
        missing = [c for c in GENE_LIST_COLUMNS if c not in header]
        if missing:
            raise GeneListError(f"{path}: missing: {', '.join(missing)}")
        n_rows = 0
        for row in reader:
            n_rows += 1
            problem = _row_problem(row)
            if problem:
                raise GeneListError(f"{path}, line {reader.line_num}: {problem}")
    if n_rows == 0:
        raise GeneListError(f"{path}: no genes")
