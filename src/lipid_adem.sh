#!/usr/bin/env bash


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# TODO update script to be runnable, include steps in USAGE and remove comment
# REFERENCE OUTLINE ONLY -- do not run end-to-end.
USAGE=$(cat <<EOF
====== mr_arrhythmia ======

Run the pipeline to associate genetic status of lipid-lowering drug target genes
with neurodegenerative outcomes.

USAGE: $(basename "$0") -r ROOT

EOF
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETUP

# constants next to this script (project_constants.sh): sets PROJECT_ROOT
# shellcheck disable=SC1091  # on PATH, resolved at runtime
. bh_constants.sh
bh_source_constants "$(dirname "${BASH_SOURCE[0]}")/project_constants.sh"
set -euo pipefail
readonly ROOT="${PROJECT_ROOT}"

# shellcheck source=/dev/null
. "${ROOT}"/src/functions.sh

# marvel 0.5.1 (aftermath b2a948d): worktree + env as in
# docs/marvel_migration_handoff.md, "Snellius to-do" step 1 (Res)
readonly MARVEL_ENV="${RES_MARVEL_ENV}"
readonly SLURM_ARRAY="${RES_SLURM_ARRAY}"
# extract chunks + the final (aggregate + associate) runs on them
readonly MARVEL_RUN="${DIR_MARVEL_RUN}"
# APOE diplotype runs (associate only, no chunks)
readonly MARVEL_APOE_RUN="${DIR_APOE_RUN}"
# one row per run, written by create_config.py:
# analysis, subset, stage (final|associate), prefix, config
readonly MARVEL_RUNS="${FILE_MARVEL_RUNS}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Submit the marvel runs of one analysis in MARVEL_RUNS.
#
# stage final: slurm_array.sh -s final on the extract chunks in
# MARVEL_RUN. stage associate: marvelous associate into MARVEL_APOE_RUN.
# Jobs of one stage share a job name and run one at a time
# (--dependency=singleton): they share an output dir, its
# aggregate/associate logs and the RUN_LOG.md script ID of slurm_array.sh
# (log_tools race, docs/log_tools_runlog_race_handoff.md).
#
# Parameters
# ----------
#   $1 - analysis : analysis column value (variant, burden, burden_fb,
#                   apoe).
#   $2 - cpus     : cores per job, also marvelous --n-jobs.
#   $3 - mem      : sbatch --mem, e.g. 16G.
#   $4 - walltime : sbatch --time, e.g. 04:00:00.
#
# Returns
# -------
#   0 on success, 1 on an unknown stage or no run of the analysis.
#
# Outputs
# -------
#   One SLURM job per run; logs in MARVEL_RUN/two_source/logs or
#   MARVEL_APOE_RUN/logs (mv_<stage>_<prefix>_<jobid>.log).
#
# Example
# -------
#   submit_marvel_runs burden 8 16G 04:00:00
# -----------------------------------------------------------------------
submit_marvel_runs() {
    local analysis="${1:?Error: analysis required}"
    local cpus="${2:?Error: cpus required}"
    local mem="${3:?Error: mem required}"
    local walltime="${4:?Error: walltime required}"
    local run_analysis subset stage prefix config log_dir
    local n_runs=0
    while IFS=$'\t' read -r run_analysis subset stage prefix config; do
        if [[ "${run_analysis}" != "${analysis}" ]]; then
            continue
        fi
        n_runs=$(( n_runs + 1 ))
        echo "[info] ${analysis} ${subset}: ${stage} ${config}"
        case "${stage}" in
            final)
                log_dir="${MARVEL_RUN}/two_source/logs"
                mkdir -p "${log_dir}"
                sbatch --partition=rome --cpus-per-task="${cpus}"          \
                    --mem="${mem}" --time="${walltime}"                    \
                    --job-name=mv_final --dependency=singleton             \
                    --output="${log_dir}/mv_final_${prefix}_%j.log"        \
                    --wrap "mamba run --no-capture-output -n ${MARVEL_ENV} \
                        ${SLURM_ARRAY} -c ${config} -o ${MARVEL_RUN} \
                        -g ${MARVEL_RUN}/two_source/geno_all.txt \
                        -s final -n ${cpus} -r ${ROOT}"
                ;;
            associate)
                log_dir="${MARVEL_APOE_RUN}/logs"
                mkdir -p "${log_dir}"
                sbatch --partition=rome --cpus-per-task="${cpus}"          \
                    --mem="${mem}" --time="${walltime}"                    \
                    --job-name=mv_associate --dependency=singleton         \
                    --output="${log_dir}/mv_associate_${prefix}_%j.log"    \
                    --wrap "mamba run --no-capture-output -n ${MARVEL_ENV} \
                        marvelous associate ${config} \
                        --outdir ${MARVEL_APOE_RUN} --n-jobs ${cpus}"
                ;;
            *)
                echo "[error] ${MARVEL_RUNS}: unknown stage ${stage}" >&2
                return 1
                ;;
        esac
    done < <(tail -n +2 "${MARVEL_RUNS}")
    if (( n_runs == 0 )); then
        echo "[error] ${MARVEL_RUNS}: no run of ${analysis}" >&2
        return 1
    fi
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# PHENOTYPES
# TODO add the commands that build the phenotype files here
# TODO move this to a UKB-specific file

# Files read (2026-10-26):
# - data/processed/lipids_full_pheno.tsv.gz: File.UKB_PHENO
#   (create_config.py, apoe_exposure.py, burden_exposure.py),
#   and the config/marvel TOMLs (config/marvel_config.toml is extract
#   only since 2026-12-18: no phenotypes)
# - data/processed/pheno_cov.tsv.gz: config/marvel_config_variant.toml
#   only. Same IDs (502166) and counts as cetp_marvel's pheno_cov.tsv.gz
#   (checked 2026-10-26); lipids_full_pheno.tsv.gz is it restricted to
#   469587 IDs (the IDs with genotypes). Burden and per-variant runs share
#   a run directory; kept as is, since marvel keeps only IDs in the
#   exposure file

# CHECK EVERY TIME a phenotype file is rebuilt or copied, or before a
# marvel run (gz md5 differs on gzip metadata alone, so compare the
# uncompressed content):
#   gzip -dc <file> | md5sum
#   validation/check_pheno.py <old file> <new file>   # IDs, n, cases
# - the files the configs read agree in IDs and outcome counts, and the
#   md5 of each is noted with the run
# - burden and per-variant results of one run have the same sample n
#   per outcome (e.g. LDL direct_i0); if not, point both tomls at
#   lipids_full_pheno.tsv.gz
# - check_pheno.py does not compare covariates (Sex, age, PCs); for
#   those diff the uncompressed files
# - cetp_marvel/data/processed/pheno_cov.tsv.gz: validation step 2
#   (old_pheno_cov.tsv.gz there = the 2026-02-06 version, A's input)

# Issues found with validation/check_pheno.py in cetp_marvel's
# pheno_cov.tsv.gz (2026-10-26); fix in the outcome build, then rebuild:
# - <outcome>_incident for the dementias: prevalent cases coded 0
#   (counted as controls); should be NA
# - ascvd_ii_incident misses ~11k cases: incident + prevalent = 63253, but
#   ascvd_ii = 74254 (02-06 file: 50644 + 21239 = 71883, consistent).
#   Likely the 2026-02-10 outcome update reached ascvd_ii but not the
#   incident column (censoring date or sources)
# - binary outcomes have no NAs any more (~15k were NA on 02-06): check
#   this is intended
# The analyses below use only the overall outcomes (ascvd_ii,
# *_dementia_{algo,combined}, lipids _i0), not _incident/_prevalent, so
# they are not affected. Checked 2026-10-26: lipids_full_pheno.tsv.gz
# (469587 IDs) is a subset of the current pheno_cov.tsv.gz (withdrawals +
# 02-10 outcomes in), has no _incident/_prevalent columns, and its counts
# equal the validation step 2 rerun. cetp_marvel's lipids_full_pheno copy
# (no lipid columns) is not read by any config.


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# VARIANT ANNOTATION

# [snellius] annotate variants for full project; clinvar and vep are skipped
# when their output exists (-f to redo), select adds the SelectedGoF sites
"${ROOT}"/src/annotate_variants.sh -v clinvar vep annotate select
# gnomAD frequencies of all annotated variants (needs internet)
RUNLOG_LOG_FILE="${DIR_LOGS}"/annotation_log.md                                \
    "${ROOT}"/src/annotate_variants.sh gnomad
# the list of every later step (File.ANALYSIS_VARIANTS): Sources.ANALYSE plus
# the SelectedGoF sites, ClinVar direction, optional Const.MAX_AF. After a
# change of ANALYSE or MAX_AF: rerun from here, without the extractions
run_mamba var_annot "${ROOT}"/src/analysis_variants.py


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CARRIER EXTRACTION

### All of Us

# variant list with a per-variant source per selected GoF site; GoF sites
# are left out of the other sources
run_mamba var_annot "${ROOT}"/src/selected_variants.py                         \
    --variants "${FILE_ANNOTATED}"                                             \
    --selected "${FILE_SELECTED_VARIANTS}" -o "${FILE_AOU_VARIANTS}" --force
# [workbench] carriers (reused for the same list and release) and the
# masked carrier tables (Const.AOU_SHARE_TABLES to tables/)
"${ROOT}"/src/extract_carriers_aou.sh -v
# [workbench] once, by hand: draft definitions, review them, save them as
# File.AOU_DEFS (the script never writes that file)
#   "${ROOT}"/src/aou_phenotypes.sh draft
# [workbench] outcomes, measurements and carrier counts per outcome
"${ROOT}"/src/aou_phenotypes.sh -v extract events


### UK Biobank

# [RAP, not tested: the RAP is closed] instead of the two steps below: marvel
# on the WES PLINK files of everyone, chunks in DIR_RAP_RUN/<run>
# (docs/rap_carrier_extraction.md); dx login and dx select first. The second
# call when the jobs are finished
#   "${ROOT}"/src/extract_carriers_ukb.sh -v variants
#   "${ROOT}"/src/extract_carriers_rap.sh -v upload submit
#   "${ROOT}"/src/extract_carriers_rap.sh -v download

# list full-sample vcf-files for some genes; exclude one of the chr1 genes
realpath "${ROOT}"/../cetp_marvel/data/temp/*plink*vcf.gz |
    grep -v PCSK9 > "${FILE_PLINK_GENE_VCFS}"

# [snellius] extraction list (File.EXTRACT_VARIANTS: Sources.EXTRACT and
# SelectedGoF sites of File.ANNOTATED, plus original forms) and the marvel
# extract jobs J1-J3 (submit_two_source.sh, config/marvel_config.toml) into
# DIR_MARVEL_RUN; -n prints the sbatch commands only. The association runs
# (submit_marvel_runs below) aggregate these chunks
"${ROOT}"/src/extract_carriers_ukb.sh -v variants extract
# [snellius] after J3: _orig check. Per chunk and status, the number of
# original-form rows (ID _orig); none found or swapped in any chunk -> the
# _orig rows can go (user decides)
sed 's|.*/||; s|\.vcf\.gz$||' "${DIR_MARVEL_RUN}"/two_source/geno_all.txt |
while IFS= read -r chunk; do
    gzip -dc "${DIR_MARVEL_RUN}/${chunk}.variants.tsv.gz" |
        awk -F'\t' -v c="${chunk}" '
            NR == 1 { for (i = 1; i <= NF; i++) col[$i] = i; next }
            $col["variant"] ~ /_orig[0-9]*$/ { n[$col["status"]]++ }
            END { for (s in n) print c, s, n[s] }'
done | awk '{ print; t[$2] += $3 } END { for (s in t) print "total", s, t[s] }'

# [snellius] new marvel TOMLs (config/marvel/<analysis>_<subset>.toml),
# MARVEL_RUNS and the per-variant list (File.MARVEL_VARIANTS);
# checks the stratum values in the phenotype file. The burden TOMLs read
# the mask lists of burden_exposure.py --mask-lists (UKB CARRIER BURDEN)
run_mamba biomed-api "${ROOT}"/src/create_config.py


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# APOE DIPLOTYPE
# Each diplotype vs all others; all samples and EUR (overall).

# [snellius] create exposure file with binary carrier column per diplotype
run_mamba biomed-api "${ROOT}"/src/apoe_exposure.py

# [snellius] marvelous associate per subset (input.exposures)
submit_marvel_runs apoe 4 16G 04:00:00

# [local] figure on the copies of MARVEL_APOE_RUN/lipid_apoe_*.results.tsv.gz
run_mamba plot-misc "${ROOT}"/src/apoe_genotype_forest.py


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# GWAS LOOKUPS

# [snellius] discover GWAS lookup studies, write job-array file
run_mamba biomed-api "${ROOT}"/src/gwas_cat_prep.py

# [snellius] download sumstats of GWAS catalog for the gene regions
TASKS="${FILE_TASKS}"
STEP=10
N_TASKS=$(( ($(wc -l < "${TASKS}") - 1 + STEP - 1) / STEP ))
TASK_LOGS="${DIR_FILTER_LOGS}"
mkdir -p "${TASK_LOGS}"

sbatch --array=1-"${N_TASKS}"%20 --partition=rome --cpus-per-task=1        \
    --mem=8G --time=04:00:00 --job-name=filter_gwas_cat                        \
    --output="${TASK_LOGS}"/%x_%A_%a.log                                       \
    --wrap "${ROOT}/src/filter_gwas_cat.sh ${TASKS} \${TMPDIR} ${STEP} \
        \$(( (SLURM_ARRAY_TASK_ID - 1) * ${STEP} + 1 ))"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# NON-AGGREGATED ANALYSES
# TODO AoU

# [snellius] marvel per-variant association (additive dosage) on the
# extract chunks; subsets all, all_apoe, eur
submit_marvel_runs variant 32 64G 12:00:00


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MERGE

# [snellius] merge GWAS Catalog, Open Targets gene-burden, and marvel_results.tsv
sbatch "${ROOT}"/src/merge_associations.sh -r "${ROOT}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# INTERMEDIATE MATCH

# [snellius] match GWAS lookups to the gene variant lists
run_mamba biomed-api "${ROOT}"/src/match_variants.py


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# UKB CARRIER BURDEN

# [snellius] long mask lists (mask = gene x variant set) for the burden
# TOMLs; sets: Sources.ANALYSE (variant_sets.py). _fb: without the Thomassen
# AD sites of matched_variants.tsv.gz. Needs File.ANALYSIS_VARIANTS and
# matched_variants.tsv.gz
sbatch --partition=rome --cpus-per-task=1 --mem=8G --time=04:00:00          \
    --job-name=burden_exposure --output="${DIR_SRC_LOGS}"/%x_%j.log            \
    --wrap "mamba run --no-capture-output -n prot_misc \
        python ${ROOT}/src/burden_exposure.py --mask-lists"

# [snellius] marvel burden (carrier of any site per mask) on the extract
# chunks; subsets all_apoe, eur; main and _fb
submit_marvel_runs burden 8 16G 04:00:00
submit_marvel_runs burden_fb 8 16G 04:00:00

# [snellius] after the all_apoe burden runs: per mask the listed and read
# sites, carriers and missing calls (results/output/
# burden_exposure_summary.tsv.gz, read by meta_analysis.py and
# figure_utils.py); streams <prefix>.exposures.tsv.gz in chunks
sbatch --partition=rome --cpus-per-task=1 --mem=8G --time=01:00:00          \
    --job-name=burden_summary --output="${DIR_SRC_LOGS}"/%x_%j.log             \
    --wrap "mamba run --no-capture-output -n prot_misc \
        python ${ROOT}/src/burden_exposure.py --summary"

# [local] UKB carrier counts per main burden mask from the burden summary
# (tables/ukb_carrier_counts.tsv; AoU: aou_ptv_am_carrier_counts.tsv)
run_mamba var_annot "${ROOT}"/src/ukb_carrier_counts.py
# [local] AoU + UKB carrier counts side by side per variant set
# (tables/aou_ukb_ptv_am_carrier_counts.tsv)
run_mamba var_annot "${ROOT}"/src/combine_carrier_counts.py

# [snellius] after the all_apoe burden runs and the per-variant extract:
# samples, cases, carriers and carrier / non-carrier cases per category
# (groups of Sources.ANALYSE + selected GoF, het/hom) and outcome
# (tables/ukb_carrier_events.tsv); streams <prefix>.exposures.tsv.gz
sbatch --partition=rome --cpus-per-task=1 --mem=8G --time=01:00:00          \
    --job-name=ukb_carrier_events --output="${DIR_SRC_LOGS}"/%x_%j.log         \
    --wrap "mamba run --no-capture-output -n prot_misc \
        python ${ROOT}/src/ukb_carrier_events.py"
# [local] UKB and AoU carriers x outcomes side by side; AoU: copy the masked
# Workbench <prefix>_counts.tsv of aou_carrier_events.py (aou_phenotypes.sh)
# to tables/aou_carrier_events.tsv first, and <prefix>_samples.tsv to
# tables/aou_carrier_events_samples.tsv (AoU WGS sample size; replaces
# CarrierOutcome.AOU_WGS_N_SAMPLES in combine_carrier_counts.py)
# (tables/carrier_outcome_overview.tsv)
run_mamba var_annot "${ROOT}"/src/carrier_outcome_overview.py
# [local] events and sample size per outcome: UKB, AoU, total
# (tables/outcome_totals.tsv)
run_mamba var_annot "${ROOT}"/src/outcome_totals.py

# [snellius] after all final runs of MARVEL_RUNS (per variant + burden):
# copy each <prefix>.results.tsv.gz to results/marvel/<prefix>_results.tsv.gz
# and list them in marvel_results.tsv; then rerun MERGE and INTERMEDIATE
# MATCH, so matched_variants.tsv.gz and matched_burden.tsv.gz hold both
run_mamba biomed-api "${ROOT}"/src/marvel_results_table.py --ancestry MULTI
# TODO script should be completely linear, here we go back (rerun merge and
# intermediate match), so please update


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# META-ANALYSIS

# [snellius] create variables for meta-analysis
THOMASSEN_STUDIES=(GCST90861026 GCST90861027 GCST90861029 GCST90861030)
FINNGEN_STUDIES=(F5_DEMENTIA_INCLAVO G6_ALZHEIMER F5_VASCDEM FTD I9_CVD_HARD)

# create names for UKB and AoU analyses
OUTCOMES=(
    {all_cause,alzheimers,vascular,frontotemporal}_dementia
    ascvd apoa apob hdl_c ldl_c tg
)
UKB_EUR_GROUPS=()
UKB_EUR_STUDIES=()
UKB_STUDIES=()
for outcome in "${OUTCOMES[@]}"; do
    UKB_EUR_GROUPS+=("marvel_ukb_EUR_${outcome}")
    for stratum in "" _e44 _e43 _e33 _e22_e32; do
        UKB_STUDIES+=("marvel_ukb_MULTI_${outcome}${stratum}")
        UKB_EUR_STUDIES+=("marvel_ukb_EUR_${outcome}${stratum}")
    done
done
# TODO AoU: marvel_aou_<EUR|MULTI>_<outcome>[_<stratum>] once its carrier
# burden is in matched_burden.tsv.gz (marvel_results_table.py has the
# cohort hard-coded as ukb)
AOU_EUR_STUDIES=()
AOU_STUDIES=()

# run per variant set of Sources.ANALYSE: name -> --variant-sources
SET_LINES="$(python3 "${ROOT}"/src/variant_sets.py)"
VARIANT_SETS=()
declare -A SET_SOURCES=()
while IFS=$'\t' read -r variant_set set_sources; do
    VARIANT_SETS+=("${variant_set}")
    SET_SOURCES["${variant_set}"]="${set_sources}"
done <<< "${SET_LINES}"
for variant_set in "${VARIANT_SETS[@]}"; do
    read -ra VARIANT_SOURCES <<< "${SET_SOURCES[${variant_set}]}"
    # [snellius] main: carrier burden per cohort
    run_mamba biomed-api "${ROOT}"/src/meta_analysis.py --ancestry EUR \
        --studies "${UKB_EUR_STUDIES[@]}" "${AOU_EUR_STUDIES[@]}" \
        --variant-sources "${VARIANT_SOURCES[@]}" --stratified \
        --label "cohort_burden_eur_${variant_set}" --ukb-burden
    # [snellius] main, combine ancestries
    run_mamba biomed-api "${ROOT}"/src/meta_analysis.py --ancestry MULTI \
        --studies "${UKB_STUDIES[@]}" "${AOU_STUDIES[@]}" \
        --variant-sources "${VARIANT_SOURCES[@]}" --stratified \
        --label "cohort_burden_multi_${variant_set}" --ukb-burden
    # [snellius] meta-analyse with Thomassen and FinnGen per-variant estimates;
    # variant priority (high to low): Thomassen -> FinnGen -> UKB (_fb mask)
    run_mamba biomed-api "${ROOT}"/src/meta_analysis.py --ancestry EUR \
        --studies "${THOMASSEN_STUDIES[@]}" "${UKB_EUR_STUDIES[@]}" \
        "${FINNGEN_STUDIES[@]}" \
        --variant-sources "${VARIANT_SOURCES[@]}" --stratified \
        --prefer-groups thomassen \
        --fallback-groups "${UKB_EUR_GROUPS[@]}" "${FINNGEN_STUDIES[@]}" \
        --label "pooled_eur_${variant_set}" --ukb-burden
done

# [snellius] CETP GoF variants one by one; flipped as GoF (lower function);
# variant priority as above: Thomassen holds UKB and FinnGen. The MULTI run
# also sees the EUR runs, so both UKB groups are fallback there
for ancestry in EUR MULTI; do
    FALLBACK_GROUPS=("${UKB_EUR_GROUPS[@]}" "${FINNGEN_STUDIES[@]}")
    if [[ "${ancestry}" == MULTI ]]; then
        FALLBACK_GROUPS+=("${UKB_EUR_GROUPS[@]/_EUR_/_MULTI_}")
    fi
    run_mamba biomed-api "${ROOT}"/src/meta_analysis.py \
        --ancestry "${ancestry}" --variant-sources SelectedGoF --stratified \
        --label "selected_gof_${ancestry,,}" --no-gene-burden \
        --prefer-groups thomassen --fallback-groups "${FALLBACK_GROUPS[@]}" \
        --require-expected-scale
done


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# FIGURES

# [local] figures of results/output/meta* and burden*. Figures in
# FigureNames.MAIN_FIGURES go to results/figures, the rest to sensitivity

# Only UKB: figure per controls/dementia; estimator per variant set
for panel in controls dementia; do
    run_mamba plot-misc "${ROOT}"/src/cohort_burden_forest.py --ancestry EUR   \
        --label cohort_burden_eur --panel "${panel}"
    run_mamba plot-misc "${ROOT}"/src/cohort_burden_forest.py                  \
        --ancestry MULTI --label cohort_burden_multi --panel "${panel}"
done

# Only UKB: figure per gene; estimator per variant set; binary and lipids
run_mamba plot-misc "${ROOT}"/src/variant_sets_forest.py --ancestry EUR        \
    --label cohort_burden_eur

# CETP UKB burden vs the FinnGen variants
run_mamba plot-misc "${ROOT}"/src/cetp_cohort_variants_forest.py

# Meta: figure per variant set; estimator per source; all binary outcomes
run_mamba plot-misc "${ROOT}"/src/sources_forest.py --ancestry EUR             \
    --label pooled_eur

# CETP GoF: figure per variant; estimator per source; binary and lipids
for ancestry in EUR MULTI; do
    run_mamba plot-misc "${ROOT}"/src/selected_variants_forest.py              \
        --ancestry "${ancestry}" --label "selected_gof_${ancestry,,}"
done

for variant_set in "${VARIANT_SETS[@]}"; do
    # scatter per variant set
    run_mamba plot-misc "${ROOT}"/src/ascvd_dementia_scatter.py                \
        --ancestry EUR --label "cohort_burden_eur_${variant_set}"
    # Only UKB: figure per outcome+variant set; estimator per apoe stratum
    run_mamba plot-misc "${ROOT}"/src/burden_apoe_forest.py --ancestry EUR     \
        --label "cohort_burden_eur_${variant_set}"
    # Meta: figure per variant set; estimator per outcome
    run_mamba plot-misc "${ROOT}"/src/pooled_forest.py --ancestry EUR          \
        --label "pooled_eur_${variant_set}"
done
