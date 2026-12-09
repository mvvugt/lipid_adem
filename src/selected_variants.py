#!/usr/bin/env python3
"""
Per-variant sources for the selected GoF variants, for aou-aggregate.

Writes a copy of a var_annot variant list in which every ``SelectedGoF``
row gets its own source ``SelectedGoF_<rsid>`` (rsid: first word of the
``name`` column of ``data/raw/selected_variants.tsv``). aou-aggregate
lower-cases the sources, so each selected variant becomes its own
category ``<GENE>_selectedgof_<rsid>``. As that category holds one
variant, its allele count is the genotype: 1 het, 2 hom-alt. Rows of
other sources, the row order and every other column stay as they are.

Also holds the names shared by ``carrier_overview.py``, ``qc_overview.py``
and ``aou_carrier_events.py``: what a per-variant source is, and the het
and hom rows (``<name>_het``, ``<name>_hom``) they add.

The output holds the same per-site annotation as the input: keep it in
the workspace. Pandas only.
"""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging

import pandas as pd

from aou_functions import AouError, exists, run_cli, write_table
from project_constants import VariantSource

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "selected_variants"
_LOG = logging.getLogger(PROG_NAME)
# source of the selected variants in the variant list
SELECTED_SOURCE: str = VariantSource.SELECTED_GOF
# start of a per-variant source as aou-aggregate writes it (lower case)
GENOTYPE_PREFIX: str = f"{SELECTED_SOURCE.lower()}_"
# genotype rows of a per-variant category and their allele count
HET: str = "het"
HOM: str = "hom"
GENOTYPE_COUNTS: dict[str, int] = {HET: 1, HOM: 2}
# variant-list and selected-variants columns used
LIST_COLUMNS: tuple[str, ...] = ("chr", "pos", "a1", "a2", "source")
SELECTED_COLUMNS: tuple[str, ...] = ("chr", "pos", "a1", "a2", "name")
SOURCE_COL: str = "source"


class SelectedError(AouError):
    """The selected variants do not match the variant list."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# NAMES

def rsid(name: str) -> str:
    """Return the rsid of a selected-variants name.

    Parameters
    ----------
    name : `str`
        The ``name`` cell, e.g. ``"rs5882 (V422I)"``.

    Returns
    -------
    rsid : `str`
        The first word, e.g. ``"rs5882"``.
    """
    return name.split()[0]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def is_genotype_source(sources: str) -> bool:
    """Return whether a source set is one per-variant source.

    Parameters
    ----------
    sources : `str`
        A source set, e.g. ``"selectedgof_rs5882"`` or ``"am,ptv"``.

    Returns
    -------
    per_variant : `bool`
        True for a single source `GENOTYPE_PREFIX` + rsid (any case);
        False for ``selectedgof`` itself, a combined set, or a genotype
        row name (``..._het``, ``..._hom``).
    """
    key = sources.strip().lower()
    if "," in key or not key.startswith(GENOTYPE_PREFIX):
        return False
    if len(key) == len(GENOTYPE_PREFIX):
        return False
    return not any(key.endswith(f"_{g}") for g in GENOTYPE_COUNTS)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def split_genotype(sources: str) -> tuple[str, str] | None:
    """Split a genotype row name into its per-variant source and genotype.

    Parameters
    ----------
    sources : `str`
        E.g. ``"selectedgof_rs5882_het"``.

    Returns
    -------
    parts : `tuple` [`str`, `str`] or `None`
        ``("selectedgof_rs5882", "het")``; `None` when ``sources`` is not
        a per-variant source followed by ``_het`` or ``_hom``.
    """
    for genotype in GENOTYPE_COUNTS:
        suffix = f"_{genotype}"
        if sources.endswith(suffix):
            base = sources[: -len(suffix)]
            if is_genotype_source(base):
                return base, genotype
    return None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def genotype_label(name: str, genotype: str) -> str:
    """Return the row name of one genotype, e.g. ``CETP_..._rs5882_het``.

    Parameters
    ----------
    name : `str`
        Category or source set of the variant.
    genotype : `str`
        `HET` or `HOM`.

    Returns
    -------
    label : `str`
        ``<name>_<genotype>``.
    """
    return f"{name}_{genotype}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# PER-VARIANT SOURCES

def _key(chrom: str, pos: str, a1: str, a2: str) -> str:
    """Return ``chr:pos:a1:a2`` of one row (as written, not normalised)."""
    return f"{chrom}:{str(pos).strip()}:{a1}:{a2}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def per_variant_sources(
    variants: pd.DataFrame, selected: pd.DataFrame,
) -> pd.DataFrame:
    """Give every `SELECTED_SOURCE` row of the list its own source.

    Parameters
    ----------
    variants : `pd.DataFrame`
        The variant list (`LIST_COLUMNS` and any others), all strings.
    selected : `pd.DataFrame`
        The selected variants (`SELECTED_COLUMNS`), all strings.

    Returns
    -------
    variants : `pd.DataFrame`
        A copy; `SELECTED_SOURCE` rows have source
        ``<SELECTED_SOURCE>_<rsid>``. Variants match on chr, pos, a1 and
        a2 exactly.

    Raises
    ------
    SelectedError
        If two selected variants share an rsid, a selected variant has no
        `SELECTED_SOURCE` row in the list, or such a row is not a
        selected variant.
    """
    names = [rsid(n) for n in selected["name"]]
    repeated = sorted({n for n in names if names.count(n) > 1})
    if repeated:
        raise SelectedError(f"rsid used twice: {', '.join(repeated)}")
    by_key = {
        _key(c, p, r, a): n
        for c, p, r, a, n in zip(selected["chr"], selected["pos"],
                                 selected["a1"], selected["a2"], names,
                                 strict=True)
    }
    rows = variants[SOURCE_COL] == SELECTED_SOURCE
    part = variants[rows]
    keys = [
        _key(c, p, r, a)
        for c, p, r, a in zip(part["chr"], part["pos"], part["a1"],
                              part["a2"], strict=True)
    ]
    unknown = sorted({k for k in keys if k not in by_key})
    if unknown:
        raise SelectedError(
            f"{SELECTED_SOURCE} row(s) not in the selected variants: "
            + ", ".join(unknown))
    missing = [f"{n} ({k})" for k, n in by_key.items() if k not in keys]
    if missing:
        raise SelectedError(
            f"selected variant(s) without a {SELECTED_SOURCE} row in the "
            "list: " + ", ".join(missing))
    out = variants.copy()
    out.loc[rows, SOURCE_COL] = [
        f"{SELECTED_SOURCE}_{by_key[k]}" for k in keys
    ]
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING

def _read(path: str, columns: tuple[str, ...]) -> pd.DataFrame:
    """Read a TSV as strings; raise `SelectedError` on missing columns."""
    table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    missing = [c for c in columns if c not in table.columns]
    if missing:
        raise SelectedError(f"{path}: missing column(s) {', '.join(missing)}")
    return table


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description=__doc__.strip().split("\n\n")[0])
    add = parser.add_argument
    add("--variants", required=True,
        help="var_annot variant list (local; chr pos a1 a2 ... source)")
    add("--selected", required=True,
        help="selected variants (data/raw/selected_variants.tsv)")
    add("-o", "--out", required=True,
        help="output variant list (.tsv.gz; keep in the workspace)")
    add("--force", action="store_true", help="overwrite existing output")
    add("-v", "--verbose", action="store_true", help="debug logging")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse the arguments; refuse to overwrite output without --force."""
    args = parser.parse_args(argv)
    if not args.force and exists(args.out):
        parser.error(f"output exists (use --force): {args.out}")
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Read the list and the selected variants; write the new list."""
    variants = _read(args.variants, LIST_COLUMNS)
    selected = _read(args.selected, SELECTED_COLUMNS)
    out = per_variant_sources(variants, selected)
    changed = out[SOURCE_COL] != variants[SOURCE_COL]
    _LOG.info("%d of %d rows given a per-variant source: %s",
              changed.sum(), len(out),
              ", ".join(sorted(set(out.loc[changed, SOURCE_COL]))))
    write_table(out, args.out)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
