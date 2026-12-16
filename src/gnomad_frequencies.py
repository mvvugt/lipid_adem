#!/usr/bin/env python3
"""
Look up gnomAD allele frequencies for any list of GRCh38 variants

* Input may be gzipped with variant IDs containing chromosome, position, and
  alleles, with or without `chr` prefix and `:`, `-`, or `_` separators in
  `--id-column`, or first column with `no-header`.
  Positions are GRCh38; indels must be left-aligned and trimmed to be found.
* Output gzipped if it ends in ``.gz``. Per dataset (``exomes``, ``genomes``)
  the column ``<dataset>_status`` is `found`, `alleles_swapped` (no frequency
  given) or `not_found`. For `found`, check ``<dataset>_filter`` for high
  quality (`PASS`). `not_found` is not a frequency of 0.

Public gnomAD files are read remotely. Finished chromosome file saved in
``<output name>_parts`` next to the output. Reruns pick up from there, output
is written at the end, then parts are removed.

gnomAD documentation: https://gnomad.broadinstitute.org/help
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path

import pandas as pd
import pysam
from log_tools.emitter import log_error, log_info, log_warn
from log_tools.setup import runlog_setup

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS AND ERRORS

# v4.1.2 changed only constraint scores: 4.1.1 has the latest frequencies
SOURCE: str = (
    "https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1.1/"
    "vcf/{dataset}/gnomad.{dataset}.v4.1.1.sites.{chrom}.vcf.bgz"
)
DATASETS: tuple[str, ...] = ("exomes", "genomes")
# ancestry groups to report; empty: all
ANCESTRIES: tuple[str, ...] = ()
# subsets to report next to everybody; empty: everybody only
SUBSETS: tuple[str, ...] = ("non_ukb",)
# what each gnomAD dataset has; other names are skipped
_EXOME_ANCESTRIES: tuple[str, ...] = (
    "afr", "amr", "asj", "eas", "fin", "mid", "nfe", "remaining", "sas",
)
GNOMAD_ANCESTRIES: dict[str, tuple[str, ...]] = {
    "exomes": _EXOME_ANCESTRIES, "genomes": ("ami", *_EXOME_ANCESTRIES),
}
GNOMAD_SUBSETS: dict[str, tuple[str, ...]] = {
    "exomes": ("non_ukb",), "genomes": (),
}
# gnomAD INFO field to output column
INFO_FIELDS: dict[str, str] = {
    "AC": "ac", "AN": "an", "nhomalt": "nhomalt",
    "fafmax_faf95_max": "faf95_max", "grpmax": "grpmax",
}
ID_COL: str = "variant_id"
FOUND: str = "found"
SWAPPED: str = "alleles_swapped"
NOT_FOUND: str = "not_found"
# positions at most this far apart are read in one go: the gnomAD index
# works in blocks of 16 kb, so smaller jumps read the same data twice
MAX_GAP: int = 16_000
RETRY_WAIT_SECONDS: int = 5
TIMEOUT_SECONDS: int = 60
VARIANT_PATTERN: re.Pattern[str] = re.compile(
    r"""
    (?:chr)?(?P<chrom>[1-9]|1\d|2[0-2]|X|Y)
    [:_-](?P<pos>[1-9]\d*)
    [:_-](?P<ref>[ACGT]+)
    [:_-](?P<alt>[ACGT]+)
    """,
    re.VERBOSE | re.IGNORECASE,
)
# (chromosome, position, ref, alt)
Variant = tuple[str, int, str, str]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
class GnomadError(ValueError):
    """Raised when the variant list or a gnomAD file cannot be used."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# VARIANT LIST

def parse_variant_id(text: str) -> Variant:
    """Split a variant ID into chromosome, position, ref and alt.

    Parameters
    ----------
    text : `str`
        Variant ID, e.g. ``chr7:150948446:T:G`` or ``7-150948446-T-G``.

    Returns
    -------
    variant : `tuple` [`str`, `int`, `str`, `str`]
        Chromosome with ``chr``, position, and upper-case alleles.

    Raises
    ------
    GnomadError
        If it is not a variant on chromosome 1-22, X or Y.
    """
    # parse the variant and error if None
    match = VARIANT_PATTERN.fullmatch(text)
    if match is None:
        raise GnomadError(f"Not a chr:pos:ref:alt variant: {text!r}")
    # parse alleles and error if equal
    ref, alt = match["ref"].upper(), match["alt"].upper()
    if ref == alt:
        raise GnomadError(f"ref and alt are the same: {text!r}")
    return f"chr{match['chrom'].upper()}", int(match["pos"]), ref, alt

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_variants(path: Path, id_column: str | None) -> dict[str, Variant]:
    """Read the unique variants of a list, in file order.

    Parameters
    ----------
    path : `Path`
        TSV, plain or gzipped (recognised by content, not by name).
    id_column : `str` or `None`
        Column with the variant IDs; `None`: no header, first column.

    Returns
    -------
    variants : `dict` [`str`, `tuple`]
        Variant ID as given to its parsed variant.

    Raises
    ------
    GnomadError
        If the column is missing, an ID is malformed or the list is empty.
    """
    # check if file is gzipped, open, and error if empty
    with open(path, "rb") as handle:
        zipped = handle.read(2) == b"\x1f\x8b"
    try:
        table = pd.read_csv(path, sep="\t", dtype=str, na_filter=False,
            header=None if id_column is None else 0,
            compression="gzip" if zipped else None,
        )
    except pd.errors.EmptyDataError as err:
        raise GnomadError(f"{path} has no variants") from err
    # check for id-column
    column = 0 if id_column is None else id_column
    if column not in table.columns:
        raise GnomadError(f"{path} has no column {column!r}")
    # obtain variants and error if empty
    ids = list(dict.fromkeys(table[column].str.strip()))
    if not ids:
        raise GnomadError(f"{path} has no variants")
    # return variants with text as key and parsed variant as value
    return {text: parse_variant_id(text) for text in ids}

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def merge_positions(
    positions: list[int], max_gap: int
) -> list[tuple[int, int]]:
    """Create regions based on requested positions

    New region is started when neighbours are `max_gap` apart, other wise
    current region is extended (1-based, both ends included).

    Parameters
    ----------
    positions : `list` [`int`]
        Positions on one chromosome, in any order.
    max_gap : `int`
        Largest distance between neighbours in one region.

    Returns
    -------
    regions : `list` [`tuple` [`int`, `int`]]
        First and last position of each region, sorted.
    """
    regions: list[tuple[int, int]] = []
    # go through all requested positions in order
    for pos in sorted(set(positions)):
        # extend region only if current and last position are close enough
        if regions and pos - regions[-1][1] <= max_gap:
            regions[-1] = (regions[-1][0], pos)
        else:
            regions.append((pos, pos))
    return regions


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# GNOMAD RECORDS

def _warn_unknown() -> None:
    """Warn about chosen ancestries and subsets that gnomAD does not have."""
    for chosen, known in (
        (ANCESTRIES, GNOMAD_ANCESTRIES), (SUBSETS, GNOMAD_SUBSETS),
    ):
        unknown = set(chosen).difference(*known.values())
        if unknown:
            log_warn(f"Not in gnomAD, skipped: {', '.join(sorted(unknown))}")

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _frequency(count: str, total: str) -> str:
    """Return count / total as text, empty if it was not measured."""
    if not count or not total or int(total) == 0:
        return ""
    return f"{int(count) / int(total):.6g}"

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def extract_frequencies(dataset: str, flt: str, info: str) -> dict[str, str]:
    """Take the counts and frequencies from one gnomAD record.

    Parameters
    ----------
    dataset : `str`
        ``exomes`` or ``genomes``; prefix of the column names.
    flt, info : `str`
        FILTER and INFO field of the record.

    Returns
    -------
    values : `dict` [`str`, `str`]
        Output column to value, all columns of the dataset but the status.
        Empty: not given by gnomAD, or a frequency with a total of 0.
    """
    # parse frequency fields
    fields = dict(
            item.split("=", 1) for item in info.split(";") if "=" in item
            )

    def get(name: str) -> str:
        """Return an INFO value, empty if absent or missing."""
        value = fields.get(name, "")
        return "" if value == "." else value

    # keep the chosen ancestries and subsets that this dataset has
    known = GNOMAD_ANCESTRIES[dataset]
    ancestries = [g for g in ANCESTRIES or known if g in known]
    subsets = [s for s in SUBSETS if s in GNOMAD_SUBSETS[dataset]]
    # obtain frequencies for everybody ("") and per subset
    values = {f"{dataset}_filter": flt}
    for subset in ("", *subsets):
        # define parts of the search string
        prefix = f"{dataset}_{subset}" if subset else dataset
        tail = f"_{subset}" if subset else ""
        # obtain frequencies etc
        for srch_str, col_str in INFO_FIELDS.items():
            values[f"{prefix}_{col_str}"] = get(f"{srch_str}{tail}")
        # add allele frequency
        values[f"{prefix}_af"] = _frequency(
                values[f"{prefix}_ac"], values[f"{prefix}_an"]
                )
        # gnomAD names: AC_grpmax_non_ukb, but AC_non_ukb_afr
        names = {"grpmax": f"grpmax{tail}"}
        names |= {g: f"{tail[1:]}_{g}".strip("_") for g in ancestries}
        # add ancestry-specific frequencies
        for group, name in names.items():
            values[f"{prefix}_ac_{group}"] = get(f"AC_{name}")
            values[f"{prefix}_an_{group}"] = get(f"AN_{name}")
            values[f"{prefix}_af_{group}"] = _frequency(
                    get(f"AC_{name}"), get(f"AN_{name}")
                    )
    return values

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def dataset_columns(dataset: str) -> list[str]:
    """Return the output columns of a dataset, the status first."""
    return [f"{dataset}_status", *extract_frequencies(dataset, "", "")]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING GNOMAD

def _local_index(url: str, folder: Path) -> str:
    """Return a local path of the ``.tbi`` of `url`, downloaded if remote.

    htslib would otherwise save it in the current working directory.
    """
    # return local file-path if not an url
    if "://" not in url:
        return f"{url}.tbi"
    path = folder / f"{url.rsplit('/', 1)[1]}.tbi"
    # download if file does not exist
    if not path.exists():
        with urllib.request.urlopen(
            f"{url}.tbi", timeout=TIMEOUT_SECONDS
        ) as response:
            # read in one go: raises IncompleteRead if the connection drops
            content = response.read()
        partial = path.with_name(f"{path.name}.partial")
        partial.write_bytes(content)
        os.replace(partial, path)
    return str(path)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def read_region(
    tabix: pysam.TabixFile, dataset: str, chrom: str,
    region: tuple[int, int], wanted: set[Variant],
) -> dict[Variant, dict[str, str]]:
    """Find the wanted variants in one region of a gnomAD file.

    Parameters
    ----------
    tabix : `pysam.TabixFile`
        Open gnomAD VCF of the chromosome.
    dataset : `str`
        ``exomes`` or ``genomes``.
    chrom : `str`
        Chromosome, with ``chr``.
    region : `tuple` [`int`, `int`]
        First and last position, 1-based.
    wanted : `set` [`tuple`]
        Variants to find.

    Returns
    -------
    hits : `dict` [`tuple`, `dict`]
        Variant to its values; variants that are not found are left out.
    """
    # prepare frequency dictionary and column to report presence / allele swap
    hits: dict[Variant, dict[str, str]] = {}
    status = f"{dataset}_status"
    # stream the gnomad frequencies file
    for line in tabix.fetch(chrom, region[0] - 1, region[1]):
        # parse the line and format variant
        _, pos, _, ref, alt, _, flt, info = line.split("\t", 7)
        variant = (chrom, int(pos), ref, alt)
        # obtain frequencies if variant is in variant list and report found
        if variant in wanted:
            values = extract_frequencies(dataset, flt, info)
            hits[variant] = {status: FOUND, **values}
        # check non-indels for swapped alleles (reverse deletion = insertion)
        swapped = (chrom, int(pos), alt, ref)
        if len(ref) == len(alt) and swapped in wanted:
            hits.setdefault(swapped, {status: SWAPPED})
    # return variant frequency dictionary
    return hits

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def look_up_chromosome(
    url: str, dataset: str, chrom: str, wanted: set[Variant],
    index_dir: Path, retries: int,
) -> dict[Variant, dict[str, str]]:
    """Find the wanted variants in one gnomAD file, region by region.

    Parameters
    ----------
    url : `str`
        URL or path of the bgzipped, tabix-indexed VCF.
    dataset, chrom : `str`
        Dataset and chromosome of the file.
    wanted : `set` [`tuple`]
        Variants to find, all on `chrom`.
    index_dir : `Path`
        Folder for the downloaded index.
    retries : `int`
        Extra attempts per region after a read error.

    Returns
    -------
    hits : `dict` [`tuple`, `dict`]
        See `read_region`.

    Raises
    ------
    GnomadError
        If a region still fails after all attempts.
    """
    # prepare frequency dictionary
    hits: dict[Variant, dict[str, str]] = {}
    # define search regions based on requested positions
    regions = merge_positions([v[1] for v in wanted], MAX_GAP)
    tabix: pysam.TabixFile | None = None
    for region in regions:
        for attempt in range(retries + 1):
            try:
                # fetch files if necessary
                if tabix is None:
                    index = _local_index(url, index_dir)
                    tabix = pysam.TabixFile(url, index=index)
                # obtain frequencies of variants in region
                hits |= read_region(tabix, dataset, chrom, region, wanted)
                break
            except (OSError, ValueError, HTTPException) as err:
                # a failed connection cannot be reused: open it again
                tabix = None
                # warn about retry or error if exhausted attempts
                where = f"{dataset} {chrom}:{region[0]}-{region[1]}"
                if attempt == retries:
                    raise GnomadError(
                        f"Cannot read {where} of {url}: {err}"
                    ) from err
                log_warn(f"Read error at {where}, trying again: {err}")
                # wait until retry
                time.sleep(RETRY_WAIT_SECONDS * (attempt + 1))
    return hits

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# OUTPUT

def _write_table(table: pd.DataFrame, path: Path) -> None:
    """Write a TSV in one step: temporary file first, then rename."""
    # checked if should be gzipped
    zipped = path.suffix == ".gz"
    partial = path.with_name(f".{path.name}.partial")
    # save without timestamp to prevent version control for equal files
    table.to_csv(
            partial, sep="\t", index=False,
            compression={"method": "gzip", "mtime": 0} if zipped else None,
            )
    os.replace(partial, path)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _part_path(
    folder: Path, url: str, dataset: str, chrom: str, wanted: set[Variant]
) -> Path:
    """Return the part file name, unique for the file, variants and columns."""
    content = repr((url, sorted(wanted), dataset_columns(dataset)))
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    return folder / f"{dataset}_{chrom}_{digest}.tsv.gz"

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def look_up_dataset(
    variants: set[Variant], dataset: str, source: str, parts_dir: Path,
    retries: int,
) -> pd.DataFrame:
    """Look up all variants in one dataset, one chromosome at a time.

    Parameters
    ----------
    variants : `set` [`tuple`]
        Variants to look up.
    dataset : `str`
        ``exomes`` or ``genomes``.
    source : `str`
        File name pattern with ``{dataset}`` and ``{chrom}``.
    parts_dir : `Path`
        Folder of the finished chromosome files.
    retries : `int`
        Extra attempts per region after a read error.

    Returns
    -------
    table : `pd.DataFrame`
        One row per variant: position, alleles, and columns of data, all text.
    """
    # prepare output and lookup per chromosome
    tables = []
    for chrom in sorted({v[0] for v in variants}):
        # subset variant list to current chromosome and define gnomad url
        wanted = {v for v in variants if v[0] == chrom}
        url = source.format(dataset=dataset, chrom=chrom)
        # use finished chromosome from previous unfinished run
        part = _part_path(parts_dir, url, dataset, chrom, wanted)
        if part.exists():
            log_info(f"{dataset} {chrom}: already done, using {part.name}")
        else:
            # obtain frequencies for requested variants
            hits = look_up_chromosome(
                url, dataset, chrom, wanted, parts_dir, retries
            )
            # create rows and add missing variants with status
            missing = {f"{dataset}_status": NOT_FOUND}
            rows = [{
                **dict(zip(("chr", "pos", "ref", "alt"), v)),
                **hits.get(v, missing),
                } for v in sorted(wanted)
            ]
            # create and write df and log
            columns = ["chr", "pos", "ref", "alt", *dataset_columns(dataset)]
            _write_table(pd.DataFrame(rows, columns=columns), part)
            log_info(
                f"{dataset} {chrom}: {len(hits)} of {len(wanted)} variants "
                "in gnomAD"
            )
        # add finished chromosome to full results df
        tables.append(pd.read_csv(part, sep="\t", dtype=str, na_filter=False))
    return pd.concat(tables, ignore_index=True)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def build_frequencies(
    variants_path: Path, output: Path, id_column: str | None, source: str,
    retries: int,
) -> None:
    """Look up a variant list in gnomAD and write the frequency table.

    Parameters
    ----------
    variants_path, output : `Path`
        Variant list and output table.
    id_column : `str` or `None`
        See `read_variants`.
    source : `str`
        See `look_up_dataset`.
    retries : `int`
        Extra attempts per region after a read error.
    """
    _warn_unknown()
    # read variant list, return as dictionary, and log
    variants = read_variants(variants_path, id_column)
    log_info(f"{len(variants)} unique variants in {variants_path}")
    # create directory to write the finished per-chromosome files to
    name = output.name.removesuffix(".gz").removesuffix(".tsv")
    parts_dir = output.parent / f"{name}_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    # initiate ouput df
    keys = ["chr", "pos", "ref", "alt"]
    table = pd.DataFrame(
        [(text, *map(str, v)) for text, v in variants.items()],
        columns=[ID_COL, *keys],
    )
    for dataset in DATASETS:
        # lookup frequencies per dataset and per chromosome
        found = look_up_dataset(
            set(variants.values()), dataset, source, parts_dir, retries
        )
        # merge results with main output df and log
        table = table.merge(found, on=keys, how="left", validate="m:1")
        counts = table[f"{dataset}_status"].value_counts().to_dict()
        log_info(f"{dataset}: {counts}")
    # write output and log
    _write_table(table, output)
    log_info(f"Wrote {len(table)} variants to {output}")
    shutil.rmtree(parts_dir)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--variants",
        type=Path,
        required=True,
        help="Variant list (TSV, may be gzipped).",
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="Output TSV(.gz)."
    )
    columns = parser.add_mutually_exclusive_group()
    columns.add_argument(
        "--id-column",
        default=ID_COL,
        help="Column with the variant IDs (default: %(default)s).",
    )
    columns.add_argument(
        "--no-header",
        action="store_true",
        help="IDs are in first column without header.",
    )
    parser.add_argument(
        "--source",
        default=SOURCE,
        help="URL or path of the gnomAD VCFs, with {dataset} and {chrom} "
        "(default: %(default)s).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=4,
        help="Extra attempts after a read error (default: %(default)s).",
    )
    return parser

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    args = parser.parse_args()
    if args.retries < 0:
        parser.error("--retries must be 0 or more")
    if args.no_header:
        args.id_column = None
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ENTRY POINT

def main() -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser)
    # the script's repo, so it can be run from any folder
    with runlog_setup(root=Path(__file__).resolve().parent.parent):
        try:
            build_frequencies(
                    args.variants, args.output, args.id_column,
                    args.source, args.retries,
                    )
        except (GnomadError, OSError) as err:
            log_error(str(err))
            sys.exit(1)

if __name__ == "__main__":
    main()
