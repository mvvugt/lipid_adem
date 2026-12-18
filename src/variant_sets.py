#!/usr/bin/env python3
"""
Variant sets of the later steps, from `Sources.ANALYSE`.

The sets are the groups of `variant_sources.source_groups` (every source
and every combination, GoF never combined) under their names in
`Burden.VARIANT_SETS`: the UKB burden masks, meta-analysis labels and
figure names. Changing `Sources.ANALYSE` changes them everywhere.

Run as a script it prints one set per line for `src/lipid_adem.sh`: the
name, a tab, and its `meta_analysis.py --variant-sources` separated by
spaces.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

from project_constants import Burden
from variant_sources import (
    SourceError,
    analyse_sources,
    label_source,
    source_groups,
)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SETS

def active_sets() -> dict[str, tuple[str, ...]]:
    """Return the variant sets to analyse.

    Returns
    -------
    sets : `dict` [`str`, `tuple` [`str`, ...]]
        The part of `Burden.VARIANT_SETS` (set name -> source labels) in
        use, in its (plotting) order.

    Raises
    ------
    SourceError
        If `Sources` breaks a rule or a group has no name in
        `Burden.VARIANT_SETS`.
    """
    groups = {frozenset(g) for g in source_groups(analyse_sources())}
    sets = {
        name: labels for name, labels in Burden.VARIANT_SETS.items()
        if frozenset(map(label_source, labels)) in groups
    }
    if len(sets) != len(groups):
        raise SourceError(
            f"Burden.VARIANT_SETS names {len(sets)} of the {len(groups)} "
            "groups of Sources.ANALYSE"
        )
    return sets


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def main() -> None:
    """Print the variant sets and their sources."""
    for name, labels in active_sets().items():
        print(name, " ".join(labels), sep="\t")


if __name__ == "__main__":
    main()
