"""Per-symbol conservation of lent capital between two accepted bases, by venue id.

Pure: no storage, no clock. Between the previous accepted basis P and this one C a
symbol may lend only what trades filled. A funding trade is an event: once read it stays.
A credit is state: a borrower can take and repay it between two reads, and the venue lists
the closed credit minutes later. So lending must be explained by trades, and a trade with
no lending to show for it is not an anomaly.

* lending: per credit key (the venue's (period, opening), else the credit id) the amount in
  C may not exceed the larger of what P had and what the trades of that key (same period,
  executed at that opening) filled. The excess is ``unexplained lending``. Keys never
  offset each other, a decrease (a loan ending or shrinking) is no anomaly, and a loan
  the venue replaces by credits of the same total keeps its key.
* fills: per offer id, what it filled in the interval: its remaining in P (its original
  amount when it is new) less its remaining in C or at its end; an offer known only by
  its trades filled what they say. Each fill is own or foreign (foreign only when nothing
  ties the offer to this bot, quarantine members included). A fill whose evidence
  disagrees with itself (a negative amount, an unknown end or original amount, or the
  funding trades of the observation) is a *conflict*.

A conflict, or unexplained lending above LEDGER_EPSILON, is ``unexplained_lending`` (a
halt). Otherwise it is ``foreign_lending`` when foreign offers filled more than the
epsilon (an alert, not a halt), else ``conserved``. No previous row for the symbol is a
``baseline``.

Fills no lending shows are recorded (a negative ``lent_unexplained`` on a conserved row),
never a halt: ADR 2026-09-28, amendment 2026-12-24. A total that falls is the NAV alert's.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

# Same tolerance as the reconcile divergence report.
LEDGER_EPSILON = Decimal("0.01")

type Conservation = Literal["baseline", "conserved", "foreign_lending", "unexplained_lending"]
CONSERVATION_VERDICTS: tuple[Conservation, ...] = (
    "baseline",
    "conserved",
    "foreign_lending",
    "unexplained_lending",
)


@dataclass(frozen=True, slots=True)
class OfferFill:
    """What one offer filled in the interval; ``conflict`` when its evidence disagrees."""

    filled: Decimal
    foreign: bool
    conflict: bool = False


@dataclass(frozen=True, slots=True)
class ConservationVerdict:
    """``lent_unexplained``: on ``unexplained_lending`` the lending no trade explains (0 when
    only a conflict tripped it); otherwise new lending less fills, negative when a fill's
    lending was not seen. ``foreign_executed`` is what foreign offers filled;
    ``fill_conflicts`` counts fills whose evidence disagrees. A baseline records nothing."""

    conservation: Conservation
    lent_unexplained: Decimal
    foreign_executed: Decimal
    fill_conflicts: int


@dataclass(frozen=True, slots=True)
class SymbolConservation:
    symbol: str
    conservation: Conservation
    lent_unexplained: Decimal
    foreign_executed: Decimal
    fill_conflicts: int


@dataclass(frozen=True, slots=True)
class AcceptedConservation:
    """The per-symbol verdicts the latest accepted basis of a scope stored."""

    basis_id: UUID
    query_id: UUID
    symbols: tuple[SymbolConservation, ...]


def new_lending(previous: Mapping[str, Decimal], current: Mapping[str, Decimal]) -> Decimal:
    """Sum of the increases per credit key; decreases and ended keys are ignored."""
    return sum(
        (max(Decimal(0), amount - previous.get(key, Decimal(0))) for key, amount in current.items()),
        Decimal(0),
    )


def unexplained_lending(
    previous: Mapping[str, Decimal],
    current: Mapping[str, Decimal],
    traded: Mapping[str, Decimal],
) -> Decimal:
    """Sum over credit keys of what exceeds both the previous amount and the key's trades."""
    zero = Decimal(0)
    return sum(
        (
            max(zero, amount - max(previous.get(key, zero), traded.get(key, zero)))
            for key, amount in current.items()
        ),
        zero,
    )


def conservation_verdict(
    previous: Mapping[str, Decimal] | None,
    current: Mapping[str, Decimal],
    traded: Mapping[str, Decimal],
    fills: Sequence[OfferFill],
    *,
    epsilon: Decimal = LEDGER_EPSILON,
) -> ConservationVerdict:
    """The verdict of ``current`` credits against ``previous``, the trades and the fills.

    ``previous`` is the symbol's credit amounts per key in the previous accepted
    basis, None when it had no row for the symbol (new currency, first basis): there
    is nothing to compare against. ``traded`` is the observation's traded amount per
    credit key.
    """
    if previous is None:
        return ConservationVerdict("baseline", Decimal(0), Decimal(0), 0)
    sound = [fill for fill in fills if not (fill.conflict or fill.filled < 0)]
    conflicts = len(fills) - len(sound)
    foreign = sum((fill.filled for fill in sound if fill.foreign), Decimal(0))
    excess = unexplained_lending(previous, current, traded)
    if conflicts or excess > epsilon:
        return ConservationVerdict("unexplained_lending", excess, foreign, conflicts)
    filled = sum((fill.filled for fill in sound), Decimal(0))
    difference = new_lending(previous, current) - filled
    if foreign > epsilon:
        return ConservationVerdict("foreign_lending", difference, foreign, 0)
    return ConservationVerdict("conserved", difference, foreign, 0)


__all__ = [
    "CONSERVATION_VERDICTS",
    "LEDGER_EPSILON",
    "AcceptedConservation",
    "Conservation",
    "ConservationVerdict",
    "OfferFill",
    "SymbolConservation",
    "conservation_verdict",
    "new_lending",
    "unexplained_lending",
]
