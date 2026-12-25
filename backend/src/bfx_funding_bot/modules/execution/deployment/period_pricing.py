"""Exact-period market pricing for deployment candidates.

`price_offer` prices what the bot sends and re-prices: one tick under the lowest ask
deep enough for the offer, raised to the rate borrowers paid lately when that is
higher, or the bid's rate when a bid already pays that much (ADR 2026-12-25).

`price` is the rule before that ADR, book only. The long-tenor measurement still
decides and prices with it: its conditions were registered before it started and stay
fixed until it ends (plan 2026-11-22 seven-day tenor).

In both, the hourly signal rate is not a lower bound: when the book has moved far
below it the offer follows the book, because an offer left at a stale signal
rate cannot fill (ADR 2026-11-22). The rate floor is the lending envelope's,
enforced at submission by `OfferEnvelopeGuard`.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

from bfx_funding_bot.modules.execution.contracts import BlockedExecution, BlockReason
from bfx_funding_bot.modules.market import MarketSnapshot
from bfx_funding_bot.modules.strategy import DecisionPayload


class PriceBranch(StrEnum):
    TAKER = "taker"
    UNDERCUT = "undercut"
    # Historical name: the offer follows a book that is below the signal rate.
    RAISE = "raise"
    # The lowest ask is under what borrowers paid lately: priced at the latter.
    FOLLOW_TRADES = "follow_trades"


@dataclass(frozen=True, slots=True)
class PriceDecision:
    rate: Decimal
    branch: PriceBranch
    evidence: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PeriodPricer:
    tick: Decimal

    def price(  # noqa: PLR0911
        self,
        *,
        candidate: DecisionPayload,
        snapshot: MarketSnapshot,
    ) -> PriceDecision | BlockedExecution:
        signal_rate = _required_decimal(candidate.offer_rate, "offer_rate")
        amount = _required_decimal(candidate.offer_amount_usdt, "offer_amount_usdt")
        period_days = candidate.offer_duration_days
        if period_days is None:
            raise ValueError("POST candidate requires offer_duration_days")
        if snapshot.symbol != candidate.symbol:
            return _blocked(
                candidate,
                BlockReason.BOOK_STALE,
                "market_snapshot_symbol",
                {
                    "expected_symbol": candidate.symbol,
                    "actual_symbol": snapshot.symbol,
                },
            )
        if not snapshot.sequence_valid:
            return _blocked(candidate, BlockReason.BOOK_SEQUENCE_INVALID, "market_snapshot")
        if not snapshot.checksum_valid:
            return _blocked(candidate, BlockReason.BOOK_CHECKSUM_INVALID, "market_snapshot")

        bids = tuple(level for level in snapshot.bids if level.period == period_days)
        asks = tuple(level for level in snapshot.asks if level.period == period_days)
        if not bids and not asks:
            return _blocked(candidate, BlockReason.PERIOD_NOT_FOUND, "exact_period")

        taker_bids = [
            level
            for level in bids
            if _decimal(level.rate) >= signal_rate and abs(_decimal(level.amount)) >= amount
        ]
        if taker_bids:
            bid = max(taker_bids, key=lambda level: level.rate)
            return PriceDecision(
                rate=signal_rate,
                branch=PriceBranch.TAKER,
                evidence={
                    "period_days": period_days,
                    "bid_rate": str(_decimal(bid.rate)),
                    "bid_amount": str(abs(_decimal(bid.amount))),
                    "snapshot_id": snapshot.snapshot_id,
                },
            )

        # An ask at or under one tick cannot be undercut by a positive rate: it is
        # not a price to follow.
        eligible_asks = [
            level for level in asks
            if _decimal(level.amount) >= amount and _decimal(level.rate) > self.tick
        ]
        if not eligible_asks:
            return _blocked(candidate, BlockReason.INSUFFICIENT_PERIOD_DEPTH, "exact_period_ask")

        ask = min(eligible_asks, key=lambda level: level.rate)
        competitive = _decimal(ask.rate) - self.tick
        evidence = {
            "period_days": period_days,
            "ask_rate": str(_decimal(ask.rate)),
            "ask_amount": str(_decimal(ask.amount)),
            "competitive_rate": str(competitive),
            "snapshot_id": snapshot.snapshot_id,
        }
        if competitive >= signal_rate:
            return PriceDecision(competitive, PriceBranch.UNDERCUT, evidence)
        return PriceDecision(competitive, PriceBranch.RAISE, evidence)

    def price_offer(
        self,
        *,
        candidate: DecisionPayload,
        snapshot: MarketSnapshot,
        traded_rate: Decimal | None,
    ) -> PriceDecision | BlockedExecution:
        """The rate to offer at, in whole ticks; `traded_rate` None prices off the book alone.

        A bid is taken when it pays what the offer would otherwise go out at, or the traded
        rate when there is no ask to follow; without a traded rate the test is the signal
        rate, as in `price`.
        """
        book = self.price(candidate=candidate, snapshot=snapshot)
        if traded_rate is None:
            return self._book_alone(book)
        if (
            isinstance(book, BlockedExecution)
            and book.reason is not BlockReason.INSUFFICIENT_PERIOD_DEPTH
        ):
            return book

        amount = _required_decimal(candidate.offer_amount_usdt, "offer_amount_usdt")
        period_days = candidate.offer_duration_days
        asks = [
            rate for level in snapshot.asks
            if level.period == period_days and _decimal(level.amount) >= amount
            and (rate := _decimal(level.rate)) > self.tick
        ]
        competitive = min(asks) - self.tick if asks else None
        target = self._whole_ticks(
            traded_rate if competitive is None else max(competitive, traded_rate))
        evidence = {
            "period_days": period_days,
            "ask_rate": str(min(asks)) if asks else None,
            "competitive_rate": str(competitive) if asks else None,
            "traded_rate": str(traded_rate),
            "snapshot_id": snapshot.snapshot_id,
        }
        bids = [
            rate for level in snapshot.bids
            if level.period == period_days and abs(_decimal(level.amount)) >= amount
            and (rate := _decimal(level.rate)) >= target
        ]
        if bids:
            return PriceDecision(self._whole_ticks(max(bids)), PriceBranch.TAKER,
                                 {**evidence, "bid_rate": str(max(bids))})
        if competitive is None:
            return _blocked(candidate, BlockReason.INSUFFICIENT_PERIOD_DEPTH, "exact_period_ask")
        if traded_rate > competitive:
            return PriceDecision(target, PriceBranch.FOLLOW_TRADES, evidence)
        signal_rate = _required_decimal(candidate.offer_rate, "offer_rate")
        branch = PriceBranch.UNDERCUT if competitive >= signal_rate else PriceBranch.RAISE
        return PriceDecision(target, branch, evidence)

    def _book_alone(
        self, book: PriceDecision | BlockedExecution,
    ) -> PriceDecision | BlockedExecution:
        """`price`'s answer in whole ticks, with a taken bid at the bid's own rate."""
        if isinstance(book, BlockedExecution):
            return book
        taker = book.branch is PriceBranch.TAKER
        rate = Decimal(str(book.evidence["bid_rate"])) if taker else book.rate
        return replace(book, rate=self._whole_ticks(rate))

    def _whole_ticks(self, rate: Decimal) -> Decimal:
        """Rounded down to the tick: an UNKNOWN submit is matched by the exact rate."""
        return rate.quantize(self.tick, rounding=ROUND_DOWN)


def _blocked(
    candidate: DecisionPayload,
    reason: BlockReason,
    dependency: str,
    evidence: Mapping[str, object] | None = None,
) -> BlockedExecution:
    result_evidence: dict[str, object] = {
        "symbol": candidate.symbol,
        "period_days": candidate.offer_duration_days,
    }
    if evidence is not None:
        result_evidence.update(evidence)
    return BlockedExecution(
        decision_id=str(candidate.signal_correlation_id),
        candidate=candidate,
        reason=reason,
        failed_dependency=dependency,
        evidence=result_evidence,
    )


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _required_decimal(value: Decimal | None, name: str) -> Decimal:
    if value is None:
        raise ValueError(f"POST candidate requires {name}")
    return value
