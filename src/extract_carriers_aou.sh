#!/usr/bin/env bash
# Runs in the AoU Workbench app; needs aou_tools, shflags, bash-helpers and
# log_tools (runlog-tools) on PATH. Identical in lipid_adem, rv_gen and
# arrhythmarvel.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== extract_carriers_aou ======

All of Us (AoU): extract the carriers of the variant list of the project,
then make the carrier tables. Steps (default: both, in this order):

  extract  variant list (Sources.EXTRACT rows, plus per-variant
           selectedgof_* rows) -> aou-carriers and aou-site-filters into
           WB_DIR/data/processed/aou_carriers/<key>/. <key> is a checksum
           of the data release (WORKSPACE_CDR) and the variant rows: a run
           of the same list and release reuses a complete extraction (all
           files and the COMPLETE marker); -f extracts again
  tables   src/run_overview.sh (the tables of the project) on the newest
           complete extraction of this list and release; raw and
           person-level files go to WB_DIR/data/processed/aou_tables/,
           the masked tables to a temporary folder; then only the tables
           named in Const.AOU_SHARE_TABLES are moved to OUTPUT

Changing only Sources.ANALYSE or Const.MAX_AF needs the tables step only.
With a frequency limit (Const.MAX_AF below 1; frequency_limit.py, needs
File.GNOMAD) the tables go to aou_tables_max_af/ and NOTHING goes to
OUTPUT: next to the tables without a limit they can reveal masked counts,
so check them by hand first. WB_DIR is the
mounted workspace bucket, ${HOME}/workspace/workspace-bucket/<project>
(Const.AOU_PROJECT); not mounted is an error. The WGS samples file is
shared by the projects: WB/genetics/aou_v9_wgs_samples.tsv.gz (made by
aou-samples when missing). The log goes to WB_DIR/logs/, also after a
failed run.

USAGE: $(basename "$0") [-r ROOT] [-i VARIANTS] [-w WB_DIR] [-o OUTPUT]
       [-d DRIVER_MEMORY] [-t TMP_DIR] [-f] [-v] [extract] [tables]
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
DEFINE_string 'root' '' 'Project root (default: repo of this script)' 'r'
DEFINE_string 'variants' '' \
    'Variant list (default: File.AOU_VARIANTS): chr pos a1|ref a2|alt gene
    source' 'i'
DEFINE_string 'wb_dir' '' \
    'Mounted project folder (default: ~/workspace/workspace-bucket/<project>)'\
    'w'
DEFINE_string 'output' '' 'Folder of the shareable tables (default: tables)'\
    'o'
DEFINE_string 'driver_memory' '20g' 'Spark driver memory (aou-carriers)' 'd'
# shellcheck disable=SC2034,SC2016  # read by bh_init.sh; literal $TMPDIR
DEFINE_string 'tmp_dir' '' 'Base of the working dir (default: $TMPDIR)' 't'
DEFINE_boolean 'force' false 'Extract again, even if complete' 'f'
# shellcheck disable=SC2034  # read by bh_init.sh
DEFINE_boolean 'verbose' false 'Print more output' 'v'
# shellcheck disable=SC2034  # read by shflags
FLAGS_HELP="${USAGE}"
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"
STEPS=("$@")
if (( ${#STEPS[@]} == 0 )); then
    STEPS=(extract tables)
fi

# bh_init.sh must be sourced after shflags has parsed the arguments
# shellcheck disable=SC2034  # read by bh_init.sh
TEMPLATE="extract_carriers_aou.XXXXXX"
# shellcheck disable=SC2034  # read by bh_init.sh
VERBOSE_TO_STDERR=1
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_init.sh
echo_prog_name "$0"
set_verbose_arg

# constants (-r's src/, else next to this script): sets PROJECT_ROOT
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
readonly VARIANTS="${FLAGS_variants:-${FILE_AOU_VARIANTS}}"
readonly WB_DIR="${FLAGS_wb_dir:-${MOUNT}/${CONST_AOU_PROJECT}}"
readonly OUTPUT="${FLAGS_output:-${DIR_TABLES}}"
readonly SAMPLES="${MOUNT}/${CONST_AOU_SAMPLES}"
readonly LOG_NAME="extract_carriers_aou_log.md"

# the log can hold AoU data: written outside the project, saved to WB_DIR
export RUNLOG_ROOT="${ROOT}"
export RUNLOG_LOG_FILE="${WORKING_DIR}/${LOG_NAME}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

set -euo pipefail


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Copy the log to WB_DIR/logs; else keep it in the temp base folder.
#
# Returns
# -------
#   0, also when the log could not be saved (a warning is printed).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
save_log() {
    local kept
    if [[ ! -f "${RUNLOG_LOG_FILE}" ]]; then
        return 0
    fi
    if [[ -d "${WB_DIR}" ]] && mkdir -p "${WB_DIR}/logs"                    \
        && cp "${RUNLOG_LOG_FILE}" "${WB_DIR}/logs/${LOG_NAME}"; then
        return 0
    fi
    kept="${TMPDIR:-/tmp}/${LOG_NAME%.md}_$(date +%y%m%d_%H%M%S)_$$.md"
    if cp "${RUNLOG_LOG_FILE}" "${kept}"; then
        echo "[warn] log not saved in ${WB_DIR}, kept here: ${kept}" >&2
    else
        echo "[warn] could not save the log" >&2
    fi
    return 0
}

# runlog's teardown, then the log copy, then bh_init.sh's clean_exit (moves
# MOVE_FROM to MOVE_TO only on success); clean_exit needs the exit code
_combined_exit_trap() {
    local exit_code="$?"
    set +e
    _runlog_teardown "${exit_code}"
    save_log
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Write the variant rows: chr pos ref alt gene source, sources in lower
# case, only those of Sources.EXTRACT and per-variant selectedgof_* ones.
#
# Parameters
# ----------
#   $1 - variants : Variant list TSV (plain or gzipped); a1/a2 or ref/alt.
#   $@ - sources  : The sources of Sources.EXTRACT.
#
# Returns
# -------
#   0 on success; non-zero on a missing column, an empty field, joined
#   sources (e.g. ClinVar;AM) or no rows.
#
# Outputs
# -------
#   Sorted unique rows on stdout (no header).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
variant_rows() {
    local variants="${1:?Error: variants required}"
    shift
    gzip -cdf "${variants}" | awk -F'\t' -v OFS='\t' -v keep="$*" '
        BEGIN { n = split(keep, k, " "); for (i = 1; i <= n; i++) ok[k[i]] }
        NR == 1 {
            for (i = 1; i <= NF; i++) col[$i] = i
            if (!("a1" in col)) col["a1"] = col["ref"]
            if (!("a2" in col)) col["a2"] = col["alt"]
            split("chr pos a1 a2 gene source", names, " ")
            for (i = 1; i <= 6; i++) if (!col[names[i]]) {
                print "[error] no column " names[i] > "/dev/stderr"; exit 1
            }
            next
        }
        {
            for (i = 1; i <= 6; i++) if ($col[names[i]] == "") {
                print "[error] line " NR ": no " names[i] > "/dev/stderr"
                exit 1
            }
            source = tolower($col["source"])
            if (source ~ /;/) {
                print "[error] line " NR ": joined sources: " source \
                    > "/dev/stderr"
                exit 1
            }
            if (!(source in ok) && source !~ /^selectedgof_./) next
            print $col["chr"], $col["pos"], $col["a1"], $col["a2"],
                $col["gene"], source
            rows++
        }
        END { if (!rows) exit 1 }
    ' | LC_ALL=C sort -u
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Whether an extraction folder is complete: the COMPLETE marker lists its
# files, and each exists and is not empty.
#
# Parameters
# ----------
#   $1 - folder : Extraction folder.
#
# Returns
# -------
#   0 when complete, 1 otherwise.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
is_complete() {
    local folder="${1:?Error: folder required}"
    local name
    [[ -s "${folder}/COMPLETE" ]] || return 1
    while IFS= read -r name; do
        [[ -s "${folder}/${name}" ]] || return 1
    done < "${folder}/COMPLETE"
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

for step in "${STEPS[@]}"; do
    case "${step}" in
        extract|tables) ;;
        *) log_error "unknown step '${step}' (extract, tables)"; exit 1 ;;
    esac
done
# person-level files are only written to the mounted bucket
if [[ ! -d "${MOUNT}" ]] || { command -v mountpoint > /dev/null           \
    && ! mountpoint -q "${MOUNT}"; }; then
    log_error "workspace bucket not mounted at ${MOUNT}: mount it in the" \
        "Workbench app first (person-level files may only go there)"
    exit 1
fi
check_file_readable "${VARIANTS}"
check_file_readable "${SRC_DIR}/run_overview.sh"
for tool in aou-init aou-carriers aou-site-filters aou-samples sha256sum; do
    if ! command -v "${tool}" > /dev/null; then
        log_error "${tool} not found (run this in the AoU Workbench app)"
        exit 1
    fi
done
mkdir -p "${WB_DIR}" "${OUTPUT}"
check_dir_writable "${WB_DIR}"
check_dir_writable "${OUTPUT}"
verbose_args=()
if [[ "${FLAGS_verbose}" -eq "${FLAGS_TRUE}" ]]; then
    verbose_args=(-v)
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# WORKSPACE AND VARIANT LIST

log_stage "workspace settings"
init_exports="$(aou-init)"
eval "${init_exports}"
: "${WORKSPACE_CDR:?Error: not set by aou-init}"
ROWS="${WORKING_DIR}/rows.tsv"
variant_rows "${VARIANTS}" "${SOURCES_EXTRACT[@]}" > "${ROWS}" || {
    log_error "no valid variant rows in ${VARIANTS}"
    exit 1
}
KEY="$({ echo "${WORKSPACE_CDR}"; cat "${ROWS}"; } | sha256sum | cut -c1-16)"
readonly KEY
readonly CARRIERS_DIR="${WB_DIR}/data/processed/aou_carriers/${KEY}"
readonly PREFIX="${CARRIERS_DIR}/aou"
readonly LIST="${CARRIERS_DIR}/aou_variants.tsv.gz"
log_info "release ${WORKSPACE_CDR}; $(wc -l < "${ROWS}") variant rows;" \
    "key ${KEY}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# EXTRACT

if [[ " ${STEPS[*]} " == *" extract "* ]]; then
    log_stage "extract"
    if [[ "${FLAGS_force}" -ne "${FLAGS_TRUE}" ]]                            \
        && is_complete "${CARRIERS_DIR}"; then
        log_info "same list and release, reusing (-f: extract again):" \
            "${CARRIERS_DIR}"
    else
        mkdir -p "${CARRIERS_DIR}"
        # an earlier marker must not survive a failed extraction
        rm -f "${CARRIERS_DIR}/COMPLETE"
        { printf 'chr\tpos\tref\talt\tgene\tsource\n'; cat "${ROWS}"; }   \
            | gzip -n > "${LIST}"
        if [[ ! -s "${SAMPLES}" ]]; then
            log_info "no WGS samples file yet: aou-samples -> ${SAMPLES}"
            aou-samples "${verbose_args[@]}"
            check_file_readable "${SAMPLES}"
        fi
        aou-carriers -i "${LIST}" -o "${PREFIX}" --samples "${SAMPLES}"     \
            --driver-memory "${FLAGS_driver_memory}" "${verbose_args[@]}"
        aou-site-filters -i "${LIST}" -o "${PREFIX}"                        \
            --driver-memory "${FLAGS_driver_memory}" "${verbose_args[@]}"
        printf '%s\n' "aou_variants.tsv.gz" "aou.carriers.tsv.bgz"           \
            "aou.site_filters.tsv.gz" > "${WORKING_DIR}/COMPLETE"
        mv "${WORKING_DIR}/COMPLETE" "${CARRIERS_DIR}/COMPLETE"
        if ! is_complete "${CARRIERS_DIR}"; then
            rm -f "${CARRIERS_DIR}/COMPLETE"
            log_error "extraction incomplete: ${CARRIERS_DIR}"
            exit 1
        fi
        log_info "extracted to ${CARRIERS_DIR}"
    fi
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# TABLES

if [[ " ${STEPS[*]} " == *" tables "* ]]; then
    log_stage "tables"
    if ! is_complete "${CARRIERS_DIR}"; then
        log_error "no complete extraction of this list and release:" \
            "${CARRIERS_DIR} (run the extract step)"
        exit 1
    fi
    RAW_STAGE="${WORKING_DIR}/raw"
    MASKED_STAGE="${WORKING_DIR}/masked"
    mkdir "${RAW_STAGE}" "${MASKED_STAGE}"
    # optional frequency limit: on a copy of the list, never the extraction
    TABLE_LIST="${LIST}"
    RAW_DIR="${WB_DIR}/data/processed/aou_tables"
    SHARE=("${CONST_AOU_SHARE_TABLES[@]}")
    if awk -v max="${CONST_MAX_AF}" 'BEGIN { exit !(max != 1) }'; then
        check_file_readable "${FILE_GNOMAD}"
        TABLE_LIST="${WORKING_DIR}/limited_variants.tsv.gz"
        python3 "${SRC_DIR}/frequency_limit.py" --variants "${LIST}"          \
            --gnomad "${FILE_GNOMAD}" --max-af "${CONST_MAX_AF}"              \
            -o "${TABLE_LIST}"
        RAW_DIR+="_max_af"
        SHARE=()
        log_warn "frequency limit ${CONST_MAX_AF}: no table goes to" \
            "${OUTPUT}; check ${RAW_DIR} for derivable counts first"
    fi
    "${SRC_DIR}/run_overview.sh" -r "${ROOT}" -i "${TABLE_LIST}" -c "${PREFIX}" \
        -S "${SAMPLES}" -q "${PREFIX}.site_filters.tsv.gz"                    \
        -o "${RAW_STAGE}" -M "${MASKED_STAGE}" -t "${WORKING_DIR}"            \
        "${verbose_args[@]}"
    # named one by one: no other file can leave by accident
    for table in "${CONST_AOU_SHARE_TABLES[@]}"; do
        check_file_readable "${MASKED_STAGE}/${table}"
    done
    mkdir -p "${RAW_DIR}"
    for file in "${RAW_STAGE}"/* "${MASKED_STAGE}"/*; do
        MOVE_FROM+=("${file}")
        MOVE_TO+=("${RAW_DIR}/$(basename "${file}")")
    done
    # the shareable copies, moved by clean_exit only if the run succeeds
    for table in "${SHARE[@]}"; do
        cp "${MASKED_STAGE}/${table}" "${WORKING_DIR}/share_${table}"
        MOVE_FROM+=("${WORKING_DIR}/share_${table}")
        MOVE_TO+=("${OUTPUT}/${table}")
    done
    log_info "raw tables: ${RAW_DIR}; ${#SHARE[@]} shareable: ${OUTPUT}"
fi
