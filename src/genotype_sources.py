#!/usr/bin/env python3
"""
Names of the per-variant sources and their genotype rows.

A per-variant source is ``SelectedGoF_<rsid>`` in the variant list
(``selected_variants.py`` in lipid_adem); aou-aggregate lower-cases it,
so its category is ``<GENE>_selectedgof_<rsid>``. As that category holds
one variant, its allele count is the genotype: a het row
(``<name>_het``, count 1) and a hom row (``<name>_hom``, count 2) follow
its carrier row. A project without selected variants has none of these
sources and every function returns `False` / `None` for its sets.

Plain Python. Identical in lipid_adem, rv_gen and arrhythmarvel.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

# source of the selected variants in the variant list
# (project_constants.VariantSource.SELECTED_GOF in lipid_adem)
SELECTED_SOURCE: str = "SelectedGoF"
# start of a per-variant source as aou-aggregate writes it (lower case)
GENOTYPE_PREFIX: str = f"{SELECTED_SOURCE.lower()}_"
# genotype rows of a per-variant category and their allele count
HET: str = "het"
HOM: str = "hom"
GENOTYPE_COUNTS: dict[str, int] = {HET: 1, HOM: 2}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def is_genotype_source(sources: str) -> bool:
    """Return whether a source set is one per-variant source.

    Parameters
    ----------
    sources : `str`
        A source set, e.g. ``"selectedgof_rs5882"`` or ``"am,ptv"``.

    Returns
    -------
    per_variant : `bool`
        True for a single source `GENOTYPE_PREFIX` + rsid (any case);
        False for ``selectedgof`` itself, a combined set, or a genotype
        row name (``..._het``, ``..._hom``).
    """
    key = sources.strip().lower()
    if "," in key or not key.startswith(GENOTYPE_PREFIX):
        return False
    if len(key) == len(GENOTYPE_PREFIX):
        return False
    return not any(key.endswith(f"_{g}") for g in GENOTYPE_COUNTS)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def split_genotype(sources: str) -> tuple[str, str] | None:
    """Split a genotype row name into its per-variant source and genotype.

    Parameters
    ----------
    sources : `str`
        E.g. ``"selectedgof_rs5882_het"``.

    Returns
    -------
    parts : `tuple` [`str`, `str`] or `None`
        ``("selectedgof_rs5882", "het")``; `None` when ``sources`` is not
        a per-variant source followed by ``_het`` or ``_hom``.
    """
    for genotype in GENOTYPE_COUNTS:
        suffix = f"_{genotype}"
        if sources.endswith(suffix):
            base = sources[: -len(suffix)]
            if is_genotype_source(base):
                return base, genotype
    return None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def genotype_label(name: str, genotype: str) -> str:
    """Return the row name of one genotype, e.g. ``CETP_..._rs5882_het``.

    Parameters
    ----------
    name : `str`
        Category or source set of the variant.
    genotype : `str`
        `HET` or `HOM`.

    Returns
    -------
    label : `str`
        ``<name>_<genotype>``.
    """
    return f"{name}_{genotype}"
