#!/usr/bin/env python3
"""
Carrier tables of one aou-aggregate run, masked together.

Builds, from the ``aou-aggregate`` output of every extracted source group
(``<prefix>.aggregate*.tsv.gz``), the four tables of a run:

- genes: per source set one row per gene plus a ``total`` row
  (``carrier_overview.py``)
- genes QC: carriers before and after genotype QC (``qc_overview.py``)
- variants: variants with carriers plus their annotation
  (``variant_carriers.py``)
- variants QC: per variant site filter and carriers lost (raw only)

All counts of the four tables go into one `CountSystem`, with the rules
of the three modules as seed, and are masked together (`mask_counts`): a
hidden count shows ``<20`` or an upper limit built from shown values and
20s, never ``masked``. A frequency or statistic of a hidden count shows
`NOT_SHOWN`; so does a mean that gives away 1-19 people with more than
one allele. Masking uses every extracted source set; only then are the
rows of ``--analyse`` kept, so a cell has the same value or label for
every ``Sources.ANALYSE``. Per-variant sets (``genotype_sources.py``) are
always kept.

Raw tables hold participant-level counts: write them to the mounted
workspace bucket. Only the ``*_masked.tsv.gz`` files may leave AoU.
Pandas only; copy next to ``aou_functions.py``, ``count_masking.py``,
``genotype_sources.py``, ``carrier_overview.py``, ``qc_overview.py`` and
``variant_carriers.py`` on Workbench. Identical in lipid_adem and rv_gen.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

import carrier_overview as co
import qc_overview as qo
import variant_carriers as vc
from aou_functions import (
    CARRIERS_COL,
    PRIMARY_LABEL,
    SOURCE_SEP,
    SOURCES_COL,
    VARIANTS_SUFFIX,
    AouError,
    run_cli,
    write_all,
)
from count_masking import NOT_SHOWN, CountSystem, is_small, mask_counts
from genotype_sources import is_genotype_source, split_genotype

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "carrier_tables"
_LOG = logging.getLogger(PROG_NAME)
GENE_COL: str = co.GENE_COL
TOTAL: str = co.TOTAL_LABEL
SITE_FAIL_SUFFIX: str = "aggregate_site_fail.tsv.gz"
# variant count columns and the allele count behind allele_freq
GENOTYPES: tuple[str, ...] = vc.GENOTYPE_COLUMNS
ALLELES: str = "n_alleles"
# output name -> table; raw files stay in the workspace
RAW_NAMES: dict[str, str] = {
    "genes": "genes_raw.tsv.gz",
    "genes_qc": "genes_qc_raw.tsv.gz",
    "variants": "variants_raw.tsv.gz",
    "variants_qc": "variants_qc_raw.tsv.gz",
}
MASKED_NAMES: dict[str, str] = {
    "genes": "genes_masked.tsv.gz",
    "genes_qc": "genes_qc_masked.tsv.gz",
    "variants": "variants_masked.tsv.gz",
}


class TablesError(AouError):
    """The carrier tables cannot be made."""


@dataclass
class RunTables:
    """The raw tables of one run (every extracted source set).

    Attributes
    ----------
    genes, genes_qc : `pd.DataFrame`
        Gene overview and genes QC table, same index and rows.
    variants : `pd.DataFrame`
        Variants with carriers plus annotation (`vc.carriers_table`).
    variants_qc : `pd.DataFrame`
        Per-variant QC table (raw only).
    all_variants : `pd.DataFrame`
        The `aggregate` per-variant table, also variants without
        carriers.
    """

    genes: pd.DataFrame
    genes_qc: pd.DataFrame
    variants: pd.DataFrame
    variants_qc: pd.DataFrame
    all_variants: pd.DataFrame


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# RAW TABLES


def build_tables(
    summary: pd.DataFrame,
    counts: pd.DataFrame,
    variants: pd.DataFrame,
    annotation: pd.DataFrame,
    site_fail: pd.DataFrame | None,
) -> RunTables:
    """Build the raw tables of every source set.

    Parameters
    ----------
    summary, counts : `pd.DataFrame`
        The `aggregate` summary and per person counts.
    variants : `pd.DataFrame`
        The `aggregate` per-variant table, every cell a string.
    annotation : `pd.DataFrame`
        The variant list given to aou-carriers, every cell a string.
    site_fail : `pd.DataFrame` or `None`
        The `aggregate` site-fail table; `None` without site filters.

    Returns
    -------
    tables : `RunTables`
        The raw tables.
    """
    summary = co.select_sources(summary, None)
    genes = co.build_overview(summary, counts)
    genes_qc = qo.genes_qc_table(summary, counts)
    carriers = vc.carriers_table(variants, annotation, None)
    variants_qc = qo.variants_qc_table(variants, site_fail)
    return RunTables(genes, genes_qc, carriers, variants_qc, variants)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# COUNTS AND RELATIONS


def _set(sources: str) -> frozenset[str]:
    """Return the sources of a source set as a set."""
    return frozenset(sources.split(SOURCE_SEP))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _variant_counts(system: CountSystem, variants: pd.DataFrame) -> None:
    """Add the per-variant counts and ``carriers = het + hom + hemi``.

    Parameters
    ----------
    system : `CountSystem`
        Changed in place.
    variants : `pd.DataFrame`
        All `aggregate` variants; those without carriers are not in the
        variant list, so their counts are implicit.
    """
    columns = (*vc.COUNT_COLUMNS,)
    for row in variants.itertuples(index=False):
        values = {c: int(getattr(row, c)) for c in columns}
        values[ALLELES] = (
            values["n_het"] + 2 * values["n_hom_alt"] + values["n_hemi"]
        )
        listed = values[CARRIERS_COL] > 0
        key = row.key
        for column, value in values.items():
            if listed:
                system.add(("v", key, column), value)
            else:
                system.add_implicit(("v", key, column), value)
        system.sum_of(
            ("v", key, CARRIERS_COL), [("v", key, c) for c in GENOTYPES]
        )
        system.relate({
            ("v", key, ALLELES): 1, ("v", key, "n_het"): -1,
            ("v", key, "n_hom_alt"): -2, ("v", key, "n_hemi"): -1,
        })


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _members(
    variants: pd.DataFrame, gene: str, sources: frozenset[str]
) -> list[str]:
    """Keys of the variants in a gene with a source in ``sources``."""
    out = []
    for key, genes, var_sources in zip(
        variants["key"], variants[GENE_COL], variants[SOURCES_COL],
        strict=True,
    ):
        if gene not in genes.split(SOURCE_SEP):
            continue
        if _set(co.source_key(var_sources)) & sources:
            out.append(key)
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def count_system(tables: RunTables) -> CountSystem:
    """All counts of the run's tables and the relations between them.

    Parameters
    ----------
    tables : `RunTables`
        The raw tables.

    Returns
    -------
    system : `CountSystem`
        Keys: ``("n", sources, gene)`` carriers after QC (genes table
        and ``n_carriers_pass`` of the genes QC table: one count),
        ``("called", ...)``, ``("lost", ...)`` and ``("v", key, column)``
        per variant.

    Notes
    -----
    Relations: per variant carriers = het + hom + hemi and its allele
    count; a gene row is the union of its variants and at least each
    one's carriers, FT fails and FT missing before QC; a total is the
    union of its genes; called = pass + lost; a source set holds the sets
    it contains and is the union of two that split it; a per-variant set
    is het + hom, which are the variant's own het and hom counts.
    """
    system = CountSystem()
    genes, qc = tables.genes, tables.genes_qc
    variants = tables.all_variants
    _variant_counts(system, variants)
    rows = list(zip(genes[SOURCES_COL], genes[GENE_COL], strict=True))
    for (sources, gene), n in zip(rows, genes[CARRIERS_COL], strict=True):
        system.add(("n", sources, gene), int(n))
    for sources, gene, called, lost in zip(
        qc[SOURCES_COL], qc[GENE_COL], qc[qo.CALLED_CARRIERS],
        qc[qo.LOST_CARRIERS], strict=True,
    ):
        if called == qo.NOT_AVAILABLE:
            continue
        system.add(("called", sources, gene), int(called))
        system.add(("lost", sources, gene), int(lost))
        system.sum_of(
            ("called", sources, gene),
            [("n", sources, gene), ("lost", sources, gene)],
        )
    per_set: dict[str, list[str]] = {}
    for sources, gene in rows:
        parts = split_genotype(sources)
        if parts is not None:
            base = ("n", parts[0], gene)
            system.sum_of(base, [
                ("n", f"{parts[0]}_{g}", gene) for g in ("het", "hom")
            ])
            continue
        if gene == TOTAL:
            continue
        per_set.setdefault(sources, []).append(gene)
        members = _members(variants, gene, _set(sources))
        if not members:
            continue
        system.union_of(
            ("n", sources, gene), [("v", k, CARRIERS_COL) for k in members],
            ("variant_overlap", sources, gene),
        )
        if is_genotype_source(sources) and len(members) == 1:
            for name, column in (("het", "n_het"), ("hom", "n_hom_alt")):
                system.sum_of(
                    ("n", f"{sources}_{name}", gene),
                    [("v", members[0], column)],
                )
        if ("called", sources, gene) in system.values:
            for k in members:
                system.relate({
                    ("v", k, CARRIERS_COL): 1, ("v", k, "n_ft_fail"): 1,
                    ("v", k, "n_ft_missing"): 1,
                    ("called", sources, gene): -1,
                }, equal=False)
    for sources, gene_list in per_set.items():
        if ("n", sources, TOTAL) in system.values:
            system.union_of(
                ("n", sources, TOTAL),
                [("n", sources, g) for g in gene_list],
                ("gene_overlap", sources),
            )
    _nested_sets(system, rows)
    return system


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _nested_sets(system: CountSystem, rows: list[tuple[str, str]]) -> None:
    """Add the relations between source sets of one gene (or the total).

    Parameters
    ----------
    system : `CountSystem`
        Changed in place.
    rows : `list` [`tuple` [`str`, `str`]]
        (sources, gene) of every genes-table row.
    """
    by_gene: dict[str, list[str]] = {}
    for sources, gene in rows:
        if split_genotype(sources) is None:
            by_gene.setdefault(gene, []).append(sources)
    for gene, sets in by_gene.items():
        for big in sets:
            for small in sets:
                if not _set(small) < _set(big):
                    continue
                for kind in ("n", "called"):
                    b, s = (kind, big, gene), (kind, small, gene)
                    if b in system.values and s in system.values:
                        system.contains(b, s, (f"{kind}_only", big, small,
                                               gene))
                rest = SOURCE_SEP.join(sorted(_set(big) - _set(small)))
                if rest in sets and small < rest:
                    system.union_of(
                        ("n", big, gene),
                        [("n", small, gene), ("n", rest, gene)],
                        ("split_overlap", big, small, gene),
                    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING


def seed_cells(tables: RunTables) -> set[tuple[str, ...]]:
    """Counts the rules of the three table modules hide.

    Parameters
    ----------
    tables : `RunTables`
        The raw tables.

    Returns
    -------
    keys : `set` [`tuple` [`str`, ...]]
        Count keys of `count_system`: genes rules 1-5
        (``carrier_overview._hidden_cells``), the before-QC rules
        (``qc_overview._hidden_called``), lost carriers when pass or
        called is hidden, and the per-variant rules
        (``variant_carriers.mask_variant_row``).
    """
    genes, qc = tables.genes, tables.genes_qc
    variants = tables.all_variants
    keys: set[tuple[str, ...]] = set()
    hidden = co._hidden_cells(genes, variants[list(co.VARIANT_COLUMNS)])
    for i in hidden:
        keys.add(("n", genes.at[i, SOURCES_COL], genes.at[i, GENE_COL]))
    called = qo._hidden_called(qc, set(hidden))
    for i in qc.index:
        if qc.at[i, qo.CALLED_CARRIERS] == qo.NOT_AVAILABLE:
            continue
        row = (qc.at[i, SOURCES_COL], qc.at[i, GENE_COL])
        if i in called:
            keys.add(("called", *row))
        if i in called or i in hidden:
            keys.add(("lost", *row))
    for _, row in tables.variants.iterrows():
        masked = vc.mask_variant_row(row)
        for column in vc.COUNT_COLUMNS:
            if masked[column] != row[column]:
                keys.add(("v", row["key"], column))
        if masked["allele_freq"] != row["allele_freq"]:
            keys.add(("v", row["key"], ALLELES))
    return keys


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _mean_shown(n_carriers: int, mean: object) -> bool:
    """Whether a mean allele count can be shown next to its carriers.

    ``mean * n_carriers - n_carriers`` is the number of extra alleles; with
    a maximum of 2 that is the people with two, so it must not be 1-19.
    """
    try:
        extra = round(float(mean) * n_carriers) - n_carriers
    except (TypeError, ValueError):
        return True
    return not is_small(extra)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_tables(tables: RunTables) -> dict[str, pd.DataFrame]:
    """Mask the genes, genes QC and variants tables together.

    Parameters
    ----------
    tables : `RunTables`
        The raw tables (every source set).

    Returns
    -------
    masked : `dict` [`str`, `pd.DataFrame`]
        ``genes``, ``genes_qc`` and ``variants`` (`MASKED_NAMES` keys),
        same rows and columns as the raw tables. A hidden count holds its
        label (`count_masking.mask_counts`); its frequency and stats hold
        `NOT_SHOWN`.
    """
    labels = mask_counts(count_system(tables), seed_cells(tables))
    genes = tables.genes.astype(object).copy()
    for i in genes.index:
        key = ("n", genes.at[i, SOURCES_COL], genes.at[i, GENE_COL])
        if key in labels:
            genes.at[i, CARRIERS_COL] = labels[key]
            for column in (co.FREQ_COL, *co.STAT_COLUMNS):
                genes.at[i, column] = NOT_SHOWN
        elif not _mean_shown(int(tables.genes.at[i, CARRIERS_COL]),
                             genes.at[i, "mean"]):
            genes.at[i, "mean"] = NOT_SHOWN
    qc = tables.genes_qc.copy()
    for i in qc.index:
        row = (qc.at[i, SOURCES_COL], qc.at[i, GENE_COL])
        qc.at[i, qo.PASS_CARRIERS] = genes.at[i, CARRIERS_COL]
        for kind, column in (("called", qo.CALLED_CARRIERS),
                             ("lost", qo.LOST_CARRIERS)):
            qc.at[i, column] = labels.get((kind, *row), qc.at[i, column])
    for column in (qo.CALLED_CARRIERS, qo.PASS_CARRIERS, qo.LOST_CARRIERS):
        qc[column] = qc[column].astype(str)
    variants = tables.variants.astype(object).copy()
    for i in variants.index:
        key = variants.at[i, "key"]
        for column in vc.COUNT_COLUMNS:
            if ("v", key, column) in labels:
                variants.at[i, column] = labels[("v", key, column)]
        if ("v", key, CARRIERS_COL) in labels:
            variants.at[i, "carrier_freq"] = NOT_SHOWN
        if ("v", key, ALLELES) in labels or any(
            ("v", key, c) in labels for c in GENOTYPES
        ):
            variants.at[i, "allele_freq"] = NOT_SHOWN
    return {"genes": genes, "genes_qc": qc, "variants": variants}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ANALYSE


def analysed_set(sources: str, analyse: frozenset[str] | None) -> bool:
    """Whether a genes-table source set is one to report.

    Parameters
    ----------
    sources : `str`
        A source set, or a het / hom row name.
    analyse : `frozenset` [`str`] or `None`
        Sources to analyse; `None` keeps every set.

    Returns
    -------
    keep : `bool`
        True for a per-variant set and its genotype rows, and for a set
        of analysed sources only.
    """
    parts = split_genotype(sources)
    if parts is not None or is_genotype_source(sources):
        return True
    return analyse is None or _set(sources) <= analyse


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def analysed_variant(sources: str, analyse: frozenset[str] | None) -> bool:
    """Whether a variant has an analysed or a per-variant source."""
    if analyse is None:
        return True
    parts = _set(co.source_key(sources))
    return bool(parts & analyse) or any(is_genotype_source(p) for p in parts)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def select_rows(
    tables: dict[str, pd.DataFrame], analyse: frozenset[str] | None
) -> dict[str, pd.DataFrame]:
    """Keep the rows (and annotation fields) of the analysed sources.

    Parameters
    ----------
    tables : `dict` [`str`, `pd.DataFrame`]
        Tables by `RAW_NAMES` / `MASKED_NAMES` key.
    analyse : `frozenset` [`str`] or `None`
        Sources to analyse; `None` keeps everything.

    Returns
    -------
    selected : `dict` [`str`, `pd.DataFrame`]
        The same tables, rows kept in order, index reset. The variants
        tables lose the annotation fields of sources not analysed.
    """
    out = {}
    unused = set()
    if analyse is not None:
        unused = {
            f for s, fields in vc.SOURCE_FIELDS.items()
            if s not in analyse and not s.startswith("selectedgof")
            for f in fields
        }
    for name, table in tables.items():
        if name.startswith("genes"):
            keep = [analysed_set(s, analyse) for s in table[SOURCES_COL]]
        else:
            keep = [analysed_variant(s, analyse) for s in table[SOURCES_COL]]
        part = table[keep].reset_index(drop=True)
        drop = [c for c in part.columns if c in unused]
        out[name] = part.drop(columns=drop)
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def parse_analyse(text: str) -> frozenset[str] | None:
    """Comma-separated sources (lower case); empty gives `None` (all)."""
    parts = {s.strip().lower() for s in text.split(SOURCE_SEP)}
    parts.discard("")
    return frozenset(parts) or None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING AND WRITING


def run_tables(
    prefix: str,
    annotation_path: Path,
    raw_prefix: str,
    masked_prefix: str,
    analyse: frozenset[str] | None,
) -> dict[str, Path]:
    """Build, mask, select and write the tables of one run.

    Parameters
    ----------
    prefix : `str`
        ``-o[.<label>]`` prefix of the `aggregate` run (local).
    annotation_path : `Path`
        Variant list given to aou-carriers.
    raw_prefix, masked_prefix : `str`
        Output prefixes of the raw (workspace only) and masked tables.
    analyse : `frozenset` [`str`] or `None`
        Sources to report; `None`: all.

    Returns
    -------
    written : `dict` [`str`, `Path`]
        ``<table>_raw`` and ``<table>_masked`` paths.

    Raises
    ------
    TablesError
        If an analysed source is not in the run.
    """
    summary, counts, _ = co.read_aggregate(prefix)
    variants = vc.read_tsv(Path(f"{prefix}.{VARIANTS_SUFFIX}"),
                           vc.VARIANT_REQUIRED)
    annotation = vc.read_tsv(annotation_path, (
        vc.ANNOT_CHR, vc.ANNOT_POS, vc.ANNOT_REF, vc.ANNOT_ALT,
        vc.ANNOT_SOURCE,
    ))
    site_fail = None
    if Path(f"{prefix}.{SITE_FAIL_SUFFIX}").is_file():
        site_fail = vc.read_tsv(Path(f"{prefix}.{SITE_FAIL_SUFFIX}"),
                                qo.SITE_FAIL_COLUMNS)
    present = {
        s for cell in summary[SOURCES_COL] for s in _set(co.source_key(cell))
    }
    if analyse is not None and analyse - present:
        raise TablesError(
            f"analysed source(s) not extracted: "
            f"{', '.join(sorted(analyse - present))}"
        )
    tables = build_tables(summary, counts, variants, annotation, site_fail)
    raw = {
        "genes": tables.genes, "genes_qc": tables.genes_qc,
        "variants": tables.variants, "variants_qc": tables.variants_qc,
    }
    masked = mask_tables(tables)
    written: dict[str, Path] = {}
    out: dict[Path, pd.DataFrame] = {}
    for name, table in select_rows(raw, analyse).items():
        path = Path(f"{raw_prefix}_{RAW_NAMES[name]}")
        written[f"{name}_raw"] = path
        out[path] = table
    for name, table in select_rows(masked, analyse).items():
        path = Path(f"{masked_prefix}_{MASKED_NAMES[name]}")
        written[f"{name}_masked"] = path
        out[path] = table
    write_all(out)
    _LOG.info("hidden counts labelled; %s",
              f"{PRIMARY_LABEL} or a limit, never a count of 1-19")
    return written


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI


def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME, description=__doc__.split("\n\n")[0].strip()
    )
    parser.add_argument("--prefix", required=True,
                        help="aou-aggregate -o[.<label>] prefix (local)")
    parser.add_argument("--annotation", required=True, type=Path,
                        help="variant list given to aou-carriers")
    parser.add_argument("--raw-prefix", required=True,
                        help="prefix of the raw tables (workspace only)")
    parser.add_argument("--masked-prefix", required=True,
                        help="prefix of the masked tables")
    parser.add_argument("--analyse", default="",
                        help="comma-separated sources to report "
                        "(default: all)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="debug logs")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None
) -> argparse.Namespace:
    """Parse the arguments."""
    return parser.parse_args(argv)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Run `run_tables` with the parsed arguments."""
    run_tables(args.prefix, args.annotation, args.raw_prefix,
               args.masked_prefix, parse_analyse(args.analyse))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point."""
    args = _parse_cmd_args(_init_cmd_args(), argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
