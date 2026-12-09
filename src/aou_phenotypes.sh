#!/usr/bin/env bash
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== aou_phenotypes ======

Manual run of AoU phenotype definitions and extraction.

USAGE: $(basename "$0") [-r REPO] [-w WB_DIR] [-t TMP_DIR] [-v]

WB_DIR mirrors the repo layout for sensitive data (person-level files);
only masked tables go to REPO.

EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP
# TODO this script contains manual steps, so should never be run at once
# (linearly). Please fix so that is possible

. shflags

DEFINE_string 'repo' "$HOME/repos/lipid_adem" 'Repo directory of the project' 'r'
DEFINE_string 'wb_dir' "${HOME}/workspace/workspace-bucket/lipid_adem" \
    'Project dir on workbench (repo mirror, for sensitive data)' 'w'
DEFINE_string 'tmp_dir' '' \
    'Override base dir for temporary working dir' 't'
DEFINE_boolean 'verbose' false 'Print more output' 'v'

FLAGS_HELP="$USAGE"

# parse arguments
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"

# *** IMPORTANT *** - This must be done after shflags has finished
VERBOSE_TO_STDERR=1
. bh_init.sh

echo_prog_name "$0"
set_verbose_arg

# constants of the repo (-r): sets PROJECT_ROOT
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_constants.sh
bh_source_constants "${FLAGS_repo}/src/project_constants.sh"
REPO="${PROJECT_ROOT}"
WB_DIR="${FLAGS_wb_dir}"

# Use the project root already given via -w/--wb_dir as RUN_LOG.md's home.
export RUNLOG_ROOT="${WB_DIR}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

# fail if any command fails
set -euo pipefail

# Chain runlog's teardown (writes RUN_LOG.md) with bh_init.sh's clean_exit
# (moves MOVE_FROM/MOVE_TO into OUTPUT) - bash keeps only the last-set EXIT
# trap, and clean_exit's own exit-code capture must see the real exit code,
# not _runlog_teardown's internal commands' exit codes, hence the subshell.
_combined_exit_trap() {
    local exit_code="$?"
    # set -e still applies inside the trap: without this, a failing exit
    # code makes the subshell below abort the trap before clean_exit runs.
    set +e
    _runlog_teardown "${exit_code}"
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

check_dir_readable "${REPO}"
# mirror the repo's directories (not hidden ones) in WB_DIR, if not yet done
while IFS= read -r dir; do
    mkdir -p "${WB_DIR}/${dir}"
done < <(cd "${REPO}" && find . -type d -not -path '*/.*')
mkdir -p "${OUTPUT}"
check_dir_writable "${OUTPUT}"
log_info "using repo directory: ${REPO}"
log_info "working directory (temporary): ${WORKING_DIR}"
log_info "results will be moved to on success: ${WB_DIR}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# START

# TODO setup aou-tools

# match existing AoU disease codes to proposed ones (--dry-run for estimate
# first)
log_info "matching codes"
aou-concepts search                                                            \
    --spec "${REPO}"/config/aou_concepts_spec.tsv                              \
    --out-prefix "${WORKING_DIR}"/data/temp/aou_search

# TODO update with correct / more concise explanation
# review draft (data/temp/aou_search_draft.tsv), noting in "include" column":
#   - "include" if code should be used
#   - "exclude" if people with only that code should not be included
#   - remove rows that should not be excluded
# reduce file to necessary columns and move to repo
cut -f1-7 "${WORKING_DIR}"/data/temp/aou_search_draft.tsv > "${REPO}"/config/aou_phenotype_definitions.tsv

# check that file is correct input and extract the phenotypes
aou-concepts check                                                             \
    --definitions "${REPO}"/config/aou_phenotype_definitions.tsv               \
    --out-prefix "${WORKING_DIR}"/data/raw/aou_pheno

aou-phenotype \
    --definitions "${REPO}"/config/aou_phenotype_definitions.tsv               \
    --out-prefix "${WORKING_DIR}"/data/raw/aou_pheno

# QC on resulting output
python "${REPO}"/src/aou_measurements_qc.py                                    \
    --measurements "${WORKING_DIR}"/data/raw/aou_pheno.measurements.tsv.gz     \
    --out-prefix "${PATHS_DATA_RAW}"/aou_meas_qc                               \
    --cleaned-out "${WORKING_DIR}"/data/processed/aou_measurements_clean.tsv.gz
python "${REPO}"/src/aou_events.py                                             \
    --conditions "${WORKING_DIR}"/data/raw/aou_pheno.conditions.tsv.gz         \
    --persons "${WORKING_DIR}"/data/raw/aou_pheno.persons.tsv.gz               \
    --cdr-cutoff 2025-01-01                                                    \
    --out-prefix "${PATHS_DATA_TEMP}"/aou_events                               \
    --events-out "${WORKING_DIR}"/data/processed/aou_events.tsv.gz

python "${REPO}"/src/aou_measurements_inspect.py                               \
    --measurements "${WORKING_DIR}"/data/raw/aou_pheno.measurements.tsv.gz     \
    --phenotype LDL_C APOA1 --out-prefix "${PATHS_DATA_TEMP}"/aou_meas_inspect

# carriers of the var_annot variants (all sources), aggregate per gene for
# every source and for AM + PTV, then the overviews per gene and per
# variant: raw (person_id in aggregate.tsv.gz) to the mirror, masked to
# the repo. The list holds a1/a2 and label (lipids) columns. Each
# SelectedGoF variant gets its own source (SelectedGoF_<rsid>) in a
# workspace copy of the list, so it is its own category with het and hom
# rows in the overviews and the outcome counts.
# -q: genotype QC as in arrhythmarvel (FT PASS and AoU site filters), plus
# the before/after-QC tables (*_genes_qc_*, *_variants_qc_raw). Carriers
# already extracted: add -k; site filters already read: add -K.
VARIANTS="${FILENAMES_ANNOTATED_VARIANTS}"
AOU_VARIANTS="${WB_DIR}/data/processed/lipid_varannot_aou_variants.tsv.gz"
python "${REPO}"/src/selected_variants.py --variants "${VARIANTS}"          \
    --selected "${FILENAMES_SELECTED_VARIANTS}"                                \
    -o "${AOU_VARIANTS}" --force
CARRIER_NAME="lipid_varannot"
CARRIERS_PREFIX="${WB_DIR}/data/raw"
# WGS sample ids of the release (person_id: bucket only), made once per
# release on the Hail cluster: aou-samples writes the default
# $WORKSPACE_BUCKET/genetics/aou_v9_wgs_samples.tsv.gz, or keeps it if it
# exists. Read here through the bucket mount. has_whole_genome_variant in
# the CDR is 0 for everyone, so this file defines who has WGS.
aou-samples -v
SAMPLES="${HOME}/workspace/workspace-bucket/genetics/aou_v9_wgs_samples.tsv.gz"
"${REPO}"/src/run_overview.sh -i "${AOU_VARIANTS}" -a "${AOU_VARIANTS}"        \
    -c "${CARRIERS_PREFIX}/${CARRIER_NAME}"                                    \
    -o "${WB_DIR}"/data/processed/aou_carriers                                 \
    -M "${PATHS_DATA_PROC}"/aou_carriers                                       \
    -n "${CARRIER_NAME}" -l label -m 'am,ptv' -S "${SAMPLES}" -q -k -v

# outcome counts by carrier status (masked; no CV_DEATH). Population:
# events persons (has_ehr_data) that are in the WGS samples file.
AOU_CARRIERS="${WB_DIR}/data/processed/aou_carriers/"\
"${CARRIER_NAME}.lipids.aggregate.tsv.gz"
python "${REPO}"/src/aou_carrier_events.py                                     \
    --events "${WB_DIR}"/data/processed/aou_events.tsv.gz                      \
    --samples "${SAMPLES}"                                                     \
    --carriers "${AOU_CARRIERS}"                                               \
    --out-prefix "${PATHS_DATA_TEMP}"/aou_carrier_events --force

# Register each finished result to be moved into OUTPUT once the whole
# script has completed without error.
MOVE_FROM+=("${WORKING_DIR}/")
MOVE_TO+=("${OUTPUT}/result.tsv")
