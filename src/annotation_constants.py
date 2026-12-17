#!/usr/bin/env python3
"""
var_annot settings of the lipid gene annotation.

``annotation_files.py config`` writes the settings into
``config/annotation.toml`` on every run, so change them here, not in
the TOML. Its paths are in project_constants.py. Adapted from rv_gen,
without the condition filter and groups: every ClinVar P/LP record of
the panel genes is kept.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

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
        "Conflicting classifications of pathogenicity",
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
