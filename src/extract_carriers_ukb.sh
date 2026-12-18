#!/usr/bin/env bash
# Needs shflags, bash-helpers and log_tools (runlog-tools) on PATH.
# Identical in lipid_adem, rv_gen and arrhythmarvel.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== extract_carriers_ukb ======

UK Biobank (UKB): extract the carriers of the variant list of the project
with marvel. Steps, always run in this order:

  variants  File.ANNOTATED -> File.EXTRACT_VARIANTS (extract_variants.py):
            one row per site x gene of Sources.EXTRACT (and SelectedGoF),
            plus the original form of a normalised site (ID + _orig)
  extract   [snellius] submit_two_source.sh with File.EXTRACT_CONFIG
            (extract only): J1 the gene VCFs of File.PLINK_GENE_VCFS
            (all individuals), J2-J3 the VEP VCFs (Res.VCF_DIR) for the
            sites J1 did not read; chunks in Dir.MARVEL_RUN. Stops while
            File.PLINK_GENE_VCFS is missing or empty. The association
            runs aggregate the chunks later.

File.EXTRACT_CONFIG must point to File.EXTRACT_VARIANTS and hold no
[[tests]]. marvel env, slurm_array.sh and the bcftools module: Res.
Paths: src/project_constants.py (via project_constants.sh).

USAGE: $(basename "$0") [-r ROOT] [-E ENV] [-n] [-t TMP] [-v]
       STEP [STEP ...]
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
DEFINE_string 'root' '' 'Project root (default: repo of this script)' 'r'
DEFINE_string 'env' 'var_annot' 'mamba env with python >= 3.11' 'E'
DEFINE_boolean 'dry_run' false 'extract: print the sbatch commands only' 'n'
# shellcheck disable=SC2034,SC2016  # read by bh_init.sh; literal $TMPDIR
DEFINE_string 'tmp_dir' '' 'Base of the working dir (default: $TMPDIR)' 't'
# shellcheck disable=SC2034  # read by bh_init.sh
DEFINE_boolean 'verbose' false 'Print more output' 'v'
# shellcheck disable=SC2034  # read by shflags
FLAGS_HELP="${USAGE}"
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"
STEPS=("$@")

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
readonly SUBMIT="${ROOT}/src/submit_two_source.sh"

# RUN_LOG.md lives in the project root
export RUNLOG_ROOT="${ROOT}"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup

set -euo pipefail

# chain runlog's teardown (writes RUN_LOG.md) with bh_init.sh's clean_exit
_combined_exit_trap() {
    local exit_code="$?"
    # without these, set -e or bh_init.sh's error trap would fire on the
    # failing subshell below and skip clean_exit
    set +e
    trap - ERR
    _runlog_teardown "${exit_code}"
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT

# run a command in the python env
in_env() {
    mamba run --no-capture-output -n "${FLAGS_env}" "$@"
}

# true (0) if list $1 (space-joined) holds item $2
has() {
    [[ " ${1} " == *" ${2:?Error: item required} "* ]]
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Stop (exit 1) unless the plink gene VCF list names at least one file.
#
# Parameters
# ----------
#   $1 - list : File.PLINK_GENE_VCFS, one gene VCF per line.
#
# Returns
# -------
#   0 when the list has a non-blank line; exits 1 otherwise.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
check_plink_list() {
    local list="${1:?Error: list required}"
    if [[ ! -f "${list}" ]] || ! grep -q '[^[:space:]]' "${list}"; then
        log_error "extract: no plink gene VCFs: ${list} is missing or\
 empty. UKB extraction needs the full-sample gene VCFs (one indexed VCF\
 per line); add them first (the RAP is closed)"
        exit 1
    fi
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Stop (exit 1) unless a marvel TOML is extract-only and reads the given
# variant list (input.variants, relative to the TOML's folder).
#
# Parameters
# ----------
#   $1 - config   : File.EXTRACT_CONFIG.
#   $2 - variants : File.EXTRACT_VARIANTS.
#
# Returns
# -------
#   0 when both hold; exits 1 otherwise (the reason is printed).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
check_config() {
    local config="${1:?Error: config required}"
    local variants="${2:?Error: variants required}"
    if ! in_env python3 -c '
import sys, tomllib
from pathlib import Path
config, expected = Path(sys.argv[1]), Path(sys.argv[2])
data = tomllib.loads(config.read_text())
if data.get("tests"):
    sys.exit(f"[error] {config}: has [[tests]]; extract only")
listed = config.parent / data.get("input", {}).get("variants", "")
if listed.resolve() != expected.resolve():
    sys.exit(f"[error] {config}: input.variants is {listed}, not {expected}")
' "${config}" "${variants}"; then
        log_error "extract: ${config} does not fit (see above)"
        exit 1
    fi
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

if (( ${#STEPS[@]} == 0 )); then
    log_error "no step given (variants, extract)"
    exit 1
fi
for step in "${STEPS[@]}"; do
    case "${step}" in
        variants|extract) ;;
        *)
            log_error "unknown step '${step}' (variants, extract)"
            exit 1
            ;;
    esac
done
DO_VARIANTS=1; DO_EXTRACT=1
if has "${STEPS[*]}" variants; then DO_VARIANTS=0; fi
if has "${STEPS[*]}" extract; then DO_EXTRACT=0; fi

# check the input of every step that runs, before any step starts
if (( DO_VARIANTS == 0 )); then
    check_file_readable "${FILE_ANNOTATED}"
fi
if (( DO_EXTRACT == 0 )); then
    check_plink_list "${FILE_PLINK_GENE_VCFS}"
    if [[ ! -x "${SUBMIT}" ]]; then
        log_error "extract: ${SUBMIT} not found; it is in lipid_adem\
 only (temporary, until VEP and the extraction move to the RAP)"
        exit 1
    fi
    if (( DO_VARIANTS != 0 )); then
        check_file_readable "${FILE_EXTRACT_VARIANTS}"
    fi
    check_file_readable "${FILE_EXTRACT_CONFIG}"
    check_config "${FILE_EXTRACT_CONFIG}" "${FILE_EXTRACT_VARIANTS}"
fi
log_info "root: ${ROOT}; steps: ${STEPS[*]}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# VARIANTS

if (( DO_VARIANTS == 0 )); then
    in_env python3 "${SRC_DIR}/extract_variants.py"                            \
        --annotated "${FILE_ANNOTATED}" --output "${FILE_EXTRACT_VARIANTS}"   \
        ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
    log_info "variants: wrote ${FILE_EXTRACT_VARIANTS}"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# EXTRACT

if (( DO_EXTRACT == 0 )); then
    submit_args=(-c "${FILE_EXTRACT_CONFIG}" -p "${FILE_PLINK_GENE_VCFS}"
        -P "${RES_VCF_DIR}/${RES_VCF_PATTERN}" -R "${RES_REFERENCE}"
        -o "${DIR_MARVEL_RUN}" -a "${RES_SLURM_ARRAY}" -e "${RES_MARVEL_ENV}"
        -m "${RES_BCFTOOLS_MODULES}" -r "${ROOT}")
    if [[ "${FLAGS_dry_run}" -eq "${FLAGS_TRUE}" ]]; then
        submit_args+=(--dry_run)
    fi
    if [[ "${FLAGS_verbose}" -eq "${FLAGS_TRUE}" ]]; then
        submit_args+=(-v)
    fi
    # submit_two_source.sh writes its own RUN_LOG.md section
    "${SUBMIT}" "${submit_args[@]}"
    log_info "extract: J1-J3 submitted (printed with -n); chunks in\
 ${DIR_MARVEL_RUN}"
fi
