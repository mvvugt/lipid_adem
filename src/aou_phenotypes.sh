#!/usr/bin/env bash
# Runs in the AoU Workbench app; needs aou_tools, shflags, bash-helpers and
# log_tools (runlog-tools) on PATH. Identical in lipid_adem, rv_gen and
# arrhythmarvel; the outcome rules (aou_events.py), the carrier counts
# (aou_carrier_events.py) and the optional measurement steps
# (aou_measurements.sh) are each project's own.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== aou_phenotypes ======

All of Us (AoU) outcomes and carrier counts per outcome. Steps:

  draft    aou-concepts search on File.AOU_CONCEPTS -> the draft
           definitions <definitions>_draft.tsv next to File.AOU_DEFS.
           Never writes File.AOU_DEFS: review the draft by hand (include /
           exclude, cut -f1-7) and save it as File.AOU_DEFS yourself
  extract  aou-concepts check and aou-phenotype on the reviewed
           File.AOU_DEFS -> WB_DIR/data/raw/aou_pheno.* (person-level)
  events   aou_events.py (outcome rules of this project), the
           measurement steps, then aou_carrier_events.py on the carriers
           of extract_carriers_aou.sh (WB_DIR/data/processed/aou_tables/
           aou.aggregate.tsv.gz)

Default: extract events. Without the reviewed File.AOU_DEFS, extract and
events stop. Person-level files only go to the mounted workspace bucket
(WB_DIR, ~/workspace/workspace-bucket/<Const.AOU_PROJECT>); the masked
reports go to OUTPUT (default: DIR_TEMP/aou_pheno). Check them before
anything leaves the workspace.

USAGE: $(basename "$0") [-r ROOT] [-w WB_DIR] [-o OUTPUT] [-c CUTOFF] [-v]
       [draft] [extract] [events]
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
DEFINE_string 'root' '' 'Project root (default: repo of this script)' 'r'
DEFINE_string 'wb_dir' '' \
    'Mounted project folder (default: ~/workspace/workspace-bucket/<project>)'\
    'w'
DEFINE_string 'output' '' 'Masked reports (default: DIR_TEMP/aou_pheno)' 'o'
DEFINE_string 'cutoff' '2025-01-01' 'CDR data cutoff (YYYY-MM-DD)' 'c'
# shellcheck disable=SC2034,SC2016  # read by bh_init.sh; literal $TMPDIR
DEFINE_string 'tmp_dir' '' 'Base of the working dir (default: $TMPDIR)' 't'
# shellcheck disable=SC2034  # read by bh_init.sh
DEFINE_boolean 'verbose' false 'Print more output' 'v'
# shellcheck disable=SC2034  # read by shflags
FLAGS_HELP="${USAGE}"
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"
STEPS=("$@")
if (( ${#STEPS[@]} == 0 )); then
    STEPS=(extract events)
fi

# shellcheck disable=SC2034  # read by bh_init.sh
TEMPLATE="aou_phenotypes.XXXXXX"
# shellcheck disable=SC2034  # read by bh_init.sh
VERBOSE_TO_STDERR=1
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_init.sh
echo_prog_name "$0"
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_constants.sh
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SRC_DIR
if [[ -n "${FLAGS_root}" ]]; then
    bh_source_constants "${FLAGS_root}/src/project_constants.sh"
else
    bh_source_constants "${SRC_DIR}/project_constants.sh"
fi
readonly ROOT="${PROJECT_ROOT}"
readonly MOUNT="${HOME}/workspace/workspace-bucket"
readonly WB_DIR="${FLAGS_wb_dir:-${MOUNT}/${CONST_AOU_PROJECT}}"
readonly OUTPUT="${FLAGS_output:-${DIR_TEMP}/aou_pheno}"
readonly DEFINITIONS="${FILE_AOU_DEFS}"
readonly DRAFT="${DEFINITIONS%.tsv}_draft.tsv"
readonly SAMPLES="${MOUNT}/${CONST_AOU_SAMPLES}"
readonly PHENO="${WB_DIR}/data/raw/aou_pheno"
readonly EVENTS="${WB_DIR}/data/processed/aou_events.tsv.gz"
# with a frequency limit (Const.MAX_AF, see extract_carriers_aou.sh): the
# limited carriers, and no carrier count leaves the bucket
CARRIERS_DIR="${WB_DIR}/data/processed/aou_tables"
COUNTS_RAW_DIR="${WB_DIR}/data/processed"
COUNTS_DIR="${OUTPUT}"
if awk -v max="${CONST_MAX_AF}" 'BEGIN { exit !(max != 1) }'; then
    CARRIERS_DIR+="_max_af"
    COUNTS_RAW_DIR="${CARRIERS_DIR}"
    COUNTS_DIR="${CARRIERS_DIR}"
fi
readonly CARRIERS_DIR COUNTS_RAW_DIR COUNTS_DIR
readonly CARRIERS="${CARRIERS_DIR}/aou.aggregate.tsv.gz"
readonly LOG_NAME="aou_phenotypes_log.md"

# the log can hold AoU data: written outside the project, saved to WB_DIR
export RUNLOG_ROOT="${ROOT}"
export RUNLOG_LOG_FILE="${WORKING_DIR}/${LOG_NAME}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

set -euo pipefail

# runlog's teardown, the log copy, then bh_init.sh's clean_exit
_combined_exit_trap() {
    local exit_code="$?"
    set +e
    _runlog_teardown "${exit_code}"
    if [[ -d "${WB_DIR}" ]] && mkdir -p "${WB_DIR}/logs"; then
        cp "${RUNLOG_LOG_FILE}" "${WB_DIR}/logs/${LOG_NAME}"
    fi
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT

# true (0) if step $1 was asked for
has_step() {
    [[ " ${STEPS[*]} " == *" ${1:?Error: step required} "* ]]
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

for step in "${STEPS[@]}"; do
    case "${step}" in
        draft|extract|events) ;;
        *) log_error "unknown step '${step}' (draft, extract, events)"
            exit 1 ;;
    esac
done
if [[ ! -d "${MOUNT}" ]] || { command -v mountpoint > /dev/null           \
    && ! mountpoint -q "${MOUNT}"; }; then
    log_error "workspace bucket not mounted at ${MOUNT}: mount it in the" \
        "Workbench app first (person-level files may only go there)"
    exit 1
fi
if { has_step extract || has_step events; } && [[ ! -s "${DEFINITIONS}" ]]
then
    log_error "no reviewed definitions: ${DEFINITIONS}. Run the draft step," \
        "review ${DRAFT} by hand and save it as ${DEFINITIONS}"
    exit 1
fi
mkdir -p "${WB_DIR}/data/raw" "${WB_DIR}/data/processed" "${OUTPUT}"
verbose_args=()
if [[ "${FLAGS_verbose}" -eq "${FLAGS_TRUE}" ]]; then
    verbose_args=(-v)
fi
init_exports="$(aou-init)"
eval "${init_exports}"
: "${WORKSPACE_CDR:?Error: not set by aou-init}"
log_info "steps: ${STEPS[*]}; definitions: ${DEFINITIONS}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# DRAFT

if has_step draft; then
    log_stage "draft definitions (review by hand)"
    check_file_readable "${FILE_AOU_CONCEPTS}"
    aou-concepts search --spec "${FILE_AOU_CONCEPTS}"                         \
        --out-prefix "${WORKING_DIR}/aou_search"
    MOVE_FROM+=("${WORKING_DIR}/aou_search_draft.tsv")
    MOVE_TO+=("${DRAFT}")
    log_info "draft: ${DRAFT}; reviewed file stays: ${DEFINITIONS}"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# EXTRACT

if has_step extract; then
    log_stage "concepts check and aou-phenotype"
    aou-concepts check --definitions "${DEFINITIONS}"                         \
        --out-prefix "${WORKING_DIR}/aou_pheno_check" --force
    aou-phenotype --definitions "${DEFINITIONS}" --out-prefix "${PHENO}"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# EVENTS

if has_step events; then
    log_stage "events"
    check_file_readable "${PHENO}.conditions.tsv.gz"
    check_file_readable "${CARRIERS}"
    check_file_readable "${SAMPLES}"
    python3 "${SRC_DIR}/aou_events.py"                                        \
        --conditions "${PHENO}.conditions.tsv.gz"                             \
        --persons "${PHENO}.persons.tsv.gz"                                   \
        --cdr-cutoff "${FLAGS_cutoff}"                                        \
        --out-prefix "${OUTPUT}/aou_events"                                   \
        --events-out "${EVENTS}" --force "${verbose_args[@]}"
    if [[ -x "${SRC_DIR}/aou_measurements.sh" ]]; then
        # the project's own measurement steps (person-level to WB_DIR)
        "${SRC_DIR}/aou_measurements.sh" "${PHENO}" "${WB_DIR}" "${OUTPUT}"
    fi
    log_stage "carrier counts per outcome"
    python3 "${SRC_DIR}/aou_carrier_events.py"                                \
        --events "${EVENTS}" --samples "${SAMPLES}" --carriers "${CARRIERS}"  \
        --out-prefix "${WORKING_DIR}/aou_carrier_events" --force              \
        "${verbose_args[@]}"
    # raw counts stay in the bucket; masked counts (and totals, where the
    # project writes them) to OUTPUT, by name
    for name in counts_raw counts samples; do
        file="${WORKING_DIR}/aou_carrier_events_${name}.tsv"
        if [[ ! -f "${file}" ]]; then
            continue
        fi
        MOVE_FROM+=("${file}")
        if [[ "${name}" == "counts_raw" ]]; then
            MOVE_TO+=("${COUNTS_RAW_DIR}/$(basename "${file}")")
        else
            MOVE_TO+=("${COUNTS_DIR}/$(basename "${file}")")
        fi
    done
    check_file_readable "${WORKING_DIR}/aou_carrier_events_counts.tsv"
fi
log_info "done: masked reports to ${OUTPUT}, carrier counts to ${COUNTS_DIR}"
