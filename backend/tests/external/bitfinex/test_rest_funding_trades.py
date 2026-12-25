"""GET /v2/trades/f{symbol}/hist: rows are [ID, MTS, AMOUNT, RATE, PERIOD]."""
from decimal import Decimal

import httpx
import pytest

from bfx_funding_bot.external.bitfinex.errors import BitfinexAPIError, BitfinexShapeError
from bfx_funding_bot.external.bitfinex.funding_trade_row import PublicFundingTrade
from bfx_funding_bot.external.bitfinex.rate_limit import FundingRateLimiter
from bfx_funding_bot.external.bitfinex.rest import BitfinexREST


async def _fetch(response: httpx.Response, seen: list[httpx.URL] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rest = BitfinexREST(http=http, base_url="https://api-pub.bitfinex.com",
                            limiter=FundingRateLimiter())
        return await rest.get_funding_trades(symbol="fUST", start=123)


async def test_parses_a_row_and_asks_for_the_window() -> None:
    seen: list[httpx.URL] = []
    trades = await _fetch(httpx.Response(200, json=[[7, 456, -150.5, 0.00019, 2]]), seen)
    assert trades == [PublicFundingTrade(7, 456, Decimal("-150.5"), Decimal("0.00019"), 2)]
    assert seen[0].path == "/v2/trades/fUST/hist"
    assert dict(seen[0].params) == {"limit": "10000", "start": "123"}


@pytest.mark.parametrize("body", [
    {"error": 1}, [1], [[1, 2, 3, 4]], [[1, 2, 3, None, 2]], [[1, 2, 3, "x", 2]],
    [[1, 2, 3, 0, 2]], [[1, 2, 3, 0.1, 0]],
])
async def test_an_unexpected_shape_is_a_shape_error(body: object) -> None:
    with pytest.raises(BitfinexShapeError):
        await _fetch(httpx.Response(200, json=body))


@pytest.mark.parametrize("body", [b"<html>", b"\xff\xfe\xfa"], ids=["html", "not-utf8"])
async def test_a_body_that_is_not_json_is_a_shape_error(body: bytes) -> None:
    with pytest.raises(BitfinexShapeError):
        await _fetch(httpx.Response(200, content=body))


async def test_a_server_error_is_an_api_error() -> None:
    with pytest.raises(BitfinexAPIError):
        await _fetch(httpx.Response(500, text="down"))
