"""Which funding symbols the hourly venue-history syncs cover."""
from __future__ import annotations

import logging
from collections.abc import Collection
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bfx_funding_bot.modules.ledger import Scope
from bfx_funding_bot.modules.ledger.attribution_reads import lent_symbols

log = logging.getLogger(__name__)


async def symbols_to_sync(
    session_factory: async_sessionmaker[AsyncSession], account: UUID, configured: Collection[str],
) -> list[str]:
    """The configured symbols and every symbol the account has lent: a credit outlives its
    cell, and its end and interest are recorded nowhere else. Never raises: without the
    mirror, the configured symbols."""
    try:
        async with session_factory() as session:
            lent = await lent_symbols(session, Scope(account))
    except Exception:
        log.exception("sync_lent_symbols_failed (fail-open)")
        lent = frozenset()
    return sorted(lent.union(configured))
