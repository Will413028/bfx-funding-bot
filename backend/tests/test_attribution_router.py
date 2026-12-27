from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest_asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

import bfx_funding_bot.modules.live_validation.tables  # noqa: F401  # registers ORM
from bfx_funding_bot.core.auth import Principal, require_operator
from bfx_funding_bot.core.db import Base
from bfx_funding_bot.modules.accounts.exchange_accounts import grant_membership
from bfx_funding_bot.modules.accounts.tables import ExchangeAccount
from bfx_funding_bot.modules.api.attribution import build_attribution_router
from bfx_funding_bot.modules.api.deps import get_session
from bfx_funding_bot.modules.api.ratelimit import shared_rate_limit_dependency
from bfx_funding_bot.modules.live_validation.tables import AttributionWeeklyRow
from tests.ingress_support import attach_ingress

_ACCOUNT_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_OTHER_ACCOUNT_ID = UUID("650e8400-e29b-41d4-a716-446655440000")
_WEEKLY_PATH = f"/api/v1/exchange-accounts/{_ACCOUNT_ID}/attribution/weekly"


def _row(
    cell: str = "fUST_p2",
    week: int = 1_782_691_200_000,
    account: str = "default",
    exchange_account_id: UUID = _ACCOUNT_ID,
) -> AttributionWeeklyRow:
    return AttributionWeeklyRow(
        account_id=account,
        exchange_account_id=exchange_account_id, cell=cell,
        week_start_ms=week, week_end_ms=week + 604_800_000, n_fills=2,
        gross_interest_usdt=Decimal("0.2"), net_interest_usdt=Decimal("0.17"),
        capital_days=Decimal("1000"), realized_apr_net_pct=Decimal("6.205"),
        baseline_close_apr_net_pct=Decimal("6.205"),
        baseline_frr_apr_net_pct=None,
        baseline_frr_util_apr_net_pct=Decimal("4.34"),
        computed_at=datetime.fromtimestamp((week + 604_800_000) / 1000, UTC),
    )


@pytest_asyncio.fixture
async def app_client(sqlite_engine, monkeypatch):
    async with sqlite_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(sqlite_engine, expire_on_commit=False)
    async with factory() as s:
        s.add(
            ExchangeAccount(
                id=_ACCOUNT_ID,
                venue="bitfinex",
                label="Primary",
                lifecycle_status="active",
            )
        )
        await s.flush()
        await grant_membership(
            s,
            exchange_account_id=_ACCOUNT_ID,
            user_id="user_abc",
            role="owner",
        )
        s.add(_row())
        s.add(_row(cell="fUST_a30"))
        # another account's row must never leak into this account's response
        s.add(_row(cell="fUST_p2", account="other", exchange_account_id=_OTHER_ACCOUNT_ID,
                   week=1_783_296_000_000))
        await s.commit()

    app = FastAPI()
    app.include_router(build_attribution_router())

    async def _fake_user():
        return Principal(user_id="user_abc", email="will@example.com", role="operator")

    async def _override_session():
        async with factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[require_operator] = _fake_user
    app.dependency_overrides[get_session] = _override_session
    return TestClient(app)


def test_weekly_returns_rows_camel_case(app_client):
    resp = app_client.get(_WEEKLY_PATH)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) == 2
    # ordered by cell: 'fUST_a30' < 'fUST_p2'
    assert [d["cell"] for d in data] == ["fUST_a30", "fUST_p2"]
    row = next(d for d in data if d["cell"] == "fUST_p2")
    assert row["weekStartMs"] == 1_782_691_200_000
    assert row["realizedAprNetPct"] == "6.205"
    assert row["baselineFrrAprNetPct"] is None
    assert row["baselineFrrUtilAprNetPct"] == "4.34"
    assert row["computedAtMs"] == 1_782_691_200_000 + 604_800_000
    assert row["grossInterestUsdt"] == "0.2"
    assert row["netInterestUsdt"] == "0.17"
    # regression guard: _dec_str must not emit scientific notation ("1E+3")
    # for whole-number Decimals.
    assert row["capitalDays"] == "1000"


def test_weekly_cell_filter(app_client):
    resp = app_client.get(_WEEKLY_PATH, params={"cell": "fUST_a30"})
    assert [d["cell"] for d in resp.json()["data"]] == ["fUST_a30"]


def test_weekly_excludes_other_account(app_client):
    """Rows of another account must never
    leak into this account's response — otherwise the FE weekly chart
    (Task 7) would plot duplicate points per cell/week."""
    resp = app_client.get(_WEEKLY_PATH)
    data = resp.json()["data"]
    assert len(data) == 2
    assert all(d["cell"] in ("fUST_a30", "fUST_p2") for d in data)
    # both of this account's rows for fUST_p2/fUST_a30 present exactly once each —
    # the other account's fUST_p2 row seeded in app_client is excluded.
    cells = [d["cell"] for d in data]
    assert cells.count("fUST_p2") == 1
    assert cells.count("fUST_a30") == 1


def test_weekly_rejects_non_operator_after_skipping_router_rate_limit(app_client):
    """A route not gated by require_operator would answer instead of refusing."""
    async def _reject_non_operator():
        raise HTTPException(status_code=403, detail="operator_required")


    async def _skip_rate_limit():
        return None

    app_client.app.dependency_overrides[require_operator] = _reject_non_operator
    app_client.app.dependency_overrides[shared_rate_limit_dependency()] = _skip_rate_limit

    assert app_client.get(_WEEKLY_PATH).status_code == 403


def test_weekly_requires_auth(sqlite_engine):
    app = attach_ingress(FastAPI())
    app.include_router(build_attribution_router())
    client = TestClient(app)
    assert client.get(_WEEKLY_PATH).status_code in (401, 403)
