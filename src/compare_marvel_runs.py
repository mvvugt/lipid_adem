#!/usr/bin/env python3
"""
Compare the new MARVELous two-source run (`Paths.MARVEL_RUN`, Snellius,
submit_two_source.sh) with the old per-gene marvel runs (Myriad):

1. variant lists: the old per-gene `*_variants.tsv` lists against the new
   `lipid_variants.tsv`, matched exactly, on the new variant's form before
   normalisation (`*_orig`), or with a1/a2 swapped; with the new extract
   status and carrier counts and the old `Exposed` count.
2. carriers: for every old carriers column (`OLD_CARRIERS_TEMPLATE`, one
   wide file per gene) of a variant in the new list, the old carriers that
   are carriers now, and the ones that are not, by reason: a called
   non-carrier, a missing call, not in the samples of the chunk that read
   the variant (VEP fallback), or the variant was not read at all. The
   IDs of the lost carriers go to `_LOST_CARRIERS` (`--lost-out`;
   individual-level, never commit it).
3. results: the old per-gene stores (`results/marvel` or `--old-stores`,
   overall, `Marvel.MODEL_MAP`) against the new per-variant all-samples
   run (`config/marvel/variant_all.toml`, `MARVEL_VARIANT_PREFIX`).

Both runs must use the same UKB application (same `f.eid`). Old carriers
files are streamed in chunks of `OLD_CARRIERS_CHUNK_ROWS` rows,
reading only the columns of variants in the new list. Does not import
`functions` (biomed_api is not needed here).
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# imports

from __future__ import annotations

import argparse
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from log_tools.emitter import log_info, log_stage, log_warn
from log_tools.setup import runlog_setup

from project_constants import (
    Const,
    FileNames,
    Marvel,
    MarvelColumns,
    MarvelCompareColumns,
    MarvelRun,
    Paths,
    Regex,
    RunlogOrder,
    Ukb,
    VariantListColumns,
)

_C = MarvelCompareColumns
_R = MarvelRun
_VL = VariantListColumns
_MC = MarvelColumns
# old per-gene wide carriers files (`f.eid` + one column per variant),
# copied from Myriad
OLD_CARRIERS_TEMPLATE: str = str(
    Paths.DATA_TEMP / "{gene}_variant_extraction.tsv.gz"
)
# rows per chunk when streaming an old wide carriers file
OLD_CARRIERS_CHUNK_ROWS: int = 50_000
# old per-gene store of all marvel results (in `Paths.MARVEL_STORE`)
MARVEL_STORE_TEMPLATE: str = "{gene}_results.tsv.gz"
# per-variant all-samples run of `FileNames.MARVEL_RUNS`
# (create_config.py), the one checked against the old per-gene stores
MARVEL_VARIANT_PREFIX: str = "lipid_variant_all"
# the variant part of a marvel exposure / carriers column name
_VARIANT_PATTERN: str = Regex.MARVEL_VARIANT
_KEY_SEP: str = ":"
# counts only; individual-level output goes to _COMPARISON_TEMP
_COMPARISON: Path = Paths.HERE / "results" / "marvel_comparison"
_COMPARISON_TEMP: Path = Paths.DATA_TEMP / "marvel_comparison"
_VARIANT_LISTS_NAME: str = "variant_lists.tsv.gz"
_CARRIERS_NAME: str = "carriers.tsv.gz"
_RESULTS_NAME: str = "results.tsv.gz"
# individual-level: never committed, delete when no longer needed
_LOST_CARRIERS: Path = _COMPARISON_TEMP / "lost_carriers.tsv.gz"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# data containers

@dataclass
class NewRun:
    """Per-variant carriers of the new run's extract chunks.

    Attributes
    ----------
    summary : `pd.DataFrame`
        One row per variant key: `_C.NEW_KEY`, `_C.NEW_CHUNK` (the chunk
        that read it, NA if none), `_C.NEW_STATUS`, `_C.NEW_N_CARRIERS`,
        `_C.NEW_N_MISSING`.
    carriers : `dict` [`str`, `set` [`str`]]
        Variant key -> IDs with dosage above the carrier threshold.
    missing : `dict` [`str`, `set` [`str`]]
        Variant key -> IDs with a missing call.
    samples : `dict` [`str`, `set` [`str`]]
        Chunk -> its sample IDs (chunks with the same samples share one
        set).
    """
    summary: pd.DataFrame
    carriers: dict[str, set[str]] = field(default_factory=dict)
    missing: dict[str, set[str]] = field(default_factory=dict)
    samples: dict[str, set[str]] = field(default_factory=dict)


@dataclass
class OldCarriers:
    """Carriers of one old wide carriers file.

    Attributes
    ----------
    ids : `set` [`str`]
        Every sample ID in the file.
    carriers : `dict` [`str`, `set` [`str`]]
        Column (old variant) -> IDs with a value above the threshold.
    missing : `dict` [`str`, `set` [`str`]]
        Column -> IDs with an NA value.
    """
    ids: set[str] = field(default_factory=set)
    carriers: dict[str, set[str]] = field(default_factory=dict)
    missing: dict[str, set[str]] = field(default_factory=dict)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# helpers

def variant_key(
    chrom: pd.Series, pos: pd.Series, a1: pd.Series, a2: pd.Series
) -> pd.Series:
    """Build ``chrom:pos:a1:a2`` keys, ``chr`` removed, alleles upper case.

    Parameters
    ----------
    chrom, pos, a1, a2 : `pd.Series`
        Variant details, read as text.

    Returns
    -------
    keys : `pd.Series`
        `string` dtype; NA where any part is missing or blank.
    """
    parts = [
        chrom.astype("string")
        .str.strip()
        .str.replace(r"^chr", "", regex=True, case=False)
        .str.upper(),
        pos.astype("string").str.strip(),
        a1.astype("string").str.strip().str.upper(),
        a2.astype("string").str.strip().str.upper(),
    ]
    keys = parts[0].str.cat(parts[1:], sep=_KEY_SEP)
    blank = pd.concat([p.isna() | (p == "") for p in parts], axis=1)
    return keys.mask(blank.any(axis=1))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def key_from_id(ids: pd.Series) -> pd.Series:
    """Build variant keys from marvel variant IDs (``chr:pos:a1:a2``).

    Parameters
    ----------
    ids : `pd.Series`
        Variant IDs or other exposure names (``Intercept``, ``PC1``).

    Returns
    -------
    keys : `pd.Series`
        `string` dtype; NA where the ID is not a variant.
    """
    parts = ids.astype("string").str.strip().str.extract(_VARIANT_PATTERN)
    return variant_key(parts["chrom"], parts["pos"], parts["a1"], parts["a2"])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def swap_key(keys: pd.Series) -> pd.Series:
    """Swap a1 and a2 of variant keys.

    Parameters
    ----------
    keys : `pd.Series`
        ``chrom:pos:a1:a2`` keys (NA allowed).

    Returns
    -------
    swapped : `pd.Series`
        ``chrom:pos:a2:a1``; NA where the key is NA.
    """
    parts = keys.astype("string").str.split(_KEY_SEP, expand=True)
    if parts.shape[1] != 4:
        return pd.Series(pd.NA, index=keys.index, dtype="string")
    return parts[0].str.cat([parts[1], parts[3], parts[2]], sep=_KEY_SEP)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _join_unique(values: pd.Series) -> str:
    """Join the distinct non-blank values of a group with ``,``.

    Parameters
    ----------
    values : `pd.Series`
        Text values.

    Returns
    -------
    joined : `str`
        Distinct values in first-seen order.
    """
    kept = [str(v) for v in values.dropna() if str(v) != ""]
    return ",".join(dict.fromkeys(kept))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _write_table_atomic(df: pd.DataFrame, path: Path) -> None:
    """Write a gzipped TSV atomically (stage-then-move).

    Same as `functions.write_table_atomic`, which is not imported here
    because `functions` needs biomed_api.

    Parameters
    ----------
    df : `pd.DataFrame`
        Table to write.
    path : `Path`
        Destination ``.tsv.gz``; its directory is created if needed.

    Returns
    -------
    `None`
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    df.to_csv(tmp_path, sep="\t", index=False, na_rep=Const.NA,
              compression="gzip")
    tmp_path.replace(path)
    log_info(f"wrote {len(df)} rows to {path}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_genes(path: Path) -> list[str]:
    """Read the gene symbols of the gene list.

    Parameters
    ----------
    path : `Path`
        `gene_list.txt` (tab-separated, `gene` column).

    Returns
    -------
    genes : `list` [`str`]
        Gene symbols in file order, `Const.EXCLUDED_GENES` left out.

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    """
    if not path.exists():
        raise FileNotFoundError(f"gene list not found: {path}")
    table = pd.read_csv(path, sep="\t", dtype=str)
    return [g for g in table["gene"] if g not in Const.EXCLUDED_GENES]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# variant lists

def load_old_lists(genes: list[str]) -> pd.DataFrame:
    """Read the old per-gene variant lists.

    Parameters
    ----------
    genes : `list` [`str`]
        Genes; a gene without a list is skipped (warned).

    Returns
    -------
    old : `pd.DataFrame`
        One row per variant key: `_C.OLD_KEY`, `_C.OLD_GENE`,
        `_C.OLD_SOURCE` (distinct values joined with ``,``).
    """
    frames = []
    for gene in genes:
        template = FileNames.VARIANT_LIST_TEMPLATE
        path = template.with_name(template.name.format(gene=gene))
        if not path.exists():
            log_warn(f"{gene}: no old variant list {path}")
            continue
        table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
        if _VL.SOURCE in table.columns:
            source = table[_VL.SOURCE]
        else:
            # marvel extraction lists (ID chr pos a1 a2 gene) have no
            # source; it is only reported, not used for matching
            log_warn(f"{gene}: no '{_VL.SOURCE}' column in {path}; NA")
            source = pd.Series(pd.NA, index=table.index, dtype="object")
        frames.append(pd.DataFrame({
            _C.OLD_KEY: variant_key(
                table[_VL.CHROM], table[_VL.POS], table[_VL.A1],
                table[_VL.A2],
            ),
            _C.OLD_GENE: table[_VL.GENE],
            _C.OLD_SOURCE: source,
        }))
        log_info(f"{gene}: {len(table)} rows in old list {path}")
    if not frames:
        raise FileNotFoundError("no old variant lists found")
    old = pd.concat(frames, ignore_index=True).dropna(subset=[_C.OLD_KEY])
    return old.groupby(_C.OLD_KEY, as_index=False, sort=False).agg(
        {_C.OLD_GENE: _join_unique, _C.OLD_SOURCE: _join_unique}
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def load_new_list(path: Path) -> pd.DataFrame:
    """Read the new variant list (`lipid_variants.tsv`).

    Parameters
    ----------
    path : `Path`
        The list, with `variant_id` and the `*_orig` columns.

    Returns
    -------
    new : `pd.DataFrame`
        One row per variant key: `_C.NEW_KEY`, `orig_key` (the form
        before normalisation, NA when blank), `_C.NEW_VARIANT`,
        `_C.NEW_GENE`, `_C.NEW_SOURCE`.

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    """
    if not path.exists():
        raise FileNotFoundError(f"new variant list not found: {path}")
    table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    new = pd.DataFrame({
        _C.NEW_KEY: variant_key(
            table[_VL.CHROM], table[_VL.POS], table[_VL.A1], table[_VL.A2]
        ),
        "orig_key": variant_key(
            table[_VL.CHROM], table[_VL.POS_ORIG], table[_VL.A1_ORIG],
            table[_VL.A2_ORIG],
        ),
        _C.NEW_VARIANT: table[_VL.VARIANT_ID],
        _C.NEW_GENE: table[_VL.GENE],
        _C.NEW_SOURCE: table[_VL.SOURCE],
    }).dropna(subset=[_C.NEW_KEY])
    new = new.groupby(_C.NEW_KEY, as_index=False, sort=False).agg({
        "orig_key": "first",
        _C.NEW_VARIANT: "first",
        _C.NEW_GENE: _join_unique,
        _C.NEW_SOURCE: _join_unique,
    })
    log_info(f"{len(new)} variants in new list {path}")
    return new


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def match_to_new(old_keys: pd.Series, new: pd.DataFrame) -> pd.DataFrame:
    """Find old variant keys in the new list.

    Tried in order: exact, the new form before normalisation, and both
    again with a1/a2 swapped (`_C.MATCH_*`).

    Parameters
    ----------
    old_keys : `pd.Series`
        Distinct old variant keys.
    new : `pd.DataFrame`
        `load_new_list` output.

    Returns
    -------
    matches : `pd.DataFrame`
        `_C.OLD_KEY`, `_C.NEW_KEY` (NA if not found), `_C.MATCH`.
    """
    old_keys = pd.Series(old_keys.unique(), dtype="string")
    exact = pd.Series(new[_C.NEW_KEY].to_numpy(), index=new[_C.NEW_KEY])
    with_orig = new.dropna(subset=["orig_key"])
    with_orig = with_orig[with_orig["orig_key"] != with_orig[_C.NEW_KEY]]
    orig = pd.Series(
        with_orig[_C.NEW_KEY].to_numpy(), index=with_orig["orig_key"]
    )
    orig = orig[~orig.index.duplicated()]
    swapped = swap_key(old_keys)
    new_key = pd.Series(pd.NA, index=old_keys.index, dtype="string")
    match = pd.Series(_C.MATCH_NONE, index=old_keys.index, dtype="string")
    lookups = (
        (exact, old_keys, _C.MATCH_EXACT),
        (orig, old_keys, _C.MATCH_ORIG),
        (exact, swapped, _C.MATCH_SWAPPED),
        (orig, swapped, _C.MATCH_SWAPPED_ORIG),
    )
    for table, keys, label in lookups:
        found = keys.map(table).astype("string")
        todo = new_key.isna() & found.notna()
        new_key[todo] = found[todo]
        match[todo] = label
    return pd.DataFrame(
        {_C.OLD_KEY: old_keys, _C.NEW_KEY: new_key, _C.MATCH: match}
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def compare_variant_lists(
    old: pd.DataFrame,
    new: pd.DataFrame,
    matches: pd.DataFrame,
    new_summary: pd.DataFrame,
    old_exposed: pd.Series,
) -> pd.DataFrame:
    """Combine the old and new lists into one row per variant.

    Parameters
    ----------
    old : `pd.DataFrame`
        `load_old_lists` output.
    new : `pd.DataFrame`
        `load_new_list` output.
    matches : `pd.DataFrame`
        `match_to_new` output for the old keys.
    new_summary : `pd.DataFrame`
        `NewRun.summary`.
    old_exposed : `pd.Series`
        Old key -> old `Exposed` (`old_exposed_counts`).

    Returns
    -------
    table : `pd.DataFrame`
        Old rows (matched or not) and the new rows no old row matched.
    """
    new_cols = [_C.NEW_KEY, _C.NEW_VARIANT, _C.NEW_GENE, _C.NEW_SOURCE]
    olds = old.merge(matches, on=_C.OLD_KEY, how="left")
    matched = olds[olds[_C.NEW_KEY].notna()].merge(
        new[new_cols], on=_C.NEW_KEY, how="left"
    )
    unmatched = olds[olds[_C.NEW_KEY].isna()]
    new_only = new.loc[
        ~new[_C.NEW_KEY].isin(matched[_C.NEW_KEY]), new_cols
    ]
    table = pd.concat([matched, unmatched, new_only], ignore_index=True)
    table[_C.IN_OLD] = table[_C.OLD_KEY].notna()
    table[_C.IN_NEW] = table[_C.NEW_KEY].notna()
    table = table.merge(new_summary, on=_C.NEW_KEY, how="left")
    table[_C.OLD_EXPOSED] = table[_C.OLD_KEY].map(old_exposed)
    order = [
        _C.OLD_KEY, _C.NEW_KEY, _C.MATCH, _C.IN_OLD, _C.IN_NEW,
        _C.OLD_GENE, _C.NEW_GENE, _C.OLD_SOURCE, _C.NEW_SOURCE,
        _C.NEW_VARIANT, _C.NEW_STATUS, _C.NEW_CHUNK, _C.NEW_N_CARRIERS,
        _C.NEW_N_MISSING, _C.OLD_EXPOSED,
    ]
    return table[order]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _log_list_summary(table: pd.DataFrame) -> None:
    """Log the variant-list comparison counts.

    Parameters
    ----------
    table : `pd.DataFrame`
        `compare_variant_lists` output.

    Returns
    -------
    `None`
    """
    olds = table[table[_C.IN_OLD]]
    counts = olds[_C.MATCH].value_counts().to_dict()
    new_only = int((~table[_C.IN_OLD]).sum())
    log_info(
        f"variant lists: {len(olds)} old, {int(table[_C.IN_NEW].sum())} "
        f"new, old matched by {counts}, {new_only} new only"
    )
    swapped = olds[olds[_C.MATCH].isin(
        [_C.MATCH_SWAPPED, _C.MATCH_SWAPPED_ORIG]
    )]
    if not swapped.empty:
        log_warn(
            f"{len(swapped)} old variant(s) are in the new list with a1/a2 "
            f"swapped (other counted allele): "
            f"{swapped[_C.OLD_KEY].head(5).tolist()}"
        )
    in_new = table[table[_C.IN_NEW]]
    statuses = in_new[_C.NEW_STATUS].fillna("no_summary").value_counts()
    log_info(f"new extract status: {statuses.to_dict()}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# new run: extract chunks

def _chunk_names(run_dir: Path) -> list[str]:
    """Return the extract chunks of a run directory.

    Parameters
    ----------
    run_dir : `Path`
        MARVELous output directory.

    Returns
    -------
    chunks : `list` [`str`]
        Chunk names (``<chunk>.carriers.tsv.gz``), sorted.

    Raises
    ------
    FileNotFoundError
        If the directory has no carriers file.
    """
    suffix = _R.CARRIERS_SUFFIX
    chunks = sorted(
        p.name[: -len(suffix)] for p in run_dir.glob(f"*{suffix}")
    )
    if not chunks:
        raise FileNotFoundError(f"no *{suffix} chunk in {run_dir}")
    for chunk in chunks:
        if not (run_dir / f"{chunk}{_R.SENTINEL_SUFFIX}").exists():
            log_warn(f"chunk {chunk}: no {_R.SENTINEL_SUFFIX} (unfinished?)")
    return chunks


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _read_chunk_samples(
    path: Path, seen: dict[str, set[str]]
) -> set[str]:
    """Read a chunk's sample IDs, sharing one set between equal chunks.

    Parameters
    ----------
    path : `Path`
        ``<chunk>.samples.tsv.gz``.
    seen : `dict` [`str`, `set` [`str`]]
        Digest of an ID list -> its set; updated in place.

    Returns
    -------
    ids : `set` [`str`]
        The sample IDs.
    """
    ids = pd.read_csv(path, sep="\t", dtype=str, usecols=[_R.ID])[_R.ID]
    ids = ids.str.strip()
    digest = hashlib.sha256("\n".join(ids).encode()).hexdigest()
    if digest not in seen:
        seen[digest] = set(ids)
    return seen[digest]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _ids_by_key(
    keys: pd.Series, ids: pd.Series, mask: np.ndarray
) -> dict[str, set[str]]:
    """Group the IDs of the masked rows per variant key.

    Parameters
    ----------
    keys, ids : `pd.Series`
        Variant key and sample ID per row.
    mask : `np.ndarray`
        Rows to keep (`bool`).

    Returns
    -------
    groups : `dict` [`str`, `set` [`str`]]
        Key -> IDs.
    """
    kept = pd.DataFrame({"key": keys[mask], "id": ids[mask]})
    return {
        key: set(group) for key, group in kept.groupby("key")["id"]
    }


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_new_run(run_dir: Path, threshold: float) -> NewRun:
    """Read the carriers, missing calls and samples of every chunk.

    Each variant is taken from the chunk that read it (status in
    `MarvelRun.READ_STATUS`); a variant read by more than one chunk is
    taken from the first (warned).

    Parameters
    ----------
    run_dir : `Path`
        MARVELous output directory.
    threshold : `float`
        A dosage above it is a carrier.

    Returns
    -------
    run : `NewRun`
        Per-variant summary, carriers, missing calls and chunk samples.
    """
    seen: dict[str, set[str]] = {}
    run = NewRun(summary=pd.DataFrame())
    summaries = []
    for chunk in _chunk_names(run_dir):
        summary = pd.read_csv(
            run_dir / f"{chunk}{_R.VARIANTS_SUFFIX}", sep="\t", dtype=str,
            keep_default_na=False,
        )
        summary[_C.NEW_KEY] = variant_key(
            summary[_R.CHROM], summary[_R.POS], summary[_R.REF],
            summary[_R.ALT],
        )
        summary[_C.NEW_CHUNK] = chunk
        # a list ID repeated with another source (PTV and ClinVar) gives
        # one summary row per list row
        summary = summary.drop_duplicates(subset=[_C.NEW_KEY])
        read = summary[summary[_R.STATUS].isin(_R.READ_STATUS)]
        # every key read by an earlier chunk is in run.carriers already
        read = read[~read[_C.NEW_KEY].isin(run.carriers.keys())]
        summaries.append(summary)
        run.samples[chunk] = _read_chunk_samples(
            run_dir / f"{chunk}{_R.SAMPLES_SUFFIX}", seen
        )
        carriers = pd.read_csv(
            run_dir / f"{chunk}{_R.CARRIERS_SUFFIX}", sep="\t",
            dtype={_R.ID: str, _R.VARIANT: str, _R.DOSAGE: float},
        )
        to_key = dict(zip(read[_R.VARIANT], read[_C.NEW_KEY]))
        keys = carriers[_R.VARIANT].map(to_key)
        ids = carriers[_R.ID].str.strip()
        dosage = carriers[_R.DOSAGE].to_numpy()
        has_key = keys.notna().to_numpy()
        run.carriers.update(
            _ids_by_key(keys, ids, has_key & (dosage > threshold))
        )
        run.missing.update(_ids_by_key(keys, ids, has_key & np.isnan(dosage)))
        for key in read[_C.NEW_KEY]:
            run.carriers.setdefault(key, set())
            run.missing.setdefault(key, set())
        log_info(
            f"chunk {chunk}: {len(read)} variant(s) read, "
            f"{len(run.samples[chunk])} samples"
        )
    run.summary = _summarise_chunks(pd.concat(summaries, ignore_index=True))
    return run


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _summarise_chunks(summaries: pd.DataFrame) -> pd.DataFrame:
    """Reduce the chunk variant summaries to one row per variant.

    Parameters
    ----------
    summaries : `pd.DataFrame`
        Every chunk's ``variants.tsv.gz`` with `_C.NEW_KEY` and
        `_C.NEW_CHUNK`.

    Returns
    -------
    summary : `pd.DataFrame`
        The reading chunk's row for read variants (the first one when
        several read it, warned); for the others the distinct statuses
        joined with ``,`` and NA chunk and counts.
    """
    is_read = summaries[_R.STATUS].isin(_R.READ_STATUS)
    read = summaries[is_read]
    twice = read[_C.NEW_KEY].duplicated()
    if twice.any():
        log_warn(
            f"{int(twice.sum())} variant(s) read by more than one chunk, "
            f"first chunk kept: {read.loc[twice, _C.NEW_KEY].head(5).tolist()}"
        )
    read = read[~twice]
    rest = summaries[~summaries[_C.NEW_KEY].isin(read[_C.NEW_KEY])]
    rest = rest.groupby(_C.NEW_KEY, as_index=False).agg(
        {_R.STATUS: _join_unique}
    )
    columns = {
        _R.STATUS: _C.NEW_STATUS,
        _R.N_CARRIERS: _C.NEW_N_CARRIERS,
        _R.N_MISSING: _C.NEW_N_MISSING,
    }
    read = read[[_C.NEW_KEY, _C.NEW_CHUNK, *columns]].rename(columns=columns)
    rest = rest.rename(columns=columns)
    summary = pd.concat([read, rest], ignore_index=True)
    for col in (_C.NEW_N_CARRIERS, _C.NEW_N_MISSING):
        summary[col] = pd.to_numeric(summary[col], errors="coerce")
    return summary


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# old run: wide carriers files

def stream_old_carriers(
    path: Path,
    columns: list[str],
    id_column: str,
    threshold: float,
    chunk_rows: int,
) -> OldCarriers:
    """Collect carriers and missing calls of some columns of a wide file.

    Parameters
    ----------
    path : `Path`
        Old carriers file: `id_column` plus one column per variant.
    columns : `list` [`str`]
        Variant columns to read.
    id_column : `str`
        Sample ID column.
    threshold : `float`
        A value above it is a carrier.
    chunk_rows : `int`
        Rows read at a time.

    Returns
    -------
    old : `OldCarriers`
        All sample IDs, and per column the carrier and missing IDs.

    Raises
    ------
    ValueError
        If `id_column` is not in the file.
    """
    old = OldCarriers(
        carriers={col: set() for col in columns},
        missing={col: set() for col in columns},
    )
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    if id_column not in header:
        raise ValueError(f"{path}: no ID column {id_column!r}")
    dtypes = {col: "float32" for col in columns}
    dtypes[id_column] = str
    reader = pd.read_csv(
        path, sep="\t", usecols=[id_column, *columns], dtype=dtypes,
        chunksize=chunk_rows,
    )
    for part in reader:
        ids = part[id_column].str.strip().to_numpy()
        old.ids.update(ids)
        for col in columns:
            values = part[col].to_numpy()
            old.carriers[col].update(ids[values > threshold])
            old.missing[col].update(ids[np.isnan(values)])
    return old


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _old_columns(path: Path, new: pd.DataFrame, gene: str) -> pd.DataFrame:
    """Return the columns of an old carriers file found in the new list.

    Parameters
    ----------
    path : `Path`
        Old carriers file.
    new : `pd.DataFrame`
        `load_new_list` output.
    gene : `str`
        Gene of the file; warned when its variants are of other genes.

    Returns
    -------
    columns : `pd.DataFrame`
        `_C.OLD_VARIANT` (column name), `_C.OLD_KEY`, `_C.NEW_KEY`,
        `_C.MATCH`, `_C.NEW_GENE`.
    """
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    cols = pd.DataFrame({_C.OLD_VARIANT: pd.Series(header, dtype="string")})
    cols[_C.OLD_KEY] = key_from_id(cols[_C.OLD_VARIANT])
    cols = cols.dropna(subset=[_C.OLD_KEY])
    found = match_to_new(cols[_C.OLD_KEY], new)
    cols = cols.merge(found, on=_C.OLD_KEY, how="left")
    n_variants = len(cols)
    cols = cols[cols[_C.NEW_KEY].notna()].merge(
        new[[_C.NEW_KEY, _C.NEW_GENE]], on=_C.NEW_KEY, how="left"
    )
    other = ~cols[_C.NEW_GENE].str.split(",").map(
        lambda genes: gene in genes
    ).astype(bool)
    if other.any():
        log_warn(
            f"{gene}: {int(other.sum())} of {len(cols)} matched column(s) of "
            f"{path.name} are variants of other genes in the new list "
            f"({_join_unique(cols.loc[other, _C.NEW_GENE])})"
        )
    log_info(
        f"{gene}: {n_variants} variant column(s) in {path.name}, "
        f"{len(cols)} in the new list"
    )
    return cols


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def compare_carriers(
    gene: str, columns: pd.DataFrame, old: OldCarriers, run: NewRun
) -> tuple[list[dict], list[pd.DataFrame]]:
    """Compare the carriers of one old file with the new run.

    Parameters
    ----------
    gene : `str`
        Gene of the old file.
    columns : `pd.DataFrame`
        `_old_columns` output.
    old : `OldCarriers`
        `stream_old_carriers` output for those columns.
    run : `NewRun`
        `read_new_run` output.

    Returns
    -------
    rows : `list` [`dict`]
        One count row per column.
    lost : `list` [`pd.DataFrame`]
        Lost carrier IDs per column and reason: `MarvelRun.ID`,
        `_C.OLD_GENE`, `_C.OLD_VARIANT`, `_C.NEW_KEY`, `_C.LOST_REASON`.
    """
    chunk_of = run.summary.set_index(_C.NEW_KEY)[_C.NEW_CHUNK]
    rows: list[dict] = []
    lost_frames: list[pd.DataFrame] = []
    for col in columns.itertuples(index=False):
        old_variant = getattr(col, _C.OLD_VARIANT)
        new_key = getattr(col, _C.NEW_KEY)
        old_c = old.carriers[old_variant]
        old_m = old.missing[old_variant]
        chunk = chunk_of.get(new_key, pd.NA)
        row = {
            _C.OLD_GENE: gene,
            _C.OLD_VARIANT: old_variant,
            _C.OLD_KEY: getattr(col, _C.OLD_KEY),
            _C.NEW_KEY: new_key,
            _C.MATCH: getattr(col, _C.MATCH),
            _C.NEW_GENE: getattr(col, _C.NEW_GENE),
            _C.NEW_CHUNK: chunk,
            _C.N_OLD_SAMPLES: len(old.ids),
            _C.N_OLD_CARRIERS: len(old_c),
            _C.N_OLD_MISSING: len(old_m),
        }
        reasons: dict[str, set[str]] = {}
        if pd.isna(chunk):
            reasons[_C.LOST_NOT_READ] = set(old_c)
            row.update({
                _C.N_NEW_SAMPLES: pd.NA, _C.NEW_N_CARRIERS: pd.NA,
                _C.N_BOTH: 0, _C.N_GAINED: pd.NA,
                _C.N_GAINED_OLD_MISSING: pd.NA,
                _C.N_GAINED_NOT_IN_OLD: pd.NA,
            })
        else:
            samples = run.samples[chunk]
            new_c = run.carriers[new_key]
            new_m = run.missing[new_key]
            lost = old_c - new_c
            not_sampled = lost - samples
            missing = (lost & new_m) - not_sampled
            reasons[_C.LOST_NOT_SAMPLED] = not_sampled
            reasons[_C.LOST_MISSING] = missing
            reasons[_C.LOST_NON_CARRIER] = lost - not_sampled - missing
            gained = new_c - old_c
            row.update({
                _C.N_NEW_SAMPLES: len(samples),
                _C.NEW_N_CARRIERS: len(new_c),
                _C.N_BOTH: len(old_c & new_c),
                _C.N_GAINED: len(gained),
                _C.N_GAINED_OLD_MISSING: len(gained & old_m),
                _C.N_GAINED_NOT_IN_OLD: len(gained - old.ids),
            })
        counts = {
            _C.N_LOST_NON_CARRIER: _C.LOST_NON_CARRIER,
            _C.N_LOST_MISSING: _C.LOST_MISSING,
            _C.N_LOST_NOT_SAMPLED: _C.LOST_NOT_SAMPLED,
            _C.N_LOST_NOT_READ: _C.LOST_NOT_READ,
        }
        for count_col, reason in counts.items():
            row[count_col] = len(reasons.get(reason, ()))
        row[_C.N_LOST] = sum(row[c] for c in counts)
        rows.append(row)
        for reason, ids in reasons.items():
            if ids:
                lost_frames.append(pd.DataFrame({
                    _R.ID: sorted(ids),
                    _C.OLD_GENE: gene,
                    _C.OLD_VARIANT: old_variant,
                    _C.NEW_KEY: new_key,
                    _C.LOST_REASON: reason,
                }))
    return rows, lost_frames


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _log_carrier_summary(table: pd.DataFrame) -> None:
    """Log the carrier comparison per old gene file.

    Parameters
    ----------
    table : `pd.DataFrame`
        Carrier comparison rows.

    Returns
    -------
    `None`
    """
    sums = [
        _C.N_OLD_CARRIERS, _C.N_BOTH, _C.N_LOST, _C.N_LOST_NON_CARRIER,
        _C.N_LOST_MISSING, _C.N_LOST_NOT_SAMPLED, _C.N_LOST_NOT_READ,
    ]
    for gene, group in table.groupby(_C.OLD_GENE, sort=False):
        totals = group[sums].sum().astype(int).to_dict()
        n_lossy = int((group[_C.N_LOST] > 0).sum())
        message = (
            f"{gene}: {len(group)} variant(s), {n_lossy} with lost "
            f"carriers; totals {totals}"
        )
        if n_lossy:
            log_warn(message)
        else:
            log_info(message)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# results

def load_old_results(
    genes: list[str], stores: Path = Paths.MARVEL_STORE
) -> pd.DataFrame:
    """Read the overall variant results of the old per-gene stores.

    Parameters
    ----------
    genes : `list` [`str`]
        Genes; a gene without a store is skipped (warned).
    stores : `Path`, optional, default: `Paths.MARVEL_STORE`
        Directory of the stores (`MARVEL_STORE_TEMPLATE`).

    Returns
    -------
    old : `pd.DataFrame`
        `_C.STORE_GENE`, `_C.OLD_VARIANT`, `_C.OLD_KEY`, `_C.OUTCOME`,
        `_C.MODEL` (new model name) and the `old_` value columns, one row
        per store gene, key, outcome and model (first kept, warned).
    """
    values = {
        _MC.CASES: _C.CASES,
        _MC.SAMPLES: _C.SAMPLES,
        _MC.EXPOSED: _C.EXPOSED,
        _MC.ESTIMATE: _C.BETA,
        _MC.SE: _C.SE,
        _MC.P_VALUE: _C.P,
    }
    keep = [
        _MC.MODEL_NAME, _MC.STRATIFICATION_NAME, _MC.VARIABLE, _MC.EXPOSURE,
        *values,
    ]
    frames = []
    for gene in genes:
        path = stores / MARVEL_STORE_TEMPLATE.format(gene=gene)
        if not path.exists():
            log_warn(f"{gene}: no old store {path}")
            continue
        store = pd.read_csv(path, sep="\t", dtype=str, usecols=keep)
        store = store[
            (store[_MC.STRATIFICATION_NAME] == _R.OVERALL)
            & store[_MC.MODEL_NAME].isin(Marvel.MODEL_MAP)
        ]
        store = store.assign(**{_C.OLD_KEY: key_from_id(store[_MC.EXPOSURE])})
        store = store.dropna(subset=[_C.OLD_KEY])
        old = pd.DataFrame({
            _C.STORE_GENE: gene,
            _C.OLD_VARIANT: store[_MC.EXPOSURE],
            _C.OLD_KEY: store[_C.OLD_KEY],
            _C.OUTCOME: store[_MC.VARIABLE],
            _C.MODEL: store[_MC.MODEL_NAME].map(Marvel.MODEL_MAP),
        })
        for source, target in values.items():
            old[_C.OLD_PREFIX + target] = pd.to_numeric(
                store[source], errors="coerce"
            )
        frames.append(old)
        log_info(f"{gene}: {len(old)} overall variant rows in {path.name}")
    if not frames:
        raise FileNotFoundError(f"no old stores in {stores}")
    old = pd.concat(frames, ignore_index=True)
    key = [_C.STORE_GENE, _C.OLD_KEY, _C.OUTCOME, _C.MODEL]
    dupes = old.duplicated(subset=key)
    if dupes.any():
        log_warn(f"{int(dupes.sum())} duplicate old result row(s), first kept")
    return old[~dupes]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def old_exposed_counts(old_results: pd.DataFrame) -> pd.Series:
    """Return the old carrier count per variant key.

    Parameters
    ----------
    old_results : `pd.DataFrame`
        `load_old_results` output.

    Returns
    -------
    exposed : `pd.Series`
        Old key -> max `Exposed` over its unadjusted overall rows.
    """
    unadjusted = Marvel.MODEL_MAP["model_1"]
    rows = old_results[old_results[_C.MODEL] == unadjusted]
    return rows.groupby(_C.OLD_KEY)[_C.OLD_PREFIX + _C.EXPOSED].max()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def load_new_results(path: Path) -> pd.DataFrame:
    """Read the overall exposure rows of the new per-variant results.

    The exposure row of a model is the one whose `term` starts with the
    exposure name (intercept and covariate rows are dropped). The
    `strata_ref` reference rows (`_R.FORMATTED` = `_R.REFERENCE`) start
    with it too and are dropped first, so the effect row is kept whatever
    the row order.

    Parameters
    ----------
    path : `Path`
        ``<prefix>.results.tsv.gz`` of the per-variant run.

    Returns
    -------
    new : `pd.DataFrame`
        `_C.NEW_KEY`, `_C.OUTCOME`, `_C.MODEL`, the `new_` value columns
        and `_C.NEW_REMARKS`.

    Raises
    ------
    FileNotFoundError
        If `path` does not exist.
    """
    if not path.exists():
        raise FileNotFoundError(
            f"new per-variant results not found: {path} (run the final "
            "stage with config/marvel/variant_all.toml first)"
        )
    results = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    results = results[results[_R.STRATUM] == _R.OVERALL]
    if _R.FORMATTED in results.columns:
        reference = results[_R.FORMATTED].str.strip() == _R.REFERENCE
        log_info(f"{int(reference.sum())} strata_ref reference row(s) dropped")
        results = results[~reference]
    exposure = results[_R.EXPOSURE].str.strip()
    term = results[_R.TERM].str.strip()
    is_exposure = np.array(
        [t.startswith(e) for t, e in zip(term, exposure)], dtype=bool
    )
    results = results[is_exposure]
    values = {
        _R.N_CASES: _C.CASES,
        _R.N_SAMPLES: _C.SAMPLES,
        _R.N_EXPOSED: _C.EXPOSED,
        _R.ESTIMATE: _C.BETA,
        _R.SE: _C.SE,
        _R.P_VALUE: _C.P,
    }
    new = pd.DataFrame({
        _C.NEW_KEY: key_from_id(results[_R.EXPOSURE]),
        _C.OUTCOME: results[_R.OUTCOME],
        _C.MODEL: results[_R.COVARIATE_MODEL],
    })
    for source, target in values.items():
        new[_C.NEW_PREFIX + target] = pd.to_numeric(
            results[source], errors="coerce"
        )
    new[_C.NEW_REMARKS] = results[_R.REMARKS].replace("", pd.NA)
    new = new.dropna(subset=[_C.NEW_KEY])
    key = [_C.NEW_KEY, _C.OUTCOME, _C.MODEL]
    dupes = new.duplicated(subset=key)
    if dupes.any():
        log_warn(f"{int(dupes.sum())} duplicate new result row(s), first kept")
    log_info(f"{int((~dupes).sum())} new overall variant rows in {path.name}")
    return new[~dupes]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def compare_results(
    old: pd.DataFrame, new: pd.DataFrame, matches: pd.DataFrame
) -> pd.DataFrame:
    """Join old and new results per variant, outcome and model.

    Parameters
    ----------
    old : `pd.DataFrame`
        `load_old_results` output.
    new : `pd.DataFrame`
        `load_new_results` output.
    matches : `pd.DataFrame`
        `match_to_new` output covering the old result keys.

    Returns
    -------
    table : `pd.DataFrame`
        Old rows of variants in the new list (with the new values where
        the new run has them) and the new rows without an old row, plus
        `_C.BETA_DIFF`, `_C.Z_DIFF` and `_C.SAME_SIGN`. Swapped matches
        are joined as they are (see `_C.MATCH`).
    """
    old = old.merge(matches, on=_C.OLD_KEY, how="left")
    old = old[old[_C.NEW_KEY].notna()]
    key = [_C.NEW_KEY, _C.OUTCOME, _C.MODEL]
    table = old.merge(new, on=key, how="outer")
    old_b = table[_C.OLD_PREFIX + _C.BETA]
    new_b = table[_C.NEW_PREFIX + _C.BETA]
    old_se = table[_C.OLD_PREFIX + _C.SE]
    new_se = table[_C.NEW_PREFIX + _C.SE]
    table[_C.BETA_DIFF] = new_b - old_b
    table[_C.Z_DIFF] = table[_C.BETA_DIFF] / np.sqrt(old_se**2 + new_se**2)
    both = old_b.notna() & new_b.notna()
    table[_C.SAME_SIGN] = (np.sign(old_b) == np.sign(new_b)).where(both)
    value_cols = [
        prefix + col
        for col in (_C.CASES, _C.SAMPLES, _C.EXPOSED, _C.BETA, _C.SE, _C.P)
        for prefix in (_C.OLD_PREFIX, _C.NEW_PREFIX)
    ]
    order = [
        _C.STORE_GENE, _C.OLD_VARIANT, _C.OLD_KEY, _C.NEW_KEY, _C.MATCH,
        _C.OUTCOME, _C.MODEL, *value_cols, _C.BETA_DIFF, _C.Z_DIFF,
        _C.SAME_SIGN, _C.NEW_REMARKS,
    ]
    return table[order]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _log_results_summary(table: pd.DataFrame) -> None:
    """Log the results comparison per model.

    Parameters
    ----------
    table : `pd.DataFrame`
        `compare_results` output.

    Returns
    -------
    `None`
    """
    for model, group in table.groupby(_C.MODEL, sort=False):
        both = group[_C.SAME_SIGN].notna()
        n_old_only = int(
            (group[_C.OLD_PREFIX + _C.BETA].notna()
             & group[_C.NEW_PREFIX + _C.BETA].isna()).sum()
        )
        n_new_only = int(group[_C.STORE_GENE].isna().sum())
        same = int(group.loc[both, _C.SAME_SIGN].astype(bool).sum())
        big = int((group[_C.Z_DIFF].abs() > 2).sum())
        log_info(
            f"results {model}: {int(both.sum())} joined rows, {same} same "
            f"sign, {big} with |z_diff| > 2; {n_old_only} old only, "
            f"{n_new_only} new only"
        )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# main step

def compare_marvel_runs(
    genes: list[str],
    run_dir: Path,
    new_list: Path,
    variant_prefix: str,
    old_carriers_template: str,
    id_column: str = Ukb.ID_COL,
    threshold: float = Marvel.CARRIER_THR,
    chunk_rows: int = OLD_CARRIERS_CHUNK_ROWS,
    skip_results: bool = False,
    old_stores: Path = Paths.MARVEL_STORE,
    out_dir: Path = _COMPARISON,
    lost_out: Path = _LOST_CARRIERS,
) -> None:
    """Write the variant-list, carrier and results comparisons.

    Parameters
    ----------
    genes : `list` [`str`]
        Genes of the old lists, carriers files and stores.
    run_dir : `Path`
        New MARVELous run directory.
    new_list : `Path`
        New variant list.
    variant_prefix : `str`
        `output.prefix` of the new per-variant run.
    old_carriers_template : `str`
        Old carriers path with ``{gene}``.
    id_column : `str`, optional, default: `Ukb.ID_COL`
        Sample ID column of the old carriers files.
    threshold : `float`, optional, default: `Marvel.CARRIER_THR`
        Carrier threshold (dosage / old value above it).
    chunk_rows : `int`, optional, default: `OLD_CARRIERS_CHUNK_ROWS`
        Rows per chunk of the old carriers files.
    skip_results : `bool`, optional, default: `False`
        Skip the results comparison (no per-variant run yet).
    old_stores : `Path`, optional, default: `Paths.MARVEL_STORE`
        Directory of the old per-gene stores.
    out_dir : `Path`, optional, default: `_COMPARISON`
        Directory of the three summary tables.
    lost_out : `Path`, optional, default: `_LOST_CARRIERS`
        Lost carriers file (individual-level, keep it out of `results/`).

    Returns
    -------
    `None`

    Notes
    -----
    Writes `_VARIANT_LISTS_NAME`, `_CARRIERS_NAME` and `_RESULTS_NAME`
    (counts and summary statistics) in `out_dir`, and `lost_out`
    (individual-level).
    """
    lists_out = out_dir / _VARIANT_LISTS_NAME
    carriers_out = out_dir / _CARRIERS_NAME
    results_out = out_dir / _RESULTS_NAME
    log_stage("variant lists")
    old_list = load_old_lists(genes)
    new = load_new_list(new_list)
    old_results = load_old_results(genes, old_stores)
    old_keys = pd.concat(
        [old_list[_C.OLD_KEY], old_results[_C.OLD_KEY]], ignore_index=True
    )
    matches = match_to_new(old_keys, new)
    run = read_new_run(run_dir, threshold)
    lists = compare_variant_lists(
        old_list, new, matches, run.summary, old_exposed_counts(old_results)
    )
    _log_list_summary(lists)
    _write_table_atomic(lists, lists_out)

    log_stage("carriers")
    rows: list[dict] = []
    lost: list[pd.DataFrame] = []
    for gene in genes:
        path = Path(old_carriers_template.format(gene=gene))
        if not path.exists():
            log_warn(f"{gene}: no old carriers file {path}")
            continue
        columns = _old_columns(path, new, gene)
        old = stream_old_carriers(
            path, columns[_C.OLD_VARIANT].tolist(), id_column, threshold,
            chunk_rows,
        )
        # a low overlap means another ID space (UKB application)
        largest = max(run.samples.values(), key=len)
        log_info(
            f"{gene}: {len(old.ids)} old samples, {len(old.ids & largest)} "
            f"of them in the largest new chunk ({len(largest)} samples)"
        )
        gene_rows, gene_lost = compare_carriers(gene, columns, old, run)
        rows.extend(gene_rows)
        lost.extend(gene_lost)
    if rows:
        carriers = pd.DataFrame(rows)
        _log_carrier_summary(carriers)
        _write_table_atomic(carriers, carriers_out)
        lost_ids = (
            pd.concat(lost, ignore_index=True) if lost
            else pd.DataFrame(columns=[
                _R.ID, _C.OLD_GENE, _C.OLD_VARIANT, _C.NEW_KEY,
                _C.LOST_REASON,
            ])
        )
        _write_table_atomic(lost_ids, lost_out)
    else:
        log_warn("no old carriers files: carriers not compared")

    if skip_results:
        log_warn("--skip-results: results not compared")
        return
    log_stage("results")
    new_results = load_new_results(
        run_dir / f"{variant_prefix}{_R.RESULTS_SUFFIX}"
    )
    results = compare_results(old_results, new_results, matches)
    _log_results_summary(results)
    _write_table_atomic(results, results_out)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Compare the new MARVELous run with the old per-gene marvel "
            "runs: variant lists, carriers and per-variant results."
        )
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        default=Paths.MARVEL_RUN,
        help="new MARVELous run directory (default: %(default)s)",
    )
    parser.add_argument(
        "--new-list",
        type=Path,
        default=FileNames.LIPID_VARIANTS,
        help="new variant list (default: %(default)s)",
    )
    parser.add_argument(
        "--variant-prefix",
        default=MARVEL_VARIANT_PREFIX,
        help="output.prefix of the per-variant run (default: %(default)s)",
    )
    parser.add_argument(
        "--old-carriers",
        default=OLD_CARRIERS_TEMPLATE,
        help="old carriers files, with {gene} (default: %(default)s)",
    )
    parser.add_argument(
        "--id-column",
        default=Ukb.ID_COL,
        help="ID column of the old carriers files (default: %(default)s)",
    )
    parser.add_argument(
        "--genes",
        nargs="+",
        help="genes to compare (default: every gene in gene_list.txt)",
    )
    parser.add_argument(
        "--skip-results",
        action="store_true",
        help="compare variant lists and carriers only",
    )
    parser.add_argument(
        "--old-stores",
        type=Path,
        default=Paths.MARVEL_STORE,
        help="directory of the old per-gene stores (default: %(default)s)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_COMPARISON,
        help="directory of the summary tables (default: %(default)s)",
    )
    parser.add_argument(
        "--lost-out",
        type=Path,
        default=_LOST_CARRIERS,
        help=(
            "lost carriers file, individual-level, keep it out of results/ "
            "(default: %(default)s)"
        ),
    )
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    args = parser.parse_args()
    if "{gene}" not in args.old_carriers:
        parser.error("--old-carriers must contain {gene}")
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Entry point

def main() -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser)

    with runlog_setup(
        root=Paths.HERE, order=RunlogOrder.COMPARE_MARVEL_RUNS
    ):
        genes = args.genes or read_genes(FileNames.GENE_LIST)
        compare_marvel_runs(
            genes,
            args.run_dir,
            args.new_list,
            args.variant_prefix,
            args.old_carriers,
            id_column=args.id_column,
            skip_results=args.skip_results,
            old_stores=args.old_stores,
            out_dir=args.out_dir,
            lost_out=args.lost_out,
        )


if __name__ == "__main__":
    main()
