#!/usr/bin/env bash


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== annotate_variants ======
Annotate variants in lipid-lowering drug target genes using ClinVar P/LP, VEP,
AlphaMissense, and GoFCards, normalising with a reference FASTA. Steps (-s):
  clinvar   query the clinvar-build databases for the genes -> CLINVAR
  vep       [snellius] run vep_extract.sh with sbatch --wait -> VEP
  annotate  [snellius] write config/annotation.toml and run var-annot
  select    append data/raw/selected_variants.tsv (SelectedGoF) to the
            output; run it after every annotate (-s annotate,select)
clinvar and vep are skipped when their output exists, unless -f.
Default paths come from src/project_constants.py (via project_constants.sh).

USAGE: $(basename "$0") [-s clinvar,vep,annotate,select] [-r ROOT] [-f]
       [-E ENV] [-t TMP] [-v]
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
# empty path defaults: filled from the project constants after parsing
# comma-separated: the Mac's BSD getopt fails on values with spaces
DEFINE_string 'steps' 'annotate' 'Steps: clinvar,vep,annotate,select' 's'
DEFINE_string 'root' '' 'Project root (default: repo of this script)' 'r'
DEFINE_boolean 'force' false 'Redo clinvar/vep if their output exists' 'f'
DEFINE_string 'env' 'var_annot' 'mamba env with var_annot and clinvar-build' 'E'
# shellcheck disable=SC2034,SC2016  # read by bh_init.sh; literal $TMPDIR
DEFINE_string 'tmp_dir' '' 'Base of the working dir (default: $TMPDIR)' 't'
# shellcheck disable=SC2034  # read by bh_init.sh
DEFINE_boolean 'verbose' false 'Print more output' 'v'

# shellcheck disable=SC2034  # read by shflags
FLAGS_HELP="${USAGE}"
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"

# bh_init.sh must be sourced after shflags has parsed the arguments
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
readonly HELPER="${SRC_DIR}/annotation_files.py"
IFS=',' read -r -a STEPS <<< "${FLAGS_steps}"
readonly SOURCES=("${SOURCES_EXTRACT[@]}")

# RUN_LOG.md lives in the project root (also for the var-annot run)
export RUNLOG_ROOT="${ROOT}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

set -euo pipefail

# chain runlog's teardown (writes RUN_LOG.md) with bh_init.sh's clean_exit
_combined_exit_trap() {
    local exit_code="$?"
    # without this, set -e aborts the trap before clean_exit runs
    set +e
    _runlog_teardown "${exit_code}"
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT

# run a command in the var_annot env
# TODO in functions.sh similar command exists
in_env() {
    mamba run --no-capture-output -n "${FLAGS_env}" "$@"
}

# true (0) if list $1 (space-joined) holds item $2
has() {
    [[ " ${1} " == *" ${2:?Error: item required} "* ]]
}

# true (0) if step $1 is to run: given with -s and output $2 missing or -f
run_step() {
    local step="${1:?Error: step required}"
    local out="${2:-}"
    has "${STEPS[*]}" "${step}" || return 1
    if [[ -n "${out}" && -e "${out}" && "${FLAGS_force}" -ne 0 ]]; then
        log_info "${step}: ${out} exists, skipping (-f to redo)"
        return 1
    fi
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

# only known steps and sources
for step in "${STEPS[@]}"; do
    case "${step}" in
        clinvar|vep|annotate|select) ;;
        *)
            log_error \
                "unknown step '${step}' (clinvar, vep, annotate, select)"
            exit 1
            ;;
    esac
done
for source in "${SOURCES[@]}"; do
    case "${source}" in
        clinvar|ptv|am|gof) ;;
        *)
            log_error "unknown source '${source}' in Sources.EXTRACT"
            exit 1
            ;;
    esac
done

# defaults: project files and machine resources from the constants
readonly GENES="${FILE_GENE_LIST}"
readonly CLINVAR="${FILE_CLINVAR}"
readonly VEP="${FILE_VEP}"
readonly CONFIG="${FILE_ANNOT_CONFIG}"
readonly OUTPUT="${FILE_ANNOTATED}"
readonly VCV_DB="${RES_VCV_DB}"
readonly RCV_DB="${RES_RCV_DB}"
readonly VCF_DIR="${RES_VCF_DIR}"
readonly VEP_EXTRACT="${RES_VEP_EXTRACT}"
readonly AM="${RES_AM}"
readonly GOF="${RES_GOF}"
readonly REFERENCE="${RES_REFERENCE}"
check_file_readable "${GENES}"

# decide once which steps run (0 = run, shflags convention)
DO_CLINVAR=1; DO_VEP=1; DO_ANNOTATE=1; DO_SELECT=1
if run_step clinvar "${CLINVAR}"; then DO_CLINVAR=0; fi
if run_step vep "${VEP}"; then DO_VEP=0; fi
if run_step annotate; then DO_ANNOTATE=0; fi
if run_step select; then DO_SELECT=0; fi

# check the input of every step that runs, before any step starts
if (( DO_CLINVAR == 0 )); then
    check_file_readable "${VCV_DB}"
    check_file_readable "${RCV_DB}"
fi
if (( DO_VEP == 0 )); then
    check_dir_readable "${VCF_DIR}"
    check_file_readable "${VEP_EXTRACT}"
fi
# annotate reads every selected source (unless made by an earlier step)
if (( DO_ANNOTATE == 0 )); then
    if (( DO_CLINVAR != 0 )); then check_file_readable "${CLINVAR}"; fi
    if has "${SOURCES[*]}" ptv && (( DO_VEP != 0 )); then
        check_file_readable "${VEP}"
    fi
    if has "${SOURCES[*]}" am; then check_file_readable "${AM}"; fi
    if has "${SOURCES[*]}" gof; then check_file_readable "${GOF}"; fi
    if [[ " ${SOURCES[*]} " =~ \ (ptv|am|gof)\  ]]; then
        check_file_readable "${REFERENCE}"
    fi
fi
if (( DO_SELECT == 0 )); then
    check_file_readable "${FILE_SELECTED_VARIANTS}"
    if (( DO_ANNOTATE != 0 )); then check_file_readable "${OUTPUT}"; fi
fi
# check the gene list format and read its genes before any step starts (an
# assignment, not `mapfile < <(...)`, which would hide a failure)
if (( DO_CLINVAR == 0 || DO_VEP == 0 || DO_ANNOTATE == 0 )); then
    GENE_LINES="$(in_env python3 "${HELPER}" genes --panel "${GENES}")"
    mapfile -t GENE_NAMES <<< "${GENE_LINES}"
fi
log_info "root: ${ROOT}; steps: ${STEPS[*]}; sources: ${SOURCES[*]}"
log_info "gene list: ${GENES}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CLINVAR

if (( DO_CLINVAR == 0 )); then
    # gene list -> clinvar-filter -> gzipped export (moved in place)
    log_info "clinvar: querying ${#GENE_NAMES[@]} genes"
    in_env clinvar-filter                                                      \
        "${VCV_DB}" --rcv-db "${RCV_DB}" -g "${GENE_NAMES[@]}"                 \
        -o "${WORKING_DIR}/clinvar.tsv" -vvv
    in_env python3 "${HELPER}" gzip --src "${WORKING_DIR}/clinvar.tsv"         \
        --dest "${CLINVAR}"
    log_info "clinvar: wrote ${CLINVAR}"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# VEP

if (( DO_VEP == 0 )); then
    # SLURM job; blocks until it ends and fails if the job fails
    mkdir -p "${DIR_SRC_LOGS}" "$(dirname "${VEP}")"
    log_info "vep: submitting vep_extract.sh and waiting for it"
    sbatch --wait -o "${DIR_SRC_LOGS}/vep_extract_%j.log" "${VEP_EXTRACT}"     \
        -e "${FLAGS_env}" -g "${GENES}" -d "${VCF_DIR}"                        \
        -p "${RES_VCF_PATTERN}" -f "${CONST_GENE_FLANK}"                       \
        -o "$(dirname "${VEP}")"                                               \
        -n "$(basename "${VEP}")" -r "${ROOT}" ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
    check_file_readable "${VEP}"
    log_info "vep: wrote ${VEP}"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# ANNOTATE

if (( DO_ANNOTATE == 0 )); then
    # optional sources: only those of Sources.EXTRACT (ptv = --vep)
    extra=()
    if has "${SOURCES[*]}" ptv; then extra+=(--vep "${VEP}"); fi
    if has "${SOURCES[*]}" am; then extra+=(--am "${AM}"); fi
    if has "${SOURCES[*]}" gof; then extra+=(--gof "${GOF}"); fi
    if (( ${#extra[@]} > 0 )); then extra+=(--reference "${REFERENCE}"); fi
    # config from annotation_constants.py, validated by var_annot
    in_env python3 "${HELPER}" config --out "${CONFIG}" --root "${ROOT}"       \
        --genes "${GENES}" --clinvar "${CLINVAR}" --output "${OUTPUT}"         \
        "${extra[@]}"
    # own RUN_LOG.md section, so it does not replace this script's section
    RUNLOG_SCRIPT_ID="var_annot_run"                                           \
        in_env var-annot run --config "${CONFIG}" --root "${ROOT}" --force
    log_info "annotate: wrote ${OUTPUT%.tsv.gz}.*"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SELECT

if (( DO_SELECT == 0 )); then
    # hand-picked GoF sites; replaces earlier selected rows (idempotent)
    in_env python3 "${HELPER}" select --root "${ROOT}" --variants "${OUTPUT}"
    log_info "select: appended to ${OUTPUT}"
fi
