"""Explicit ExchangeAccount projection read endpoints."""
from __future__ import annotations

import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bfx_funding_bot.modules.api.account_scope import ExchangeAccountContext, require_account_member
from bfx_funding_bot.modules.api.attribution import _dec_str
from bfx_funding_bot.modules.api.deps import ReadModels, get_read_models, get_session
from bfx_funding_bot.modules.api.ratelimit import shared_rate_limit_dependency
from bfx_funding_bot.modules.api.schemas import (
    Envelope,
    ExecutionEventResponse,
    ExecutionsPage,
    ExecutionsPagination,
    InterestPaymentResponse,
    LoanResponse,
    OfferClaimResponse,
    PositionResponse,
)
from bfx_funding_bot.modules.ledger import ExecutionCursorError, Scope
from bfx_funding_bot.modules.live_validation.tables import FundingInterestPaymentRow

_ACTIVE_CLAIM_STATES = ("pending", "unknown", "claimed")
_EXECUTIONS_LIMIT_CAP = 200
_INTEREST_DAYS_CAP = 400
_DAY_MS = 86_400_000


def build_projections_router() -> APIRouter:
    router = APIRouter(
        prefix="/api/v1", tags=["projections"],
        dependencies=[Depends(shared_rate_limit_dependency())],
    )
    @router.get("/exchange-accounts/{exchange_account_id}/positions")
    async def account_positions(
        context: ExchangeAccountContext = Depends(require_account_member),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
        models: ReadModels = Depends(get_read_models),  # noqa: B008
    ) -> Envelope[list[PositionResponse]]:
        views = await models.operator_reads.list_positions(
            session, Scope(context.exchange_account_id)
        )
        return Envelope(data=[
                PositionResponse(
                    symbol=view.symbol,
                    available=_dec_str(view.available),
                    offered=_dec_str(view.offered),
                    lent=_dec_str(view.lent),
                    n_credits=view.n_credits,
                    last_updated_ms=view.last_updated_ms,
                    last_reconciled_at=view.last_reconciled_at_ms,
                )
                for view in views
        ])

    @router.get("/exchange-accounts/{exchange_account_id}/loans")
    async def account_loans(
        context: Annotated[ExchangeAccountContext, Depends(require_account_member)],
        session: Annotated[AsyncSession, Depends(get_session)],
        models: Annotated[ReadModels, Depends(get_read_models)],
    ) -> Envelope[list[LoanResponse]]:
        views = await models.operator_reads.list_loans(session, Scope(context.exchange_account_id))
        return Envelope(data=[
                LoanResponse(
                    loan_key=view.loan_key,
                    symbol=view.symbol,
                    amount=_dec_str(view.amount),
                    rate=None if view.rate is None else _dec_str(view.rate),
                    period_days=view.period_days,
                    opened_at_ms=view.opened_at_ms,
                )
                for view in views
        ])

    @router.get("/exchange-accounts/{exchange_account_id}/interest")
    async def account_interest(
        context: Annotated[ExchangeAccountContext, Depends(require_account_member)],
        session: Annotated[AsyncSession, Depends(get_session)],
        days: Annotated[int, Query(ge=1, le=_INTEREST_DAYS_CAP)] = 62,
    ) -> Envelope[list[InterestPaymentResponse]]:
        """The payments of the last ``days`` times 24 hours, oldest first."""
        rows = (await session.scalars(
            select(FundingInterestPaymentRow)
            .where(
                FundingInterestPaymentRow.exchange_account_id == context.exchange_account_id,
                FundingInterestPaymentRow.mts >= int(time.time() * 1000) - days * _DAY_MS,
            )
            .order_by(FundingInterestPaymentRow.mts, FundingInterestPaymentRow.ledger_id)
        )).all()
        return Envelope(data=[
                InterestPaymentResponse(
                    payment_id=str(row.ledger_id),
                    currency=row.currency,
                    paid_at_ms=row.mts,
                    amount=_dec_str(row.amount),
                )
                for row in rows
        ])

    @router.get("/exchange-accounts/{exchange_account_id}/offers")
    async def account_offers(
        state: str | None = None,
        context: ExchangeAccountContext = Depends(require_account_member),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
        models: ReadModels = Depends(get_read_models),  # noqa: B008
    ) -> Envelope[list[OfferClaimResponse]]:
        views = await models.operator_reads.list_offers(
            session,
            Scope(context.exchange_account_id),
            states=_ACTIVE_CLAIM_STATES if state is None else (state,),
        )
        return Envelope(data=[
                OfferClaimResponse(
                    offer_key=view.offer_key,
                    venue_offer_id=view.venue_offer_id,
                    state=view.state,
                    symbol=view.symbol,
                    size_usdt=_dec_str(view.size_usdt),
                    occurred_at_ms=view.occurred_at_ms,
                    last_updated_ms=view.last_updated_ms,
                )
                for view in views
        ])

    @router.get("/exchange-accounts/{exchange_account_id}/executions")
    async def account_executions(  # noqa: PLR0913, PLR0917
        limit: int = Query(default=50, ge=1, le=_EXECUTIONS_LIMIT_CAP),
        before: str | None = Query(default=None, description="opaque cursor (nextBefore)"),
        event_type: str | None = Query(default=None),
        context: ExchangeAccountContext = Depends(require_account_member),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
        models: ReadModels = Depends(get_read_models),  # noqa: B008
    ) -> ExecutionsPage:
        try:
            page = await models.execution_history.list_executions(
                session,
                Scope(context.exchange_account_id),
                before=before, limit=limit, event_type=event_type,
            )
        except ExecutionCursorError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="invalid_cursor"
            ) from None
        return ExecutionsPage(
            data=[
                ExecutionEventResponse(
                    event_key=event.event_key,
                    event_type=event.event_type,
                    occurred_at_ms=event.occurred_at_ms,
                    symbol=event.symbol,
                    venue_offer_id=event.venue_offer_id,
                    cid=event.cid,
                    amount=event.amount,
                    rate=event.rate,
                )
                for event in page.events
            ],
            pagination=ExecutionsPagination(
                has_more=page.next_before is not None,
                next_before=page.next_before,
            ),
        )

    return router
