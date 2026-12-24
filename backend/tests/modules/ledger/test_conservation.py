"""The ledger's id-level conservation verdict (pure layer).

This replaces the legacy ``LedgerConservation`` offered-drop heuristic, which cannot tell a
cancel from a fill, so there is no differential test against it: the two are a documented
divergence (``ledger/conservation.py``), not a pair to keep equal case by case. The property test
below is what pins the rule instead.

Mutations (apply one at a time in ``modules/ledger/conservation.py``, run this file, revert):

a. let a repaid lending offset another (``max(zero, ...)`` dropped in ``unexplained_lending``):
   ``test_verdict_table`` (``loan_end_plus_unexplained_credit``), ``test_property_*``.
b. halt on a fill no lending shows (``abs(difference) > epsilon``): ``test_verdict_table``
   (``fill_without_credit``), ``test_property_*``.
b2. add P's amount and the trades instead of taking the larger: ``test_verdict_table``
   (``a_trade_the_previous_basis_knew_explains_no_growth``).
c. classify a foreign fill as own (``fill.foreign`` ignored): ``test_verdict_table``
   (``foreign_fill_is_an_alert``).
d. ignore a conflict (``conflicts`` dropped from the condition):
   ``test_verdict_table`` (``conflict_*``).
e. count a conflicting foreign fill as foreign (``conflict or filled < 0`` -> ``conflict and
   filled < 0`` in the foreign sum): ``test_verdict_table``
   (``conflicting_foreign_fill_is_not_foreign_executed``).
The id-level mutations (initial amount vs previous remaining, dropping terminal-history fills,
ignoring the trades/remaining disagreement) are in ``tests/integration/test_ledger_conservation.py``.
"""

from __future__ import annotations

import random
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from bfx_funding_bot.modules import ledger
from bfx_funding_bot.modules.execution.safety import protection
from bfx_funding_bot.modules.ledger.conservation import (
    CONSERVATION_VERDICTS,
    LEDGER_EPSILON,
    ConservationVerdict,
    OfferFill,
    conservation_verdict,
    new_lending,
    unexplained_lending,
)

D = Decimal


def own(amount: str, *, conflict: bool = False) -> OfferFill:
    return OfferFill(D(amount), False, conflict)


def foreign(amount: str, *, conflict: bool = False) -> OfferFill:
    return OfferFill(D(amount), True, conflict)


def credits(**amounts: str) -> dict[str, D]:
    return {key: D(value) for key, value in amounts.items()}


# name -> (previous, current, traded, fills, verdict, lent_unexplained, foreign_executed, conflicts)
NONE = credits()
CASES = {
    "no_previous_row": (None, credits(a="500"), NONE, [], "baseline", "0", "0", 0),
    "nothing_changed": (credits(a="200"), credits(a="200"), NONE, [], "conserved", "0", "0", 0),
    "loan_ended": (credits(a="200"), credits(a="50"), NONE, [], "conserved", "0", "0", 0),
    "every_loan_ended": (credits(a="200"), NONE, NONE, [], "conserved", "0", "0", 0),
    "own_fill_explains_new_credit": (
        credits(a="10"), credits(a="10", b="60"), credits(b="60"), [own("60")],
        "conserved", "0", "0", 0,
    ),
    "foreign_fill_is_an_alert": (
        NONE, credits(b="60"), credits(b="60"), [foreign("60")], "foreign_lending", "0", "60", 0,
    ),
    "cancel_is_not_lending": (
        credits(a="10"), credits(a="10"), NONE, [own("0")], "conserved", "0", "0", 0,
    ),
    "unexplained_credit": (NONE, credits(b="60"), NONE, [], "unexplained_lending", "60", "0", 0),
    "lending_above_its_trades": (
        NONE, credits(b="100"), credits(b="40"), [own("40")],
        "unexplained_lending", "60", "0", 0,
    ),
    # The trade is the evidence, not the offer: a fill without its trade explains nothing.
    "fill_without_its_trade": (
        NONE, credits(b="60"), NONE, [own("60")], "unexplained_lending", "60", "0", 0,
    ),
    "trade_of_another_lending": (
        NONE, credits(b="60"), credits(c="60"), [own("60")],
        "unexplained_lending", "60", "0", 0,
    ),
    # Lent and repaid between two reads (incidents 2026-12-12 and 2026-12-14): recorded, no halt.
    "fill_without_credit": (
        NONE, NONE, credits(b="60"), [own("60")], "conserved", "-60", "0", 0,
    ),
    "foreign_fill_without_credit": (
        NONE, NONE, credits(b="60"), [foreign("60")], "foreign_lending", "-60", "60", 0,
    ),
    "partly_repaid_before_it_was_seen": (
        NONE, credits(b="25"), credits(b="60"), [own("60")], "conserved", "-35", "0", 0,
    ),
    "unseen_lending_does_not_offset_an_unexplained_one": (
        NONE, credits(x="60"), credits(b="60"), [own("60")],
        "unexplained_lending", "60", "0", 0,
    ),
    "existing_lending_grows": (
        credits(a="100"), credits(a="150"), credits(b="50"), [own("50")],
        "unexplained_lending", "50", "0", 0,
    ),
    "a_trade_the_previous_basis_knew_explains_no_growth": (
        credits(a="100"), credits(a="150"), credits(a="100"), [],
        "unexplained_lending", "50", "0", 0,
    ),
    "a_listed_trade_of_an_older_fill_changes_nothing": (
        credits(a="100"), credits(a="100"), credits(a="100"), [], "conserved", "0", "0", 0,
    ),
    "seen_one_read_after_its_fill": (
        NONE, credits(b="60"), credits(b="60"), [], "conserved", "60", "0", 0,
    ),
    "loan_end_plus_unexplained_credit": (
        credits(a="100"), credits(b="70"), NONE, [], "unexplained_lending", "70", "0", 0,
    ),
    "cancel_and_loan_end_plus_unexplained_credit": (
        credits(a="100"), credits(b="70"), NONE, [own("0")],
        "unexplained_lending", "70", "0", 0,
    ),
    "loan_end_does_not_offset_lending_above_its_trades": (
        credits(a="100"), credits(a="40", b="60"), credits(b="30"), [own("30")],
        "unexplained_lending", "30", "0", 0,
    ),
    "split_under_different_keys_looks_new": (
        credits(a="100"), credits(a="40", b="60"), NONE, [],
        "unexplained_lending", "60", "0", 0,
    ),
    "same_key_split_is_not_new": (
        credits(k="100"), credits(k="100"), NONE, [], "conserved", "0", "0", 0,
    ),
    "conflict_alone": (
        NONE, NONE, NONE, [own("0", conflict=True)], "unexplained_lending", "0", "0", 1,
    ),
    "conflict_even_if_the_lending_is_explained": (
        NONE, credits(b="60"), credits(b="60"), [own("60"), own("0", conflict=True)],
        "unexplained_lending", "0", "0", 1,
    ),
    # A conflicting fill counts in neither sum, foreign or not (the verdict alone flags it).
    "conflicting_foreign_fill_is_not_foreign_executed": (
        NONE, NONE, NONE, [foreign("60", conflict=True)], "unexplained_lending", "0", "0", 1,
    ),
    "negative_fill_is_a_conflict": (
        NONE, NONE, NONE, [own("-5")], "unexplained_lending", "0", "0", 1,
    ),
    "epsilon_edge_is_conserved": (
        NONE, credits(b="0.01"), NONE, [], "conserved", "0.01", "0", 0,
    ),
    "epsilon_plus_one_is_unexplained": (
        NONE, credits(b="0.02"), NONE, [], "unexplained_lending", "0.02", "0", 0,
    ),
    "excess_adds_up_over_keys": (
        NONE, credits(b="0.01", c="0.01"), NONE, [], "unexplained_lending", "0.02", "0", 0,
    ),
    "foreign_dust_is_not_an_alert": (
        NONE, credits(b="0.01"), credits(b="0.01"), [foreign("0.01")],
        "conserved", "0", "0.01", 0,
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_verdict_table(name: str) -> None:
    previous, current, traded, fills, verdict, unexplained, foreign_executed, conflicts = CASES[name]
    found = conservation_verdict(previous, current, traded, fills)
    assert found == ConservationVerdict(
        verdict,  # type: ignore[arg-type]
        D(unexplained),
        D(foreign_executed),
        conflicts,
    ), found


def test_new_lending_counts_increases_only() -> None:
    assert new_lending(credits(a="100", b="5"), credits(a="30", b="9", c="2")) == D("6")


def test_unexplained_lending_takes_the_larger_allowance_per_key() -> None:
    found = unexplained_lending(
        credits(a="10", b="5"), credits(a="12", b="9", c="4"), credits(a="11", b="9")
    )
    assert found == D("5")  # a: 12 - 11, b: covered by its trades, c: nothing behind it


def test_the_epsilon_is_the_one_protection_uses() -> None:
    assert protection.LEDGER_EPSILON is LEDGER_EPSILON is ledger.LEDGER_EPSILON
    assert D("0.01") == LEDGER_EPSILON


def test_every_stored_verdict_is_named() -> None:
    assert set(CONSERVATION_VERDICTS) == {
        "baseline",
        "conserved",
        "foreign_lending",
        "unexplained_lending",
    }


# --- property: any sequence of id-level movements --------------------------------------------

_MOVES = ("fill_own", "fill_foreign", "cancel", "loan_end", "loan_shrink", "repaid_unseen")


def _world(rng: random.Random) -> dict[str, D]:
    return {f"p{i}": D(rng.randint(10, 500)) for i in range(rng.randint(0, 4))}


def _interval(
    rng: random.Random, before: dict[str, D]
) -> tuple[dict[str, D], dict[str, D], list[OfferFill], D, D]:
    """Random movements: credits after, trades, fills, their foreign part, and what was lent
    and repaid before anyone read it."""
    after = dict(before)
    traded: dict[str, D] = {}
    fills: list[OfferFill] = []
    foreign_part = unseen = D(0)
    for number, move in enumerate(rng.choices(_MOVES, k=rng.randint(0, 8))):
        if move in ("fill_own", "fill_foreign", "repaid_unseen"):
            amount = D(rng.randint(1, 300))
            is_foreign = move == "fill_foreign"
            fills.append(OfferFill(amount, is_foreign))
            traded[f"n{number}"] = amount
            foreign_part += amount if is_foreign else 0
            left = D(rng.randint(0, int(amount) - 1)) if move == "repaid_unseen" else amount
            unseen += amount - left
            if left:
                after[f"n{number}"] = left
        elif move == "cancel":
            fills.append(OfferFill(D(0), rng.random() < 0.5))
        elif move == "loan_end" and after.keys() & before.keys():
            after.pop(rng.choice(sorted(after.keys() & before.keys())))
        elif move == "loan_shrink" and after.keys() & before.keys():
            key = rng.choice(sorted(after.keys() & before.keys()))
            after[key] = max(D(0), after[key] - D(rng.randint(1, 50)))
    return after, traded, fills, foreign_part, unseen


# The generator draws from a Hypothesis-controlled Random, so a failure shrinks to the fewest
# and smallest movements; the example budget comes from the profile (tests/conftest.py).
@pytest.mark.property
@settings(deadline=None)
@given(st.randoms(note_method_calls=True, use_true_random=False))
def test_property_lending_with_its_trades_is_conserved_whatever_was_repaid(
        rng: random.Random) -> None:
    before = _world(rng)
    after, traded, fills, foreign_part, unseen = _interval(rng, before)
    verdict = conservation_verdict(before, after, traded, fills)
    assert verdict == ConservationVerdict(
        "foreign_lending" if foreign_part > LEDGER_EPSILON else "conserved",
        -unseen, foreign_part, 0)


@pytest.mark.property
@settings(deadline=None)
@given(st.randoms(note_method_calls=True, use_true_random=False))
def test_property_lending_no_trade_explains_is_caught_beside_anything(
        rng: random.Random) -> None:
    before = _world(rng) or {"p0": D(100)}
    after, traded, fills, _, _ = _interval(rng, before)
    injected = D(rng.choice(["0.05", "3", "250"]))
    # A lending from nowhere, or one that grew: whatever else moved, all of it is reported.
    key = rng.choice(["injected", *sorted(after)])
    held = max(before.get(key, D(0)), traded.get(key, D(0)))
    after[key] = held + injected
    verdict = conservation_verdict(before, after, traded, fills)
    assert (verdict.conservation, verdict.lent_unexplained) == ("unexplained_lending", injected)
