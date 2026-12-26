from decimal import Decimal
from uuid import uuid4

import pytest

from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel
from bfx_funding_bot.modules.execution.contracts import BlockedExecution, BlockReason
from bfx_funding_bot.modules.execution.deployment.period_pricing import (
    PeriodPricer,
    PriceBranch,
    PriceDecision,
)
from bfx_funding_bot.modules.market import MarketSnapshot
from bfx_funding_bot.modules.strategy import DecisionOutcome, DecisionPayload


def _decision(
    *,
    symbol: str = "fUST",
    offer_rate: str = "0.00020",
    offer_amount_usdt: str = "100",
    offer_duration_days: int = 14,
) -> DecisionPayload:
    return DecisionPayload(
        decision_outcome=DecisionOutcome.POST,
        signal_correlation_id=uuid4(),
        offer_rate=float(offer_rate),
        offer_amount_usdt=float(offer_amount_usdt),
        offer_duration_days=offer_duration_days,
        symbol=symbol,
    )


def _snapshot(
    *levels: FundingBookLevel,
    symbol: str = "fUST",
    sequence_valid: bool = True,
    checksum_valid: bool = True,
) -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id="book-1",
        symbol=symbol,
        bids=tuple(level for level in levels if level.amount < 0),
        asks=tuple(level for level in levels if level.amount > 0),
        captured_at_ms=1_000,
        received_at_ms=1_000,
        source="ws",
        sequence_valid=sequence_valid,
        checksum_valid=checksum_valid,
        sequence=2,
    )


def _level(*, rate: float, amount: float, period: int) -> FundingBookLevel:
    return FundingBookLevel(rate=rate, period=period, count=1, amount=amount)


def _pricer() -> PeriodPricer:
    return PeriodPricer(tick=Decimal("0.00000001"))


def test_missing_exact_period_returns_period_not_found() -> None:
    candidate = _decision(offer_duration_days=14)

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.00021, amount=500, period=7)),
    )

    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.PERIOD_NOT_FOUND
    assert result.candidate is candidate


def test_other_symbol_snapshot_is_rejected_with_expected_and_actual_symbols() -> None:
    candidate = _decision(symbol="fUST")

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(
            _level(rate=0.00021, amount=-100, period=14), symbol="fUSD",
        ),
    )

    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.BOOK_STALE
    assert result.failed_dependency == "market_snapshot_symbol"
    assert result.evidence["expected_symbol"] == "fUST"
    assert result.evidence["actual_symbol"] == "fUSD"


def test_invalid_sequence_snapshot_is_rejected_before_pricing() -> None:
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(
            _level(rate=0.00021, amount=-100, period=14), sequence_valid=False,
        ),
    )

    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.BOOK_SEQUENCE_INVALID
    assert result.failed_dependency == "market_snapshot"


def test_invalid_checksum_snapshot_is_rejected_before_pricing() -> None:
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(
            _level(rate=0.00021, amount=-100, period=14), checksum_valid=False,
        ),
    )

    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.BOOK_CHECKSUM_INVALID
    assert result.failed_dependency == "market_snapshot"


def test_exact_period_bid_with_sufficient_depth_keeps_signal_rate_as_taker() -> None:
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.00021, amount=-100, period=14)),
    )

    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00020")
    assert result.branch is PriceBranch.TAKER


def test_exact_period_ask_is_undercut_when_competitive_rate_is_above_signal() -> None:
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.00023, amount=100, period=14)),
    )

    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00022999")
    assert result.branch is PriceBranch.UNDERCUT


def test_exact_period_ask_raises_when_competitive_rate_is_below_signal() -> None:
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.00019, amount=100, period=14)),
    )

    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00018999")
    assert result.branch is PriceBranch.RAISE


def test_exact_period_ask_far_below_signal_is_still_followed() -> None:
    # The book is the market. An hourly signal rate 20% above it is stale, and an
    # offer left there cannot fill; the lower bound on the rate is the lending
    # envelope's floor, checked at submission, not the signal.
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.00016, amount=100, period=14)),
    )

    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00015999")
    assert result.branch is PriceBranch.RAISE
    assert "signal_floor" not in result.evidence


def test_offer_follows_a_book_at_less_than_half_the_hourly_signal() -> None:
    # 2026-11-21 16:51 UTC, fUST 2-day: the hourly signal was 0.00029645 while the
    # lowest ask stood at 0.0001334. Three offers went out at the signal rate, 2.2x
    # the market, and rested unfilled.
    candidate = _decision(offer_rate=Decimal("0.00029645"), offer_duration_days=2)

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.0001334, amount=5000, period=2)),
    )

    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00013339")
    assert result.branch is PriceBranch.RAISE


def test_exact_period_requires_ask_depth_after_bid_cannot_take() -> None:
    candidate = _decision()

    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(
            _level(rate=0.00019, amount=-100, period=14),
            _level(rate=0.00023, amount=99, period=14),
        ),
    )

    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.INSUFFICIENT_PERIOD_DEPTH


def test_an_ask_that_cannot_be_undercut_by_a_positive_rate_is_not_followed() -> None:
    candidate = _decision()

    zero = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.0, amount=100, period=14),
                           _level(rate=0.00000001, amount=100, period=14)),
    )
    assert isinstance(zero, BlockedExecution)
    assert zero.reason is BlockReason.INSUFFICIENT_PERIOD_DEPTH

    # A real ask behind the degenerate ones is the one to follow.
    result = _pricer().price(
        candidate=candidate,
        snapshot=_snapshot(_level(rate=0.0, amount=100, period=14),
                           _level(rate=0.00019, amount=100, period=14)),
    )
    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00018999")


# --- New offers: no lower than what borrowers paid lately (ADR 2026-12-25) ---------------


def _offer_price(*levels: FundingBookLevel, traded: str | None, signal: str = "0.00020"):
    return _pricer().price_offer(
        candidate=_decision(offer_rate=signal, offer_duration_days=2),
        snapshot=_snapshot(*levels),
        traded_rate=None if traded is None else Decimal(traded),
    )


def test_offer_goes_to_the_traded_rate_above_a_small_cheap_ask() -> None:
    result = _offer_price(_level(rate=0.00012, amount=500, period=2), traded="0.00019")
    assert isinstance(result, PriceDecision)
    assert (result.rate, result.branch) == (Decimal("0.00019"), PriceBranch.FOLLOW_TRADES)
    assert result.evidence["traded_rate"] == "0.00019"
    assert result.evidence["competitive_rate"] == "0.00011999"


def test_offer_stays_one_tick_under_an_ask_above_the_traded_rate() -> None:
    result = _offer_price(_level(rate=0.00025, amount=500, period=2), traded="0.00019")
    assert isinstance(result, PriceDecision)
    assert (result.rate, result.branch) == (Decimal("0.00024999"), PriceBranch.UNDERCUT)


def test_a_bid_that_pays_the_offer_price_does_not_raise_it() -> None:
    result = _offer_price(_level(rate=0.00012, amount=500, period=2),
                          _level(rate=0.00021, amount=-500, period=2), traded="0.00019")
    assert isinstance(result, PriceDecision)
    assert (result.rate, result.branch) == (Decimal("0.00019"), PriceBranch.TAKER)
    assert result.evidence["bid_rate"] == "0.00021"


@pytest.mark.parametrize("traded", ["0.00015", None])
def test_a_bid_nobody_can_hit_does_not_set_the_price(traded: str | None) -> None:
    # 2026-11-08..13: 1,000 UST bid at 0.001 a day stood over asks at 0.00015 for five days
    # while 55,000 trades passed it by. An offer sent at its rate would have sat there too,
    # and the reprice reference, read off the same bid, would never have called it stale.
    result = _offer_price(_level(rate=0.00017178, amount=277, period=2),
                          _level(rate=0.001, amount=-1000, period=2),
                          traded=traded, signal="0.00016")
    assert isinstance(result, PriceDecision)
    assert result.rate <= Decimal("0.00017177")


def test_offer_ignores_a_bid_under_the_offer_price_even_above_the_signal() -> None:
    result = _offer_price(_level(rate=0.00020, amount=500, period=2),
                          _level(rate=0.00015, amount=-500, period=2),
                          traded="0.00019", signal="0.00014")
    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00019999")


def test_offer_ignores_a_bid_too_small_for_it() -> None:
    result = _offer_price(_level(rate=0.00012, amount=500, period=2),
                          _level(rate=0.00021, amount=-99, period=2), traded="0.00019")
    assert isinstance(result, PriceDecision)
    assert result.branch is PriceBranch.FOLLOW_TRADES


def test_without_a_traded_rate_the_offer_is_priced_off_the_book() -> None:
    maker = _offer_price(_level(rate=0.00012, amount=500, period=2), traded=None)
    taker = _offer_price(_level(rate=0.00026, amount=500, period=2),
                         _level(rate=0.00022, amount=-500, period=2), traded=None)
    assert isinstance(maker, PriceDecision) and isinstance(taker, PriceDecision)
    assert (maker.rate, maker.branch) == (Decimal("0.00011999"), PriceBranch.RAISE)
    # Not at the signal, which may be far under a market that already pays more.
    assert (taker.rate, taker.branch) == (Decimal("0.00025999"), PriceBranch.UNDERCUT)


def test_without_a_traded_rate_or_an_ask_a_bid_takes_at_the_signal() -> None:
    result = _offer_price(_level(rate=0.00022, amount=-500, period=2), traded=None)
    assert isinstance(result, PriceDecision)
    assert (result.rate, result.branch) == (Decimal("0.0002"), PriceBranch.TAKER)


def test_without_an_ask_the_traded_rate_alone_prices_nothing() -> None:
    result = _offer_price(_level(rate=0.00015, amount=-500, period=2), traded="0.00019")
    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.INSUFFICIENT_PERIOD_DEPTH


@pytest.mark.parametrize(("ask", "traded", "rate"), [
    (0.00012, "0.000190015", "0.00019001"),            # an even-count median
    (0.0002054794520547945, "0.00019", "0.00020546"),  # a venue ask, less one tick
])
def test_the_sent_rate_is_whole_ticks(
    ask: float, traded: str, rate: str,
) -> None:
    # An UNKNOWN submit is matched to the venue's offer by the exact rate (ledger/matching.py),
    # and the venue keeps 8 decimals: a finer rate could never be matched again.
    result = _offer_price(_level(rate=ask, amount=500, period=2), traded=traded)
    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal(rate)


def test_without_a_traded_rate_a_fine_grained_book_still_prices_whole_ticks() -> None:
    result = _offer_price(_level(rate=0.0002054794520547945, amount=500, period=2), traded=None)
    assert isinstance(result, PriceDecision)
    assert result.rate == Decimal("0.00020546")


def test_without_an_ask_only_a_bid_at_the_traded_rate_is_taken() -> None:
    under = _offer_price(_level(rate=0.00015, amount=-500, period=2),
                         traded="0.00019", signal="0.00014")
    paying = _offer_price(_level(rate=0.00020, amount=-500, period=2),
                          traded="0.00019", signal="0.00025")
    assert isinstance(under, BlockedExecution)
    assert under.reason is BlockReason.INSUFFICIENT_PERIOD_DEPTH
    assert isinstance(paying, PriceDecision)
    assert (paying.rate, paying.branch) == (Decimal("0.00019"), PriceBranch.TAKER)


def test_a_traded_rate_does_not_price_an_invalid_book() -> None:
    result = _pricer().price_offer(
        candidate=_decision(offer_duration_days=2),
        snapshot=_snapshot(_level(rate=0.0002, amount=500, period=2), checksum_valid=False),
        traded_rate=Decimal("0.00019"),
    )
    assert isinstance(result, BlockedExecution)
    assert result.reason is BlockReason.BOOK_CHECKSUM_INVALID
