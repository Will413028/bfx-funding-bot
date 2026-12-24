"""Closed credits for the operator's execution history, from the synced venue history."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, Text, cast, func, select

from bfx_funding_bot.modules.ledger import Scope
from bfx_funding_bot.modules.live_validation.tables import FundingCreditHistoryRow


def credit_ends(scope: Scope, since_ms: int) -> Select[Any]:
    """``ledger.read.execution_history.CreditEnds``: credits (not loans) that ended at or after
    ``since_ms``. The end is the last payout (a closed row's MTS_UPDATE equals its MTS_CREATE), or
    MTS_UPDATE without one, as in ``attribution_loader.credit_from_history``."""
    row = FundingCreditHistoryRow
    ended = func.coalesce(row.mts_last_payout, row.mts_update)
    return select(
        ended.label("ended_at_ms"),
        cast(row.credit_id, Text).label("credit_id"),
        row.symbol.label("symbol"),
        row.amount.label("amount"),
        row.rate.label("rate"),
    ).where(
        row.exchange_account_id == scope.exchange_account_id,
        row.kind == "credit",
        ended >= since_ms,
    )
