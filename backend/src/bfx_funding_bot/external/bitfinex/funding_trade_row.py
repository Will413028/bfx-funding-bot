"""One public funding trade: a row of ``/v2/trades/f<currency>/hist``."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class PublicFundingTrade:
    trade_id: int
    mts: int
    amount: Decimal  # signed by the aggressor: negative = a borrower took an offer
    rate: Decimal    # daily rate
    period: int

    @classmethod
    def from_bitfinex(cls, row: list[object]) -> PublicFundingTrade:
        """Parse ``[ID, MTS, AMOUNT, RATE, PERIOD]``; raises ValueError on any other shape."""
        if len(row) < 5:
            raise ValueError(f"funding trade needs 5 fields, got {len(row)}")
        trade_id, mts, amount, rate, period = (Decimal(str(value)) for value in row[:5])
        if not (amount.is_finite() and rate.is_finite() and rate > 0 and period > 0):
            raise ValueError("funding trade amount, rate and period must be usable numbers")
        return cls(int(trade_id), int(mts), amount, rate, int(period))
