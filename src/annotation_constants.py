#!/usr/bin/env python3
"""
var_annot settings and paths of the lipid gene annotation.

``annotation_files.py config`` writes the settings into
``config/annotation.toml`` on every run, so change them here, not in
the TOML. ``annotation_files.py paths`` gives annotate_variants.sh its
default paths. Adapted from rv_gen, without the condition filter and
groups: every ClinVar P/LP record of the panel genes is kept.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETTINGS


class AnnotationSettings:
    """Settings of the var_annot config.

    ClinVar alone runs without normalisation. VEP (PTV), AM and GoF need
    a reference FASTA (``normalise = true``).
    """

    # [project] label: the label column, so aou-aggregate's <run>.lipids.*
    LABEL: str = "lipids"
    # ClinVar: classification per condition (RCV), P/LP only
    CLASSIFICATION_COLUMN: str = "rcv_classification"
    PATHOGENIC_CLASSIFICATIONS: tuple[str, ...] = (
        "Pathogenic",
        "Likely pathogenic",
        "Pathogenic/Likely pathogenic",
    )
    # drop variants whose overall (aggregate) classification is one of these
    EXCLUDE_AGGREGATE_CLASSIFICATIONS: tuple[str, ...] = (
        "Uncertain significance",
        "Likely benign",
        "Benign",
        "Benign/Likely benign",
    )
    # 0 keeps every review status; stricter cuts are in the scope table
    MIN_REVIEW_STARS: int = 0
    RESTRICT_TO_GENE_LIST: bool = True
    # highest review status, never excluded; var_annot orders the rest
    REVIEW_STATUS_CORE: str = "reviewed by expert panel"
    # VEP: protein-truncating variants (set name = source label "PTV")
    VEP_FORMAT: str = "tsv"
    VEP_TRANSCRIPT: str = "canonical"
    VEP_KEEP_AF_AC: bool = False
    VEP_SETS: ClassVar[dict[str, dict[str, tuple[str, ...]]]] = {
        "PTV": {
            "consequences": (
                "stop_gained",
                "frameshift_variant",
                "splice_acceptor_variant",
                "splice_donor_variant",
            ),
            "lof": ("HC",),
        },
    }
    # AlphaMissense classes kept
    AM_CLASSES: tuple[str, ...] = ("likely_pathogenic",)
    # hand-picked CETP GoF sites appended after var_annot (``selected``)
    SELECTED_SOURCE: str = "SelectedGoF"
    # their alleles are not normalised by var_annot
    SELECTED_NORM_STATUS: str = "not_checked"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# PATHS


class ProjectPaths:
    """Annotation files, relative to the project root.

    The VEP extract is derived from UK Biobank VCFs: it stays in
    data/temp (not in git).
    """

    GENES: str = "data/raw/gene_list.txt"
    CLINVAR: str = "data/raw/clinvar_varannot_export.tsv.gz"
    VEP: str = "data/temp/vep_varannot_gene_csq.tsv.gz"
    CONFIG: str = "config/annotation.toml"
    # var_annot writes its side files next to this
    OUTPUT: str = "data/processed/lipid_varannot_variants.tsv.gz"
    # sites appended to OUTPUT by ``annotation_files.py selected``
    SELECTED: str = "data/raw/selected_variants.tsv"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
class Resources:
    """Machine-specific inputs (absolute paths).

    The ClinVar databases are on the Mac (clinvar step, local); the rest
    is on Snellius (vep and annotate steps).
    """

    _CLINVAR_DIR: Path = Path.home() / "Documents/work.nosync/data/clinvar"
    _SNELLIUS: str = "/projects/0/aus20644/data/resources"
    VCV_DB: str = str(_CLINVAR_DIR / "clinvar_vcv.db")
    RCV_DB: str = str(_CLINVAR_DIR / "clinvar_rcv.db")
    # VEP/LOFTEE-annotated UKB VCFs, chr{chrom}_merged_vep.vcf.gz
    VCF_DIR: str = "/gpfs/work2/0/aus20644/data/ukbiobank/genetics/b38/lof"
    AM: str = f"{_SNELLIUS}/annotations/AlphaMissense_hg38.sorted.tsv.bgz"
    GOF: str = f"{_SNELLIUS}/annotations/gofcards_hg38.tsv.bgz"
    REFERENCE: str = (
        f"{_SNELLIUS}/human_genome/b38/"
        "Homo_sapiens.GRCh38.dna.primary_assembly.fa.gz"
    )
    VEP_EXTRACT: str = str(
        Path.home() / "software/var_annot/scripts/vep_extract.sh"
    )
