#!/usr/bin/env bash
# Called by aou_phenotypes.sh (events step); lipid_adem's own measurement
# steps. Runs in the AoU Workbench app.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Measurement QC (cleaned values: person-level, to the bucket) and the
# LDL-C / ApoA1 inspection reports.
#
# Parameters
# ----------
#   $1 - pheno  : aou-phenotype --out-prefix (person-level, in the bucket).
#   $2 - wb_dir : Mounted project folder in the workspace bucket.
#   $3 - output : Folder of the reports.
#
# Returns
# -------
#   0 on success, non-zero when a step fails.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
set -euo pipefail
readonly PHENO="${1:?Error: pheno prefix required}"
readonly WB_DIR="${2:?Error: bucket folder required}"
readonly OUTPUT="${3:?Error: output folder required}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SRC_DIR
python3 "${SRC_DIR}/aou_measurements_qc.py"                                    \
    --measurements "${PHENO}.measurements.tsv.gz"                              \
    --out-prefix "${OUTPUT}/aou_meas_qc"                                       \
    --cleaned-out "${WB_DIR}/data/processed/aou_measurements_clean.tsv.gz"     \
    --force
python3 "${SRC_DIR}/aou_measurements_inspect.py"                               \
    --measurements "${PHENO}.measurements.tsv.gz"                              \
    --phenotype LDL_C APOA1 --out-prefix "${OUTPUT}/aou_meas_inspect" --force
