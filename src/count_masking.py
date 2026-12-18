#!/usr/bin/env python3
"""
Joint small-count masking with upper limits, for every AoU table of a run.

The tables of one run are linked: a total is the union of its genes, a
gene row the union of its variants, ``carriers = het + hom``, ``called =
pass + lost``, a source set holds the sets it contains. A count of 1-19
that is hidden in one table can then follow from shown values elsewhere.
`CountSystem` holds every count the tables show (`CountSystem.add`), the
counts no table shows but that follow from them (overlaps, differences:
`CountSystem.add_implicit`) and the linear relations between them.
`mask_counts` then decides which cells to hide and what to show instead:

1. Every shown count of 1-19 gets `PRIMARY_LABEL` (``<20``).
2. The caller's own rules (``seed``) hide more cells.
3. Bounds are computed from what is public only: shown values, ``1-19``
   for a `PRIMARY_LABEL` cell, ``>= 0`` for every other hidden cell and
   every implicit count. A hidden or implicit count of 1-19 whose lower
   and upper bound meet would be given away: the nearest shown cell in
   its relations is hidden too, and this repeats until nothing is pinned.
4. A hidden cell that is not `PRIMARY_LABEL` shows ``<L``, with ``L - 1``
   its public upper bound (``L`` is never 20, so ``<20`` always means
   1-19). That bound is built from shown values and the ``19`` of each
   `PRIMARY_LABEL` cell only, never from a hidden count, so it tells
   nothing the word "masked" would not. A hidden cell without a finite
   public bound shows `UNBOUNDED_LABEL`. Such a cell is 0 or >= 20 (else
   it would be `PRIMARY_LABEL`), and a reader can tell: the bounds use
   that too.

Bounds come from interval propagation over the relations; this is sound
(a bound is always true) but not complete (an integer programme can find
tighter ones). Plain Python, no pandas; copy next to the other AoU scripts
on Workbench. Identical in lipid_adem, rv_gen and arrhythmarvel.
"""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# IMPORTS

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# CONSTANTS

MIN_COUNT: int = 20  # AoU dissemination policy: no counts 1-19
PRIMARY_LABEL: str = f"<{MIN_COUNT}"
# a hidden cell without a finite public upper bound
UNBOUNDED_LABEL: str = "hidden"
# a frequency or statistic of a hidden count: not shown
NOT_SHOWN: str = "NA"
# propagation rounds; bounds stay true when it stops early
MAX_ROUNDS: int = 200
INF: float = math.inf
Key = Hashable


class MaskingError(Exception):
    """The counts or relations cannot be masked."""


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# SYSTEM


@dataclass
class Relation:
    """A linear relation ``sum(coef * count) == 0`` (or ``<= 0``).

    Attributes
    ----------
    terms : `dict` [`Key`, `int`]
        Count key -> integer coefficient.
    equal : `bool`
        True for ``== 0``, False for ``<= 0``.
    """

    terms: dict[Key, int]
    equal: bool


@dataclass
class CountSystem:
    """Counts of the tables of one run and the relations between them.

    Attributes
    ----------
    values : `dict` [`Key`, `int`]
        Counts shown in a table, by key (a key names one count; the
        same count in two tables has one key).
    implicit : `dict` [`Key`, `int`]
        Counts that follow from the tables but are in none (>= 0).
    relations : `list` [`Relation`]
        Linear relations between the counts.
    """

    values: dict[Key, int] = field(default_factory=dict)
    implicit: dict[Key, int] = field(default_factory=dict)
    relations: list[Relation] = field(default_factory=list)

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def add(self, key: Key, value: int) -> None:
        """Add a shown count; the same key twice must hold the same value.

        Parameters
        ----------
        key : `Key`
            Name of the count.
        value : `int`
            The raw count (>= 0).

        Raises
        ------
        MaskingError
            If the value is negative or differs from an earlier one.
        """
        _check_value(key, value)
        if key in self.values and self.values[key] != int(value):
            raise MaskingError(
                f"{key!r}: two values ({self.values[key]}, {value})"
            )
        self.values[key] = int(value)

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def add_implicit(self, key: Key, value: int) -> None:
        """Add a count no table shows (e.g. people in two genes).

        Parameters
        ----------
        key : `Key`
            Name of the count; must not be a shown count.
        value : `int`
            The raw count (>= 0).

        Raises
        ------
        MaskingError
            If the value is negative or the key is a shown count.
        """
        _check_value(key, value)
        if key in self.values:
            raise MaskingError(f"{key!r} is a shown count")
        self.implicit[key] = int(value)

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def value(self, key: Key) -> int:
        """Return the raw value of a shown or implicit count."""
        if key in self.values:
            return self.values[key]
        return self.implicit[key]

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def relate(self, terms: dict[Key, int], equal: bool = True) -> None:
        """Add ``sum(coef * count) == 0`` (or ``<= 0``); it must hold.

        Parameters
        ----------
        terms : `dict` [`Key`, `int`]
            Count key -> coefficient; every key must be added already.
        equal : `bool`, optional, default: `True`
            False for ``<= 0``.

        Raises
        ------
        MaskingError
            If a key is unknown or the raw values break the relation.
        """
        terms = {k: int(c) for k, c in terms.items() if c != 0}
        unknown = [k for k in terms if k not in self.values
                   and k not in self.implicit]
        if unknown:
            raise MaskingError(f"unknown count(s): {unknown!r}")
        total = sum(c * self.value(k) for k, c in terms.items())
        if total > 0 or (equal and total != 0):
            raise MaskingError(f"relation does not hold: {terms!r}")
        if terms:
            self.relations.append(Relation(terms, equal))

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def sum_of(self, total: Key, parts: Iterable[Key]) -> None:
        """Add ``total == sum(parts)`` (each part counted once).

        Parameters
        ----------
        total : `Key`
            The total count.
        parts : `Iterable` [`Key`]
            Its disjoint parts.
        """
        terms: dict[Key, int] = {total: 1}
        for part in parts:
            terms[part] = terms.get(part, 0) - 1
        self.relate(terms)

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def at_most(self, small: Key, big: Key) -> None:
        """Add ``small <= big``."""
        if small != big:
            self.relate({small: 1, big: -1}, equal=False)

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def union_of(self, union: Key, parts: Iterable[Key], extra: Key) -> None:
        """Add ``union = sum(parts) - extra`` and ``part <= union``.

        Parameters
        ----------
        union : `Key`
            People in at least one part.
        parts : `Iterable` [`Key`]
            The (overlapping) parts.
        extra : `Key`
            New implicit count: the people counted more than once in
            ``sum(parts)`` (added here from the raw values).
        """
        parts = list(dict.fromkeys(parts))
        surplus = sum(self.value(p) for p in parts) - self.value(union)
        self.add_implicit(extra, surplus)
        terms: dict[Key, int] = {union: 1, extra: 1}
        for part in parts:
            terms[part] = terms.get(part, 0) - 1
        self.relate(terms)
        for part in parts:
            self.at_most(part, union)

    # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    def contains(self, big: Key, small: Key, extra: Key) -> None:
        """Add ``big = small + extra`` (``small`` is a subset of ``big``).

        Parameters
        ----------
        big, small : `Key`
            Counts of a set and of a subset of the same people.
        extra : `Key`
            New implicit count: people in ``big`` only.
        """
        self.add_implicit(extra, self.value(big) - self.value(small))
        self.relate({big: 1, small: -1, extra: -1})


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _check_value(key: Key, value: int) -> None:
    """Raise `MaskingError` if a count is not a non-negative integer."""
    if int(value) != value or value < 0:
        raise MaskingError(f"{key!r}: not a count: {value!r}")


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# BOUNDS


def is_small(value: int, min_count: int = MIN_COUNT) -> bool:
    """Return whether a count must be hidden (1 to ``min_count - 1``)."""
    return 0 < value < min_count


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def public_bounds(
    system: CountSystem, hidden: dict[Key, str], min_count: int = MIN_COUNT
) -> dict[Key, tuple[float, float]]:
    """Bounds of every count from what the masked tables give away.

    Parameters
    ----------
    system : `CountSystem`
        Counts and relations.
    hidden : `dict` [`Key`, `str`]
        Hidden shown-count keys -> label (`primary_label` means 1 to
        ``min_count - 1``).
    min_count : `int`, optional, default: `MIN_COUNT`
        Smallest count that may be shown.

    Returns
    -------
    bounds : `dict` [`Key`, `tuple` [`float`, `float`]]
        Count key -> (lower, upper); `INF` for no upper bound. Uses only
        shown values, 1-19 for `PRIMARY_LABEL` and >= 0 for the rest.
    """
    bounds: dict[Key, list[float]] = {}
    primary = primary_label(min_count)
    gapped = {k for k, label in hidden.items() if label != primary}
    for key, value in system.values.items():
        if key not in hidden:
            bounds[key] = [value, value]
        elif hidden[key] == primary:
            bounds[key] = [1, min_count - 1]
        else:
            bounds[key] = [0, INF]
    for key in system.implicit:
        bounds[key] = [0, INF]
    _propagate(bounds, system.relations, gapped, min_count)
    return {k: (b[0], b[1]) for k, b in bounds.items()}


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _propagate(
    bounds: dict[Key, list[float]],
    relations: list[Relation],
    gapped: set[Key],
    min_count: int = MIN_COUNT,
) -> None:
    """Tighten integer bounds in place until nothing changes.

    Parameters
    ----------
    bounds : `dict` [`Key`, `list` [`float`]]
        Key -> [lower, upper], changed in place.
    relations : `list` [`Relation`]
        The relations; each is used for every one of its counts.
    gapped : `set` [`Key`]
        Counts known to be 0 or >= ``min_count``.
    min_count : `int`, optional, default: `MIN_COUNT`
        Smallest count that may be shown.

    Notes
    -----
    For ``sum(c * x) <= 0``: ``c_k x_k <= -min(rest)``; for ``== 0`` also
    ``c_k x_k >= -max(rest)``. Stops after `MAX_ROUNDS` rounds.
    """
    for _ in range(MAX_ROUNDS):
        changed = False
        for rel in relations:
            lows = {k: min(c * bounds[k][0], c * bounds[k][1])
                    for k, c in rel.terms.items()}
            highs = {k: max(c * bounds[k][0], c * bounds[k][1])
                     for k, c in rel.terms.items()}
            low_sum, low_inf = _finite_sum(lows.values(), -INF)
            high_sum, high_inf = _finite_sum(highs.values(), INF)
            for key, coef in rel.terms.items():
                rest_low = _rest(low_sum, low_inf, lows[key], -INF)
                rest_high = _rest(high_sum, high_inf, highs[key], INF)
                if _tighten(bounds[key], coef, -rest_low, upper=True):
                    changed = True
                if rel.equal and _tighten(
                    bounds[key], coef, -rest_high, upper=False
                ):
                    changed = True
        for key in gapped:
            if _skip_gap(bounds[key], min_count):
                changed = True
        if not changed:
            return


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _skip_gap(bound: list[float], min_count: int = MIN_COUNT) -> bool:
    """Move [lower, upper] of a count that is 0 or >= 20 off 1-19."""
    changed = False
    if 0 < bound[0] < min_count:
        bound[0] = min_count
        changed = True
    if 0 < bound[1] < min_count:
        bound[1] = 0
        changed = True
    if bound[0] > bound[1]:
        raise MaskingError(f"contradicting bounds {bound!r}")
    return changed


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _finite_sum(values: Iterable[float], inf: float) -> tuple[float, int]:
    """Sum the finite values and count the ones equal to ``inf``."""
    total = 0.0
    count = 0
    for value in values:
        if value == inf:
            count += 1
        else:
            total += value
    return total, count


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _rest(total: float, n_inf: int, own: float, inf: float) -> float:
    """Sum of the other terms: ``inf`` if another term is infinite."""
    if own == inf:
        return inf if n_inf > 1 else total
    return inf if n_inf > 0 else total - own


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _tighten(
    bound: list[float], coef: int, limit: float, upper: bool
) -> bool:
    """Apply ``coef * x <= limit`` (``upper``) or ``>= limit`` to ``x``.

    Parameters
    ----------
    bound : `list` [`float`]
        [lower, upper] of ``x``, changed in place.
    coef : `int`
        Non-zero coefficient of ``x``.
    limit : `float`
        Right-hand side; infinite means no information.
    upper : `bool`
        True for ``<=``, False for ``>=``.

    Returns
    -------
    changed : `bool`
        Whether a bound moved.

    Raises
    ------
    MaskingError
        If the bounds cross (the relations contradict each other).
    """
    if math.isinf(limit):
        return False
    value = limit / coef
    # dividing by a negative coefficient flips the inequality
    gives_upper = upper == (coef > 0)
    changed = False
    if gives_upper:
        new = math.floor(value + 1e-9)
        if new < bound[1]:
            bound[1] = new
            changed = True
    else:
        new = math.ceil(value - 1e-9)
        if new > bound[0]:
            bound[0] = new
            changed = True
    if bound[0] > bound[1]:
        raise MaskingError(f"contradicting bounds {bound!r}")
    return changed


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# MASKING


def pinned_counts(
    system: CountSystem,
    hidden: dict[Key, str],
    bounds: dict[Key, tuple[float, float]],
    min_count: int = MIN_COUNT,
) -> list[Key]:
    """Hidden or implicit counts of 1-19 whose public bounds meet.

    Parameters
    ----------
    system : `CountSystem`
        Counts and relations.
    hidden : `dict` [`Key`, `str`]
        Hidden shown-count keys -> label.
    bounds : `dict` [`Key`, `tuple` [`float`, `float`]]
        Output of `public_bounds`.
    min_count : `int`, optional, default: `MIN_COUNT`
        Smallest count that may be shown.

    Returns
    -------
    keys : `list` [`Key`]
        The counts a reader could work out, in system order.
    """
    keys = [*hidden, *system.implicit]
    return [
        k for k in keys
        if is_small(system.value(k), min_count)
        and bounds[k][0] == bounds[k][1]
    ]


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _cell_to_hide(
    system: CountSystem,
    hidden: dict[Key, str],
    start: Key,
    by_key: dict[Key, list[Relation]],
    keep: frozenset[Key] = frozenset(),
) -> Key | None:
    """Nearest shown count in the relations around a pinned count.

    Parameters
    ----------
    system : `CountSystem`
        Counts and relations.
    hidden : `dict` [`Key`, `str`]
        Hidden shown-count keys.
    start : `Key`
        The pinned count.
    by_key : `dict` [`Key`, `list` [`Relation`]]
        Relations per count key.
    keep : `frozenset` [`Key`], optional, default: ``frozenset()``
        Shown counts to hide only when nothing else can be hidden (e.g.
        the population size).

    Returns
    -------
    key : `Key` or `None`
        Of the shown counts (not in ``keep``) in the first ring of
        relations that has any, the largest (ties: first added); else
        the same among ``keep``; `None` if no relation reaches a shown
        count.
    """
    for allowed in (lambda k: k not in keep, lambda k: True):
        key = _nearest(system, hidden, start, by_key, allowed)
        if key is not None:
            return key
    return None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def _nearest(
    system: CountSystem,
    hidden: dict[Key, str],
    start: Key,
    by_key: dict[Key, list[Relation]],
    allowed: Callable[[Key], bool],
) -> Key | None:
    """Largest allowed shown count in the nearest ring (`_cell_to_hide`)."""
    order = {k: i for i, k in enumerate(system.values)}
    seen = {start}
    ring = [start]
    while ring:
        nxt: list[Key] = []
        shown: set[Key] = set()
        for key in ring:
            for rel in by_key.get(key, []):
                for other in rel.terms:
                    if other in seen:
                        continue
                    seen.add(other)
                    nxt.append(other)
                    if (other in system.values and other not in hidden
                            and allowed(other)):
                        shown.add(other)
        if shown:
            return max(shown, key=lambda k: (system.values[k], -order[k]))
        ring = nxt
    return None


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def primary_label(min_count: int = MIN_COUNT) -> str:
    """Label of a count of 1 to ``min_count - 1``, e.g. ``<20``."""
    return f"<{min_count}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def limit_label(upper: float, min_count: int = MIN_COUNT) -> str:
    """Label of a hidden count with public upper bound ``upper``.

    Parameters
    ----------
    upper : `float`
        Public upper bound (`INF`: none).
    min_count : `int`, optional, default: `MIN_COUNT`
        Smallest count that may be shown.

    Returns
    -------
    label : `str`
        ``"<{upper + 1}"``, but ``<21`` for an upper bound of 19, so
        `PRIMARY_LABEL` only ever means 1-19; `UNBOUNDED_LABEL` for
        `INF`.
    """
    if math.isinf(upper):
        return UNBOUNDED_LABEL
    limit = int(upper) + 1
    return f"<{min_count + 1}" if limit == min_count else f"<{limit}"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def mask_counts(
    system: CountSystem,
    seed: Iterable[Key] = (),
    min_count: int = MIN_COUNT,
    keep: Iterable[Key] = (),
) -> dict[Key, str]:
    """Decide which shown counts to hide and the label of each.

    Parameters
    ----------
    system : `CountSystem`
        Every count of the run's tables and their relations.
    seed : `Iterable` [`Key`], optional, default: ``()``
        Shown counts the caller's own rules hide.
    min_count : `int`, optional, default: `MIN_COUNT`
        Smallest count that may be shown (the AoU policy: 20).
    keep : `Iterable` [`Key`], optional, default: ``()``
        Shown counts hidden to protect another only as a last resort.

    Returns
    -------
    labels : `dict` [`Key`, `str`]
        Hidden count key -> `PRIMARY_LABEL`, ``"<L"`` (`limit_label`) or
        `UNBOUNDED_LABEL`. Keys not listed are shown as they are.

    Raises
    ------
    MaskingError
        If a seed key is unknown, or a pinned count cannot be protected
        (no shown count left in its relations).
    """
    primary = primary_label(min_count)
    hidden: dict[Key, str] = {
        k: primary for k, v in system.values.items()
        if is_small(v, min_count)
    }
    for key in seed:
        if key not in system.values:
            raise MaskingError(f"seed {key!r} is not a shown count")
        hidden.setdefault(key, "")
    by_key: dict[Key, list[Relation]] = {}
    for rel in system.relations:
        for key in rel.terms:
            by_key.setdefault(key, []).append(rel)
    while True:
        bounds = public_bounds(system, hidden, min_count)
        pinned = pinned_counts(system, hidden, bounds, min_count)
        if not pinned:
            break
        new = set()
        for key in pinned:
            target = _cell_to_hide(system, hidden, key, by_key,
                                   frozenset(keep))
            if target is None:
                raise MaskingError(f"cannot protect {key!r}")
            new.add(target)
        for key in new:
            hidden[key] = ""
    return {
        k: label if label == primary else limit_label(bounds[k][1],
                                                      min_count)
        for k, label in hidden.items()
    }
