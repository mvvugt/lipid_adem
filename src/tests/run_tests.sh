#!/usr/bin/env bash
# Tests for submit_two_source.sh: dry run, missing index, end to end
# through a stub sbatch, and the plink overlap guard. Fixtures are
# written here with printf/awk; expected values are worked out by hand.
#
# Needs on PATH (or in BCFTOOLS_BIN / MARVEL_BIN): bcftools >= 1.17,
# bgzip, tabix, marvelous, python3 with marvel.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="${HERE}/../submit_two_source.sh"
REPO="$(cd "${HERE}/../../.." && pwd)"
SLURM_ARRAY="${REPO}/resources/workflows/slurm_array.sh"
PATH="${HERE}/bin:${BCFTOOLS_BIN:+${BCFTOOLS_BIN}:}${MARVEL_BIN:+${MARVEL_BIN}:}${PATH}"
export PATH
for tool in bcftools bgzip tabix marvelous python3; do
    if ! command -v "${tool}" > /dev/null 2>&1; then
        echo "[error] ${tool} not on PATH (see BCFTOOLS_BIN, MARVEL_BIN)" >&2
        exit 2
    fi
done
WORK="${HERE}/work"
rm -rf "${WORK}"
mkdir -p "${WORK}/tmp"
export TMPDIR="${WORK}/tmp"
N_FAIL=0
N_PASS=0


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Helpers

# -----------------------------------------------------------------------
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Record one check.
#
# Parameters
# ----------
#   $1 - name     : Check name.
#   $2 - expected : Expected value.
#   $3 - actual   : Actual value.
#
# Returns
# -------
#   0 always (failures are counted).
# -----------------------------------------------------------------------
check() {
    local name="${1:?}" expected="${2?}" actual="${3?}"
    if [[ "${expected}" == "${actual}" ]]; then
        N_PASS=$(( N_PASS + 1 ))
        echo "PASS ${name}"
    else
        N_FAIL=$(( N_FAIL + 1 ))
        echo "FAIL ${name}: expected [${expected}] got [${actual}]"
    fi
}
# -----------------------------------------------------------------------
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Print one column of a row of a gzipped TSV with a header.
#
# Parameters
# ----------
#   $1 - file   : .tsv.gz file.
#   $2 - keycol : Column name to match.
#   $3 - key    : Value to match (first matching row).
#   $4 - col    : Column to print.
#
# Returns
# -------
#   0 always; prints "MISSING" when there is no such row.
# -----------------------------------------------------------------------
cell() {
    gzip -dc "$1" | awk -F'\t' -v k="$2" -v v="$3" -v c="$4" '
        NR == 1 { for (i = 1; i <= NF; i++) h[$i] = i; next }
        $h[k] == v { print $h[c]; found = 1; exit }
        END { if (!found) print "MISSING" }'
}
# -----------------------------------------------------------------------
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Print the exposure of one sample and category from a long table.
#
# Parameters
# ----------
#   $1 - file     : <prefix>.exposures.tsv.gz.
#   $2 - id       : Sample ID.
#   $3 - category : Category.
#
# Returns
# -------
#   0 always; prints "MISSING" when there is no such row.
# -----------------------------------------------------------------------
exposure() {
    gzip -dc "$1" | awk -F'\t' -v s="$2" -v g="$3" '
        NR == 1 { for (i = 1; i <= NF; i++) h[$i] = i; next }
        $h["id"] == s && $h["category"] == g {
            e = $h["exposure"]; print (e == "NA" ? e : e + 0); found = 1
            exit }
        END { if (!found) print "MISSING" }'
}
# -----------------------------------------------------------------------
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Print the stub job IDs marked failed, sorted, space separated.
#
# Parameters
# ----------
#   None (reads SBATCH_STUB_DIR).
#
# Returns
# -------
#   0 always.
# -----------------------------------------------------------------------
failed_jobs() {
    find "${SBATCH_STUB_DIR}" -name '*.failed' -exec basename {} .failed \; \
        | sort -n | paste -sd' ' -
}
# -----------------------------------------------------------------------
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# bgzip and tabix-index a VCF text file (replaces it by .vcf.gz).
#
# Parameters
# ----------
#   $1 - vcf : Plain-text VCF path ending in .vcf.
#
# Returns
# -------
#   0 on success.
# -----------------------------------------------------------------------
pack_vcf() {
    bgzip -f "$1"
    tabix -f -p vcf "$1.gz"
}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Fixtures

D="${WORK}/data"
mkdir -p "${D}/vep"
# Reference: deterministic non-repetitive sequence; chr1:101-106 = GAAAAC
# so a one-A deletion left-aligns from 104 AA>A to 101 GA>G.
seq_of() {
    awk -v n="$1" -v s="$2" 'BEGIN { x = s; b = "ACGT"
        for (i = 0; i < n; i++) { x = (x * 1103515245 + 12345) % 2147483648
            printf "%s", substr(b, int(x / 65536) % 4 + 1, 1) } }'
}
SEQ1="$(seq_of 200 7)"
SEQ1="${SEQ1:0:100}GAAAAC${SEQ1:106}"
SEQ2="$(seq_of 100 11)"
printf '>chr1\n%s\n>chr2\n%s\n' "${SEQ1}" "${SEQ2}" > "${D}/ref.fa"
printf 'chr1\t200\t6\t200\t201\nchr2\t100\t213\t100\t101\n' > "${D}/ref.fa.fai"
ref1() { echo "${SEQ1:$(( $1 - 1 )):1}"; }
ref2() { echo "${SEQ2:$(( $1 - 1 )):1}"; }
alt() { echo "$1" | tr ACGT GATC; }
other() { echo "$1" | tr ACGT TGCA; }
R50="$(ref1 50)"; A50="$(alt "${R50}")"
R60="$(ref1 60)"; A60="$(alt "${R60}")"
R150="$(ref1 150)"; A150="$(alt "${R150}")"; X150="$(other "${R150}")"
R160="$(ref1 160)"; A160="$(alt "${R160}")"
R170="$(ref1 170)"; A170="$(alt "${R170}")"
R30="$(ref2 30)"; A30="$(alt "${R30}")"
# Variant list (normalised). GENEA/GENEB on chr 1 (plink), GENEC chr 2.
{
    printf 'chr\tpos\ta1\ta2\tgene\n'
    printf '1\t50\t%s\t%s\tGENEA\n' "${R50}" "${A50}"
    printf '1\t60\t%s\t%s\tGENEA\n' "${R60}" "${A60}"
    printf '1\t101\tGA\tG\tGENEA\n'
    printf '1\t150\t%s\t%s\tGENEB\n' "${R150}" "${A150}"
    printf '1\t160\t%s\t%s\tGENEB\n' "${R160}" "${A160}"
    printf '2\t30\t%s\t%s\tGENEC\n' "${R30}" "${A30}"
} > "${D}/variants.tsv"
HDR_PLINK='##fileformat=VCFv4.2
##contig=<ID=1,length=200>
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">'
COLS='#CHROM	POS	ID	REF	ALT	QUAL	FILTER	INFO	FORMAT'
ALL='S1	S2	S3	S4	S5	S6'
# plink gene A: 50 (S1 het), 60 stored swapped (S2 hom for listed ALT)
{
    printf '%s\n%s\t%s\n' "${HDR_PLINK}" "${COLS}" "${ALL}"
    printf '1\t50\t.\t%s\t%s\t.\t.\t.\tGT\t0/1\t0/0\t0/0\t0/0\t0/0\t0/0\n' \
        "${R50}" "${A50}"
    printf '1\t60\t.\t%s\t%s\t.\t.\t.\tGT\t1/1\t0/0\t1/1\t1/1\t1/1\t1/1\n' \
        "${A60}" "${R60}"
} > "${D}/geneA.vcf"
# plink gene B: 160 only (S4 het); 150 is not there -> VEP fallback
{
    printf '%s\n%s\t%s\n' "${HDR_PLINK}" "${COLS}" "${ALL}"
    printf '1\t160\t.\t%s\t%s\t.\t.\t.\tGT\t0/0\t0/0\t0/0\t0/1\t0/0\t0/0\n' \
        "${R160}" "${A160}"
} > "${D}/geneB.vcf"
pack_vcf "${D}/geneA.vcf"
pack_vcf "${D}/geneB.vcf"
printf '%s\n' "${D}/geneA.vcf.gz" "${D}/geneB.vcf.gz" > "${D}/plink_list.txt"
# VEP: subset S1-S3, chr-prefixed, INFO/CSQ and FORMAT/AD, not normalised
HDR_VEP='##fileformat=VCFv4.2
##contig=<ID=chr1,length=200>
##contig=<ID=chr2,length=100>
##INFO=<ID=CSQ,Number=.,Type=String,Description="VEP">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Depths">'
SUB='S1	S2	S3'
{
    printf '%s\n%s\t%s\n' "${HDR_VEP}" "${COLS}" "${SUB}"
    # 50 is also in plink: must not be read from VEP (S3 would be a carrier)
    printf 'chr1\t50\t.\t%s\t%s\t.\tPASS\tCSQ=x|y\tGT:AD\t0/0:9,0\t0/0:9,0\t0/1:5,4\n' \
        "${R50}" "${A50}"
    # right-shifted deletion of v 1:101 GA>G
    printf 'chr1\t104\t.\tAA\tA\t.\tPASS\tCSQ=x\tGT:AD\t0/1:5,4\t0/0:9,0\t0/0:9,0\n'
    # multiallelic: S2 carries the listed ALT, S3 only the other one
    printf 'chr1\t150\t.\t%s\t%s,%s\t.\tPASS\tCSQ=x,y\tGT:AD\t0/0:9,0,0\t0/1:5,4,0\t0/2:5,0,4\n' \
        "${R150}" "${A150}" "${X150}"
    printf 'chr1\t170\t.\t%s\t%s\t.\tPASS\tCSQ=z\tGT:AD\t1/1:0,9\t1/1:0,9\t1/1:0,9\n' \
        "${R170}" "${A170}"
} > "${D}/vep/chr1.vep.vcf"
{
    printf '%s\n%s\t%s\n' "${HDR_VEP}" "${COLS}" "${SUB}"
    printf 'chr2\t30\t.\t%s\t%s\t.\tPASS\tCSQ=q\tGT:AD\t0/0:9,0\t0/0:9,0\t0/1:5,4\n' \
        "${R30}" "${A30}"
} > "${D}/vep/chr2.vep.vcf"
pack_vcf "${D}/vep/chr1.vep.vcf"
pack_vcf "${D}/vep/chr2.vep.vcf"
printf 'id\ty\tage\n' > "${D}/pheno.tsv"
for i in 1 2 3 4 5 6; do
    printf 'S%s\t%s.5\t%s\n' "${i}" "$(( i * 3 % 7 ))" "$(( 40 + i ))" \
        >> "${D}/pheno.tsv"
done
cat > "${D}/config.toml" <<EOF
[input]
variants = "variants.tsv"
geno = []
phenotypes = "pheno.tsv"
covariates = "pheno.tsv"

[extract]
category_column = "gene"

[[tests]]
outcome = "y"
type = "continuous"
tests = ["OLS"]

[covariates.age]
columns = ["age"]

[options]
raise_on_error = false

[output]
prefix = "marvel"
EOF
COMMON=(-c "${D}/config.toml" -p "${D}/plink_list.txt"
    -P "${D}/vep/chr{chrom}.vep.vcf.gz" -R "${D}/ref.fa" -a "${SLURM_ARRAY}"
    -t "${TMPDIR}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# 1. Dry run: four sbatch calls, right arrays and dependencies

echo "== dry run"
OUT="${WORK}/dry"
rc=0
bash "${SCRIPT}" "${COMMON[@]}" -o "${OUT}" -D > "${WORK}/dry.log" 2>&1 \
    || rc=$?
check "dry run exit" 0 "${rc}"
calls="$(grep '^sbatch --parsable' "${WORK}/dry.log" || true)"
check "dry run: 4 sbatch calls" 4 "$(grep -c . <<< "${calls}")"
check "J1 plink array 1-2" 1 \
    "$(grep -c -- '--job-name=mv_plink --array=1-2%50' <<< "${calls}")"
check "J2 prep afterok J1, array 1-2" 1 \
    "$(grep -c -- '--array=1-2%50 --dependency=afterok:J1 .* -s vep_prep' \
        <<< "${calls}")"
check "J3 aftercorr J2" 1 \
    "$(grep -c -- '--dependency=aftercorr:J2 .*geno_vep.txt' <<< "${calls}")"
check "J4 final afterok J3" 1 \
    "$(grep -c -- '--dependency=afterok:J3 .*geno_all.txt -s final -n 4' \
        <<< "${calls}")"
check "chroms.txt" "1 2" "$(paste -sd' ' "${OUT}/two_source/chroms.txt")"
check "geno_all has 4 files" 4 \
    "$(grep -c . "${OUT}/two_source/geno_all.txt")"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# 2. Missing index: exit 2, nothing submitted

echo "== missing index"
mv "${D}/vep/chr2.vep.vcf.gz.tbi" "${D}/vep/chr2.tbi.bak"
rc=0
bash "${SCRIPT}" "${COMMON[@]}" -o "${WORK}/noindex" -D \
    > "${WORK}/noindex.log" 2>&1 || rc=$?
mv "${D}/vep/chr2.tbi.bak" "${D}/vep/chr2.vep.vcf.gz.tbi"
check "missing index exit 2" 2 "${rc}"
check "missing index: no sbatch" 0 \
    "$(grep -c '^sbatch' "${WORK}/noindex.log" || true)"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# 3. End to end through the stub sbatch

echo "== end to end"
# -n 1: joblib/loky workers need semaphores the local sandbox blocks
COMMON+=(-n 1)
OUT="${WORK}/e2e"
export SBATCH_STUB_DIR="${WORK}/stub_e2e"
rc=0
bash "${SCRIPT}" "${COMMON[@]}" -o "${OUT}" > "${WORK}/e2e.log" 2>&1 \
    || rc=$?
check "submit exit" 0 "${rc}"
check "no job failed" "" "$(failed_jobs)"
V="${OUT}/marvel.variants.tsv.gz"
E="${OUT}/marvel.exposures.tsv.gz"
check "aggregate wrote variants" yes "$([[ -f "${V}" ]] && echo yes)"
check "associate wrote results" yes \
    "$([[ -f "${OUT}/marvel.results.tsv.gz" ]] && echo yes)"
VEP1="${OUT}/two_source/vep/vep_chr1.vcf.gz"
check "vep_chr1 records: only fallback sites" \
    "chr1:101:GA:G chr1:150:${R150}:${A150}" \
    "$(bcftools query -f '%CHROM:%POS:%REF:%ALT\n' "${VEP1}" | paste -sd' ' -)"
check "vep_chr1 has no INFO/CSQ" 0 \
    "$(bcftools view -h "${VEP1}" | grep -c 'ID=CSQ' || true)"
check "vep_chr1 indexed" yes "$([[ -f "${VEP1}.tbi" ]] && echo yes)"
for v in "1:50:${R50}:${A50}=found=1" "1:60:${R60}:${A60}=swapped=1" \
    "1:101:GA:G=found=1" "1:150:${R150}:${A150}=found=1" \
    "1:160:${R160}:${A160}=found=1" "2:30:${R30}:${A30}=found=1"; do
    IFS='=' read -r id status n <<< "${v}"
    check "${id} status" "${status}" "$(cell "${V}" variant "${id}" status)"
    check "${id} n_carriers" "${n}" \
        "$(cell "${V}" variant "${id}" n_carriers)"
done
check "1:50 read from plink chunk geneA" found \
    "$(cell "${OUT}/geneA.variants.tsv.gz" variant "1:50:${R50}:${A50}" \
        status)"
check "1:50 not read from vep_chr1 chunk" not_found \
    "$(cell "${OUT}/vep_chr1.variants.tsv.gz" variant "1:50:${R50}:${A50}" \
        status)"
# GENEA: S1 (1:50 + 1:101), S2 (1:60 swapped); S5 misses 1/3 -> NA
check "GENEA S1" 1 "$(exposure "${E}" S1 GENEA)"
check "GENEA S2" 1 "$(exposure "${E}" S2 GENEA)"
check "GENEA S3" 0 "$(exposure "${E}" S3 GENEA)"
check "GENEA S5 (outside VEP subset)" NA "$(exposure "${E}" S5 GENEA)"
# GENEB: S2 listed ALT; S3 only the other ALT of the split record
check "GENEB S2" 1 "$(exposure "${E}" S2 GENEB)"
check "GENEB S3" 0 "$(exposure "${E}" S3 GENEB)"
# GENEC: VEP only
check "GENEC S3" 1 "$(exposure "${E}" S3 GENEC)"
check "GENEC S1" 0 "$(exposure "${E}" S1 GENEC)"
check "GENEC S6 (outside VEP subset)" NA "$(exposure "${E}" S6 GENEC)"
check "prep log reports mixed gene" 1 \
    "$(cat "${SBATCH_STUB_DIR}"/job_*_1.log \
        | grep -c 'GENEA: 2 plink, 1 vep fallback (mixed sources)' || true)"
# Rerun of prep is idempotent: same file, extraction skipped
bash "${SCRIPT}" "${COMMON[@]}" -o "${OUT}" > "${WORK}/e2e_rerun.log" 2>&1 \
    || true
check "rerun: no job failed" "" "$(failed_jobs)"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# 4. Overlap guard: a variant read by two plink gene VCFs stops J2

echo "== overlap guard"
cp "${D}/geneA.vcf.gz" "${D}/geneA_dup.vcf.gz"
cp "${D}/geneA.vcf.gz.tbi" "${D}/geneA_dup.vcf.gz.tbi"
printf '%s\n' "${D}/geneA.vcf.gz" "${D}/geneA_dup.vcf.gz" \
    > "${D}/plink_dup.txt"
OUT="${WORK}/dup"
export SBATCH_STUB_DIR="${WORK}/stub_dup"
rc=0
bash "${SCRIPT}" "${COMMON[@]}" -p "${D}/plink_dup.txt" -o "${OUT}" \
    > "${WORK}/dup.log" 2>&1 || rc=$?
check "overlap: submit exit" 0 "${rc}"
check "overlap: J2, J3, J4 failed/cancelled" "102 103 104" "$(failed_jobs)"
check "overlap: message (both prep tasks)" 2 \
    "$(cat "${SBATCH_STUB_DIR}"/job_102_*.log \
        | grep -c 'read by more than one plink gene VCF' || true)"
check "overlap: no aggregate output" no \
    "$([[ -f "${OUT}/marvel.variants.tsv.gz" ]] && echo yes || echo no)"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
echo "== ${N_PASS} passed, ${N_FAIL} failed"
(( N_FAIL == 0 ))
