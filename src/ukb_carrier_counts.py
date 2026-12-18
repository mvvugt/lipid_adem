#!/usr/bin/env python3
"""
UKB carrier counts per main burden mask, the counterpart of the AoU table
`tables/aou_ptv_am_carrier_counts.tsv`.

Reads `File.BURDEN_SUMMARY` (burden_exposure.py --summary)
and writes one row per ``<GENE>_<mask>`` of the variant sets in use
(`variant_sets.active_sets`; no `_fb` masks): the sources
of the mask, the listed and read sites, the carriers, missing calls and
the sample size. Counts only: the marvel burden exposures are 0/1, so
the alleles per carrier (AoU mean/median/...) are not available here.
People counts from 1 to `_MIN_COUNT` - 1 are written as ``<20``
(AoU-style small-cell masking, so the table can be shared); 0 is kept.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from log_tools.emitter import log_info, log_stage
from log_tools.setup import runlog_setup

from project_constants import Burden, Dir, File, RunlogOrder
from variant_sets import active_sets

# summary columns (burden_exposure.py `write_summary`)
_S_GENE = "gene"
_S_EXPOSURE = "exposure"
_S_LISTED = "n_sites_listed"
_S_READ = "n_sites_read"
_S_CARRIERS = "n_carriers"
_S_MISSING = "n_missing"
_S_SAMPLES = "n_samples"
# output column names, AoU style where AoU has the column
_OUT_RENAME: dict[str, str] = {
    _S_EXPOSURE: "category",
    _S_GENE: "gene",
    _S_LISTED: "n_variants",
    _S_READ: "n_variants_read",
    _S_CARRIERS: "n_people",
    _S_MISSING: "n_missing",
    _S_SAMPLES: "sample_size",
}
_OUT_COLUMNS: tuple[str, ...] = (
    "category", "gene", "mask", "sources", "n_variants", "n_variants_read",
    "n_people", "n_missing", "sample_size",
)
# people counts to mask below this (0 is kept: it identifies no one)
_MIN_COUNT: int = 20
_MASK_COLUMNS: tuple[str, ...] = ("n_people", "n_missing")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASK SOURCES

def mask_sources(
    variant_sets: dict[str, tuple[str, ...]] = Burden.VARIANT_SETS,
    directed: dict[str, str] = Burden.DIRECTED_MASKS,
) -> dict[str, str]:
    """Map each main mask to its sources, AoU style (``ptv,am``).

    Parameters
    ----------
    variant_sets : `dict` [`str`, `tuple` [`str`, ...]], optional
        Mask -> variant-list sources (`Burden.VARIANT_SETS`).
    directed : `dict` [`str`, `str`], optional
        Mask -> its directed form (`Burden.DIRECTED_MASKS`); a directed
        mask has the sources of its base mask.

    Returns
    -------
    sources : `dict` [`str`, `str`]
        Mask -> lowercase sources joined by ``,``, in list order.
    """
    sources = {
        mask: ",".join(s.lower() for s in mask_srcs)
        for mask, mask_srcs in variant_sets.items()
    }
    for base, directed_mask in directed.items():
        if base in sources:
            sources[directed_mask] = sources[base]
    return sources


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CARRIER COUNTS

def carrier_counts(
    summary: pd.DataFrame,
    fallback_suffix: str = Burden.FALLBACK_SUFFIX,
) -> pd.DataFrame:
    """Build the carrier-count table from the burden summary.

    Parameters
    ----------
    summary : `pd.DataFrame`
        `File.BURDEN_SUMMARY`: one row per mask with
        `gene`, `exposure` (``<GENE>_<mask>[_fb]``) and the counts.
    fallback_suffix : `str`, optional, default: `Burden.FALLBACK_SUFFIX`
        Exposures ending in this are left out.

    Returns
    -------
    counts : `pd.DataFrame`
        One row per main mask of the sets in use, columns `_OUT_COLUMNS`,
        sorted by category.

    Raises
    ------
    ValueError
        If an exposure does not start with its gene or has an unknown
        mask, or no mask is in use.
    """
    main = summary[
        ~summary[_S_EXPOSURE].str.endswith(fallback_suffix)
    ].copy()
    prefix = main[_S_GENE] + "_"
    bad = ~main.apply(
        lambda r: r[_S_EXPOSURE].startswith(f"{r[_S_GENE]}_"), axis=1
    )
    if bad.any():
        raise ValueError(
            "exposure without its gene prefix: "
            + ", ".join(main.loc[bad, _S_EXPOSURE])
        )
    main["mask"] = [
        exp[len(pre):] for exp, pre in zip(main[_S_EXPOSURE], prefix)
    ]
    sources = mask_sources()
    active = set(mask_sources(active_sets()))
    unknown = sorted(set(main["mask"]) - set(sources))
    if unknown:
        raise ValueError(f"unknown burden mask(s): {', '.join(unknown)}")
    main = main[main["mask"].isin(active)]
    if main.empty:
        raise ValueError("no burden mask of Sources.ANALYSE in the summary")
    main = main.assign(sources=main["mask"].map(sources))
    counts = main.rename(columns=_OUT_RENAME)[list(_OUT_COLUMNS)]
    return counts.sort_values("category", ignore_index=True)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_small_counts(
    counts: pd.DataFrame,
    columns: tuple[str, ...] = _MASK_COLUMNS,
    min_count: int = _MIN_COUNT,
) -> pd.DataFrame:
    """Write people counts from 1 to `min_count` - 1 as ``<min_count``.

    Parameters
    ----------
    counts : `pd.DataFrame`
        Carrier-count table with integer `columns`.
    columns : `tuple` [`str`, ...], optional, default: `_MASK_COLUMNS`
        Columns with counts of people.
    min_count : `int`, optional, default: `_MIN_COUNT`
        Smallest count shown as is; 0 is always shown.

    Returns
    -------
    masked : `pd.DataFrame`
        Copy with `columns` as strings, small counts as ``<min_count``.
    """
    masked = counts.copy()
    for col in columns:
        small = (masked[col] > 0) & (masked[col] < min_count)
        masked[col] = masked[col].astype(str)
        masked.loc[small, col] = f"<{min_count}"
    return masked


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_carrier_counts(summary_path: Path, out: Path) -> None:
    """Read the burden summary and write the carrier-count table.

    Parameters
    ----------
    summary_path : `Path`
        `File.BURDEN_SUMMARY`.
    out : `Path`
        Table to write (gzipped when it ends in ``.gz``).

    Returns
    -------
    `None`

    Raises
    ------
    FileNotFoundError
        If `summary_path` does not exist.
    """
    log_stage("UKB carrier counts")
    # no functions.require_file: functions.py needs biomed_api, which is
    # not in the local envs
    if not summary_path.exists():
        raise FileNotFoundError(
            f"burden summary {summary_path} not found "
            "(run burden_exposure.py --summary on Snellius)"
        )
    summary = pd.read_csv(
        summary_path, sep="\t", keep_default_na=False,
        usecols=list(_OUT_RENAME),
    )
    counts = mask_small_counts(carrier_counts(summary))
    out.parent.mkdir(parents=True, exist_ok=True)
    # stage-then-move; the tmp name keeps the suffix so pandas gzips
    tmp = out.with_name(f".tmp_{out.name}")
    counts.to_csv(tmp, sep="\t", index=False)
    tmp.replace(out)
    n_masked = sum(
        (counts[c] == f"<{_MIN_COUNT}").sum() for c in _MASK_COLUMNS
    )
    log_info(f"masked {n_masked} counts below {_MIN_COUNT}")
    log_info(f"wrote {len(counts)} masks to {out}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "UKB carrier counts per main burden mask from the burden "
            "summary (AoU carrier-count counterpart)."
        )
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=File.BURDEN_SUMMARY,
        help="burden_exposure.py --summary output (default: %(default)s)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=File.UKB_COUNTS,
        help="table to write (default: %(default)s)",
    )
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

    with runlog_setup(root=Dir.HERE, order=RunlogOrder.UKB_CARRIER_COUNTS):
        write_carrier_counts(args.summary, args.out)


if __name__ == "__main__":
    main()
