#!/usr/bin/env python3
"""
Write the one variant list of the later steps (`File.ANALYSIS_VARIANTS`).

Reads `File.ANNOTATED` (annotate_variants.sh) and keeps the sources of
`Sources.ANALYSE` plus the hand-picked ``Selected*`` rows, one row per
site x gene x source:

- a site on the GoF list is left out of every other source, also when GoF
  is not analysed (`variant_keys.drop_gof_overlap`);
- the ClinVar rows (one per condition) become one row with a
  `clinvar_direction` (`File.CLINVAR_DIRECTION`);
- an MNV of `Marvel.MNV_PROXIES` becomes its proxy SNV, as in the UKB
  extraction list (extract_variants.py);
- sites over `Const.MAX_AF` are dropped, when that limit is on
  (frequency_limit.py).

Changing `Sources.ANALYSE` or `Const.MAX_AF` needs a rerun of this script
and the steps after it, not a new extraction. Read by create_config.py,
burden_exposure.py and match_variants.py. Sites only.

Requires log_tools installed (pip install log_tools) for RUN_LOG.md
logging.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info, log_warn
from log_tools.setup import runlog_setup

from frequency_limit import (
    is_selected,
    limit_is_on,
    read_frequencies,
    sites_over_limit,
)
from project_constants import (
    ClinVar,
    ClinVarDirection,
    ConditionDirectionColumns,
    Const,
    Dir,
    File,
    Marvel,
    NormStatus,
    RunlogOrder,
    VariantListColumns,
    VariantSource,
)
from variant_keys import _write_table_atomic, drop_gof_overlap
from variant_sources import analyse_sources, label_source


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

_VL = VariantListColumns
_CD = ConditionDirectionColumns
# columns of `File.ANNOTATED` used for the direction and the AM class
_CONSEQUENCE: str = "rcv_molecular_consequence"
_AM_CLASS: str = "am_class"
# columns written
LIST_COLUMNS: list[str] = [
    _VL.VARIANT_ID, _VL.CHROM, _VL.POS, _VL.A1, _VL.A2, _VL.SOURCE, _VL.GENE,
    _VL.AM_PATHOGENICITY, _VL.TRI_CLASS, _VL.CLINVAR_DIRECTION,
    _VL.POS_ORIG, _VL.A1_ORIG, _VL.A2_ORIG, _VL.NORM_STATUS,
]
# one row of the list
_ROW_KEY: list[str] = [_VL.VARIANT_ID, _VL.GENE, _VL.SOURCE]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLINVAR DIRECTION

def _collapse_direction(directions: pd.Series) -> str:
    """Combine the condition directions of one variant into one value.

    Parameters
    ----------
    directions : `pd.Series`
        `ClinVarDirection` values of the variant's conditions.

    Returns
    -------
    direction : `str`
        `lowering`, `raising` or `altered` when only that one occurs among
        the known directions, `conflicting` when more than one occurs,
        else `unknown`.
    """
    known = set(directions) & {
        ClinVarDirection.LOWERING,
        ClinVarDirection.RAISING,
        ClinVarDirection.ALTERED,
    }
    if len(known) > 1:
        return ClinVarDirection.CONFLICTING
    if len(known) == 1:
        return known.pop()
    return ClinVarDirection.UNKNOWN


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def add_direction(
    variants: pd.DataFrame, directions: pd.DataFrame
) -> pd.DataFrame:
    """Add `clinvar_direction` to the ClinVar rows.

    A variant with a consequence in `ClinVar.TRUNCATING_CONSEQUENCES` is
    always `lowering` (less gene product, whatever the conditions say).

    Parameters
    ----------
    variants : `pd.DataFrame`
        Rows of `File.ANNOTATED` (one per ClinVar condition), as text.
    directions : `pd.DataFrame`
        `File.CLINVAR_DIRECTION`.

    Returns
    -------
    variants : `pd.DataFrame`
        A copy with `clinvar_direction`: the same on every ClinVar row of
        a site and gene, empty for the other sources. Conditions without
        a direction count as `unknown` (warned).
    """
    out = variants.copy()
    out[_VL.CLINVAR_DIRECTION] = ""
    clinvar = out[out[_VL.SOURCE] == VariantSource.CLINVAR]
    if clinvar.empty:
        return out
    known = directions.set_index([_CD.GENE, _CD.CONDITION])[_CD.DIRECTION]
    conditions = pd.MultiIndex.from_frame(clinvar[[_VL.GENE, _CD.CONDITION]])
    per_row = pd.Series(
        known.reindex(conditions).to_numpy(), index=clinvar.index
    )
    missing = clinvar.loc[per_row.isna(), [_VL.GENE, _CD.CONDITION]]
    for gene, condition in missing.drop_duplicates().itertuples(index=False):
        log_warn(
            f"{gene} condition '{condition}' not in "
            f"{File.CLINVAR_DIRECTION.name}: counted as unknown"
        )
    site = [clinvar[_VL.VARIANT_ID], clinvar[_VL.GENE]]
    direction = (
        per_row.fillna(ClinVarDirection.UNKNOWN)
        .groupby(site).transform(_collapse_direction)
    )
    truncating = (
        clinvar[_CONSEQUENCE].isin(ClinVar.TRUNCATING_CONSEQUENCES)
        .groupby(site).transform("any")
    )
    out.loc[clinvar.index, _VL.CLINVAR_DIRECTION] = direction.mask(
        truncating, ClinVarDirection.LOWERING
    )
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# LIST

def apply_mnv_proxies(
    variants: pd.DataFrame, proxies: dict[str, str]
) -> pd.DataFrame:
    """Replace MNVs that UKB stores as separate SNVs by a proxy SNV.

    Parameters
    ----------
    variants : `pd.DataFrame`
        Variant-list rows.
    proxies : `dict` [`str`, `str`]
        `Marvel.MNV_PROXIES`: MNV `variant_id` -> proxy ``chr:pos:a1:a2``.

    Returns
    -------
    replaced : `pd.DataFrame`
        A copy; the rows of an MNV have the proxy's ID and site, the MNV
        in `pos_orig`/`a1_orig`/`a2_orig` and `norm_status`
        `NormStatus.MNV_PROXY`.

    Raises
    ------
    ValueError
        If a proxy is not on the chromosome of its MNV.
    """
    out = variants.copy()
    site = [_VL.POS, _VL.A1, _VL.A2]
    for mnv, proxy in proxies.items():
        rows = out[_VL.VARIANT_ID] == mnv
        if not rows.any():
            continue
        chrom, pos, a1, a2 = proxy.split(":")
        if chrom != mnv.split(":")[0]:
            raise ValueError(f"proxy {proxy} is not on the chr of {mnv}")
        out.loc[rows, [_VL.POS_ORIG, _VL.A1_ORIG, _VL.A2_ORIG]] = (
            out.loc[rows, site].to_numpy()
        )
        out.loc[rows, site] = [pos, a1, a2]
        out.loc[rows, _VL.VARIANT_ID] = proxy
        out.loc[rows, _VL.NORM_STATUS] = NormStatus.MNV_PROXY
        log_info(f"MNV {mnv}: {int(rows.sum())} rows -> proxy {proxy}")
    return out


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def analysis_list(
    annotated: pd.DataFrame,
    directions: pd.DataFrame,
    sources: tuple[str, ...],
    max_af: float = Const.MAX_AF,
    gnomad: Path = File.GNOMAD,
) -> pd.DataFrame:
    """Build the list of the later steps from the annotated list.

    Parameters
    ----------
    annotated : `pd.DataFrame`
        `File.ANNOTATED`, as text.
    directions : `pd.DataFrame`
        `File.CLINVAR_DIRECTION`, as text.
    sources : `tuple` [`str`, ...]
        `variant_sources.analyse_sources()`.
    max_af : `float`, optional, default: `Const.MAX_AF`
        Highest gnomAD frequency kept; 1 is no limit.
    gnomad : `Path`, optional, default: `File.GNOMAD`
        Only read when the limit is on.

    Returns
    -------
    variants : `pd.DataFrame`
        `LIST_COLUMNS`, one row per site, gene and source, sorted by gene,
        chromosome, position, alleles and source.

    Raises
    ------
    ValueError
        If an analysed source has no row.
    SourceError
        If a source label is unknown.
    FrequencyError
        If the limit or the gnomAD table cannot be used.
    """
    rows = annotated[~annotated[_VL.GENE].isin(Const.EXCLUDED_GENES)]
    rows = drop_gof_overlap(rows)
    selected = rows[_VL.SOURCE].map(is_selected).astype(bool)
    analysed = pd.Series(
        [
            not hand_picked and label_source(label) in sources
            for label, hand_picked in zip(
                rows[_VL.SOURCE], selected, strict=True
            )
        ],
        index=rows.index, dtype=bool,
    )
    found = {label_source(s) for s in rows.loc[analysed, _VL.SOURCE]}
    absent = [s for s in sources if s not in found]
    if absent:
        raise ValueError(
            f"{File.ANNOTATED.name}: no rows of {', '.join(absent)} "
            "(Sources.ANALYSE)"
        )
    if limit_is_on(max_af):
        ids = set(rows.loc[analysed, _VL.VARIANT_ID])
        over = sites_over_limit(ids, read_frequencies(gnomad), max_af)
        analysed &= ~rows[_VL.VARIANT_ID].isin(over)
        log_info(f"frequency limit {max_af}: {len(over)} sites dropped: "
                 + ", ".join(sorted(over)))
    variants = add_direction(rows[analysed | selected], directions)
    variants[_VL.TRI_CLASS] = variants[_AM_CLASS]
    variants = apply_mnv_proxies(variants, Marvel.MNV_PROXIES)
    variants = variants.drop_duplicates(_ROW_KEY)
    variants = variants.assign(_pos=pd.to_numeric(variants[_VL.POS]))
    variants = variants.sort_values(
        [_VL.GENE, _VL.CHROM, "_pos", _VL.A1, _VL.A2, _VL.SOURCE]
    )
    counts = variants.groupby([_VL.GENE, _VL.SOURCE]).size()
    for (gene, source), n in counts.items():
        log_info(f"{gene} {source}: {n} variants")
    return variants[LIST_COLUMNS].reset_index(drop=True)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description="Write the variant list of the later steps."
    )
    parser.add_argument(
        "--annotated", type=Path, default=File.ANNOTATED,
        help="annotated list (default: %(default)s)",
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=File.ANALYSIS_VARIANTS,
        help="output (default: %(default)s)",
    )
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    return parser.parse_args()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main() -> None:
    """Entry point for the CLI."""
    parser = _init_cmd_args()
    args = _parse_cmd_args(parser)

    with runlog_setup(root=Dir.HERE, order=RunlogOrder.ANALYSIS_VARIANTS):
        sources = analyse_sources()
        log_info(f"sources: {', '.join(sources)}")
        annotated = pd.read_csv(
            args.annotated, sep="\t", dtype=str, keep_default_na=False
        )
        directions = pd.read_csv(
            File.CLINVAR_DIRECTION, sep="\t", dtype=str, keep_default_na=False
        )
        _write_table_atomic(
            analysis_list(annotated, directions, sources), args.output
        )


if __name__ == "__main__":
    main()
