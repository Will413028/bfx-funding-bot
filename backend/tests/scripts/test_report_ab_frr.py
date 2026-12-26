"""Tests for the read-only bot-vs-FRR sub-account A/B CLI (ADR 2026-09-22)."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import respx

from bfx_funding_bot.external.bitfinex.auth_rest import BitfinexAuthREST, InterestPayment
from bfx_funding_bot.external.bitfinex.credentials import Credentials
from bfx_funding_bot.modules.live_validation.ab_frr import ArmAWeekRow
from bfx_funding_bot.modules.live_validation.credit_attribution import (
    PAYOUT_LAG_MS,
    PAYOUT_SETTLE_MS,
    CreditLifetime,
)
from bfx_funding_bot.modules.live_validation.interest_ledger import MS_PER_DAY
from bfx_funding_bot.modules.live_validation.weekly_attribution import WEEK_MS
from scripts import report_ab_frr

ACCOUNT_UUID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
MONDAY_0 = int(datetime(2026, 9, 28, 0, tzinfo=UTC).timestamp() * 1000)


def _ms(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(datetime(year, month, day, hour, tzinfo=UTC).timestamp() * 1000)


def test_parse_env_file_handles_comments_quotes_and_equals(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.ab-subaccount.local"
    env_file.write_text(
        "# wizard output\n"
        "\n"
        "BFX_AB_START_MS=1790553600000\n"
        "BFX_AB_SUBACCOUNT_LABEL='ab-frr-b-arm'\n"
        'BFX_AB_SUBACCOUNT_API_SECRET="abc=def=="\n'
    )
    parsed = report_ab_frr.parse_env_file(env_file)
    assert parsed == {
        "BFX_AB_START_MS": "1790553600000",
        "BFX_AB_SUBACCOUNT_LABEL": "ab-frr-b-arm",
        "BFX_AB_SUBACCOUNT_API_SECRET": "abc=def==",
    }


def test_cli_rejects_non_adr_weeks(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        report_ab_frr._parse_args([
            "--registry-entry", "bot vs FRR auto-renew A/B",
            "--output", str(tmp_path / "ab.md"),
            "--weeks", "6",
        ])
    assert exc.value.code != 0


@pytest.mark.asyncio
async def test_load_arm_b_refuses_writable_api_key_by_default() -> None:
    with respx.mock(base_url="https://api.bitfinex.com", assert_all_called=False) as mock:
        mock.post("/v2/auth/r/permissions").mock(
            return_value=httpx.Response(200, json=[
                ["wallets", 1, 0],
                ["funding", 1, 1],  # write enabled!
            ])
        )
        async with httpx.AsyncClient() as http:
            rest = BitfinexAuthREST(http=http, base_url="https://api.bitfinex.com")
            with pytest.raises(RuntimeError, match=r"read-only.*funding"):
                await report_ab_frr.load_arm_b_via_rest(
                    rest=rest,
                    request=report_ab_frr.SubAccountFetch(
                        credentials=Credentials("test-key-should-not-echo", "test-secret-should-not-echo"),
                        symbol="fUST",
                        first_week_start_ms=MONDAY_0,
                        now_ms=MONDAY_0 + 2 * WEEK_MS,
                    ),
                )


@pytest.mark.asyncio
async def test_load_arm_b_reads_only_read_endpoints_and_parses_credits_and_ledgers() -> None:
    payout_mts = MONDAY_0 + PAYOUT_LAG_MS + 2 * 3_600_000
    credit_row = [
        1001, "fUST", 1, MONDAY_0, MONDAY_0 + MS_PER_DAY, 300.0,
        None, "CLOSED", "FRR", None, None, 0.0, 2, MONDAY_0, MONDAY_0 + MS_PER_DAY,
    ]
    ledger_row = [
        501, "UST", "funding", payout_mts, None, 0.06, 300.06, None,
        "Margin Funding Payment on wallet funding",
    ]
    margin_ledger_row = [
        502, "UST", "margin", payout_mts, None, 9.99, 999.99, None,
        "Margin Funding Payment on wallet margin",
    ]
    null_wallet_row = [
        503, "UST", None, payout_mts, None, 1.11, 100.0, None,
        "unknown wallet row",
    ]
    called_paths: list[str] = []

    def _record(path: str, payload: object) -> httpx.Response:
        called_paths.append(path)
        return httpx.Response(200, json=payload)

    with respx.mock(base_url="https://api.bitfinex.com", assert_all_called=True) as mock:
        mock.post("/v2/auth/r/permissions").mock(
            side_effect=lambda _: _record("permissions", [
                ["wallets", 1, 0], ["funding", 1, 0], ["account", 1, 0],
            ])
        )
        mock.post("/v2/auth/r/funding/credits/fUST").mock(
            side_effect=lambda _: _record("active_credits", [])
        )
        mock.post("/v2/auth/r/funding/loans/fUST").mock(
            side_effect=lambda _: _record("active_loans", [])
        )
        mock.post("/v2/auth/r/funding/credits/fUST/hist").mock(
            side_effect=lambda _: _record("hist_credits", [credit_row])
        )
        mock.post("/v2/auth/r/funding/loans/fUST/hist").mock(
            side_effect=lambda _: _record("hist_loans", [])
        )
        mock.post("/v2/auth/r/ledgers/UST/hist").mock(
            side_effect=lambda _: _record("ledgers", [ledger_row, margin_ledger_row, null_wallet_row])
        )
        async with httpx.AsyncClient() as http:
            rest = BitfinexAuthREST(http=http, base_url="https://api.bitfinex.com")
            credits, payments = await report_ab_frr.load_arm_b_via_rest(
                rest=rest,
                request=report_ab_frr.SubAccountFetch(
                    credentials=Credentials("sub-key", "sub-secret"),
                    symbol="fUST",
                    first_week_start_ms=MONDAY_0,
                    now_ms=MONDAY_0 + 2 * WEEK_MS,
                ),
            )

    # Active credits/loans must be fetched BEFORE history to close the TOCTOU gap.
    assert called_paths.index("active_credits") < called_paths.index("hist_credits")
    assert called_paths.index("active_loans") < called_paths.index("hist_loans")

    assert len(credits) == 1
    assert credits[0].credit_id == "1001"
    assert credits[0].amount == Decimal("300.0")
    # Margin wallet entry is filtered out; only funding wallet payout survives.
    assert [p.ledger_id for p in payments] == [501]


@pytest.mark.asyncio
async def test_amain_writes_md_json_and_run_record_without_leaking_secrets(
    tmp_path: Path,
) -> None:
    secret_key = "SUPER_SECRET_AB_API_KEY_123"
    secret_val = "SUPER_SECRET_AB_API_SECRET_456"
    env_file = tmp_path / ".env.ab-subaccount.local"
    env_file.write_text(
        f"BFX_AB_START_MS={MONDAY_0}\n"
        f"BFX_AB_SUBACCOUNT_LABEL=ab-frr-b-arm\n"
        f"BFX_AB_B_ARM_AMOUNT_UST=300\n"
        f"BFX_AB_A_ARM_TARGET_UST=500\n"
        f"BFX_AB_B_ARM_PERIOD=2\n"
        f"BFX_AB_SUBACCOUNT_API_KEY={secret_key}\n"
        f"BFX_AB_SUBACCOUNT_API_SECRET={secret_val}\n"
    )
    out = tmp_path / "2026-12-26-ab-frr-baseline.md"

    a_rows: list[ArmAWeekRow] = []
    a_pay: list[InterestPayment] = []
    b_credits: list[CreditLifetime] = []
    b_pay: list[InterestPayment] = []
    lid = 1
    for i in range(8):
        wk = MONDAY_0 + i * WEEK_MS
        a_rows.append(ArmAWeekRow("fUST_p2", wk, 3, Decimal("0.90"), Decimal("3500")))
        b_credits.append(CreditLifetime(
            credit_id=str(10 + i), symbol="fUST", amount=Decimal("300"),
            rate=Decimal("0"), period_days=2, mts_create=wk, opened_ms=wk,
            closed_ms=wk + WEEK_MS,
        ))
        for d in range(7):
            mts = wk + PAYOUT_LAG_MS + d * MS_PER_DAY + 3_600_000
            a_pay.append(InterestPayment(lid, "UST", "funding", mts,
                                         Decimal("0.90") / 7, Decimal("500.13"), "funding"))
            lid += 1
            b_pay.append(InterestPayment(lid, "UST", "funding", mts,
                                         Decimal("0.42") / 7, Decimal("300.06"), "funding"))
            lid += 1

    async def fake_load_a(account_id: UUID, symbol: str) -> tuple[list[ArmAWeekRow], list[InterestPayment]]:
        assert account_id == ACCOUNT_UUID
        assert symbol == "fUST"
        return a_rows, a_pay

    async def fake_load_b(
        request: report_ab_frr.SubAccountFetch,
    ) -> tuple[list[CreditLifetime], list[InterestPayment]]:
        assert request.credentials.api_key == secret_key
        assert request.credentials.api_secret == secret_val
        assert request.symbol == "fUST"
        assert request.first_week_start_ms == MONDAY_0
        assert not request.allow_writable_key
        return b_credits, b_pay

    now_ms = MONDAY_0 + 8 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    exit_code = await report_ab_frr._amain(
        [
            "--registry-entry", "bot vs FRR auto-renew A/B",
            "--output", str(out),
            "--env-file", str(env_file),
            "--exchange-account-id", str(ACCOUNT_UUID),
            "--resamples", "500",
        ],
        load_a=fake_load_a,
        load_b=fake_load_b,
        now_ms=now_ms,
        environ={},
    )
    assert exit_code == 0

    md_text = out.read_text()
    json_path = out.with_suffix(".json")
    run_path = out.with_suffix(".run.json")
    assert json_path.is_file()
    assert run_path.is_file()

    # Never echo credentials into any output artifact.
    for path in (out, json_path, run_path):
        blob = path.read_text()
        assert secret_key not in blob
        assert secret_val not in blob

    data = json.loads(json_path.read_text())
    assert data["verdict"]["state"] == "BOT_WINS"
    assert len(data["weeks"]) == 8
    run_rec = json.loads(run_path.read_text())
    assert run_rec["runner"] == "report_ab_frr"
    assert len(run_rec["inputs"]) == 4
    assert run_rec["params"]["a_capital_fallback"] == "500"
    assert run_rec["params"]["b_capital_fallback"] == "300"
    assert run_rec["params"]["allow_writable_key"] is False
    assert "subaccount_api_key" not in run_rec["params"]
    assert "subaccount_api_secret" not in run_rec["params"]
    assert "BOT_WINS" in md_text


@pytest.mark.asyncio
async def test_load_arm_a_from_session_filters_account_and_currency() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from bfx_funding_bot.modules.live_validation.tables import (
        AttributionWeeklyRow,
        FundingInterestPaymentRow,
    )

    other_account = UUID("11111111-2222-4333-8444-555555555555")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: AttributionWeeklyRow.__table__.create(sync_conn)
            )
            await conn.run_sync(
                lambda sync_conn: FundingInterestPaymentRow.__table__.create(sync_conn)
            )
        sf = async_sessionmaker(engine, expire_on_commit=False)
        async with sf() as session:
            session.add_all([
                AttributionWeeklyRow(
                    account_id=str(ACCOUNT_UUID),
                    exchange_account_id=ACCOUNT_UUID,
                    cell="fUST_p2",
                    week_start_ms=MONDAY_0,
                    week_end_ms=MONDAY_0 + WEEK_MS,
                    n_fills=4,
                    gross_interest_usdt=Decimal("1.0"),
                    net_interest_usdt=Decimal("0.85"),
                    capital_days=Decimal("3500"),
                ),
                AttributionWeeklyRow(
                    account_id=str(other_account),
                    exchange_account_id=other_account,
                    cell="fUST_p2",
                    week_start_ms=MONDAY_0,
                    week_end_ms=MONDAY_0 + WEEK_MS,
                    n_fills=9,
                    gross_interest_usdt=Decimal("9.0"),
                    net_interest_usdt=Decimal("7.65"),
                    capital_days=Decimal("3500"),
                ),
                FundingInterestPaymentRow(
                    exchange_account_id=ACCOUNT_UUID,
                    ledger_id=10,
                    currency="UST",
                    mts=MONDAY_0 + PAYOUT_LAG_MS + 3_600_000,
                    amount=Decimal("0.85"),
                    balance=Decimal("500.85"),
                    description="funding",
                ),
                FundingInterestPaymentRow(
                    exchange_account_id=ACCOUNT_UUID,
                    ledger_id=11,
                    currency="USD",
                    mts=MONDAY_0 + PAYOUT_LAG_MS + 3_600_000,
                    amount=Decimal("9.99"),
                    balance=Decimal("999.99"),
                    description="wrong currency",
                ),
            ])
            await session.commit()

        async with sf() as session:
            rows, payments = await report_ab_frr.load_arm_a_from_session(
                session, account_id=ACCOUNT_UUID, symbol="fUST",
            )
    finally:
        await engine.dispose()

    assert len(rows) == 1
    assert rows[0].cell == "fUST_p2"
    assert rows[0].net_interest_usdt == Decimal("0.85")
    assert [p.ledger_id for p in payments] == [10]
    assert payments[0].wallet == "funding"
