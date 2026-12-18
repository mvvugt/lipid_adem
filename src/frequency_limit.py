#!/usr/bin/env python3
"""
Optional gnomAD frequency limit of the later steps (`Const.MAX_AF`).

A site is over the limit when its highest gnomAD ancestry-group frequency
(``grpmax``, exomes or genomes) in `File.GNOMAD` (annotate_variants.sh
gnomad) is above the limit. Sites gnomAD does not have are kept. The
hand-picked sites (`genotype_sources.SELECTED_SOURCE`) are never dropped.
A limit of `NO_LIMIT` (1.0) is off.

The limit works after the extraction: the extracted lists always hold
every site. Used by lipid_adem's ``analysis_variants.py`` and, as a
script, by the tables step of ``extract_carriers_aou.sh``:

    frequency_limit.py --variants LIST --gnomad GNOMAD --max-af 0.01 -o OUT

Standard library only (runs in the AoU Workbench). The same file is used
in lipid_adem, rv_gen and arrhythmarvel: change it in all three.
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
from pathlib import Path

from genotype_sources import SELECTED_SOURCE

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME: str = "frequency_limit"
_LOG = logging.getLogger(PROG_NAME)
# a frequency is never above 1, so this limit drops nothing
NO_LIMIT: float = 1.0
# columns of the gnomAD table (var-annot-gnomad)
ID_COL: str = "variant_id"
AF_COLS: tuple[str, ...] = ("exomes_af_grpmax", "genomes_af_grpmax")
# columns of the variant list: site (either spelling) and source
SITE_COLS: tuple[tuple[str, ...], ...] = (
    ("chr", "pos", "ref", "alt"),
    ("chr", "pos", "a1", "a2"),
)
SOURCE_COL: str = "source"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS


class FrequencyError(ValueError):
    """The limit, the gnomAD table or the variant list cannot be used."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# LIMIT


def limit_is_on(max_af: float) -> bool:
    """Return whether `max_af` is a limit (below `NO_LIMIT`).

    Parameters
    ----------
    max_af : `float`
        `Const.MAX_AF`.

    Returns
    -------
    on : `bool`
        False for `NO_LIMIT`.

    Raises
    ------
    FrequencyError
        If `max_af` is not above 0 and at most 1.
    """
    if not 0 < max_af <= NO_LIMIT:
        raise FrequencyError(
            f"frequency limit {max_af}: must be above 0 and at most 1 "
            "(1 = no limit)"
        )
    return max_af < NO_LIMIT


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_frequencies(path: Path) -> dict[str, float | None]:
    """Read the highest ancestry-group frequency per site.

    Parameters
    ----------
    path : `Path`
        `File.GNOMAD` (gzipped TSV).

    Returns
    -------
    frequencies : `dict` [`str`, `float` or `None`]
        ``chr:pos:ref:alt`` -> highest of `AF_COLS`; `None` when gnomAD
        has no frequency for the site.

    Raises
    ------
    FrequencyError
        If the file or a column is missing.
    """
    if not path.exists():
        raise FrequencyError(
            f"{path} not found: run annotate_variants.sh gnomad"
        )
    frequencies: dict[str, float | None] = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        missing = [
            c for c in (ID_COL, *AF_COLS) if c not in (reader.fieldnames or [])
        ]
        if missing:
            raise FrequencyError(f"{path}: missing: {', '.join(missing)}")
        for row in reader:
            values = [
                float(row[c]) for c in AF_COLS if row[c] not in ("", "NA")
            ]
            frequencies[row[ID_COL]] = max(values, default=None)
    return frequencies


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def sites_over_limit(
    sites: set[str], frequencies: dict[str, float | None], max_af: float
) -> set[str]:
    """Return the sites with a frequency above the limit.

    Parameters
    ----------
    sites : `set` [`str`]
        ``chr:pos:ref:alt`` of the variant list.
    frequencies : `dict` [`str`, `float` or `None`]
        From `read_frequencies`.
    max_af : `float`
        Highest frequency kept.

    Returns
    -------
    over : `set` [`str`]
        The sites to drop.

    Raises
    ------
    FrequencyError
        If a site was never looked up: the gnomAD table is older than the
        list, so a common site could pass unseen.
    """
    absent = sorted(sites - set(frequencies))
    if absent:
        raise FrequencyError(
            f"{len(absent)} sites are not in the gnomAD table (e.g. "
            f"{absent[0]}): run annotate_variants.sh gnomad again"
        )
    return {s for s in sites if (frequencies[s] or 0.0) > max_af}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def is_selected(source: str) -> bool:
    """Return whether a source is hand-picked, in any spelling.

    Parameters
    ----------
    source : `str`
        E.g. ``"SelectedGoF"`` or AoU's ``"selectedgof_rs5882"``.

    Returns
    -------
    selected : `bool`
        True when it starts with `SELECTED_SOURCE` (any case).
    """
    return source.lower().startswith(SELECTED_SOURCE.lower())


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# VARIANT LIST FILE


def limit_list(
    variants: Path, gnomad: Path, max_af: float, output: Path
) -> None:
    """Write a variant list without the sites over the limit.

    Parameters
    ----------
    variants : `Path`
        Gzipped TSV with a site (`SITE_COLS`) and `SOURCE_COL`.
    gnomad : `Path`
        `File.GNOMAD`.
    max_af : `float`
        Highest frequency kept.
    output : `Path`
        Gzipped TSV, written atomically; same columns and row order.

    Returns
    -------
    `None`

    Raises
    ------
    FrequencyError
        If a column is missing, a site was not looked up, or no row is
        left.
    """
    limit_is_on(max_af)
    with gzip.open(variants, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        header = list(reader.fieldnames or [])
        site_cols = next(
            (cols for cols in SITE_COLS if set(cols) <= set(header)), None
        )
        if site_cols is None or SOURCE_COL not in header:
            raise FrequencyError(f"{variants}: no site or source columns")
        rows = list(reader)
    ids = [":".join(row[c] for c in site_cols) for row in rows]
    limited = {
        site for site, row in zip(ids, rows, strict=True)
        if not is_selected(row[SOURCE_COL])
    }
    over = sites_over_limit(limited, read_frequencies(gnomad), max_af)
    kept = [
        row for site, row in zip(ids, rows, strict=True)
        if site not in over or is_selected(row[SOURCE_COL])
    ]
    if not kept:
        raise FrequencyError(f"{variants}: no site at or below {max_af}")
    temp = output.with_name(f"{output.name}_partial")
    try:
        with (
            gzip.GzipFile(temp, mode="wb", mtime=0) as raw,
            io.TextIOWrapper(raw, encoding="utf-8", newline="") as handle,
        ):
            writer = csv.DictWriter(
                handle, header, delimiter="\t", lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(kept)
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    _LOG.info("limit %s: %d sites dropped, %d of %d rows kept",
              max_af, len(over), len(kept), len(rows))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI


def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="Drop the sites over a gnomAD frequency from a list.",
    )
    add = parser.add_argument
    add("--variants", type=Path, required=True, help="variant list (.tsv.gz)")
    add("--gnomad", type=Path, required=True, help="File.GNOMAD")
    add("--max-af", type=float, required=True, help="highest frequency kept")
    add("-o", "--output", type=Path, required=True, help="output (.tsv.gz)")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None
) -> argparse.Namespace:
    """Parse the command-line arguments."""
    return parser.parse_args(argv)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    logging.basicConfig(level=logging.INFO, format="[info] %(message)s")
    try:
        limit_list(args.variants, args.gnomad, args.max_af, args.output)
    except FrequencyError as err:
        parser.exit(1, f"[error] {err}\n")


if __name__ == "__main__":
    main()
