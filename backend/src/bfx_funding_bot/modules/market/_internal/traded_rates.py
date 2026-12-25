"""What borrowers paid lately: the median rate of the last hour's public trades.

New 2-day offers are priced no lower than this (ADR 2026-12-25). The lowest ask alone
is a poor price: it is often one small offer that borrowers clear within seconds.

Polled over REST once a minute and kept in memory. Every failure only makes the rate
unavailable once the last good one is too old, and the offer is then priced off the
book as before.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import Protocol

from bfx_funding_bot.external.bitfinex.errors import BitfinexError
from bfx_funding_bot.external.bitfinex.funding_trade_row import PublicFundingTrade

log = logging.getLogger(__name__)

# The rule validated in ADR 2026-12-25; changing any of these needs a new validation.
PERIOD_DAYS = 2
WINDOW_MS = 3_600_000
MIN_TRADES = 3

POLL_INTERVAL_S = 60
MAX_AGE_MS = 300_000
# Well under the container's 30 s stop grace: a silent venue must not hold up a stop.
READ_TIMEOUT_S = 10


class _RestProtocol(Protocol):
    async def get_funding_trades(
        self, *, symbol: str, start: int, limit: int = 10_000
    ) -> list[PublicFundingTrade]: ...


@dataclass(frozen=True, slots=True)
class _Reading:
    rate: Decimal | None  # None: too few trades in the window
    read_at_ms: int


class TradedRatePoller:
    def __init__(
        self, *, rest: _RestProtocol, symbols: Sequence[str], clock: Callable[[], int],
    ) -> None:
        self._rest = rest
        self._symbols = tuple(symbols)
        self._clock = clock
        self._readings: dict[str, _Reading] = {}

    def rate(self, symbol: str, *, period_days: int, now_ms: int) -> Decimal | None:
        """The median rate, or None when it is not for this period, too old or too thin."""
        reading = self._readings.get(symbol)
        if period_days != PERIOD_DAYS or reading is None:
            return None
        return reading.rate if now_ms - reading.read_at_ms <= MAX_AGE_MS else None

    async def poll(self) -> None:
        """Read every symbol once; a failed read keeps the previous reading."""
        for symbol in self._symbols:
            asked_at = self._clock()
            try:
                async with asyncio.timeout(READ_TIMEOUT_S):
                    trades = await self._rest.get_funding_trades(
                        symbol=symbol, start=asked_at - WINDOW_MS)
            except (BitfinexError, TimeoutError) as exc:
                log.warning("traded_rate_unavailable symbol=%s error=%r", symbol, exc)
                continue
            rates = [trade.rate for trade in trades if trade.period == PERIOD_DAYS]
            self._readings[symbol] = _Reading(
                median(rates) if len(rates) >= MIN_TRADES else None, asked_at)

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            await self.poll()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=POLL_INTERVAL_S)
            except TimeoutError:
                continue
