"""
Count every study once in `meta_analysis.py`.

One study can report a trait several times: pooled over ancestries and per
ancestry (own runs: `marvel_ukb_MULTI_*` and `marvel_ukb_EUR_*`; GWAS
Catalog: one paper with several accessions). These accessions form one
study family, of which `keep_one_form` keeps one form per variant (or
gene) and outcome.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info, log_warn

import functions
from project_constants import (
    Ancestry,
    ColumnNames,
    FileNames,
    Gwas,
    HarmonisedColumns,
    Marvel,
    MetaColumns,
    OutcomeColumns,
    StudyColumns,
)

_STUDY: str = HarmonisedColumns.STUDY_ACCESSION
_POOLED: str = "pooled"
# `source_db` and cohort key of FinnGen
_FINNGEN: str = "finngen"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def load_catalog_studies(
    path: Path = FileNames.STUDY_DISCOVERY_LOG,
) -> pd.DataFrame:
    """Read family, ancestry form and cohorts of the discovered studies.

    Parameters
    ----------
    path : `Path`, optional, default: `FileNames.STUDY_DISCOVERY_LOG`
        gwas_cat_prep.py output.

    Returns
    -------
    studies : `pd.DataFrame`
        Indexed by study accession: `STUDY_FAMILY` (``<pubmed_id>:<trait>``,
        or the accession without either), `STUDY_FORM` (``pooled`` when
        the sample has more than one ancestry, else its `Ancestry` code)
        and `STUDY_COHORTS` (free text).

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    """
    functions.require_file(path, hint="run gwas_cat_prep.py first")
    log = pd.read_csv(path, sep="\t", dtype=str).fillna("")
    log = log.drop_duplicates(_STUDY).set_index(_STUDY)
    family = [
        ":".join(part for part in functions._cap_slot(record) if part)
        for record in (
            {
                "accession_id": accession,
                "pubmed_id": pubmed_id,
                "disease_trait": trait,
            }
            for accession, pubmed_id, trait in zip(
                log.index,
                log[StudyColumns.PUBMED_ID],
                log[OutcomeColumns.TRAIT],
            )
        )
    ]
    # per sample segment: `ancestry_group` also calls a pooled study with
    # >= Ancestry.DOMINANT_FRACTION of one ancestry by that ancestry
    n_codes = log[ColumnNames.ANCESTRY].map(
        lambda cell: len(
            {
                functions.harmonise_ancestry(segment)
                for segment in cell.split(";")
                if segment.strip()
            }
        )
    )
    group = log[ColumnNames.ANCESTRY_GROUP]
    return pd.DataFrame(
        {
            MetaColumns.STUDY_FAMILY: family,
            MetaColumns.STUDY_FORM: group.mask(
                group.eq(Ancestry.MULTI) | n_codes.gt(1), _POOLED
            ),
            MetaColumns.STUDY_COHORTS: log[StudyColumns.COHORT],
        },
        index=log.index,
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def add_study_family(rows: pd.DataFrame) -> pd.DataFrame:
    """Add each row's study family and ancestry form.

    Own runs: the study group without its ancestry, so
    ``marvel_ukb_MULTI_ascvd`` and ``marvel_ukb_EUR_ascvd`` are one family.
    Other curated study groups (e.g. ``thomassen``) are one family each,
    the rest follows `load_catalog_studies`, or else is its own family.

    Parameters
    ----------
    rows : `pd.DataFrame`
        Rows with `study_accession`, `STUDY_ANCESTRY` and `STUDY_GROUP`.

    Returns
    -------
    labelled : `pd.DataFrame`
        `rows` plus `STUDY_FAMILY`, `STUDY_FORM` (``pooled`` or an
        `Ancestry` code) and `STUDY_COHORTS` (``""`` when unknown).
    """
    columns = [
        MetaColumns.STUDY_FAMILY, MetaColumns.STUDY_FORM,
        MetaColumns.STUDY_COHORTS,
    ]
    source_db = HarmonisedColumns.SOURCE_DB
    studies = rows.dropna(subset=[_STUDY]).drop_duplicates(_STUDY)
    # the UKB carrier-burden rows have no source_db
    sources = (
        studies[source_db]
        if source_db in rows.columns
        else [""] * len(studies)
    )
    catalog: pd.DataFrame | None = None
    labels: dict[str, tuple[str, str, str]] = {}
    unknown: list[str] = []
    for study, group, code, source in zip(
        studies[_STUDY],
        studies[MetaColumns.STUDY_GROUP],
        studies[MetaColumns.STUDY_ANCESTRY],
        sources,
    ):
        form = _POOLED if code == Ancestry.MULTI else code
        if study.startswith(Marvel.SOURCE_DB_PREFIX):
            family = group.replace(f"_{code}_", "_", 1)
            labels[study] = (family, form, study.split("_")[1])
        elif source == _FINNGEN:
            labels[study] = (group, form, _FINNGEN)
        elif group != study:
            # curated in apoe_strata.tsv
            labels[study] = (group, form, "")
        else:
            if catalog is None:
                catalog = load_catalog_studies()
            if study in catalog.index:
                labels[study] = tuple(catalog.loc[study, columns])
            else:
                labels[study] = (study, form, "")
                unknown.append(study)
    if unknown:
        log_warn(
            f"not in {FileNames.STUDY_DISCOVERY_LOG.name}, each counted as "
            f"a study of its own: {', '.join(sorted(unknown))}"
        )
    labelled = rows.copy()
    for i, column in enumerate(columns):
        labelled[column] = labelled[_STUDY].map(
            {study: label[i] for study, label in labels.items()}
        )
    return labelled


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def keep_one_form(
    rows: pd.DataFrame, unit: list[str], ancestry: str
) -> pd.DataFrame:
    """Keep one ancestry form of each study family per unit.

    A ``MULTI`` run takes the family's pooled result, or else its
    per-ancestry results; a run of one ancestry the other way around.
    When accessions of the same family, form and APOE stratum are left
    (one paper, same trait and ancestry), the smallest SE is kept.

    Parameters
    ----------
    rows : `pd.DataFrame`
        From `add_study_family`, one row per study and unit, with
        `SE_USED`. Rows without a study accession are all kept.
    unit : `list[str]`
        Columns of what is pooled, e.g. `MetaColumns.KEYS`.
    ancestry : `str`
        The run's `Ancestry` code.

    Returns
    -------
    kept : `pd.DataFrame`
        In the original row order; the dropped studies are logged.
    """
    family = [*unit, MetaColumns.STUDY_FAMILY]
    has_study = rows[_STUDY].notna()
    known = rows.loc[has_study]
    if known.empty:
        return rows
    is_pooled = known[MetaColumns.STUDY_FORM] == _POOLED
    is_wanted = is_pooled if ancestry == Ancestry.MULTI else ~is_pooled
    any_wanted = is_wanted.groupby(
        [known[column] for column in family], dropna=False
    ).transform("any")
    one_form = known.loc[is_wanted | ~any_wanted]
    best = one_form.sort_values(
        [MetaColumns.SE_USED, _STUDY], kind="stable"
    ).drop_duplicates(
        [*family, MetaColumns.STUDY_FORM, MetaColumns.APOE_STRATUM]
    )
    kept = rows.loc[~has_study | rows.index.isin(best.index)]
    dropped = rows.loc[~rows.index.isin(kept.index)]
    counts = dropped.groupby([MetaColumns.STUDY_FAMILY, _STUDY]).size()
    for (name, study), n in counts.items():
        log_info(
            f"{study}: {n} estimates left out, study {name} already counted"
        )
    return kept.copy()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def warn_shared_cohorts(rows: pd.DataFrame) -> None:
    """Warn per outcome about cohorts in more than one pooled study.

    Only a warning: their samples overlap, but how much is unknown.
    Cohorts given as ``multiple``, ``other`` or blank cannot be checked.

    Parameters
    ----------
    rows : `pd.DataFrame`
        From `keep_one_form`.

    Returns
    -------
    `None`
    """
    outcome, family = HarmonisedColumns.OUTCOME, MetaColumns.STUDY_FAMILY
    cohort = MetaColumns.STUDY_COHORTS
    studies = rows[[outcome, family, cohort]].drop_duplicates()
    studies = studies.dropna().assign(
        **{cohort: lambda table: table[cohort].map(_cohort_names)}
    ).explode(cohort)
    counts = (
        studies.dropna().drop_duplicates().groupby([outcome, cohort]).size()
    )
    shared = counts[counts > 1]
    for name_outcome, part in shared.groupby(level=0):
        names = ", ".join(
            f"{name} ({n} studies)" for (_, name), n in part.items()
        )
        log_warn(
            f"{name_outcome}: samples may overlap, shared cohorts {names}"
        )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _cohort_names(cell: str) -> list[str]:
    """Split a `cohort` cell into names, aliases mapped to their key.

    Parameters
    ----------
    cell : `str`
        E.g. ``"UKBB; MVP; other"``.

    Returns
    -------
    names : `list[str]`
        E.g. ``["mvp", "ukb"]``, without `Gwas.UNNAMED_COHORTS`.
    """
    aliases = {
        alias: key
        for key, names in Gwas.COHORT_ALIASES.items()
        for alias in names
    }
    tokens = {
        token.strip().lower()
        for token in functions._COHORT_SPLIT_PATTERN.split(cell)
    }
    return sorted(
        {aliases.get(name, name) for name in tokens - Gwas.UNNAMED_COHORTS}
    )
