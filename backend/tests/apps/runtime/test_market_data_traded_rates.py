"""The market-data runtime keeps the traded rate fresh while the bot runs."""
import asyncio
from decimal import Decimal
from unittest.mock import MagicMock

from bfx_funding_bot.apps.runtime.market_data import MarketDataRuntime
from bfx_funding_bot.core.health import HealthProbe
from bfx_funding_bot.external.bitfinex.funding_trade_row import PublicFundingTrade
from bfx_funding_bot.modules.market._internal.traded_rates import TradedRatePoller
from bfx_funding_bot.modules.marketfeed.candle_writer import CandleWriter


class _Rest:
    async def get_funding_trades(
        self, *, symbol: str, start: int, limit: int = 10_000
    ) -> list[PublicFundingTrade]:
        return [PublicFundingTrade(1, 1, Decimal("-1"), Decimal("0.0002"), 2)] * 3


async def test_the_runtime_polls_the_traded_rate_and_stops_with_the_bot() -> None:
    poller = TradedRatePoller(rest=_Rest(), symbols=("fUST",), clock=lambda: 0)
    queue: asyncio.Queue = asyncio.Queue()
    probe = HealthProbe()
    runtime = MarketDataRuntime(
        cells=[], probe=probe, candle_q=queue,
        writer=CandleWriter(queue=queue, session_factory=MagicMock(), probe=probe),
        ws_client=None, bitfinex=MagicMock(), session_factory=MagicMock(),
        traded_rates=poller,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(runtime.run(stop))
    async with asyncio.timeout(2):
        while poller.rate("fUST", period_days=2, now_ms=0) is None:
            await asyncio.sleep(0)
        stop.set()
        await task
