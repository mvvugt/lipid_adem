#!/usr/bin/env bash
# Runs on the AoU Workbench; adapted from rv_gen (src/run_overview.sh).
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
USAGE=$(cat <<EOF
====== run_overview ======

Carriers, per-gene aggregation and a carrier overview of a variant list
(var_annot output: a1/a2 alleles, source and label columns).

1. aou-carriers  -> <carriers-prefix>[.<label>].carriers.tsv.bgz (skip: -k)
2. aou-aggregate -> <output>/<name>[.<label>].aggregate*.tsv.gz, every
   source plus the -m combinations
3. carrier_overview.py -> <name>[_<label>][_<tag>]_genes_{raw,masked}
   .tsv.gz: per source set a row per gene plus a total row of unique
   carriers; -s restricts the source sets before masking
4. variant_carriers.py (only with -a) -> <name>[_<label>][_<tag>]
   _variants_{raw,masked}.tsv.gz: variants with carriers plus the
   annotation fields of their sources
-q: genotype QC as in arrhythmarvel. aou-aggregate always keeps only
   calls with FT PASS; -q also runs aou-site-filters after the carriers
   (-> <carriers-prefix>.site_filters.tsv.gz, one file for all labels;
   skip: -K, reuse it) and drops calls at failed sites in aggregate
   (-> <name>[.<label>].aggregate_site_fail.tsv.gz). Then
   qc_overview.py -> <name>[_<label>][_<tag>]_genes_qc_{raw,masked}
   .tsv.gz (variants and carriers before and after QC per gene) and
   _variants_qc_raw.tsv.gz (per variant, raw only)
-S: samples file of the release (aou-samples, made once per release),
   passed to aou-carriers and aou-aggregate as --samples; without it
   both use $WORKSPACE_BUCKET/genetics/aou_v9_wgs_samples.tsv.gz
*_masked.tsv.gz go to -M (default: -o); everything else to -o. Only the
masked files may leave the workspace; <name>.<label>.aggregate.tsv.gz
holds person_id.

Steps 2-4 run in a temporary working directory; nothing is moved unless
every step succeeds. RUN_LOG.md is written to -o (it can hold AoU log
lines: keep it out of git).

USAGE: $(basename "$0") -i VARIANTS -c CARRIERS_PREFIX -o OUTPUT
       [-M MASKED_DIR] [-n NAME] [-a ANNOTATION] [-l LABEL_COLUMN]
       [-m 'COMBOS'|all] [-s 'SOURCE_SETS'] [-g TAG] [-x REF_COL]
       [-y ALT_COL] [-d DRIVER_MEMORY] [-T TMP_BUCKET] [-t TMP_DIR]
       [-S SAMPLES] [-k] [-q [-K]] [-v]
-m and -s take ';'-separated source sets, e.g. -m 'clinvar,ptv;am,ptv';
-m all combines every set of two or more sources of the variant list.
EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# shellcheck disable=SC1091  # on PATH, resolved at runtime
. shflags
# ';' between sets: the Mac's BSD getopt fails on values with spaces
DEFINE_string 'variants' '' \
    'Variant list TSV (local; chr pos a1 a2 gene source [label])' 'i'
DEFINE_string 'carriers_prefix' '' 'Carriers output prefix (local or gs://)' 'c'
DEFINE_string 'output' '' 'Output directory (local; raw files)' 'o'
DEFINE_string 'masked_dir' '' 'Directory of the masked files (default: -o)' 'M'
DEFINE_string 'name' 'overview' 'Output file name' 'n'
DEFINE_string 'annotation' '' \
    'Annotation for the per-variant carrier list (default: no list)' 'a'
DEFINE_string 'label_column' '' \
    'Label column: one carriers/aggregate/overview set per label' 'l'
DEFINE_string 'combos' '' \
    "';'-separated source sets for aggregate --combine, or all" 'm'
DEFINE_string 'source_sets' '' \
    "';'-separated source sets for the overview (default: all)" 's'
DEFINE_string 'tag' '' 'Tag added to the overview file names' 'g'
DEFINE_string 'ref_col' 'a1' 'Reference allele column of the variants' 'x'
DEFINE_string 'alt_col' 'a2' 'Alternate allele column of the variants' 'y'
DEFINE_string 'driver_memory' '' 'Spark driver memory for carriers' 'd'
DEFINE_string 'tmp_bucket' '' 'Temp bucket for carriers (--tmp-dir)' 'T'
DEFINE_string 'samples' '' \
    'Samples file of the release (aou-samples; local or gs://)' 'S'
# shellcheck disable=SC2034,SC2016  # read by bh_init.sh; literal $TMPDIR
DEFINE_string 'tmp_dir' '' \
    'Base dir of the temporary working dir (default: $TMPDIR)' 't'
DEFINE_boolean 'skip_carriers' false \
    'Skip carriers; reuse the carriers files' 'k'
DEFINE_boolean 'site_filters' false \
    'Genotype QC: site filters in aggregate, plus the QC tables' 'q'
DEFINE_boolean 'skip_site_filters' false \
    'With -q: skip aou-site-filters; reuse its file' 'K'
# shellcheck disable=SC2034  # read by bh_init.sh
DEFINE_boolean 'verbose' false 'Verbose logs (this script and aou tools)' 'v'
# shellcheck disable=SC2034  # read by shflags
FLAGS_HELP="${USAGE}"
FLAGS "$@" || exit $?
eval set -- "${FLAGS_ARGV}"
VARIANTS="${FLAGS_variants}"
CARRIERS_PREFIX="${FLAGS_carriers_prefix}"
OUTPUT="${FLAGS_output}"
MASKED_DIR="${FLAGS_masked_dir:-${FLAGS_output}}"
NAME="${FLAGS_name}"
ANNOTATION="${FLAGS_annotation}"
LABEL_COLUMN="${FLAGS_label_column}"
COMBOS="${FLAGS_combos}"
SOURCE_SETS="${FLAGS_source_sets}"
TAG="${FLAGS_tag}"
DRIVER_MEMORY="${FLAGS_driver_memory}"
TMP_BUCKET="${FLAGS_tmp_bucket}"
SAMPLES="${FLAGS_samples}"
SKIP_CARRIERS="${FLAGS_skip_carriers}"
SITE_FILTERS="${FLAGS_site_filters}"
SKIP_SITE_FILTERS="${FLAGS_skip_site_filters}"
# required flags, checked before bh_init.sh makes the working dir
if [[ -z "${VARIANTS}" || -z "${CARRIERS_PREFIX}" || -z "${OUTPUT}" ]]; then
    echo "[error] -i, -c and -o are required" >&2
    flags_help >&2
    exit 2
fi
if [[ "${SKIP_SITE_FILTERS}" -eq 0 && "${SITE_FILTERS}" -ne 0 ]]; then
    echo "[error] -K needs -q" >&2
    exit 2
fi
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
# bh_init.sh: WORKING_DIR (named after TEMPLATE), MOVE_FROM/MOVE_TO moved on
# success by clean_exit, VERBOSE from -v, check_* helpers
# shellcheck disable=SC2034  # read by bh_init.sh
TEMPLATE="run_overview.XXXXXX"
# shellcheck disable=SC2034  # read by bh_init.sh
VERBOSE_TO_STDERR=1
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_init.sh
set_verbose_arg
mkdir -p "${OUTPUT}" "${MASKED_DIR}"
OUTPUT="$(cd "${OUTPUT}" && pwd)"
MASKED_DIR="$(cd "${MASKED_DIR}" && pwd)"
# RUN_LOG.md in OUTPUT (it can hold AoU log lines: keep it out of git)
export RUNLOG_LOG_FILE="${OUTPUT}/RUN_LOG.md"
# shellcheck disable=SC1090  # resolved at runtime via console script
source "$(runlog-setup-path)"
runlog_setup
set -euo pipefail


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Write RUN_LOG.md, then run bh_init.sh's clean_exit (moves the results on
# success). On failure remove WORKING_DIR here: clean_exit does not.
#
# Returns
# -------
#   The script's exit code.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
_combined_exit_trap() {
    local exit_code="$?"
    # without this, set -e aborts the trap before clean_exit runs
    set +e
    _runlog_teardown "${exit_code}"
    if (( exit_code != 0 )); then
        log_error "failed (exit ${exit_code}); ${OUTPUT} left untouched"
        rmtemp_files
    fi
    # clean_exit reads the exit code from $?
    ( exit "${exit_code}" )
    clean_exit
}
trap '_combined_exit_trap' EXIT


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Print the unique values of one column of a TSV, one per line, sorted.
#
# Parameters
# ----------
#   $1 - tsv    : Tab-separated file with a header (plain or gzipped).
#   $2 - column : Column name.
#
# Returns
# -------
#   0 on success, 1 when the column is missing.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
column_values() {
    local tsv="${1:?Error: tsv required}"
    local column="${2:?Error: column required}"
    gzip -cdf "${tsv}" | awk -F'\t' -v col="${column}" '
        NR == 1 { for (i = 1; i <= NF; i++) if ($i == col) c = i
                  if (!c) exit 1; next }
        $c != "" { print $c }
    ' | sort -u
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Print every set of two or more of the given sources, comma-joined, one
# per line (each set in the order of the arguments).
#
# Parameters
# ----------
#   $@ - sources : The sources, e.g. am clinvar gof ptv.
#
# Returns
# -------
#   0.
#
# Example
# -------
#   all_combos am clinvar ptv   # am,clinvar am,ptv clinvar,ptv ...
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
all_combos() {
    local -a sources=("$@")
    local n="${#sources[@]}"
    local mask i
    for (( mask = 1; mask < (1 << n); mask++ )); do
        local -a subset=()
        for (( i = 0; i < n; i++ )); do
            if (( (mask >> i) & 1 )); then subset+=("${sources[i]}"); fi
        done
        if (( ${#subset[@]} >= 2 )); then
            (IFS=","; echo "${subset[*]}")
        fi
    done
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CHECKS

check_file_readable "${VARIANTS}"
if [[ -n "${ANNOTATION}" ]]; then
    check_file_readable "${ANNOTATION}"
fi
tools=(aou-carriers aou-aggregate)
if [[ "${SITE_FILTERS}" -eq 0 && "${SKIP_SITE_FILTERS}" -ne 0 ]]; then
    tools+=(aou-site-filters)
fi
for tool in "${tools[@]}"; do
    if ! command -v "${tool}" > /dev/null; then
        log_error "${tool} not on PATH (pip install aou_tools)"
        exit 1
    fi
done
# aou-aggregate lower-cases the sources of the list
SOURCES="$(column_values "${VARIANTS}" source)" || {
    log_error "no 'source' column in ${VARIANTS}"
    exit 1
}
mapfile -t SOURCE_LIST < <(tr '[:upper:]' '[:lower:]' <<< "${SOURCES}" |
    sort -u)
# aggregate prefixes to read, and overview prefixes to write: one per label
PREFIXES=("${WORKING_DIR}/${NAME}")
OUT_PREFIXES=("${WORKING_DIR}/${NAME}")
label_args=()
if [[ -n "${LABEL_COLUMN}" ]]; then
    label_values="$(column_values "${VARIANTS}" "${LABEL_COLUMN}")" || {
        log_error "no '${LABEL_COLUMN}' column in ${VARIANTS}"
        exit 1
    }
    mapfile -t labels <<< "${label_values}"
    PREFIXES=()
    OUT_PREFIXES=()
    for label in "${labels[@]}"; do
        PREFIXES+=("${WORKING_DIR}/${NAME}.${label}")
        OUT_PREFIXES+=("${WORKING_DIR}/${NAME}_${label}")
    done
    label_args=(--label-column "${LABEL_COLUMN}")
fi
column_args=(--ref-col "${FLAGS_ref_col}" --alt-col "${FLAGS_alt_col}")
if [[ "${COMBOS}" == all ]]; then
    mapfile -t combos < <(all_combos "${SOURCE_LIST[@]}")
else
    IFS=';' read -r -a combos <<< "${COMBOS}"
fi
combine_args=()
for combo in "${combos[@]}"; do
    combine_args+=(--combine "${combo}")
done
source_args=()
IFS=';' read -r -a source_sets <<< "${SOURCE_SETS}"
if (( ${#source_sets[@]} > 0 )); then
    source_args=(--sources "${source_sets[@]}")
fi
tag="${TAG:+_${TAG}}"
# written by aou-site-filters -o CARRIERS_PREFIX
SITE_FILTERS_FILE="${CARRIERS_PREFIX}.site_filters.tsv.gz"
site_args=()
if [[ "${SITE_FILTERS}" -eq 0 ]]; then
    site_args=(--site-filters "${SITE_FILTERS_FILE}")
fi
samples_args=()
if [[ -n "${SAMPLES}" ]]; then
    samples_args=(--samples "${SAMPLES}")
fi
log_info "variant list: ${VARIANTS}; sources: ${SOURCE_LIST[*]}"
log_info "combinations: ${combos[*]:-none}; overview sets: ${SOURCE_SETS:-all}"
log_info "carriers prefix: ${CARRIERS_PREFIX}"
log_info "samples file: ${SAMPLES:-aou-tools default (WORKSPACE_BUCKET)}"
log_info "site filters (genotype QC, -q): ${site_args[1]:-none}"
log_info "per-variant list annotation: ${ANNOTATION:-none (no list)}"
log_info "working directory (temporary): ${WORKING_DIR}"
log_info "results will be moved on success to: ${OUTPUT} (masked:" \
    "${MASKED_DIR})"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# START

if [[ "${SKIP_CARRIERS}" -eq 0 ]]; then
    log_stage "carriers (skipped, -k)"
else
    log_stage "carriers"
    carrier_args=(-i "${VARIANTS}" -o "${CARRIERS_PREFIX}" "${label_args[@]}"
        "${column_args[@]}" "${samples_args[@]}")
    if [[ -n "${DRIVER_MEMORY}" ]]; then
        carrier_args+=(--driver-memory "${DRIVER_MEMORY}")
    fi
    if [[ -n "${TMP_BUCKET}" ]]; then
        carrier_args+=(--tmp-dir "${TMP_BUCKET}")
    fi
    aou-carriers "${carrier_args[@]}" ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
fi
if [[ "${SITE_FILTERS}" -eq 0 && "${SKIP_SITE_FILTERS}" -eq 0 ]]; then
    log_stage "site filters (skipped, -K): ${SITE_FILTERS_FILE}"
elif [[ "${SITE_FILTERS}" -eq 0 ]]; then
    log_stage "site filters"
    # no --label-column: one file serves every label
    site_filter_args=(-i "${VARIANTS}" -o "${CARRIERS_PREFIX}"
        "${column_args[@]}")
    if [[ -n "${DRIVER_MEMORY}" ]]; then
        site_filter_args+=(--driver-memory "${DRIVER_MEMORY}")
    fi
    if [[ -n "${TMP_BUCKET}" ]]; then
        site_filter_args+=(--tmp-dir "${TMP_BUCKET}")
    fi
    aou-site-filters "${site_filter_args[@]}" ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
fi
log_stage "aggregate"
aou-aggregate -i "${VARIANTS}" -o "${WORKING_DIR}/${NAME}"                   \
    --carriers-prefix "${CARRIERS_PREFIX}" "${label_args[@]}"                \
    "${column_args[@]}" "${combine_args[@]}" "${site_args[@]}"               \
    "${samples_args[@]}" ${VERBOSE_ARG:+"${VERBOSE_ARG}"}
log_stage "overview"
for i in "${!PREFIXES[@]}"; do
    python3 "${SCRIPT_DIR}/carrier_overview.py"                              \
        --aggregate-prefix "${PREFIXES[i]}" "${source_args[@]}"              \
        -o "${OUT_PREFIXES[i]}${tag}"
done
if [[ -n "${ANNOTATION}" ]]; then
    log_stage "variant carriers"
    for i in "${!PREFIXES[@]}"; do
        python3 "${SCRIPT_DIR}/variant_carriers.py"                          \
            --aggregate-prefix "${PREFIXES[i]}" --annotation "${ANNOTATION}" \
            "${source_args[@]}" -o "${OUT_PREFIXES[i]}${tag}"
    done
fi
if [[ "${SITE_FILTERS}" -eq 0 ]]; then
    log_stage "QC overview (before and after genotype QC)"
    for i in "${!PREFIXES[@]}"; do
        python3 "${SCRIPT_DIR}/qc_overview.py"                               \
            --aggregate-prefix "${PREFIXES[i]}"                              \
            --site-fail "${PREFIXES[i]}.aggregate_site_fail.tsv.gz"          \
            "${source_args[@]}" -o "${OUT_PREFIXES[i]}${tag}"
    done
fi
for f in "${WORKING_DIR}/${NAME}"*.tsv.gz; do
    MOVE_FROM+=("${f}")
    if [[ "${f}" == *_masked.tsv.gz ]]; then
        MOVE_TO+=("${MASKED_DIR}/$(basename "${f}")")
    else
        MOVE_TO+=("${OUTPUT}/$(basename "${f}")")
    fi
done
log_info "done: ${#MOVE_FROM[@]} files to ${OUTPUT} and ${MASKED_DIR}"
