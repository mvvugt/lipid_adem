#!/usr/bin/env python3
"""
File handling for annotate_variants.sh.

Subcommands:

- ``gene-list``: write the gene list without `Const.EXCLUDED_GENES`.
- ``genes``: print the panel's unique genes, one per line.
- ``gzip``: gzip a file deterministically, stage-then-move.
- ``config``: write the var_annot config from `AnnotationSettings`, with
  the sources that are given (VEP, AM and GoF need ``--reference``).
  Paths inside the root are written relative to it.
- ``select``: append the hand-picked GoF sites
  (``data/raw/selected_variants.tsv``, source ``SelectedGoF``) to the
  var_annot output; rerunning replaces them (same bytes).

Default paths are in project_constants.py (``File``, ``Res``).

Adapted from rv_gen. Exit codes: 0 ok; 1 input or config error.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import csv
import gzip
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pandas as pd
from log_tools.emitter import log_error, log_info

from annotation_constants import AnnotationSettings
from project_constants import Const, Dir, File
from variant_sources import GeneListError, check_gene_list

try:  # only the config subcommand needs var_annot
    from var_annot.config import write_config
    from var_annot.errors import ConfigError
except ImportError:  # pragma: no cover
    write_config = None

    class ConfigError(Exception):  # type: ignore[no-redef]
        """Stand-in while var_annot is not installed."""

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS, ERRORS AND CONTAINERS

GENE_COL = "gene"
# selected_variants.tsv columns used; var_annot output columns filled
SELECTED_COLS: tuple[str, ...] = ("chr", "pos", "a1", "a2", "source", "gene")
VARIANT_ID_SEP = ":"


class InputError(Exception):
    """An input table or option cannot be used."""


class ExtraSources(NamedTuple):
    """Files of the non-ClinVar sources; `None` leaves a source out."""

    vep: Path | None = None
    am: Path | None = None
    gof: Path | None = None
    reference: Path | None = None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# GENES, GZIP AND PATHS UNDER A ROOT

def panel_genes(panel: Path) -> list[str]:
    """Return the unique, non-empty genes of a gene panel, in file order.

    Parameters
    ----------
    panel : `pathlib.Path`
        Gene panel TSV with a ``gene`` column (var_annot gene list).

    Returns
    -------
    genes : `list` [`str`]
        Gene symbols.

    Raises
    ------
    InputError
        If the ``gene`` column is missing or holds no gene.
    """
    table = pd.read_csv(panel, sep="\t", dtype=str, keep_default_na=False)
    if GENE_COL not in table.columns:
        raise InputError(f"{panel}: missing column: {GENE_COL}")
    genes = [g for g in dict.fromkeys(table[GENE_COL]) if g]
    if not genes:
        raise InputError(f"{panel}: no genes")
    return genes


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_gene_list(
    panel: Path, dest: Path, exclude: Sequence[str],
) -> int:
    """Write the gene list without some genes, stage-then-move.

    Parameters
    ----------
    panel : `pathlib.Path`
        Gene list TSV; not changed.
    dest : `pathlib.Path`
        Gene list to write (plain TSV, all columns); parent created if
        needed.
    exclude : `Sequence` [`str`]
        Genes to leave out; a gene that is not in the list is ignored.

    Returns
    -------
    n_rows : `int`
        Number of rows left out.

    Raises
    ------
    InputError
        If no gene is left.
    """
    table = _read_tsv(panel)
    kept = table[~table[GENE_COL].isin(exclude)]
    if kept.empty:
        raise InputError(f"{panel}: no genes left without the excluded ones")
    dest.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}_")
    os.close(handle)
    try:
        kept.to_csv(temp, sep="\t", index=False, quoting=csv.QUOTE_NONE,
                    lineterminator="\n")
        # mkstemp makes a file that only the owner can read
        os.chmod(temp, 0o644)
        os.replace(temp, dest)
    finally:
        Path(temp).unlink(missing_ok=True)
    return len(table) - len(kept)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def gzip_file(src: Path, dest: Path) -> Path:
    """Gzip `src` to `dest` without name or time stamp, stage-then-move.

    Parameters
    ----------
    src : `pathlib.Path`
        Plain input file; left in place.
    dest : `pathlib.Path`
        Output; replaced if it exists, parent created if needed.

    Returns
    -------
    dest : `pathlib.Path`
        The written file: same input gives the same bytes.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}_")
    try:
        with (
            open(src, "rb") as plain,
            os.fdopen(handle, "wb") as raw,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz,
        ):
            shutil.copyfileobj(plain, gz)
        os.replace(temp, dest)
    finally:
        Path(temp).unlink(missing_ok=True)
    return dest


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def under_root(path: Path, root: Path) -> Path:
    """Return a project file's path below another project root.

    Parameters
    ----------
    path : `pathlib.Path`
        A `File` path, below `Dir.HERE`.
    root : `pathlib.Path`
        Project root to use instead (not resolved).

    Returns
    -------
    path : `pathlib.Path`
        `path` relative to `Dir.HERE`, joined to `root`.
    """
    return root / path.relative_to(Dir.HERE)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONFIG

def project_path(path: Path, root: Path) -> str:
    """Return `path` relative to `root` if inside it, else absolute.

    Parameters
    ----------
    path : `pathlib.Path`
        Any path; resolved (symlinks, ``..``) before comparing.
    root : `pathlib.Path`
        Project root; resolved the same way.

    Returns
    -------
    path : `str`
        POSIX path relative to `root`, or the resolved absolute path.
    """
    resolved = path.resolve()
    root = root.resolve()
    if resolved.is_relative_to(root):
        return resolved.relative_to(root).as_posix()
    return str(resolved)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def annotation_config(
    *, root: Path, config: Path, genes: Path, output: Path,
    clinvar: Path | None = None, extra: ExtraSources | None = None,
) -> dict[str, Any]:
    """Return the var_annot config as plain data.

    Parameters
    ----------
    root : `pathlib.Path`
        Project root.
    config : `pathlib.Path`
        Where the TOML goes: ``[project] root`` is relative to its dir.
    genes : `pathlib.Path`
        Gene panel TSV (var_annot gene list).
    output : `pathlib.Path`
        var_annot main output (``.tsv.gz``); side files go next to it.
    clinvar : `pathlib.Path` or `None`, optional, default: `None`
        ClinVar export (clinvar-filter); `None` leaves ClinVar out.
    extra : `ExtraSources` or `None`, optional, default: `None`
        VEP/AM/GoF files to add as sources, and the reference FASTA they
        need (sets ``normalise = true``).

    Returns
    -------
    config : `dict` [`str`, `Any`]
        Top-level tables for `var_annot.config.write_config`.

    Raises
    ------
    InputError
        If there is no source, or a VEP/AM/GoF file is given without a
        reference.
    """
    settings = AnnotationSettings
    project: dict[str, Any] = {
        "label": settings.LABEL,
        "root": Path(
            os.path.relpath(root.resolve(), config.parent.resolve())
        ).as_posix(),
        "genes": project_path(genes, root),
        "output": project_path(output, root),
        "flank_bp": Const.GENE_FLANK,
    }
    sources: dict[str, Any] = {}
    if clinvar is not None:
        sources["clinvar"] = {
            "path": project_path(clinvar, root),
            "classification_column": settings.CLASSIFICATION_COLUMN,
            "pathogenic_classifications": list(
                settings.PATHOGENIC_CLASSIFICATIONS),
            "exclude_aggregate_classifications": list(
                settings.EXCLUDE_AGGREGATE_CLASSIFICATIONS),
            "restrict_to_gene_list": settings.RESTRICT_TO_GENE_LIST,
            "min_review_stars": settings.MIN_REVIEW_STARS,
            "scope": {"review_status": {"core": settings.REVIEW_STATUS_CORE}},
        }
    extra = extra or ExtraSources()
    if extra.vep is not None:
        sources["vep"] = {
            "path": str(extra.vep.resolve()),
            "format": settings.VEP_FORMAT,
            "transcript": settings.VEP_TRANSCRIPT,
            "keep_af_ac": settings.VEP_KEEP_AF_AC,
            "sets": {
                name: {key: list(values) for key, values in rules.items()}
                for name, rules in settings.VEP_SETS.items()
            },
        }
    if extra.am is not None:
        sources["am"] = {
            "path": str(extra.am.resolve()),
            "classes": list(settings.AM_CLASSES),
        }
    if extra.gof is not None:
        sources["gof"] = {"path": str(extra.gof.resolve())}
    if not sources:
        raise InputError("no source given")
    if list(sources) != ["clinvar"]:
        if extra.reference is None:
            raise InputError(
                "VEP/AM/GoF sources need a reference FASTA (--reference) "
                "to normalise positions across sources")
        project["normalise"] = True
        project["reference"] = str(extra.reference.resolve())
    return {"project": project, "sources": sources}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SELECTED GOF VARIANTS

def _read_tsv(path: Path) -> pd.DataFrame:
    """Read a TSV as strings, as written (no NA parsing, no quoting)."""
    return pd.read_csv(
        path, sep="\t", dtype=str, keep_default_na=False,
        quoting=csv.QUOTE_NONE,
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def selected_rows(selected: Path, columns: list[str]) -> pd.DataFrame:
    """Return the selected sites as var_annot output rows.

    Parameters
    ----------
    selected : `pathlib.Path`
        Hand-made list with `SELECTED_COLS` (other columns are ignored),
        every row of source `AnnotationSettings.SELECTED_SOURCE`.
    columns : `list` [`str`]
        Columns of the var_annot output.

    Returns
    -------
    rows : `pd.DataFrame`
        One row per site in `columns`: ``variant_id`` (chr:pos:a1:a2),
        the site, gene, source, `AnnotationSettings.LABEL`, the
        ``*_orig`` copies and ``norm_status`` set; the rest empty.

    Raises
    ------
    InputError
        If a column is missing or a row has another source.
    """
    settings = AnnotationSettings
    table = _read_tsv(selected)
    missing = [c for c in SELECTED_COLS if c not in table.columns]
    if missing:
        raise InputError(f"{selected}: missing columns: {', '.join(missing)}")
    other = sorted(set(table["source"]) - {settings.SELECTED_SOURCE})
    if other:
        raise InputError(
            f"{selected}: sources other than {settings.SELECTED_SOURCE}: "
            f"{', '.join(other)}")
    rows = pd.DataFrame("", index=table.index, columns=columns)
    for col in SELECTED_COLS:
        rows[col] = table[col]
    rows["variant_id"] = table[["chr", "pos", "a1", "a2"]].agg(
        VARIANT_ID_SEP.join, axis=1)
    rows["label"] = settings.LABEL
    for col in ("pos", "a1", "a2"):
        rows[f"{col}_orig"] = table[col]
    rows["norm_status"] = settings.SELECTED_NORM_STATUS
    return rows[columns]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def add_selected(variants: Path, selected: Path) -> int:
    """Append the selected sites to the var_annot output, in place.

    Parameters
    ----------
    variants : `pathlib.Path`
        var_annot main output (``.tsv.gz``). Earlier selected rows are
        dropped first, so a rerun gives the same bytes.
    selected : `pathlib.Path`
        Hand-made list (see `selected_rows`).

    Returns
    -------
    n_rows : `int`
        Number of selected rows written.

    Raises
    ------
    InputError
        If the selected list cannot be used (`variants` is unchanged).
    FileNotFoundError
        If a file does not exist.
    """
    table = _read_tsv(variants)
    rows = selected_rows(selected, list(table.columns))
    kept = table[table["source"] != AnnotationSettings.SELECTED_SOURCE]
    out = pd.concat([kept, rows], ignore_index=True)
    handle, temp = tempfile.mkstemp(
        dir=variants.parent, prefix=f".{variants.name}_", suffix=".tsv")
    os.close(handle)
    try:
        out.to_csv(temp, sep="\t", index=False, quoting=csv.QUOTE_NONE,
                   lineterminator="\n")
        gzip_file(Path(temp), variants)
    finally:
        Path(temp).unlink(missing_ok=True)
    return len(rows)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description="File handling for annotate_variants.sh.",
        epilog="Exit codes: 0 ok, 1 input or config error.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    subset = commands.add_parser(
        "gene-list", help="Write the gene list without the excluded genes.")
    subset.add_argument("--panel", type=Path, required=True, help="Gene list.")
    subset.add_argument(
        "--dest", type=Path, required=True, help="TSV to write.")
    genes = commands.add_parser("genes", help="Print the panel's genes.")
    genes.add_argument("--panel", type=Path, required=True, help="Panel TSV.")
    gz = commands.add_parser("gzip", help="Gzip a file deterministically.")
    gz.add_argument("--src", type=Path, required=True, help="Plain file.")
    gz.add_argument("--dest", type=Path, required=True, help="Output .gz.")
    config = commands.add_parser("config", help="Write the var_annot TOML.")
    for name, what in (
        ("out", "TOML to write (replaced if it exists)."),
        ("root", "Project root."),
        ("genes", "Gene panel TSV."),
        ("output", "var_annot main output (.tsv.gz)."),
    ):
        config.add_argument(f"--{name}", type=Path, required=True, help=what)
    for name, what in (
        ("clinvar", "ClinVar export (adds the ClinVar source)."),
        ("vep", "VEP gene consequence TSV (adds the PTV source)."),
        ("am", "AlphaMissense TSV (adds the AM source)."),
        ("gof", "GoFCards TSV (adds the GoF source)."),
        ("reference", "Reference FASTA (needed with --vep/--am/--gof)."),
    ):
        config.add_argument(f"--{name}", type=Path, default=None, help=what)
    selected = commands.add_parser(
        "select", help="Append the selected sites to the output.")
    selected.add_argument("--root", type=Path, required=True,
                          help="Project root (default file locations).")
    selected.add_argument(
        "--variants", type=Path, default=None,
        help="var_annot output (default: File.ANNOTATED).")
    selected.add_argument(
        "--select", type=Path, default=None,
        help="Selected sites (default: File.SELECTED_VARIANTS).")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None = None,
) -> argparse.Namespace:
    """Parse arguments (`None` = ``sys.argv[1:]``)."""
    return parser.parse_args(argv)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _write_config(args: argparse.Namespace) -> None:
    """Build the config from the arguments and write the TOML."""
    data = annotation_config(
        root=args.root, config=args.out, genes=args.genes,
        clinvar=args.clinvar, output=args.output,
        extra=ExtraSources(args.vep, args.am, args.gof, args.reference),
    )
    if write_config is None:
        raise InputError("writing the config needs var_annot")
    write_config(args.out, data, force=True)
    log_info(f"wrote {args.out}: {', '.join(data['sources'])}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ENTRY POINT

def main(argv: list[str] | None = None) -> int:
    """Run the CLI; return the exit code."""
    args = _parse_cmd_args(_init_cmd_args(), argv)
    try:
        if args.command in ("gene-list", "genes", "config"):
            check_gene_list(
                args.genes if args.command == "config" else args.panel)
        if args.command == "gene-list":
            n_rows = write_gene_list(
                args.panel, args.dest, Const.EXCLUDED_GENES)
            log_info(f"gene list: {n_rows} rows left out "
                     f"({', '.join(Const.EXCLUDED_GENES)}) -> {args.dest}")
        elif args.command == "genes":
            print("\n".join(panel_genes(args.panel)))
        elif args.command == "gzip":
            gzip_file(args.src, args.dest)
        elif args.command == "select":
            variants = args.variants or under_root(
                File.ANNOTATED, args.root)
            n_rows = add_selected(variants, args.select or under_root(
                File.SELECTED_VARIANTS, args.root))
            log_info(f"select: {n_rows} rows appended to {variants}")
        else:
            _write_config(args)
    except (InputError, GeneListError, ConfigError, FileNotFoundError) as exc:
        log_error(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
