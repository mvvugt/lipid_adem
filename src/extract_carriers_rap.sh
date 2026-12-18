#!/usr/bin/env bash
# Needs shflags, bash-helpers and log_tools (runlog-tools) on PATH, and
# dx-toolkit (dx login and dx select done).
# Identical in lipid_adem, rv_gen and arrhythmarvel.
# !! NOT TESTED ON THE RAP: the RAP is closed; only run with a fake dx.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== extract_carriers_rap ======

NOT TESTED ON THE RAP (closed). See docs/rap_carrier_extraction.md of
lipid_adem for the checks of the first run.

UK Biobank (UKB): extract the carriers of File.EXTRACT_VARIANTS with
marvel on the Research Analysis Platform (RAP), from the WES PLINK files
(Rap.WES_PLINK, everyone with WES; marvel reads the .bed directly). Needs
extract_carriers_ukb.sh variants first. Steps, always run in this order:

  upload    File.EXTRACT_VARIANTS and File.EXTRACT_CONFIG to the RAP
  submit    one marvel extract job per chromosome of the list that is not
            finished yet (marvel's rap_swiss_army_knife.sh with Rap.IMAGE,
            Rap.INSTANCE, Rap.PRIORITY). A second submit needs -f: check
            first that no job of this run is still running
  download  when every chromosome is finished: the chunks, to
            Dir.RAP_RUN/<run>. Individual-level data: check first that the
            UKB approval allows this, and never commit them

<run> is a checksum of the list, the config, the image and the genotype
files. Each run has its own folder on the RAP (Rap.DIR/<run>) and locally,
so runs never mix. Nothing is deleted on the RAP.
Paths: src/project_constants.py (via project_constants.sh).

USAGE: $(basename "$0") [-r ROOT] [-E ENV] [-w WRAPPER] [-n] [-f] [-t TMP]
       [-v] STEP [STEP ...]
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
DEFINE_string 'root' '' 'Project root (default: repo of this script)' 'r'
DEFINE_string 'env' 'var_annot' 'mamba env with python >= 3.11' 'E'
DEFINE_string 'wrapper' '' \
    "marvel's rap_swiss_army_knife.sh (default: Res.RAP_SUBMIT)" 'w'
DEFINE_boolean 'dry_run' false \
    'upload, submit: print the dx commands only (no login needed)' 'n'
DEFINE_boolean 'force' false \
    'submit: again, only the chromosomes that are not finished' 'f'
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
readonly WRAPPER="${FLAGS_wrapper:-${RES_RAP_SUBMIT}}"
# where a job sees the files of the RAP project (read-only)
readonly MOUNT="/mnt/project"
# marvel's files per chunk; SUCCESS last: it marks a complete chunk
readonly CHUNK_FILES=(samples.tsv.gz carriers.tsv.gz variants.tsv.gz
    extract.log SUCCESS)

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

# true (0) if the list_remote table $1 holds a file named $2
in_remote() {
    awk -F'\t' -v n="${2:?Error: name required}" '$1 == n { hit = 1 }
        END { exit !hit }' "${1:?Error: table required}"
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Stop (exit 1) unless a marvel TOML is extract-only and reads the given
# variant list (input.variants, relative to the TOML's folder). The same
# function is in extract_carriers_ukb.sh.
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
        log_error "${config} does not fit (see above)"
        exit 1
    fi
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Write the genotype file (as a job sees it) of every chromosome in the
# variant list, in chromosome order.
#
# Parameters
# ----------
#   $1 - variants : File.EXTRACT_VARIANTS.
#   $2 - out      : Output, one path per line.
#
# Returns
# -------
#   0 on success; exits 1 on an empty list or a chromosome that is not
#   1-22, X or Y (no WES file).
#
# Outputs
# -------
#   Writes $2, and $2.chroms (the chromosomes, without chr).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
write_geno_list() {
    local variants="${1:?Error: variants required}"
    local out="${2:?Error: out required}"
    local chrom
    gzip -dc "${variants}" | awk -F'\t' '
        NR == 1 { for (i = 1; i <= NF; i++) if ($i == "chr") c = i
                  if (!c) exit 1
                  next }
        { name = $c; sub(/^chr/, "", name); print name }' |
        sort -u | sort -V > "${out}.chroms"
    if [[ ! -s "${out}.chroms" ]]; then
        log_error "${variants}: no variants"
        exit 1
    fi
    : > "${out}"
    while IFS= read -r chrom; do
        if [[ ! "${chrom}" =~ ^([1-9]|1[0-9]|2[0-2]|X|Y)$ ]]; then
            log_error "${variants}: no WES file for chromosome '${chrom}'"
            exit 1
        fi
        echo "${RAP_WES_PLINK}/${RAP_WES_PATTERN//\{chrom\}/${chrom}}"        \
            >> "${out}"
    done < "${out}.chroms"
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Set RUN_ID: the first 12 characters of the SHA-256 checksum of all that
# decides the result (list, config, image and genotype files).
#
# Parameters
# ----------
#   $1 - geno : Genotype list of write_geno_list.
#
# Returns
# -------
#   0 on success, the exit code of the checksum tool otherwise.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
set_run_id() {
    local geno="${1:?Error: geno required}"
    local input="${WORKING_DIR}/run_id_input"
    local -a hasher=(sha256sum)
    if ! command -v sha256sum > /dev/null 2>&1; then
        hasher=(shasum -a 256)
    fi
    cat "${FILE_EXTRACT_VARIANTS}" "${FILE_EXTRACT_CONFIG}" "${geno}"         \
        > "${input}"
    printf '%s\n' "${RAP_IMAGE}" >> "${input}"
    RUN_ID="$("${hasher[@]}" "${input}" | cut -c1-12)"
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# List the complete (closed) files in one RAP folder; the folder is made
# when it is not there.
#
# Parameters
# ----------
#   $1 - folder : Absolute folder in the RAP project.
#   $2 - out    : Output TSV without header: name, project:file ID.
#
# Returns
# -------
#   0 on success; exits 1 when a file name occurs more than once (the RAP
#   allows this; only the user knows which one is right).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
list_remote() {
    local folder="${1:?Error: folder required}"
    local out="${2:?Error: out required}"
    local twice
    dx mkdir -p "${folder}"
    dx find data --class file --state closed --norecurse                      \
        --path "${folder}" --json > "${out}.json"
    in_env python3 -c '
import json, sys
with open(sys.argv[1]) as handle:
    hits = json.load(handle)
for hit in hits:
    print(hit["describe"]["name"], hit["project"] + ":" + hit["id"], sep="\t")
' "${out}.json" > "${out}"
    twice="$(cut -f1 "${out}" | sort | uniq -d | tr '\n' ' ')"
    if [[ -n "${twice}" ]]; then
        log_error "${folder} on the RAP has a file more than once: ${twice};\
 remove the wrong one (dx ls -l, dx rm <file ID>)"
        exit 1
    fi
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Upload one file of the project to the same relative folder in the run
# folder on the RAP, unless it is there already (a run folder belongs to
# one version of its files).
#
# Parameters
# ----------
#   $1 - path : File inside ROOT.
#
# Returns
# -------
#   0 on success, the dx exit code otherwise.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
upload_file() {
    local path="${1:?Error: path required}"
    local relative="${path#"${ROOT}"/}"
    local folder
    folder="${REMOTE}/$(dirname "${relative}")"
    if [[ "${FLAGS_dry_run}" -eq "${FLAGS_TRUE}" ]]; then
        echo "dx upload ${path} --path ${folder}/ --wait"
        return 0
    fi
    list_remote "${folder}" "${WORKING_DIR}/remote.tsv"
    if in_remote "${WORKING_DIR}/remote.tsv" "$(basename "${path}")"; then
        log_info "upload: ${folder}/$(basename "${path}") is there already"
        return 0
    fi
    # --wait: a job only sees closed files
    dx upload "${path}" --path "${folder}/" --wait --brief --no-progress
    log_info "upload: ${relative} -> ${folder}/"
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Stop (exit 1) unless the list and the config of this run are on the RAP.
#
# Parameters
# ----------
#   None.
#
# Returns
# -------
#   0 when both are there; exits 1 otherwise.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
check_uploaded() {
    local path folder name
    for path in "${FILE_EXTRACT_VARIANTS}" "${FILE_EXTRACT_CONFIG}"; do
        folder="${REMOTE}/$(dirname "${path#"${ROOT}"/}")"
        name="$(basename "${path}")"
        list_remote "${folder}" "${WORKING_DIR}/remote.tsv"
        if ! in_remote "${WORKING_DIR}/remote.tsv" "${name}"; then
            log_error "submit: ${folder}/${name} is not on the RAP; run\
 upload first"
            exit 1
        fi
    done
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

if (( ${#STEPS[@]} == 0 )); then
    log_error "no step given (upload, submit, download)"
    exit 1
fi
for step in "${STEPS[@]}"; do
    case "${step}" in
        upload|submit|download) ;;
        *)
            log_error "unknown step '${step}' (upload, submit, download)"
            exit 1
            ;;
    esac
done
DO_UPLOAD=1; DO_SUBMIT=1; DO_DOWNLOAD=1
if has "${STEPS[*]}" upload; then DO_UPLOAD=0; fi
if has "${STEPS[*]}" submit; then DO_SUBMIT=0; fi
if has "${STEPS[*]}" download; then DO_DOWNLOAD=0; fi
log_warn "this script was not tested on the RAP: check every step"

check_file_readable "${FILE_EXTRACT_VARIANTS}"
check_file_readable "${FILE_EXTRACT_CONFIG}"
check_config "${FILE_EXTRACT_CONFIG}" "${FILE_EXTRACT_VARIANTS}"
if (( DO_SUBMIT == 0 )) && [[ ! -x "${WRAPPER}" ]]; then
    log_error "submit: ${WRAPPER} not found or not executable; give marvel's\
 resources/workflows/rap_swiss_army_knife.sh with -w"
    exit 1
fi
if [[ "${FLAGS_dry_run}" -eq "${FLAGS_TRUE}" ]]; then
    if (( DO_DOWNLOAD == 0 )); then
        log_error "download has no dry run (-n)"
        exit 1
    fi
elif ! dx pwd; then
    log_error "dx does not work: install dx-toolkit, then dx login and\
 dx select <project>"
    exit 1
fi

readonly GENO="${WORKING_DIR}/geno_all.txt"
write_geno_list "${FILE_EXTRACT_VARIANTS}" "${GENO}"
RUN_ID=""
set_run_id "${GENO}"
readonly RUN_ID
readonly REMOTE="${RAP_DIR}/${RUN_ID}"
readonly LOCAL="${DIR_RAP_RUN}/${RUN_ID}"
log_info "root: ${ROOT}; steps: ${STEPS[*]}"
log_info "run ${RUN_ID}: RAP ${REMOTE}, local ${LOCAL}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# UPLOAD

# same relative folders as in the project, so input.variants of the config
# is right on the RAP too
if (( DO_UPLOAD == 0 )); then
    upload_file "${FILE_EXTRACT_VARIANTS}"
    upload_file "${FILE_EXTRACT_CONFIG}"
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SUBMIT

if (( DO_SUBMIT == 0 )); then
    readonly TODO="${WORKING_DIR}/geno_todo.txt"
    job_dir="${LOCAL}"
    submit_args=()
    if [[ "${FLAGS_dry_run}" -eq "${FLAGS_TRUE}" ]]; then
        cp "${GENO}" "${TODO}"
        job_dir="${WORKING_DIR}/dry_run"
        submit_args+=(-D)
    else
        if [[ -f "${LOCAL}/rap_jobs.tsv.gz" &&                                \
                "${FLAGS_force}" -ne "${FLAGS_TRUE}" ]]; then
            log_error "submit: run ${RUN_ID} was submitted before\
 (${LOCAL}/rap_jobs.tsv.gz). When none of its jobs is running (dx find\
 jobs --tag marvelous), submit the unfinished chromosomes with -f"
            exit 1
        fi
        check_uploaded
        list_remote "${REMOTE}/extract" "${WORKING_DIR}/done.tsv"
        # keep the genotype files whose <chunk>.SUCCESS is not there
        awk -F'\t' 'FILENAME == ARGV[1] { done[$1] = 1; next }
            { n = $0; sub(/.*\//, "", n); sub(/\.bed$/, ".SUCCESS", n) }
            !(n in done)' "${WORKING_DIR}/done.tsv" "${GENO}" > "${TODO}"
    fi
    if [[ "${FLAGS_verbose}" -eq "${FLAGS_TRUE}" ]]; then
        submit_args+=(-v)
    fi
    n_todo="$(wc -l < "${TODO}" | tr -d ' ')"
    if (( n_todo == 0 )); then
        log_info "submit: every chromosome is finished, nothing to submit"
    else
        # one job per line of -g; writes rap_jobs.tsv.gz (job IDs) to -o
        "${WRAPPER}" -s extract                                               \
            -c "${MOUNT}${REMOTE}/${FILE_EXTRACT_CONFIG#"${ROOT}"/}"          \
            -g "${TODO}" -d "${REMOTE}/extract" -i "${RAP_IMAGE}"             \
            -I "${RAP_INSTANCE}" -p "${RAP_PRIORITY}" -o "${job_dir}"         \
            -r "${ROOT}" ${submit_args[@]+"${submit_args[@]}"}
        log_info "submit: ${n_todo} job(s) submitted (printed with -n)"
    fi
fi


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# DOWNLOAD

if (( DO_DOWNLOAD == 0 )); then
    list_remote "${REMOTE}/extract" "${WORKING_DIR}/done.tsv"
    # name and file ID of every file, SUCCESS files last
    for kind in "${CHUNK_FILES[@]}"; do
        while IFS= read -r geno; do
            awk -F'\t' -v n="$(basename "${geno}" .bed).${kind}"              \
                '$1 == n { id = $2 } END { print n "\t" id }'                 \
                "${WORKING_DIR}/done.tsv"
        done < "${GENO}"
    done > "${WORKING_DIR}/wanted.tsv"
    missing="$(awk -F'\t' '$2 == "" { printf "%s ", $1 }'                     \
        "${WORKING_DIR}/wanted.tsv")"
    if [[ -n "${missing}" ]]; then
        log_error "download: not on the RAP (yet), nothing downloaded:\
 ${missing}"
        exit 1
    fi
    partial="${LOCAL}/partial"
    mkdir -p "${partial}"
    while IFS=$'\t' read -r name id; do
        # -f: a rerun replaces what an interrupted download left; dx checks
        # the checksum. stdin: dx must not read the list of this loop
        dx download "${id}" -o "${partial}/${name}" -f --no-progress          \
            < /dev/null
    done < "${WORKING_DIR}/wanted.tsv"
    while IFS=$'\t' read -r name id; do
        mv -f "${partial}/${name}" "${LOCAL}/${name}"
    done < "${WORKING_DIR}/wanted.tsv"
    rmdir "${partial}"
    # chunk names for a later marvel aggregate (-g)
    cp "${GENO}" "${LOCAL}/geno_all.txt"
    log_info "download: $(wc -l < "${GENO}" | tr -d ' ') chunk(s) in ${LOCAL}"
fi
