#!/usr/bin/env python3
"""
Per-variant carrier list with annotation, from aou-aggregate.

Keeps the variants of ``<prefix>.aggregate_variants.tsv.gz`` with
``n_carriers`` > 0 and adds, per source, its annotation fields
(`SOURCE_FIELDS`) from the var_annot annotation; distinct values
of one variant are joined with `JOIN`. Writes:

- ``<out>_variants_raw.tsv.gz``: raw counts; stays in the workspace.
- ``<out>_variants_masked.tsv.gz``: masked per variant
  (`mask_variant_row`); annotation fields are not masked.

``--sources`` keeps the variants with one of the given sources (sets are
split) and adds only their fields. A kept variant without an annotation row
for one of those sources is an error. Ported from rv_gen (adapted from
arrhythmarvel). Pandas only; copy next to ``aou_functions.py`` on
Workbench.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pandas as pd

from aou_functions import (
    CARRIERS_COL,
    PRIMARY_LABEL,
    SECONDARY_LABEL,
    SOURCE_SEP,
    SOURCES_COL,
    VARIANTS_SUFFIX,
    AouError,
    is_small,
    run_cli,
    write_all,
)
from selected_variants import SELECTED_SOURCE, is_genotype_source

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "variant_carriers"
_LOG = logging.getLogger(PROG_NAME)
# per-variant table (aou-aggregate)
KEY_COL: str = "key"
GENOTYPE_COLUMNS: tuple[str, ...] = ("n_het", "n_hom_alt", "n_hemi")
COUNT_COLUMNS: tuple[str, ...] = (
    CARRIERS_COL, *GENOTYPE_COLUMNS, "n_ft_fail", "n_ft_missing",
)
VARIANT_REQUIRED: tuple[str, ...] = (
    KEY_COL, SOURCES_COL, *COUNT_COLUMNS, "carrier_freq", "allele_freq",
)
# annotation (var_annot): position columns and the source column
ANNOT_CHR: str = "chr"
ANNOT_POS: str = "pos"
ANNOT_REF: str = "a1"
ANNOT_ALT: str = "a2"
ANNOT_SOURCE: str = "source"
# annotation fields per source (lower case), in output order
SOURCE_FIELDS: dict[str, tuple[str, ...]] = {
    "clinvar": (
        "vcv_accession",
        "variation_id",
        "variation_name",
        "variant_type",
        "ac_classification",
        "ac_review_status",
        "submitted_classifications",
        "classification_count",
        "rcv_classification",
        "rcv_review_status",
        "review_stars",
        "rcv_condition",
        "rcv_molecular_consequence",
    ),
    "ptv": (
        "vep_consequence",
        "vep_impact",
        "vep_hgvsc",
        "vep_hgvsp",
        "vep_lof",
        "vep_lof_filter",
        "vep_lof_flags",
    ),
    "am": ("am_protein_variant", "am_pathogenicity", "am_class"),
    "gof": (
        "gof_disorder",
        "gof_pmid",
        "gof_pscore",
        "gof_animal_model",
        "gof_cell_model",
    ),
    # hand-picked sites (annotation_files.py selected): no own fields;
    # also used by their per-variant sources (`_field_key`)
    "selectedgof": (),
}
# separator of distinct values within one cell
JOIN: str = "; "
RAW_SUFFIX: str = "variants_raw.tsv.gz"
MASKED_SUFFIX: str = "variants_masked.tsv.gz"


class CarriersError(AouError):
    """An input cannot be used for the carrier list."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# KEYS AND SOURCES


def min_rep_key(chrom: str, pos: int, ref: str, alt: str) -> str:
    """Return the min-rep ``chr:pos:ref:alt`` key, as aou-tools builds it.

    Parameters
    ----------
    chrom : `str`
        Contig, as in the variant list (e.g. ``chr2``).
    pos : `int`
        1-based position of ``ref``.
    ref, alt : `str`
        Reference and alternate allele.

    Returns
    -------
    key : `str`
        Shared suffix trimmed, then shared prefix (position moved), each
        allele keeping at least one base.
    """
    pos = int(pos)
    while len(ref) > 1 and len(alt) > 1 and ref[-1] == alt[-1]:
        ref, alt = ref[:-1], alt[:-1]
    while len(ref) > 1 and len(alt) > 1 and ref[0] == alt[0]:
        ref, alt = ref[1:], alt[1:]
        pos += 1
    return f"{chrom}:{pos}:{ref}:{alt}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def wanted_sources(source_sets: list[str] | None) -> list[str] | None:
    """Split source sets into distinct lower-case sources.

    Parameters
    ----------
    source_sets : `list` [`str`] or `None`
        E.g. ``["clinvar", "clinvar,ptv"]``; `None` means all.

    Returns
    -------
    sources : `list` [`str`] or `None`
        Distinct sources in order of first appearance; each set is sorted
        first (``"PTV,clinvar"`` gives ``clinvar, ptv``).
    """
    if source_sets is None:
        return None
    out: dict[str, None] = {}
    for source_set in source_sets:
        parts = {s.strip().lower() for s in source_set.split(SOURCE_SEP)}
        out.update(dict.fromkeys(sorted(p for p in parts if p)))
    return list(out)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _split(sources: str) -> list[str]:
    """Split a comma-joined sources cell into lower-case sources."""
    return [s.strip().lower() for s in sources.split(SOURCE_SEP) if s.strip()]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def restrict_sources(
    variants: pd.DataFrame, sources: list[str] | None
) -> pd.DataFrame:
    """Keep the variants with at least one of the wanted sources.

    Parameters
    ----------
    variants : `pd.DataFrame`
        The per-variant table.
    sources : `list` [`str`] or `None`
        Output of `wanted_sources`; `None` keeps all.

    Returns
    -------
    kept : `pd.DataFrame`
        The kept rows in input order; ``sources`` unchanged.

    Raises
    ------
    CarriersError
        If a wanted source is not in the table.
    """
    if sources is None:
        return variants
    present = {s for cell in variants[SOURCES_COL] for s in _split(cell)}
    missing = [s for s in sources if s not in present]
    if missing:
        raise CarriersError(
            f"source(s) not in the variant table: {', '.join(missing)}; "
            f"present: {', '.join(sorted(present))}"
        )
    keep = [bool(set(_split(c)) & set(sources)) for c in variants[SOURCES_COL]]
    return variants[keep]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ANNOTATION


def _field_key(source: str) -> str:
    """Return the `SOURCE_FIELDS` key of a lower-case source.

    A per-variant source (``selectedgof_<rsid>``, selected_variants.py)
    has the fields of ``selectedgof``; any other source is its own key.
    """
    if is_genotype_source(source):
        return SELECTED_SOURCE.lower()
    return source



def _distinct(values: pd.Series) -> str:
    """Join the distinct non-empty values, in order of first appearance."""
    seen = dict.fromkeys(v for v in values if v != "")
    return JOIN.join(seen)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def collapse_source(annotation: pd.DataFrame, source: str) -> pd.DataFrame:
    """One row per variant of one source with that source's fields.

    Parameters
    ----------
    annotation : `pd.DataFrame`
        The annotation, every cell a string.
    source : `str`
        Lower-case source whose `_field_key` is in `SOURCE_FIELDS`.

    Returns
    -------
    fields : `pd.DataFrame`
        Index: min-rep key of the variants with an annotation row of
        `source`; columns ``SOURCE_FIELDS[source]``, each cell the
        distinct values of those rows joined with `JOIN`.
    """
    rows = annotation[annotation[ANNOT_SOURCE].str.lower() == source]
    keys = [
        min_rep_key(c, p, r, a)
        for c, p, r, a in zip(
            rows[ANNOT_CHR], rows[ANNOT_POS], rows[ANNOT_REF], rows[ANNOT_ALT],
            strict=True,
        )
    ]
    fields = list(SOURCE_FIELDS[_field_key(source)])
    out = rows[fields].assign(**{KEY_COL: keys})
    return out.groupby(KEY_COL, sort=False)[fields].agg(_distinct)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def carriers_table(
    variants: pd.DataFrame,
    annotation: pd.DataFrame,
    sources: list[str] | None,
) -> pd.DataFrame:
    """Variants with carriers plus the annotation fields of their sources.

    Parameters
    ----------
    variants : `pd.DataFrame`
        The per-variant table (raw counts).
    annotation : `pd.DataFrame`
        The annotation, every cell a string.
    sources : `list` [`str`] or `None`
        Output of `wanted_sources`; `None` keeps all sources.

    Returns
    -------
    table : `pd.DataFrame`
        Rows of `restrict_sources` with ``n_carriers`` > 0, index reset,
        plus the fields of `sources` (or of every source present) in
        `SOURCE_FIELDS` order; empty for a source the variant lacks.

    Raises
    ------
    CarriersError
        If a source is unknown, its fields are missing from the
        annotation, or a kept variant has no annotation row for it.
    """
    kept = restrict_sources(variants, sources)
    kept = kept[kept[CARRIERS_COL].astype(int) > 0].reset_index(drop=True)
    split = [_split(c) for c in kept[SOURCES_COL]]
    present = {s for parts in split for s in parts}
    field_sources = sources if sources is not None else sorted(present)
    unknown = [s for s in field_sources if _field_key(s) not in SOURCE_FIELDS]
    if unknown:
        raise CarriersError(
            f"no annotation fields defined for source(s): {', '.join(unknown)}"
        )
    order = list(SOURCE_FIELDS)
    field_sources = sorted(
        set(field_sources), key=lambda s: (order.index(_field_key(s)), s)
    )
    needed = [f for s in field_sources for f in SOURCE_FIELDS[_field_key(s)]]
    missing = [c for c in needed if c not in annotation.columns]
    if missing:
        raise CarriersError(
            f"annotation is missing column(s): {', '.join(missing)}"
        )
    out = kept.copy()
    for source in field_sources:
        fields = collapse_source(annotation, source)
        has = [source in parts for parts in split]
        lost = sorted(
            k for k, h in zip(kept[KEY_COL], has, strict=True)
            if h and k not in fields.index
        )
        if lost:
            raise CarriersError(
                f"{len(lost)} {source} variant(s) not in the annotation: "
                f"{', '.join(lost[:5])}"
            )
        joined = fields.reindex(kept[KEY_COL]).fillna("")
        for col in fields.columns:
            out[col] = [
                v if h else ""
                for v, h in zip(joined[col], has, strict=True)
            ]
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING


def mask_variant_row(row: pd.Series) -> dict[str, object]:
    """Mask one per-variant row.

    Parameters
    ----------
    row : `pd.Series`
        A row of the carrier table (raw counts).

    Returns
    -------
    masked : `dict` [`str`, `object`]
        The row with hidden cells replaced by `PRIMARY_LABEL` (a count of
        1-19) or `SECONDARY_LABEL` (a value a hidden count follows from).

    Notes
    -----
    Rules, as in arrhythmarvel's ``variant_overview.py``:

    1. Every count column of 1-19 gets `PRIMARY_LABEL`.
    2. ``n_carriers = n_het + n_hom_alt + n_hemi``. When ``n_carriers`` is
       shown and the hidden genotype counts sum to 1-19, the smallest
       shown non-zero genotype count is hidden too (`SECONDARY_LABEL`);
       that count is >= 20, so the hidden sum becomes >= 20.
    3. ``carrier_freq`` is hidden when ``n_carriers`` is.
    4. ``allele_freq`` gives the allele count ``n_het + 2 n_hom_alt +
       n_hemi``; it is hidden when that count is 1-19 or any genotype
       count is hidden.
    """
    out: dict[str, object] = row.to_dict()
    counts = {c: int(row[c]) for c in COUNT_COLUMNS}
    primary = {c for c, v in counts.items() if is_small(v)}
    secondary: set[str] = set()
    if CARRIERS_COL not in primary:
        hidden_sum = sum(counts[c] for c in GENOTYPE_COLUMNS if c in primary)
        if is_small(hidden_sum):
            shown = [
                c
                for c in GENOTYPE_COLUMNS
                if c not in primary and counts[c] > 0
            ]
            if shown:
                secondary.add(min(shown, key=lambda c: counts[c]))
    for col in primary:
        out[col] = PRIMARY_LABEL
    for col in secondary:
        out[col] = SECONDARY_LABEL
    if CARRIERS_COL in primary:
        out["carrier_freq"] = SECONDARY_LABEL
    allele_count = counts["n_het"] + 2 * counts["n_hom_alt"] + counts["n_hemi"]
    hidden_genotype = any(
        c in primary or c in secondary for c in GENOTYPE_COLUMNS
    )
    if is_small(allele_count) or hidden_genotype:
        out["allele_freq"] = SECONDARY_LABEL
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_variants(table: pd.DataFrame) -> pd.DataFrame:
    """Mask the carrier table row by row (see `mask_variant_row`).

    Parameters
    ----------
    table : `pd.DataFrame`
        Output of `carriers_table` (raw counts).

    Returns
    -------
    masked : `pd.DataFrame`
        A copy with the same rows and columns; masked cells hold strings.
    """
    rows = [mask_variant_row(r) for _, r in table.iterrows()]
    return pd.DataFrame(rows, columns=list(table.columns))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READING AND WRITING


def read_tsv(path: Path, required: tuple[str, ...]) -> pd.DataFrame:
    """Read a (gzipped) TSV as strings and check its columns.

    Parameters
    ----------
    path : `Path`
        TSV file.
    required : `tuple` [`str`, ...]
        Columns that must be present.

    Returns
    -------
    table : `pd.DataFrame`
        Every cell a string; empty cells are ``""``.

    Raises
    ------
    CarriersError
        If the file does not exist or a required column is missing.
    """
    if not path.is_file():
        raise CarriersError(f"not a file: {path}")
    table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    missing = [c for c in required if c not in table.columns]
    if missing:
        raise CarriersError(f"{path}: missing column(s) {', '.join(missing)}")
    return table


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run_carriers(
    prefix: str,
    annotation_path: Path,
    out_prefix: str,
    source_sets: list[str] | None,
) -> dict[str, Path]:
    """Build, mask and write the carrier list.

    Parameters
    ----------
    prefix : `str`
        ``-o`` prefix of the `aggregate` run.
    annotation_path : `Path`
        var_annot annotation.
    out_prefix : `str`
        Output prefix.
    source_sets : `list` [`str`] or `None`
        Source sets to keep (`None`: all).

    Returns
    -------
    written : `dict` [`str`, `Path`]
        ``raw`` and ``masked`` paths.

    Raises
    ------
    CarriersError
        If an input is missing, malformed or not annotated.
    """
    variants = read_tsv(Path(f"{prefix}.{VARIANTS_SUFFIX}"), VARIANT_REQUIRED)
    annotation = read_tsv(
        annotation_path,
        (ANNOT_CHR, ANNOT_POS, ANNOT_REF, ANNOT_ALT, ANNOT_SOURCE),
    )
    raw = carriers_table(variants, annotation, wanted_sources(source_sets))
    _LOG.info("%d of %d variants have carriers", len(raw), len(variants))
    masked = mask_variants(raw)
    written = {
        "raw": Path(f"{out_prefix}_{RAW_SUFFIX}"),
        "masked": Path(f"{out_prefix}_{MASKED_SUFFIX}"),
    }
    write_all({written["raw"]: raw, written["masked"]: masked})
    return written


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI


def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description=__doc__.strip().split("\n\n")[0]
    )
    parser.add_argument(
        "--aggregate-prefix",
        required=True,
        help="-o[.<label>] prefix of the aou-aggregate run (local).",
    )
    parser.add_argument(
        "--annotation",
        type=Path,
        required=True,
        help="var_annot annotation, e.g. lipid_varannot_variants.tsv.gz.",
    )
    parser.add_argument(
        "--sources",
        nargs="+",
        default=None,
        help="Keep variants with one of these sources; source sets are "
        "split, e.g. clinvar clinvar,ptv (default: all).",
    )
    parser.add_argument(
        "-o", "--out-prefix", required=True,
        help="Output prefix: <prefix>_variants_{raw,masked}.tsv.gz.",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Debug logging.")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse arguments (`None` = ``sys.argv[1:]``)."""
    return parser.parse_args(argv)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Build, mask and write the carrier list of the parsed arguments."""
    run_carriers(args.aggregate_prefix, args.annotation, args.out_prefix,
                 args.sources)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ENTRY POINT


def main(argv: list[str] | None = None) -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser, argv)
    run_cli(PROG_NAME, args, run)


if __name__ == "__main__":
    main()
