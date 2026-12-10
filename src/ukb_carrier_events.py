#!/usr/bin/env python3
"""
Carriers x outcomes in UKB (Snellius), the counterpart of
``aou_carrier_events.py``: per carrier category and outcome the persons
with outcome and genotype data, the cases, and how they split over
carriers and non-carriers. Same columns and counting rules as AoU
(`aou_carrier_events.counts_table`), unmasked.

Categories, in AoU names (``<GENE>_<source>``):

- gene burden: for every source in ``CarrierOutcome.SOURCES`` the marvel
  burden mask ``CarrierOutcome.UKB_MASKS[source]`` of the
  ``CarrierOutcome.UKB_BURDEN_ANALYSIS`` run of subset
  ``CarrierOutcome.UKB_SUBSET`` (``<prefix>.exposures.tsv.gz``: exposure
  > 0 carrier, 0 non-carrier, NA left out);
- selected GoF, one by one: ``<GENE>_selectedgof_<rsid>`` for every row
  of ``FileNames.SELECTED_VARIANTS``, genotypes from the marvel extract
  chunks (``<chunk>.carriers.tsv.gz``, dosage rounded: 1 het, 2 hom; a
  sample of the chunk without a row is 0, NA left out), each followed by
  ``_het`` and ``_hom`` rows.

Population: the samples of the burden run (``<prefix>.samples.tsv.gz``)
with a row in the phenotype file of that run's marvel config. Outcomes:
the UKB columns of ``CarrierOutcome.OUTCOMES`` (1 case, 0 control, NA
left out). ``n_samples`` of a burden row should equal marvel's
``n_samples`` of the same exposure and outcome.

Writes ``FileNames.UKB_CARRIER_EVENTS`` (no person IDs; not masked).
Env: prot_misc (pandas, log_tools).
"""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd
import tomllib
from log_tools.emitter import log_info, log_stage
from log_tools.setup import runlog_setup

from aou_carrier_events import counts_table
from project_constants import (
    CarrierOutcome,
    Const,
    FileNames,
    MarvelRun,
    Paths,
    RunlogOrder,
)
from selected_variants import GENOTYPE_PREFIX, rsid
from variant_keys import variant_key

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

# allele count of a sample whose exposure / genotype is missing: neither
# carrier (>= 1) nor non-carrier (0) in `counts_table`
MISSING: int = -1
# marvel config keys of the phenotype file and its ID column
_CFG_INPUT: str = "input"
_CFG_PHENO: str = "phenotypes"
_CFG_ID: str = "id_column"
# FileNames.SELECTED_VARIANTS columns
_SEL_COLUMNS: tuple[str, ...] = ("chr", "pos", "a1", "a2", "gene", "name")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# RUNS

def find_run(
    runs: Path, analysis: str, subset: str = CarrierOutcome.UKB_SUBSET,
) -> tuple[str, Path]:
    """Return the prefix and config of the one run of an analysis.

    Parameters
    ----------
    runs : `Path`
        `FileNames.MARVEL_RUNS` (create_config.py).
    analysis : `str`
        `MarvelRun.RUNS_ANALYSIS` value, e.g. ``"burden"``.
    subset : `str`, optional, default: `CarrierOutcome.UKB_SUBSET`
        UKB subset.

    Returns
    -------
    prefix : `str`
        Run prefix in the run directory.
    config : `Path`
        The run's marvel TOML.

    Raises
    ------
    FileNotFoundError
        If `runs` does not exist.
    ValueError
        If the analysis has not exactly one run for `subset`.
    """
    if not runs.exists():
        raise FileNotFoundError(f"{runs} not found: run create_config.py")
    table = pd.read_csv(runs, sep="\t", dtype=str, keep_default_na=False)
    rows = table[(table[MarvelRun.RUNS_ANALYSIS] == analysis)
                 & (table[MarvelRun.RUNS_SUBSET] == subset)]
    if len(rows) != 1:
        raise ValueError(
            f"{runs}: {len(rows)} runs of {analysis} {subset}, expected 1")
    return rows[MarvelRun.RUNS_PREFIX].iloc[0], Path(rows["config"].iloc[0])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def pheno_of_config(config: Path) -> tuple[Path, str]:
    """Return the phenotype file and its ID column of a marvel config.

    Parameters
    ----------
    config : `Path`
        Marvel TOML (``[input] phenotypes``, ``id_column``; a relative
        path is relative to the TOML).

    Returns
    -------
    pheno : `Path`
    id_column : `str`

    Raises
    ------
    FileNotFoundError
        If `config` does not exist.
    """
    if not config.exists():
        raise FileNotFoundError(f"{config} not found")
    with config.open("rb") as handle:
        section = tomllib.load(handle)[_CFG_INPUT]
    pheno = Path(section[_CFG_PHENO])
    if not pheno.is_absolute():
        pheno = config.parent / pheno
    return pheno, section[_CFG_ID]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING

def read_ids(path: Path) -> pd.Index:
    """Return the sample IDs of a marvel ``samples.tsv.gz`` (as text).

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    """
    if not path.exists():
        raise FileNotFoundError(f"{path} not found: run the marvel runs")
    ids = pd.read_csv(path, sep="\t", usecols=[MarvelRun.ID], dtype=str)
    return pd.Index(ids[MarvelRun.ID].str.strip())


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_pheno(
    path: Path, id_column: str, outcomes: Sequence[str],
) -> pd.DataFrame:
    """Read the outcome statuses of the UKB phenotype file.

    Parameters
    ----------
    path : `Path`
        Phenotype TSV of the marvel run.
    id_column : `str`
        Its sample ID column (marvel ``id_column``).
    outcomes : `Sequence` [`str`]
        Binary outcome columns (1 case, 0 control, NA left out).

    Returns
    -------
    status : `pd.DataFrame`
        Indexed by sample ID (text); one ``Int8`` column per outcome.

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    ValueError
        If a column is missing, an ID occurs twice or a status is not
        0, 1 or NA.
    """
    if not path.exists():
        raise FileNotFoundError(f"{path} not found")
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    missing = [col for col in (id_column, *outcomes) if col not in header]
    if missing:
        raise ValueError(f"{path}: no column " + ", ".join(missing))
    data = pd.read_csv(path, sep="\t", usecols=[id_column, *outcomes],
                       dtype={id_column: str}, na_values=[Const.NA])
    data[id_column] = data[id_column].str.strip()
    if data[id_column].duplicated().any():
        raise ValueError(f"{path}: duplicated {id_column}")
    status = data.set_index(id_column)[list(outcomes)]
    bad = [col for col in outcomes
           if not status[col].dropna().isin([0, 1]).all()]
    if bad:
        raise ValueError(f"{path}: not 0/1/NA: " + ", ".join(bad))
    log_info(f"{path.name}: {len(status)} samples, outcomes "
             + ", ".join(outcomes))
    return status.astype("Int8")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_burden(
    path: Path, masks: dict[str, str], ids: pd.Index,
    chunksize: int = CarrierOutcome.CHUNK_ROWS,
) -> pd.DataFrame:
    """Read the burden exposures of some masks as allele-count flags.

    Streams the long exposure table in chunks of `chunksize` rows and
    keeps only the rows of categories ``<GENE>_<mask>`` of `masks` (the
    gene has no ``_``), for every gene in the table.

    Parameters
    ----------
    path : `Path`
        ``<prefix>.exposures.tsv.gz`` (marvel aggregate, long: ID,
        category, exposure; dense or sparse).
    masks : `dict` [`str`, `str`]
        Marvel mask -> AoU source (`CarrierOutcome.UKB_MASKS` inverted).
    ids : `pd.Index`
        Samples of the run: a sample without a row is a non-carrier.

    Returns
    -------
    counts : `pd.DataFrame`
        Indexed by `ids`; one column per category, renamed to
        ``<GENE>_<source>``, sorted by gene then `masks` order: 1 carrier
        (exposure > 0), 0 non-carrier, `MISSING` (NA).

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    ValueError
        If no category of `masks` is in the table, or an ID occurs twice
        in a category.
    """
    if not path.exists():
        raise FileNotFoundError(f"{path} not found: run the burden runs")
    wanted: set[str] = set()
    columns = [MarvelRun.ID, MarvelRun.AGG_CATEGORY, MarvelRun.AGG_EXPOSURE]
    parts: list[pd.DataFrame] = []
    reader = pd.read_csv(path, sep="\t", usecols=columns, chunksize=chunksize,
                         dtype={MarvelRun.ID: str,
                                MarvelRun.AGG_CATEGORY: "category"},
                         na_values=[Const.NA])
    with reader:
        for chunk in reader:
            wanted |= {cat for cat in chunk[MarvelRun.AGG_CATEGORY]
                       .cat.categories if cat.partition("_")[2] in masks}
            keep = chunk[chunk[MarvelRun.AGG_CATEGORY].isin(wanted)]
            value = pd.to_numeric(keep[MarvelRun.AGG_EXPOSURE])
            flag = np.where(value.isna(), MISSING, (value > 0).astype(int))
            parts.append(pd.DataFrame({
                MarvelRun.ID: keep[MarvelRun.ID].str.strip(),
                MarvelRun.AGG_CATEGORY: keep[MarvelRun.AGG_CATEGORY]
                .astype(str),
                "flag": flag,
            }))
    if not wanted:
        raise ValueError(f"{path}: no category of mask " + ", ".join(masks))
    long = pd.concat(parts, ignore_index=True)
    if long.duplicated([MarvelRun.ID, MarvelRun.AGG_CATEGORY]).any():
        raise ValueError(f"{path}: an ID occurs twice in a category")
    wide = long.pivot(index=MarvelRun.ID, columns=MarvelRun.AGG_CATEGORY,
                      values="flag")
    order = list(masks)
    found = sorted(wanted, key=lambda cat: (
        cat.partition("_")[0], order.index(cat.partition("_")[2])))
    names = {cat: f"{cat.partition('_')[0]}_{masks[cat.partition('_')[2]]}"
             for cat in found}
    for mask, source in masks.items():
        genes = [cat.partition("_")[0] for cat in found
                 if cat.partition("_")[2] == mask]
        log_info(f"mask {mask} ({source}): " + ", ".join(genes))
    wide = wide.reindex(index=ids, columns=found).fillna(0).astype("int8")
    return wide.rename(columns=names)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def selected_categories(path: Path) -> dict[str, str]:
    """Return variant key -> AoU-style category of the selected variants.

    Parameters
    ----------
    path : `Path`
        `FileNames.SELECTED_VARIANTS`.

    Returns
    -------
    categories : `dict` [`str`, `str`]
        ``chrom:pos:a1:a2`` (`variant_key`) -> ``<GENE>_selectedgof_<rsid>``
        (as aou-aggregate names it, see selected_variants.py), file order.
    """
    table = pd.read_csv(path, sep="\t", dtype=str, usecols=list(_SEL_COLUMNS))
    keys = variant_key(table["chr"], table["pos"], table["a1"], table["a2"])
    names = [f"{gene}_{GENOTYPE_PREFIX}{rsid(name)}"
             for gene, name in zip(table["gene"], table["name"])]
    return dict(zip(keys, names))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_genotypes(
    run_dir: Path, selected: dict[str, str], ids: pd.Index,
) -> pd.DataFrame:
    """Read the genotypes of the selected variants from extract chunks.

    A chunk is a ``<chunk>.carriers.tsv.gz`` with ``<chunk>.variants`` and
    ``<chunk>.samples``. A variant is taken from the first chunk (sorted)
    that read it (status in `MarvelRun.READ_STATUS`); a later one is
    logged and skipped.

    Parameters
    ----------
    run_dir : `Path`
        Marvel run directory.
    selected : `dict` [`str`, `str`]
        `selected_categories` output.
    ids : `pd.Index`
        Population sample IDs.

    Returns
    -------
    counts : `pd.DataFrame`
        Indexed by `ids`; one column per category of `selected` (its
        order): rounded dosage 0 / 1 / 2, `MISSING` for NA or a sample
        not in the chunk.

    Raises
    ------
    FileNotFoundError
        If a selected variant was read by no chunk.
    """
    counts = pd.DataFrame(index=ids)
    suffix = MarvelRun.CARRIERS_SUFFIX
    chunks = sorted(p.name[: -len(suffix)] for p in run_dir.glob(f"*{suffix}"))
    for chunk in chunks:
        variants = pd.read_csv(run_dir / f"{chunk}{MarvelRun.VARIANTS_SUFFIX}",
                               sep="\t", dtype=str, keep_default_na=False)
        read = variants[variants[MarvelRun.STATUS].isin(MarvelRun.READ_STATUS)]
        keys = variant_key(read[MarvelRun.CHROM], read[MarvelRun.POS],
                           read[MarvelRun.REF], read[MarvelRun.ALT])
        hits = {var: selected[key]
                for var, key in zip(read[MarvelRun.VARIANT], keys)
                if key in selected}
        for var, category in list(hits.items()):
            if category in counts.columns:
                log_info(f"chunk {chunk}: {category} already read, skipped")
                del hits[var]
        if not hits:
            continue
        in_chunk = ids.isin(read_ids(run_dir
                                     / f"{chunk}{MarvelRun.SAMPLES_SUFFIX}"))
        carriers = pd.read_csv(run_dir / f"{chunk}{suffix}", sep="\t",
                               dtype={MarvelRun.ID: str,
                                      MarvelRun.VARIANT: str,
                                      MarvelRun.DOSAGE: float})
        carriers = carriers[carriers[MarvelRun.VARIANT].isin(hits)]
        for var, category in hits.items():
            rows = carriers[carriers[MarvelRun.VARIANT] == var]
            dosage = pd.Series(rows[MarvelRun.DOSAGE].to_numpy(),
                               index=rows[MarvelRun.ID].str.strip())
            geno = dosage.round().reindex(ids).fillna(0).astype(int)
            geno[dosage.reindex(ids).isna() & ids.isin(dosage.index)] = (
                MISSING)
            geno[~in_chunk] = MISSING
            counts[category] = geno.to_numpy()
            log_info(f"chunk {chunk}: {category} ({var}), "
                     f"{int((geno > 0).sum())} carriers")
    absent = [cat for cat in selected.values() if cat not in counts.columns]
    if absent:
        raise FileNotFoundError(
            f"{run_dir}: no chunk read " + ", ".join(absent))
    return counts[list(selected.values())].astype("int8")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COUNTS

def burden_masks() -> dict[str, str]:
    """Return marvel mask -> AoU source for `CarrierOutcome.SOURCES`.

    Returns
    -------
    masks : `dict` [`str`, `str`]
        In `CarrierOutcome.SOURCES` order.

    Raises
    ------
    KeyError
        If a source has no `CarrierOutcome.UKB_MASKS` entry.
    """
    missing = [src for src in CarrierOutcome.SOURCES
               if src not in CarrierOutcome.UKB_MASKS]
    if missing:
        raise KeyError("no CarrierOutcome.UKB_MASKS for " + ", ".join(missing))
    return {CarrierOutcome.UKB_MASKS[src]: src
            for src in CarrierOutcome.SOURCES}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_carrier_events(run_dir: Path, runs: Path, out: Path) -> None:
    """Count UKB samples and cases by carrier status and write the table.

    Parameters
    ----------
    run_dir : `Path`
        Marvel run directory (`Paths.MARVEL_RUN`).
    runs : `Path`
        `FileNames.MARVEL_RUNS`.
    out : `Path`
        Output TSV, written atomically.
    """
    log_stage("population")
    prefix, config = find_run(runs, CarrierOutcome.UKB_BURDEN_ANALYSIS)
    pheno_path, id_column = pheno_of_config(config)
    outcomes = [ukb for ukb, _ in CarrierOutcome.OUTCOMES.values()]
    status = read_pheno(pheno_path, id_column, outcomes)
    run_ids = read_ids(run_dir / f"{prefix}{MarvelRun.SAMPLES_SUFFIX}")
    ids = run_ids[run_ids.isin(status.index)]
    log_info(f"population: {len(ids)} of {len(run_ids)} samples of {prefix} "
             f"in {pheno_path.name}")
    log_stage("burden exposures")
    burden = read_burden(run_dir / f"{prefix}{MarvelRun.EXPOSURES_SUFFIX}",
                         burden_masks(), ids)
    log_stage("selected variants")
    selected = selected_categories(FileNames.SELECTED_VARIANTS)
    genotypes = read_genotypes(run_dir, selected, ids)
    log_stage("counts")
    table = counts_table(status.loc[ids], pd.concat([burden, genotypes],
                                                    axis=1),
                         list(genotypes.columns))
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
        description="UKB samples and cases by carrier status per outcome "
        "(AoU aou_carrier_events.py counterpart).")
    parser.add_argument(
        "--run-dir", type=Path, default=Paths.MARVEL_RUN,
        help="marvel run directory (default: %(default)s)")
    parser.add_argument(
        "--runs", type=Path, default=FileNames.MARVEL_RUNS,
        help="marvel run table (default: %(default)s)")
    parser.add_argument(
        "--out", type=Path, default=FileNames.UKB_CARRIER_EVENTS,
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
    with runlog_setup(root=Paths.HERE, order=RunlogOrder.UKB_CARRIER_EVENTS):
        write_carrier_events(args.run_dir, args.runs, args.out)


if __name__ == "__main__":
    main()
