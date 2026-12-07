#!/usr/bin/env python3
"""
QC of the AoU lipid measurements written by ``aou-phenotype``.

Reads ``<run>.measurements.tsv.gz`` (columns ``person_id, phenotype,
date, value, unit, code, measurement_concept_id``; ``unit`` is the raw
``unit_source_value``) and applies the PROPOSED unit and range rules
below. Writes:

- four report tables, aggregated and without ``person_id``; counts 1-19
  are written ``<20`` and the quantiles of groups under 20 persons are
  left empty, so these can be copied off Workbench for review:

  - ``<prefix>_effect.tsv``: per phenotype, raw rows/persons, rows
    dropped by unit / below / above range, kept rows/persons, quantiles
    of the kept values (mg/dL);
  - ``<prefix>_units.tsv``: per phenotype + raw unit, the action and
    factor, raw-value quantiles, % in range after conversion;
  - ``<prefix>_codes.tsv``: per phenotype + code, rows, kept rows and
    quantiles of the kept values;
  - ``<prefix>_repeats.tsv``: per phenotype, persons by number of kept
    values (1, 2, 3-5, 6-10, >10) and same-day repeats;

- the cleaned file (``--cleaned-out``, person-level: keep it in the
  workspace bucket): kept rows only, value in mg/dL.

Proposed rules (all values end up in mg/dL):

- keep: ``mg/dL``, ``258797006`` (the SNOMED code for mg/dL) and
  ``mg/dL{calc}``;
- keep_unknown: a missing unit and ``No matching concept``; taken as
  mg/dL and caught by the range check;
- convert: cholesterol mmol/L x 38.67 and umol/L x 0.03867;
  triglycerides mmol/L x 88.57; apolipoproteins g/L x 100 and
  mg/L x 0.1;
- drop: everything else (%, ratios, [U], nmol/L = particle number,
  ...);
- range (mg/dL, after conversion): see ``RANGES_MG_DL``. Wide on
  purpose: high HDL (CETP deficiency) and very high TG are real.

Runs on Workbench with pandas only (``gs://`` paths need ``gcsfs``).
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import namedtuple
from pathlib import Path

import pandas as pd

try:  # only needed for gs:// paths (Workbench)
    import fsspec
except ImportError:  # pragma: no cover
    fsspec = None

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

PROG_NAME = "aou_measurements_qc"
_LOG = logging.getLogger(PROG_NAME)
# input columns (aou-phenotype measurements contract)
_IN_COLUMNS: tuple[str, ...] = (
    "person_id", "phenotype", "date", "value", "unit", "code",
    "measurement_concept_id",
)
_IN_DTYPES: dict[str, str] = {
    "person_id": "int64",
    "phenotype": "category",
    "date": "string",
    "value": "float64",
    "unit": "string",
    "code": "category",
    "measurement_concept_id": "int64",
}
_CLEAN_COLUMNS: tuple[str, ...] = (
    "person_id", "phenotype", "date", "value_mg_dl", "value_raw",
    "unit_raw", "code", "measurement_concept_id", "unit_action",
)
MISSING_UNIT = "(missing)"
# AoU dissemination policy: no counts 1-19
MIN_COUNT = 20
QUANTILES: tuple[float, ...] = (0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99)
# row status values
KEPT = "kept"
DROP_UNIT = "drop_unit"
BELOW = "below_range"
ABOVE = "above_range"
# unit actions
KEEP = "keep"
KEEP_UNKNOWN = "keep_unknown"
CONVERT = "convert"
DROP = "drop"
UnitRule = namedtuple("UnitRule", ["action", "factor"])
# unit keys (stripped, lower case) that already mean mg/dL
_MG_DL_KEYS: frozenset[str] = frozenset({"mg/dl", "258797006", "mg/dl{calc}"})
# unit keys taken as mg/dL; the range check catches other scales
_UNKNOWN_KEYS: frozenset[str] = frozenset(
    {MISSING_UNIT, "no matching concept"}
)
# mmol/L -> mg/dL: cholesterol 386.65 g/mol, triolein 885.7 g/mol
_CHOL_MMOL = 38.67
_TG_MMOL = 88.57
_CHOL_FACTORS: dict[str, float] = {
    "mmol/l": _CHOL_MMOL,
    "umol/l": _CHOL_MMOL / 1000,
}
_TG_FACTORS: dict[str, float] = {"mmol/l": _TG_MMOL}
_APO_FACTORS: dict[str, float] = {"g/l": 100.0, "mg/l": 0.1}
# phenotype -> unit key -> mg/dL factor
CONVERSIONS: dict[str, dict[str, float]] = {
    "HDL_C": _CHOL_FACTORS,
    "LDL_C": _CHOL_FACTORS,
    "TG": _TG_FACTORS,
    "TG_FASTING": _TG_FACTORS,
    "APOA1": _APO_FACTORS,
    "APOB": _APO_FACTORS,
}
# phenotype -> (min, max) plausible mg/dL, both inclusive. PROPOSAL.
RANGES_MG_DL: dict[str, tuple[float, float]] = {
    "HDL_C": (5.0, 250.0),
    "LDL_C": (5.0, 600.0),
    "TG": (10.0, 5000.0),
    "TG_FASTING": (10.0, 5000.0),
    "APOA1": (20.0, 300.0),
    "APOB": (10.0, 300.0),
}
# kept values per person: (column suffix, low, high), both inclusive
_REPEAT_BINS: tuple[tuple[str, int, float], ...] = (
    ("1", 1, 1), ("2", 2, 2), ("3_5", 3, 5), ("6_10", 6, 10),
    ("gt10", 11, float("inf")),
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ERRORS

class MeasurementQCError(Exception):
    """A domain error: bad input or an unknown phenotype."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# RULES

def unit_key(raw: object) -> str:
    """Normalise a raw unit: strip and lower-case; empty or NaN -> missing.

    Parameters
    ----------
    raw : `object`
        The raw ``unit_source_value`` (a string, NaN or ``pd.NA``).

    Returns
    -------
    key : `str`
        The unit key, e.g. ``mg/dl`` or ``(missing)``.
    """
    if raw is None or (not isinstance(raw, str) and pd.isna(raw)):
        return MISSING_UNIT
    key = str(raw).strip().lower()
    if key == "":
        return MISSING_UNIT
    return key


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def unit_rule(phenotype: str, key: str) -> UnitRule:
    """Return the action and mg/dL factor for a phenotype + unit key.

    Parameters
    ----------
    phenotype : `str`
        A phenotype name from the definitions file, e.g. ``HDL_C``.
    key : `str`
        A unit key from `unit_key`.

    Returns
    -------
    rule : `UnitRule`
        ``action`` is keep, keep_unknown, convert or drop; ``factor`` is
        the multiplier to mg/dL, or None for drop.

    Raises
    ------
    MeasurementQCError
        If the phenotype has no rules.
    """
    if phenotype not in CONVERSIONS:
        raise MeasurementQCError(
            f"no unit rules for phenotype {phenotype!r}; known: "
            f"{', '.join(sorted(CONVERSIONS))}"
        )
    if key in _MG_DL_KEYS:
        return UnitRule(KEEP, 1.0)
    if key in _UNKNOWN_KEYS:
        return UnitRule(KEEP_UNKNOWN, 1.0)
    factor = CONVERSIONS[phenotype].get(key)
    if factor is not None:
        return UnitRule(CONVERT, factor)
    return UnitRule(DROP, None)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# READ AND CLASSIFY

def read_measurements(path: str | Path) -> pd.DataFrame:
    """Read an aou-phenotype measurements file with compact dtypes.

    Parameters
    ----------
    path : `str` or `pathlib.Path`
        Local path or ``gs://`` URL (TSV, gzipped or not).

    Returns
    -------
    data : `pd.DataFrame`
        The measurements, ``unit`` kept as read (empty is NA).

    Raises
    ------
    MeasurementQCError
        If a required column is missing.
    """
    header = pd.read_csv(path, sep="\t", nrows=0).columns
    missing = [col for col in _IN_COLUMNS if col not in header]
    if missing:
        raise MeasurementQCError(
            f"{path}: missing column(s) {', '.join(missing)}"
        )
    data = pd.read_csv(
        path, sep="\t", usecols=list(_IN_COLUMNS), dtype=_IN_DTYPES,
        keep_default_na=False, na_values={"value": [""], "unit": [""]},
    )
    _LOG.info("read %d rows from %s", len(data), path)
    return data


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _rule_table(data: pd.DataFrame) -> pd.DataFrame:
    """Return the rule for each distinct phenotype + unit key in data."""
    pairs = data[["phenotype", "unit_key"]].drop_duplicates()
    rows = []
    for phenotype, key in pairs.itertuples(index=False):
        rule = unit_rule(str(phenotype), key)
        low, high = RANGES_MG_DL[str(phenotype)]
        rows.append((phenotype, key, rule.action, rule.factor, low, high))
    return pd.DataFrame(
        rows,
        columns=["phenotype", "unit_key", "unit_action", "factor",
                 "range_min", "range_max"],
    )


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def classify(data: pd.DataFrame) -> pd.DataFrame:
    """Add unit key, action, mg/dL value and status to each row.

    Parameters
    ----------
    data : `pd.DataFrame`
        Measurements from `read_measurements`.

    Returns
    -------
    data : `pd.DataFrame`
        A copy in the input order, with ``unit_key``, ``unit_action``,
        ``factor``, ``value_mg_dl`` (NaN for dropped units) and
        ``status`` (kept, drop_unit, below_range, above_range).

    Raises
    ------
    MeasurementQCError
        If a phenotype has no rules.
    """
    out = data.copy()
    # map the distinct raw units only, not every row
    raw_units = out["unit"].astype("object")
    keys = {raw: unit_key(raw) for raw in pd.unique(raw_units)}
    out["unit_key"] = raw_units.map(keys).astype("category")
    rules = _rule_table(out)
    out = out.reset_index(names="_row").merge(
        rules, on=["phenotype", "unit_key"], how="left", validate="m:1",
    ).sort_values("_row").drop(columns="_row").reset_index(drop=True)
    out["value_mg_dl"] = out["value"] * out["factor"]
    status = pd.Series(KEPT, index=out.index, dtype="object")
    status[out["value_mg_dl"] < out["range_min"]] = BELOW
    status[out["value_mg_dl"] > out["range_max"]] = ABOVE
    status[out["unit_action"] == DROP] = DROP_UNIT
    out["status"] = status.astype("category")
    for col in ("phenotype", "unit_key", "unit_action"):
        out[col] = out[col].astype("category")
    return out.drop(columns=["range_min", "range_max"])


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING

def mask_count(n: int, min_count: int = MIN_COUNT) -> str:
    """Write a count, masking 1 to min_count - 1 as ``<min_count``.

    Parameters
    ----------
    n : `int`
        The count.
    min_count : `int`, optional, default: `MIN_COUNT`
        Counts from 1 to ``min_count - 1`` are masked; 0 is kept.

    Returns
    -------
    text : `str`
        The count, or e.g. ``<20``.
    """
    n = int(n)
    if 0 < n < min_count:
        return f"<{min_count}"
    return str(n)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _quantile_cells(
    values: pd.Series, n_persons: int, min_count: int, prefix: str = "p",
) -> dict[str, str]:
    """Quantiles as text, empty when n_persons is under min_count."""
    names = [f"{prefix}{round(q * 100):02d}" for q in QUANTILES]
    if n_persons < min_count or values.dropna().empty:
        return dict.fromkeys(names, "")
    got = values.dropna().quantile(list(QUANTILES))
    return {name: f"{val:.6g}" for name, val in zip(names, got)}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# REPORT TABLES

def effect_table(
    data: pd.DataFrame, min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Per phenotype: raw, dropped and kept counts, kept quantiles.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `classify`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        One row per phenotype, all cells text. Kept quantiles are named
        ``p01_kept`` ... ``p99_kept`` (mg/dL).
    """
    rows = []
    for phenotype, group in data.groupby("phenotype", observed=True):
        kept = group[group["status"] == KEPT]
        n_persons_kept = kept["person_id"].nunique()
        row = {
            "phenotype": phenotype,
            "n_rows": mask_count(len(group), min_count),
            "n_persons": mask_count(group["person_id"].nunique(), min_count),
            "n_drop_unit": mask_count(
                (group["status"] == DROP_UNIT).sum(), min_count),
            "n_below_range": mask_count(
                (group["status"] == BELOW).sum(), min_count),
            "n_above_range": mask_count(
                (group["status"] == ABOVE).sum(), min_count),
            "n_rows_kept": mask_count(len(kept), min_count),
            "n_persons_kept": mask_count(n_persons_kept, min_count),
            "n_persons_lost": mask_count(
                group["person_id"].nunique() - n_persons_kept, min_count),
        }
        cells = _quantile_cells(
            kept["value_mg_dl"], n_persons_kept, min_count)
        row.update({f"{name}_kept": val for name, val in cells.items()})
        rows.append(row)
    return pd.DataFrame(rows)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def units_table(
    data: pd.DataFrame, min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Per phenotype + unit key: action, raw quantiles, % in range.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `classify`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        One row per phenotype and unit key, sorted by phenotype and
        descending rows; all cells text. Quantiles (``p01`` ... ``p99``)
        are of the raw values, so a wrong scale shows. ``pct_in_range``
        is empty for dropped units.
    """
    rows = []
    groups = data.groupby(["phenotype", "unit_key"], observed=True)
    for (phenotype, key), group in groups:
        n_persons = group["person_id"].nunique()
        action = str(group["unit_action"].iloc[0])
        factor = group["factor"].iloc[0]
        pct = ""
        if action != DROP:
            pct = f"{100 * (group['status'] == KEPT).mean():.1f}"
        row = {
            "phenotype": phenotype,
            "unit_key": key,
            "raw_units": ";".join(sorted(
                {unit_key_raw(u) for u in group["unit"].astype("object")})),
            "action": action,
            "factor": "" if pd.isna(factor) else f"{factor:g}",
            "n_rows": mask_count(len(group), min_count),
            "n_persons": mask_count(n_persons, min_count),
            "_n": len(group),
        }
        row.update(_quantile_cells(group["value"], n_persons, min_count))
        row["pct_in_range"] = pct
        rows.append(row)
    table = pd.DataFrame(rows).sort_values(
        ["phenotype", "_n"], ascending=[True, False])
    return table.drop(columns="_n").reset_index(drop=True)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def unit_key_raw(raw: object) -> str:
    """Return a raw unit as text for the report, missing as (missing)."""
    if raw is None or (not isinstance(raw, str) and pd.isna(raw)):
        return MISSING_UNIT
    return str(raw)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def codes_table(
    data: pd.DataFrame, min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Per phenotype + code: rows, kept rows, kept-value quantiles.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `classify`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        One row per phenotype and code; all cells text. Quantiles are of
        the kept values in mg/dL (compare concepts before combining).
    """
    rows = []
    groups = data.groupby(["phenotype", "code"], observed=True)
    for (phenotype, code), group in groups:
        kept = group[group["status"] == KEPT]
        n_persons_kept = kept["person_id"].nunique()
        row = {
            "phenotype": phenotype,
            "code": code,
            "n_rows": mask_count(len(group), min_count),
            "n_persons": mask_count(group["person_id"].nunique(), min_count),
            "n_rows_kept": mask_count(len(kept), min_count),
            "n_persons_kept": mask_count(n_persons_kept, min_count),
            "n_zero": mask_count((group["value"] == 0).sum(), min_count),
        }
        row.update(_quantile_cells(
            kept["value_mg_dl"], n_persons_kept, min_count))
        rows.append(row)
    return pd.DataFrame(rows)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def repeats_table(
    data: pd.DataFrame, min_count: int = MIN_COUNT,
) -> pd.DataFrame:
    """Per phenotype: persons by number of kept values, same-day repeats.

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `classify`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Masking threshold, see `mask_count`.

    Returns
    -------
    table : `pd.DataFrame`
        One row per phenotype; ``n_persons_<bin>`` for the bins 1, 2,
        3_5, 6_10, gt10; ``n_persons_same_day`` = persons with more than
        one kept value on one date; all cells text.
    """
    kept = data[data["status"] == KEPT]
    rows = []
    for phenotype, group in kept.groupby("phenotype", observed=True):
        per_person = group.groupby("person_id").size()
        row = {"phenotype": phenotype}
        for suffix, low, high in _REPEAT_BINS:
            n = ((per_person >= low) & (per_person <= high)).sum()
            row[f"n_persons_{suffix}"] = mask_count(n, min_count)
        per_day = group.groupby(["person_id", "date"]).size()
        same_day = per_day[per_day > 1].index.get_level_values(0).nunique()
        row["n_persons_same_day"] = mask_count(same_day, min_count)
        row["median_values_per_person"] = (
            f"{per_person.median():g}" if len(per_person) >= min_count
            else ""
        )
        rows.append(row)
    return pd.DataFrame(rows)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def cleaned_table(data: pd.DataFrame) -> pd.DataFrame:
    """Return the kept rows in the cleaned-file layout (person-level).

    Parameters
    ----------
    data : `pd.DataFrame`
        Output of `classify`.

    Returns
    -------
    table : `pd.DataFrame`
        Columns `_CLEAN_COLUMNS`, kept rows only, input order.
    """
    kept = data[data["status"] == KEPT].rename(
        columns={"value": "value_raw", "unit": "unit_raw"})
    return kept.loc[:, list(_CLEAN_COLUMNS)]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# WRITING

def _is_remote(path: str) -> bool:
    """Return True for a ``gs://`` URL."""
    return str(path).startswith("gs://")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _exists(path: str) -> bool:
    """Return True if a local path or ``gs://`` object exists."""
    if _is_remote(path):
        if fsspec is None:
            raise MeasurementQCError(f"{path}: gs:// needs fsspec + gcsfs")
        return fsspec.filesystem("gs").exists(path)
    return Path(path).exists()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def write_table(table: pd.DataFrame, path: str) -> None:
    """Write a TSV atomically (local: temp file + rename).

    Parameters
    ----------
    table : `pd.DataFrame`
        The table to write.
    path : `str`
        Local path or ``gs://`` URL; ``.gz`` is gzipped. A ``gs://``
        object is uploaded in one piece by gcsfs.
    """
    if _is_remote(path):
        table.to_csv(path, sep="\t", index=False)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f"{target.name}_partial")
    compression = "gzip" if target.suffix == ".gz" else None
    table.to_csv(temp, sep="\t", index=False, compression=compression)
    os.replace(temp, target)
    _LOG.info("wrote %d rows to %s", len(table), target)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLI

def _init_cmd_args() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="QC of AoU lipid measurements from aou-phenotype: "
        "masked report tables and a cleaned file in mg/dL.",
    )
    parser.add_argument(
        "--measurements", required=True,
        help="aou-phenotype <run>.measurements.tsv.gz (local or gs://)")
    parser.add_argument(
        "--out-prefix", required=True,
        help="prefix of the report tables <prefix>_{effect,units,codes,"
        "repeats}.tsv (masked, no person_id)")
    parser.add_argument(
        "--cleaned-out",
        help="cleaned person-level file (.tsv.gz); keep it in the "
        "workspace bucket. Not written if omitted.")
    parser.add_argument(
        "--min-count", type=int, default=MIN_COUNT,
        help="mask counts 1 to N-1 in the report (default: %(default)s)")
    parser.add_argument(
        "--force", action="store_true", help="overwrite existing outputs")
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="debug logging")
    return parser


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _parse_cmd_args(
    parser: argparse.ArgumentParser, argv: list[str] | None,
) -> argparse.Namespace:
    """Parse and validate the arguments; refuse to overwrite outputs."""
    args = parser.parse_args(argv)
    if args.min_count < 1:
        parser.error("--min-count must be >= 1")
    args.report_paths = {
        name: f"{args.out_prefix}_{name}.tsv"
        for name in ("effect", "units", "codes", "repeats")
    }
    outputs = list(args.report_paths.values())
    if args.cleaned_out:
        outputs.append(args.cleaned_out)
    if not args.force:
        existing = [path for path in outputs if _exists(path)]
        if existing:
            parser.error(
                "output exists (use --force): " + ", ".join(existing))
    return args


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def run(args: argparse.Namespace) -> None:
    """Read, classify and write all outputs."""
    data = classify(read_measurements(args.measurements))
    builders = {
        "effect": effect_table,
        "units": units_table,
        "codes": codes_table,
        "repeats": repeats_table,
    }
    for name, build in builders.items():
        write_table(build(data, min_count=args.min_count),
                    args.report_paths[name])
    if args.cleaned_out:
        write_table(cleaned_table(data), args.cleaned_out)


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
        run(args)
    except MeasurementQCError as err:
        _LOG.error("%s", err)
        sys.exit(1)
    except (BrokenPipeError, KeyboardInterrupt):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        _LOG.warning("interrupted")
        sys.exit(1)


if __name__ == "__main__":
    main()
