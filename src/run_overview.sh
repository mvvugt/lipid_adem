#!/usr/bin/env bash
# Runs in the AoU Workbench app; called by extract_carriers_aou.sh (tables
# step). Identical in lipid_adem and rv_gen.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== run_overview ======

Carrier tables of one extraction:

1. aou-aggregate: every source of the list plus every group of
   variant_sources.source_groups(Sources.EXTRACT) (GoF is never
   combined), with the WGS samples (-S) and the site filters (-q)
   -> <raw>/aou.aggregate*.tsv.gz (aou.aggregate.tsv.gz has person_id)
2. carrier_tables.py: genes, genes QC, variants and variants QC tables,
   masked together on every group, then the rows of Sources.ANALYSE kept
   -> <raw>/<project>_*_raw.tsv.gz, <masked>/<project>_*_masked.tsv.gz

Everything runs in a temporary folder and is moved to -o and -M only
when every step succeeds. -o must be in the mounted workspace bucket.

USAGE: $(basename "$0") -i VARIANTS -c CARRIERS_PREFIX -S SAMPLES
       -q SITE_FILTERS -o RAW_DIR -M MASKED_DIR [-r ROOT] [-t TMP_DIR] [-v]
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
DEFINE_string 'root' '' 'Project root (default: repo of this script)' 'r'
DEFINE_string 'variants' '' 'Variant list of the extraction' 'i'
DEFINE_string 'carriers_prefix' '' 'aou-carriers -o prefix' 'c'
DEFINE_string 'samples' '' 'WGS samples file (aou-samples)' 'S'
DEFINE_string 'site_filters' '' 'aou-site-filters file' 'q'
DEFINE_string 'output' '' 'Folder of the raw files (workspace bucket)' 'o'
DEFINE_string 'masked_dir' '' 'Folder of the masked tables' 'M'
# shellcheck disable=SC2034,SC2016  # read by bh_init.sh; literal $TMPDIR
DEFINE_string 'tmp_dir' '' 'Base of the working dir (default: $TMPDIR)' 't'
# shellcheck disable=SC2034  # read by bh_init.sh
DEFINE_boolean 'verbose' false 'Print more output' 'v'
# shellcheck disable=SC2034  # read by shflags
FLAGS_HELP="${USAGE}"
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"
for flag in variants carriers_prefix samples site_filters output masked_dir; do
    name="FLAGS_${flag}"
    if [[ -z "${!name}" ]]; then
        echo "[error] -i, -c, -S, -q, -o and -M are required" >&2
        exit 2
    fi
done

# shellcheck disable=SC2034  # read by bh_init.sh
TEMPLATE="run_overview.XXXXXX"
# shellcheck disable=SC2034  # read by bh_init.sh
VERBOSE_TO_STDERR=1
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_init.sh
set_verbose_arg
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_constants.sh
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SRC_DIR
if [[ -n "${FLAGS_root}" ]]; then
    bh_source_constants "${FLAGS_root}/src/project_constants.sh"
else
    bh_source_constants "${SRC_DIR}/project_constants.sh"
fi
# log to the caller's log (extract_carriers_aou.sh), else a temporary one
export RUNLOG_ROOT="${PROJECT_ROOT}"
export RUNLOG_LOG_FILE="${RUNLOG_LOG_FILE:-${WORKING_DIR}/run_overview_log.md}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

set -euo pipefail

# runlog's teardown, then bh_init.sh's clean_exit (moves on success only)
_combined_exit_trap() {
    local exit_code="$?"
    set +e
    _runlog_teardown "${exit_code}"
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Print the source groups of the project: line 1 the analysed sources
# (comma-separated), then one combined group (two or more sources) per line.
# The rules are those of variant_sources.py; Sources is read in the
# generated shell constants (the Python constants are not loaded on AoU).
#
# Returns
# -------
#   0 on success; non-zero when Sources breaks a rule (variant_sources.py).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
source_groups() {
    python3 - "${SRC_DIR}" "${SOURCES_EXTRACT[*]}" "${SOURCES_ANALYSE[*]:-}" \
        <<'EOF'
import sys
import types
sys.path.insert(0, sys.argv[1])
# Sources as in the shell constants (SOURCES_EXTRACT, SOURCES_ANALYSE)
sources = type("Sources", (), {"EXTRACT": tuple(sys.argv[2].split()),
                               "ANALYSE": tuple(sys.argv[3].split())})
sys.modules["project_constants"] = types.SimpleNamespace(Sources=sources)
import variant_sources as vs
print(",".join(vs.analyse_sources()))
for group in vs.source_groups(sources.EXTRACT):
    if len(group) > 1:
        print(",".join(group))
EOF
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

check_file_readable "${FLAGS_variants}"
check_file_readable "${FLAGS_samples}"
check_file_readable "${FLAGS_site_filters}"
check_file_readable "${SRC_DIR}/carrier_tables.py"
check_dir_writable "${FLAGS_output}"
check_dir_writable "${FLAGS_masked_dir}"
if ! command -v aou-aggregate > /dev/null; then
    log_error "aou-aggregate not on PATH (install aou_tools)"
    exit 1
fi
groups_text="$(source_groups)" || {
    log_error "Sources in project_constants.py break a rule"
    exit 1
}
mapfile -t GROUPS_LINES <<< "${groups_text}"
ANALYSE="${GROUPS_LINES[0]}"
combine_args=()
for group in "${GROUPS_LINES[@]:1}"; do
    if [[ -n "${group}" ]]; then
        combine_args+=(--combine "${group}")
    fi
done
log_info "analysed sources: ${ANALYSE}; combined: ${GROUPS_LINES[*]:1}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# AGGREGATE AND TABLES

log_stage "aggregate"
aou-aggregate -i "${FLAGS_variants}" -o "${WORKING_DIR}/aou"                  \
    --carriers-prefix "${FLAGS_carriers_prefix}" "${combine_args[@]}"         \
    --samples "${FLAGS_samples}" --site-filters "${FLAGS_site_filters}"       \
    ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
log_stage "tables"
mkdir "${WORKING_DIR}/masked"
python3 "${SRC_DIR}/carrier_tables.py" --prefix "${WORKING_DIR}/aou"          \
    --annotation "${FLAGS_variants}" --analyse "${ANALYSE}"                   \
    --raw-prefix "${WORKING_DIR}/${CONST_AOU_PROJECT}"                        \
    --masked-prefix "${WORKING_DIR}/masked/${CONST_AOU_PROJECT}"              \
    ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
for file in "${WORKING_DIR}"/*.tsv.gz; do
    MOVE_FROM+=("${file}")
    MOVE_TO+=("${FLAGS_output}/$(basename "${file}")")
done
for file in "${WORKING_DIR}"/masked/*_masked.tsv.gz; do
    MOVE_FROM+=("${file}")
    MOVE_TO+=("${FLAGS_masked_dir}/$(basename "${file}")")
done
log_info "done: ${#MOVE_FROM[@]} files"
