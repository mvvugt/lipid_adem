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
# TODO model after lipid_adem.sh, so it can be run (no manual running)

. shflags

DEFINE_string 'repo' "${HOME}/repos/lipid_adem" 'Repo directory of the project' 'r'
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
# the repo's data directories, mirrored in WB_DIR and WORKING_DIR
WB_RAW="${WB_DIR}${PATHS_DATA_RAW#"${PROJECT_ROOT}"}"
WB_PROC="${WB_DIR}${PATHS_DATA_PROC#"${PROJECT_ROOT}"}"
WORK_RAW="${WORKING_DIR}${PATHS_DATA_RAW#"${PROJECT_ROOT}"}"
WORK_TEMP="${WORKING_DIR}${PATHS_DATA_TEMP#"${PROJECT_ROOT}"}"
WORK_PROC="${WORKING_DIR}${PATHS_DATA_PROC#"${PROJECT_ROOT}"}"

# Use the project root already given via -w/--wb_dir as RUN_LOG.md's home.
export RUNLOG_ROOT="${WB_DIR}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

# fail if any command fails
set -euo pipefail

# Chain runlog's teardown (writes RUN_LOG.md) with bh_init.sh's clean_exit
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

# TODO first make sure aou-tools is present
# TODO make sure init is only run if was not yet done before
out="$(aou-init)" && eval "$out"
# create AoU WGS sample list
aou-samples -v

# match existing AoU disease codes to proposed ones (--dry-run for estimate)
log_info "matching codes"
aou-concepts search                                                            \
    --spec "${FILENAMES_AOU_CONCEPTS_SPEC}"                                    \
    --out-prefix "${WORK_TEMP}"/aou_search

# TODO update with correct / more concise explanation
# review draft (data/temp/aou_search_draft.tsv), noting in "include" column":
#   - "include" if code should be used
#   - "exclude" if people with only that code should not be included
#   - remove rows that should not be excluded
# reduce file to necessary columns and move to repo
cut -f1-7 "${WORK_TEMP}"/aou_search_draft.tsv > "${FILENAMES_AOU_PHENOTYPE_DEFINITIONS}"

# check that file is correct input and extract the phenotypes
aou-concepts check                                                             \
    --definitions "${FILENAMES_AOU_PHENOTYPE_DEFINITIONS}"                     \
    --out-prefix "${WORK_RAW}"/aou_pheno

aou-phenotype \
    --definitions "${FILENAMES_AOU_PHENOTYPE_DEFINITIONS}"                     \
    --out-prefix "${WORK_RAW}"/aou_pheno

# QC on resulting output
python "${REPO}"/src/aou_measurements_qc.py                                    \
    --measurements "${WORK_RAW}"/aou_pheno.measurements.tsv.gz                 \
    --out-prefix "${PATHS_DATA_RAW}"/aou_meas_qc                               \
    --cleaned-out "${WORK_PROC}"/aou_measurements_clean.tsv.gz
python "${REPO}"/src/aou_events.py                                             \
    --conditions "${WORK_RAW}"/aou_pheno.conditions.tsv.gz                     \
    --persons "${WORK_RAW}"/aou_pheno.persons.tsv.gz                           \
    --cdr-cutoff 2025-01-01                                                    \
    --out-prefix "${PATHS_DATA_TEMP}"/aou_events                               \
    --events-out "${WORK_PROC}"/aou_events.tsv.gz

# process measurements
python "${REPO}"/src/aou_measurements_inspect.py                               \
    --measurements "${WORK_RAW}"/aou_pheno.measurements.tsv.gz                 \
    --phenotype LDL_C APOA1 --out-prefix "${PATHS_DATA_TEMP}"/aou_meas_inspect

# aggregate and separate selected variants
VARIANTS="${FILENAMES_ANNOTATED_VARIANTS}"
AOU_VARIANTS="${WB_PROC}/lipid_varannot_aou_variants.tsv.gz"
python "${REPO}"/src/selected_variants.py --variants "${VARIANTS}"          \
    --selected "${FILENAMES_SELECTED_VARIANTS}"                                \
    -o "${AOU_VARIANTS}" --force

# TODO move all constants to the top (or separate file?)
CARRIER_NAME="lipid_varannot"
CARRIERS_PREFIX="${WB_RAW}"
SAMPLES="${HOME}/workspace/workspace-bucket/genetics/aou_v9_wgs_samples.tsv.gz"
"${REPO}"/src/run_overview.sh -i "${AOU_VARIANTS}" -a "${AOU_VARIANTS}"        \
    -c "${CARRIERS_PREFIX}/${CARRIER_NAME}"                                    \
    -o "${WB_PROC}"/aou_carriers                                               \
    -M "${PATHS_DATA_PROC}"/aou_carriers                                       \
    -n "${CARRIER_NAME}" -l label -m 'am,ptv' -S "${SAMPLES}" -q -k -v

# outcome counts by carrier status. Population: EHR + WGS data available
AOU_CARRIERS="${WB_PROC}/aou_carriers/"\
"${CARRIER_NAME}.lipids.aggregate.tsv.gz"
python "${REPO}"/src/aou_carrier_events.py                                     \
    --events "${WB_PROC}"/aou_events.tsv.gz                                    \
    --samples "${SAMPLES}"                                                     \
    --carriers "${AOU_CARRIERS}"                                               \
    --out-prefix "${PATHS_DATA_TEMP}"/aou_carrier_events --force

# TODO remove or modify if useful
# Register each finished result to be moved into OUTPUT once the whole
# script has completed without error.
MOVE_FROM+=("${WORKING_DIR}/")
MOVE_TO+=("${OUTPUT}/result.tsv")
