#!/usr/bin/env python3
"""
Write the UKB extraction list (marvel) from the annotated variant list.

Reads `File.ANNOTATED` (annotate_variants.sh; one row per variant x source
x annotation), keeps the rows of the sources in `Sources.EXTRACT` (source
labels as in `variant_sources.SOURCE_LABELS`) and the hand-picked
`genotype_sources.SELECTED_SOURCE` rows (always kept, not a source), and
writes one row per unique site x gene to `File.EXTRACT_VARIANTS`:

    ID, chr, pos, a1, a2, gene

``ID`` is var_annot's normalised ``variant_id``. When the original form of
a site (``pos_orig``, ``a1_orig``, ``a2_orig``) differs from the normalised
form, a second row holds the original form with ``ID`` = ``variant_id`` +
`ORIG_SUFFIX`, so marvel also finds a genotype file that stores the site
un-normalised (a third form gets ``_orig2``, and so on).

An MNV in `Marvel.MNV_PROXIES` (UKB stores it as separate SNVs) is
replaced by its proxy SNV: ``ID`` and site are the proxy's, and the MNV
gets no row.

Sites only (no samples or counts). Standard library and the project's
`project_constants`, `variant_sources` and `genotype_sources`; the same
file is used in lipid_adem, rv_gen and arrhythmarvel: change it in all
three. The output is gzipped and written atomically.
"""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import csv
import gzip
import io
import logging
import os
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from genotype_sources import SELECTED_SOURCE
from project_constants import File, Marvel, Sources
from variant_sources import SourceError, label_source, resolve_sources

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME: str = "extract_variants"
_LOG = logging.getLogger(PROG_NAME)
# ID of the original-form row: normalised `variant_id` + this suffix
ORIG_SUFFIX: str = "_orig"
# columns read from the annotated list
ID_COL: str = "variant_id"
GENE_COL: str = "gene"
SOURCE_COL: str = "source"
SITE_COLS: tuple[str, ...] = ("chr", "pos", "a1", "a2")
ORIG_COLS: tuple[str, ...] = ("pos_orig", "a1_orig", "a2_orig")
IN_COLUMNS: tuple[str, ...] = (
    (ID_COL, GENE_COL, SOURCE_COL) + SITE_COLS + ORIG_COLS
)
# columns written (marvel `input.variant_column` is ``ID``)
OUT_COLUMNS: tuple[str, ...] = ("ID", "chr", "pos", "a1", "a2", "gene")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS


class ExtractListError(ValueError):
    """The annotated list cannot be turned into an extraction list."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# DATA


@dataclass(frozen=True)
class Site:
    """One form of a variant: chromosome, position and alleles."""

    chrom: str
    pos: str
    a1: str
    a2: str


@dataclass
class SiteGene:
    """A normalised site in one gene and its other (original) forms."""

    site: Site
    origs: list[Site] = field(default_factory=list)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READ


def keep_label(label: str, extract: tuple[str, ...]) -> bool:
    """Return whether rows with this `source` label go in the list.

    Parameters
    ----------
    label : `str`
        Value of the `source` column, e.g. ``"PTV"``.
    extract : `tuple` [`str`, ...]
        The checked `Sources.EXTRACT`.

    Returns
    -------
    keep : `bool`
        True for `SELECTED_SOURCE` and for a label whose source is in
        `extract`.

    Raises
    ------
    SourceError
        If the label is neither `SELECTED_SOURCE` nor a known source label.
    """
    if label == SELECTED_SOURCE:
        return True
    return label_source(label) in extract


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _rows(path: Path) -> Iterator[dict[str, str]]:
    """Yield the rows of a (gzipped) TSV as dicts of text.

    Parameters
    ----------
    path : `Path`
        The annotated list; ``.gz`` is read as gzip.

    Yields
    ------
    row : `dict` [`str`, `str`]
        Column -> value; a missing value is ``""``.

    Raises
    ------
    ExtractListError
        If a column of `IN_COLUMNS` is missing.
    """
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        header = reader.fieldnames or []
        missing = [c for c in IN_COLUMNS if c not in header]
        if missing:
            raise ExtractListError(f"{path}: missing: {', '.join(missing)}")
        for row in reader:
            yield {k: (v or "").strip() for k, v in row.items() if k}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def collect_sites(
    path: Path, extract: tuple[str, ...]
) -> dict[tuple[str, str], SiteGene]:
    """Read the annotated list and collect the sites to extract.

    Parameters
    ----------
    path : `Path`
        `File.ANNOTATED`.
    extract : `tuple` [`str`, ...]
        The checked `Sources.EXTRACT`.

    Returns
    -------
    sites : `dict` [`tuple` [`str`, `str`], `SiteGene`]
        (variant_id, gene) -> its normalised site and original forms, in
        first-seen order. Kept and left-out rows per source label are
        logged; rows without an ID or site are left out with a warning.

    Raises
    ------
    ExtractListError
        If a column is missing, one ID has two different sites, or no row
        is kept.
    SourceError
        If a `source` label is unknown.
    """
    sites: dict[tuple[str, str], SiteGene] = {}
    kept: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    incomplete: Counter[tuple[str, str]] = Counter()
    for row in _rows(path):
        label = row[SOURCE_COL]
        if not keep_label(label, extract):
            skipped[label] += 1
            continue
        if not all(row[c] for c in (ID_COL, GENE_COL) + SITE_COLS):
            incomplete[(row[GENE_COL], label)] += 1
            continue
        kept[label] += 1
        site = Site(*(row[c] for c in SITE_COLS))
        key = (row[ID_COL], row[GENE_COL])
        entry = sites.setdefault(key, SiteGene(site))
        if entry.site != site:
            raise ExtractListError(
                f"{path}: {key[0]} ({key[1]}) has two sites: {entry.site} "
                f"and {site}"
            )
        if all(row[c] for c in ORIG_COLS):
            orig = Site(site.chrom, *(row[c] for c in ORIG_COLS))
            if orig != site and orig not in entry.origs:
                entry.origs.append(orig)
    for (gene, label), n in sorted(incomplete.items()):
        _LOG.warning("%s %s: %d rows without ID, chr, pos or alleles left "
                     "out", gene, label, n)
    for label, n in sorted(kept.items()):
        _LOG.info("kept %d rows of %s", n, label)
    for label, n in sorted(skipped.items()):
        _LOG.info("left out %d rows of %s (not in Sources.EXTRACT)", n, label)
    if not sites:
        raise ExtractListError(
            f"{path}: no rows of Sources.EXTRACT ({', '.join(extract)})"
        )
    return sites


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def apply_mnv_proxies(
    sites: dict[tuple[str, str], SiteGene], proxies: dict[str, str]
) -> dict[tuple[str, str], SiteGene]:
    """Replace MNVs that UKB stores as separate SNVs by a proxy SNV.

    Parameters
    ----------
    sites : `dict` [`tuple` [`str`, `str`], `SiteGene`]
        From `collect_sites`.
    proxies : `dict` [`str`, `str`]
        `Marvel.MNV_PROXIES`: normalised MNV ``variant_id`` -> proxy
        ``chr:pos:a1:a2``.

    Returns
    -------
    replaced : `dict` [`tuple` [`str`, `str`], `SiteGene`]
        `sites` with the proxy (its ``ID`` too) in place of each MNV. The
        original forms of the MNV are left out. A proxy that is in the
        list itself stays one site. Replacements are logged; an MNV that
        is not in the list is warned.

    Raises
    ------
    ExtractListError
        If a proxy is not ``chr:pos:a1:a2`` or not on the MNV's chromosome.
    """
    replaced = dict(sites)
    for mnv, proxy in proxies.items():
        parts = proxy.split(":")
        if len(parts) != 4 or parts[0] != mnv.split(":")[0]:
            raise ExtractListError(
                f"proxy {proxy} of {mnv}: not chr:pos:a1:a2 on the same "
                "chromosome"
            )
        genes = [gene for variant_id, gene in sites if variant_id == mnv]
        if not genes:
            _LOG.warning("MNV %s not in the list, no proxy applied", mnv)
            continue
        for gene in genes:
            del replaced[(mnv, gene)]
            replaced.setdefault((proxy, gene), SiteGene(Site(*parts)))
        _LOG.info("MNV %s -> proxy %s (%s)", mnv, proxy, ", ".join(genes))
    return replaced


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ROWS


def _pos_key(pos: str) -> tuple[int, str]:
    """Return a sort key that orders whole-number positions numerically."""
    return (int(pos), "") if pos.isdecimal() else (sys.maxsize, pos)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def extraction_rows(
    sites: dict[tuple[str, str], SiteGene],
) -> list[tuple[str, ...]]:
    """Turn the collected sites into extraction rows.

    Parameters
    ----------
    sites : `dict` [`tuple` [`str`, `str`], `SiteGene`]
        From `collect_sites`.

    Returns
    -------
    rows : `list` [`tuple` [`str`, ...]]
        `OUT_COLUMNS` values: per site x gene the normalised row, then one
        row per original form (``ID`` + `ORIG_SUFFIX`, then ``_orig2``,
        ...). Sorted by gene, chromosome, position and ``ID``. Sites with
        more than one original form are warned.
    """
    rows: list[tuple[str, ...]] = []
    for (variant_id, gene), entry in sites.items():
        site = entry.site
        rows.append((variant_id, site.chrom, site.pos, site.a1, site.a2, gene))
        if len(entry.origs) > 1:
            _LOG.warning("%s (%s): %d original forms", variant_id, gene,
                         len(entry.origs))
        for i, orig in enumerate(entry.origs, start=1):
            suffix = ORIG_SUFFIX if i == 1 else f"{ORIG_SUFFIX}{i}"
            rows.append((variant_id + suffix, orig.chrom, orig.pos, orig.a1,
                         orig.a2, gene))
    rows.sort(key=lambda r: (r[5], r[1], _pos_key(r[2]), r[0]))
    n_orig = sum(len(e.origs) for e in sites.values())
    n_genes = len({gene for _, gene in sites})
    _LOG.info("%d sites x gene in %d genes, %d original-form rows",
              len(sites), n_genes, n_orig)
    return rows


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# WRITE


def write_rows(rows: list[tuple[str, ...]], path: Path) -> None:
    """Write the rows as a gzipped TSV, atomically.

    Parameters
    ----------
    rows : `list` [`tuple` [`str`, ...]]
        From `extraction_rows`.
    path : `Path`
        Output (``.tsv.gz``). Written to ``<name>_partial`` next to it and
        moved in place; a failed write leaves the old file as it was. The
        gzip time stamp is 0, so the same rows give the same bytes.

    Returns
    -------
    `None`
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}_partial")
    try:
        with (
            gzip.GzipFile(temp, mode="wb", mtime=0) as raw,
            io.TextIOWrapper(raw, encoding="utf-8", newline="") as handle,
        ):
            writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
            writer.writerow(OUT_COLUMNS)
            writer.writerows(rows)
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()
    _LOG.info("wrote %d rows to %s", len(rows), path)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI


def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description=__doc__.split("\n\n")[0].strip(),
    )
    parser.add_argument(
        "--annotated", type=Path, default=File.ANNOTATED,
        help="annotated variant list (default: File.ANNOTATED)",
    )
    parser.add_argument(
        "--output", type=Path, default=File.EXTRACT_VARIANTS,
        help="extraction list, .tsv.gz (default: File.EXTRACT_VARIANTS)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="debug logging",
    )
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse the arguments; the input must exist, the output be .gz."""
    args = parser.parse_args(argv)
    if not args.annotated.is_file():
        parser.error(f"annotated list not found: {args.annotated}")
    if args.output.suffix != ".gz":
        parser.error(f"--output must end in .gz: {args.output}")
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(annotated: Path, output: Path) -> None:
    """Write the extraction list of `annotated` to `output`.

    Parameters
    ----------
    annotated : `Path`
        `File.ANNOTATED`.
    output : `Path`
        `File.EXTRACT_VARIANTS`.

    Returns
    -------
    `None`

    Raises
    ------
    SourceError
        If `Sources.EXTRACT` breaks a rule or a source label is unknown.
    ExtractListError
        If the list cannot be made (see `collect_sites`) or a proxy is
        wrong (see `apply_mnv_proxies`).
    """
    extract = resolve_sources(Sources.EXTRACT)
    _LOG.info("Sources.EXTRACT: %s (+ %s)", ", ".join(extract),
              SELECTED_SOURCE)
    sites = collect_sites(annotated, extract)
    rows = extraction_rows(apply_mnv_proxies(sites, Marvel.MNV_PROXIES))
    write_rows(rows, output)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(levelname)s] %(message)s",
    )
    _LOG.info("%s: %s", PROG_NAME, vars(args))
    try:
        run(args.annotated, args.output)
    except (SourceError, ExtractListError) as err:
        _LOG.error("%s", err)
        sys.exit(1)
    except (BrokenPipeError, KeyboardInterrupt):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        _LOG.warning("interrupted")
        sys.exit(1)


if __name__ == "__main__":
    main()
