"""Explicit ExchangeAccount weekly attribution read endpoint."""
from __future__ import annotations

from datetime import UTC
from decimal import Decimal

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bfx_funding_bot.modules.api.account_scope import (
    ExchangeAccountContext,
    require_account_member,
)
from bfx_funding_bot.modules.api.deps import get_session
from bfx_funding_bot.modules.api.ratelimit import shared_rate_limit_dependency
from bfx_funding_bot.modules.api.schemas import Envelope, WeeklyAttributionResponse
from bfx_funding_bot.modules.live_validation.tables import AttributionWeeklyRow


def _dec_str(value: Decimal) -> str:
    """Canonical decimal string for the FE (`Number()` — precision preserved).

    `normalize()` then fixed-point `format` — NOT bare `str()` — because
    SQLAlchemy's generic `Numeric` type round-trips through a DBAPI-returned
    string on sqlite and reconstructs the Decimal at `decimal_return_scale=10`
    (e.g. `Decimal("6.205")` comes back as `Decimal("6.2050000000")`; plain
    `Numeric` on Postgres/asyncpg doesn't hit this, but sqlite is our test
    backend). `normalize()` alone would emit scientific notation for whole
    numbers (`Decimal("1000").normalize()` == `Decimal("1E+3")`); `format(...,
    "f")` forces fixed-point either way.
    """
    return format(value.normalize(), "f")


def _to_response(row: AttributionWeeklyRow) -> WeeklyAttributionResponse:
    computed_at = row.computed_at
    if computed_at.tzinfo is None:  # SQLite gives back UTC without saying so.
        computed_at = computed_at.replace(tzinfo=UTC)
    return WeeklyAttributionResponse(
        cell=row.cell,
        week_start_ms=row.week_start_ms,
        week_end_ms=row.week_end_ms,
        n_fills=row.n_fills,
        gross_interest_usdt=_dec_str(row.gross_interest_usdt),
        net_interest_usdt=_dec_str(row.net_interest_usdt),
        capital_days=_dec_str(row.capital_days),
        realized_apr_net_pct=(
            _dec_str(row.realized_apr_net_pct)
            if row.realized_apr_net_pct is not None else None
        ),
        baseline_close_apr_net_pct=(
            _dec_str(row.baseline_close_apr_net_pct)
            if row.baseline_close_apr_net_pct is not None else None
        ),
        baseline_frr_apr_net_pct=(
            _dec_str(row.baseline_frr_apr_net_pct)
            if row.baseline_frr_apr_net_pct is not None else None
        ),
        baseline_frr_util_apr_net_pct=(
            _dec_str(row.baseline_frr_util_apr_net_pct)
            if row.baseline_frr_util_apr_net_pct is not None else None
        ),
        computed_at_ms=int(computed_at.timestamp() * 1000),
    )


def build_attribution_router() -> APIRouter:
    router = APIRouter(
        prefix="/api/v1", tags=["attribution"],
        dependencies=[Depends(shared_rate_limit_dependency())],
    )
    @router.get("/exchange-accounts/{exchange_account_id}/attribution/weekly")
    async def account_weekly(
        cell: str | None = None,
        context: ExchangeAccountContext = Depends(require_account_member),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
    ) -> Envelope[list[WeeklyAttributionResponse]]:
        stmt = (
            select(AttributionWeeklyRow)
            .where(
                AttributionWeeklyRow.exchange_account_id == context.exchange_account_id,
            )
            .order_by(AttributionWeeklyRow.cell, AttributionWeeklyRow.week_start_ms)
        )
        if cell is not None:
            stmt = stmt.where(AttributionWeeklyRow.cell == cell)
        rows = (await session.execute(stmt)).scalars().all()
        return Envelope(data=[_to_response(row) for row in rows])

    return router
