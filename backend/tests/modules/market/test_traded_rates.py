"""The last hour's median 2-day rate, and when it must be unavailable."""
import asyncio
from decimal import Decimal

from bfx_funding_bot.external.bitfinex.errors import BitfinexShapeError
from bfx_funding_bot.external.bitfinex.funding_trade_row import PublicFundingTrade
from bfx_funding_bot.modules.market._internal import traded_rates
from bfx_funding_bot.modules.market._internal.traded_rates import TradedRatePoller

HOUR = 3_600_000


def _trade(rate: str, *, period: int = 2) -> PublicFundingTrade:
    return PublicFundingTrade(1, 1, Decimal("-100"), Decimal(rate), period)


class _Rest:
    def __init__(self, *answers: list[PublicFundingTrade] | Exception) -> None:
        self.answers = list(answers)
        self.starts: list[int] = []

    async def get_funding_trades(
        self, *, symbol: str, start: int, limit: int = 10_000
    ) -> list[PublicFundingTrade]:
        self.starts.append(start)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _poller(rest: _Rest, now: list[int]) -> TradedRatePoller:
    return TradedRatePoller(rest=rest, symbols=("fUST",), clock=lambda: now[0])


async def test_median_of_the_two_day_trades_of_the_last_hour() -> None:
    rest = _Rest([_trade("0.0001"), _trade("0.0009"), _trade("0.0002"),
                  _trade("0.09", period=30), _trade("0.09", period=120)])
    poller = _poller(rest, [10 * HOUR])
    await poller.poll()
    assert rest.starts == [9 * HOUR]
    assert poller.rate("fUST", period_days=2, now_ms=10 * HOUR) == Decimal("0.0002")
    assert poller.rate("fUST", period_days=7, now_ms=10 * HOUR) is None
    assert poller.rate("fUSD", period_days=2, now_ms=10 * HOUR) is None


async def test_too_few_trades_replace_an_earlier_rate_with_unknown() -> None:
    now = [10 * HOUR]
    poller = _poller(_Rest([_trade("0.0002")] * 3, [_trade("0.0002")] * 2), now)
    await poller.poll()
    assert poller.rate("fUST", period_days=2, now_ms=now[0]) is not None
    await poller.poll()
    assert poller.rate("fUST", period_days=2, now_ms=now[0]) is None


async def test_a_failed_read_keeps_the_last_rate_until_it_is_five_minutes_old() -> None:
    now = [10 * HOUR]
    poller = _poller(_Rest([_trade("0.0002")] * 3, BitfinexShapeError("bad")), now)
    await poller.poll()
    read_at, now[0] = now[0], now[0] + 60_000
    await poller.poll()
    assert poller.rate("fUST", period_days=2, now_ms=read_at + 300_000) == Decimal("0.0002")
    assert poller.rate("fUST", period_days=2, now_ms=read_at + 300_001) is None


async def test_run_polls_at_once_and_stops() -> None:
    stop = asyncio.Event()
    rest = _Rest([_trade("0.0002")] * 3)
    poller = _poller(rest, [HOUR])
    task = asyncio.create_task(poller.run(stop))
    while not rest.starts:
        await asyncio.sleep(0)
    stop.set()
    await asyncio.wait_for(task, timeout=1)
    assert poller.rate("fUST", period_days=2, now_ms=HOUR) == Decimal("0.0002")


async def test_a_read_that_never_answers_is_given_up(monkeypatch) -> None:
    # The container gets 30 s to stop; a read must not hold the daemon for that long.
    assert traded_rates.READ_TIMEOUT_S <= 10
    monkeypatch.setattr(traded_rates, "READ_TIMEOUT_S", 0.01)

    class _Silent(_Rest):
        async def get_funding_trades(
            self, *, symbol: str, start: int, limit: int = 10_000
        ) -> list[PublicFundingTrade]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    poller = _poller(_Silent(), [HOUR])
    await asyncio.wait_for(poller.poll(), timeout=1)
    assert poller.rate("fUST", period_days=2, now_ms=HOUR) is None


async def test_probe_rate_is_linear_interpolated_p75_of_two_day_trades() -> None:
    # Sorted 2-day rates: [0.0001, 0.0002, 0.0004, 0.0008] -> n=4, pos=0.75*3=2.25
    # p75 = 0.0004 + 0.25 * (0.0008 - 0.0004) = 0.0005; p50 = 0.0003.
    rest = _Rest([
        _trade("0.0008"), _trade("0.0001"), _trade("0.0004"), _trade("0.0002"),
        _trade("0.09", period=30),
    ])
    poller = _poller(rest, [10 * HOUR])
    await poller.poll()
    assert poller.rate("fUST", period_days=2, now_ms=10 * HOUR) == Decimal("0.0003")
    assert poller.probe_rate("fUST", period_days=2, now_ms=10 * HOUR) == Decimal("0.0005")
    assert poller.probe_rate("fUST", period_days=7, now_ms=10 * HOUR) is None
    assert poller.probe_rate("fUSD", period_days=2, now_ms=10 * HOUR) is None
    # Stale after 5 minutes, same as median.
    assert poller.probe_rate("fUST", period_days=2, now_ms=10 * HOUR + 300_000) == Decimal("0.0005")
    assert poller.probe_rate("fUST", period_days=2, now_ms=10 * HOUR + 300_001) is None


async def test_probe_rate_is_none_with_fewer_than_three_trades() -> None:
    poller = _poller(_Rest([_trade("0.0002"), _trade("0.0005")]), [10 * HOUR])
    await poller.poll()
    assert poller.probe_rate("fUST", period_days=2, now_ms=10 * HOUR) is None
