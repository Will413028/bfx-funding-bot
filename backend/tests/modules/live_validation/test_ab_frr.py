"""Unit tests for bot-vs-FRR sub-account A/B evaluation (ADR 2026-09-22)."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bfx_funding_bot.external.bitfinex.auth_rest import (
    ActiveFundingCredit,
    FundingCreditRecord,
    InterestPayment,
    KeyPermissions,
)
from bfx_funding_bot.modules.live_validation.ab_frr import (
    EXTENDED_WEEKS,
    PRIMARY_WEEKS,
    AbConfig,
    AbInputs,
    AbVerdictState,
    ArmAWeekRow,
    BootstrapConfig,
    DenominatorOutcome,
    ab_report_to_json,
    credit_lifetimes_from_venue,
    evaluate_ab_frr,
    first_ab_week_start,
    render_ab_markdown,
    settled_ab_week_starts,
    write_permission_scopes,
)
from bfx_funding_bot.modules.live_validation.credit_attribution import (
    PAYOUT_LAG_MS,
    PAYOUT_SETTLE_MS,
    UNATTRIBUTED,
    CreditLifetime,
)
from bfx_funding_bot.modules.live_validation.interest_ledger import MS_PER_DAY
from bfx_funding_bot.modules.live_validation.weekly_attribution import WEEK_MS


def _ms(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(datetime(year, month, day, hour, tzinfo=UTC).timestamp() * 1000)


# 2026-09-28 is a Monday 00:00 UTC.
MONDAY_0 = _ms(2026, 9, 28, 0)


def _week_fixture(
    *,
    n_weeks: int,
    a_apr_pct: list[Decimal],
    b_apr_pct: list[Decimal],
    a_util: Decimal = Decimal("1.0"),
    b_util: Decimal = Decimal("0.8"),
    a_capital: Decimal = Decimal("500"),
    b_capital: Decimal = Decimal("300"),
    fills_per_week: int = 4,
) -> tuple[list[ArmAWeekRow], list[InterestPayment], list[CreditLifetime], list[InterestPayment]]:
    """Build synthetic A-arm and B-arm weekly series with exact known APRs.

    B-arm credits intentionally carry rate=0 (Bitfinex's FRR marker) to prove B-arm
    interest comes from the venue ledger while capital_days comes from credit lifetimes.
    """
    a_rows: list[ArmAWeekRow] = []
    a_payments: list[InterestPayment] = []
    b_credits: list[CreditLifetime] = []
    b_payments: list[InterestPayment] = []
    ledger_id = 1

    for idx in range(n_weeks):
        wk = MONDAY_0 + idx * WEEK_MS
        # A arm: capital_days = a_capital * 7 * a_util
        a_cap_days = a_capital * Decimal("7") * a_util
        a_net = a_apr_pct[idx] / Decimal("100") / Decimal("365") * a_cap_days
        a_rows.append(ArmAWeekRow(
            cell="fUST_p2",
            week_start_ms=wk,
            n_fills=fills_per_week,
            net_interest_usdt=a_net,
            capital_days=a_cap_days,
        ))
        # Ledger payout lands inside the +1 day shifted window; daily payout 1/7th of week.
        a_daily = a_net / Decimal("7")
        b_cap_days = b_capital * Decimal("7") * b_util
        b_net = b_apr_pct[idx] / Decimal("100") / Decimal("365") * b_cap_days
        b_daily = b_net / Decimal("7")

        for day in range(7):
            payout_mts = wk + PAYOUT_LAG_MS + day * MS_PER_DAY + 2 * 3_600_000
            a_payments.append(InterestPayment(
                ledger_id=ledger_id, currency="UST", wallet="funding",
                mts=payout_mts, amount=a_daily, balance=a_capital + a_daily,
                description="Margin Funding Payment on wallet funding",
            ))
            ledger_id += 1
            b_payments.append(InterestPayment(
                ledger_id=ledger_id, currency="UST", wallet="funding",
                mts=payout_mts, amount=b_daily, balance=b_capital + b_daily,
                description="Margin Funding Payment on wallet funding",
            ))
            ledger_id += 1

        # One FRR credit (rate=0!) covering b_util of the week.
        held_ms = int(Decimal(WEEK_MS) * b_util)
        if held_ms > 0:
            b_credits.append(CreditLifetime(
                credit_id=str(1000 + idx),
                symbol="fUST",
                amount=b_capital,
                rate=Decimal("0"),
                period_days=2,
                mts_create=wk,
                opened_ms=wk,
                closed_ms=wk + held_ms,
            ))

    return a_rows, a_payments, b_credits, b_payments


def test_first_ab_week_start_aligns_to_monday_on_or_after_start() -> None:
    assert first_ab_week_start(MONDAY_0) == MONDAY_0
    # Wednesday 2026-09-23 -> next Monday 2026-09-28
    assert first_ab_week_start(_ms(2026, 9, 23, 12)) == MONDAY_0
    # One ms after Monday 00:00 -> next Monday
    assert first_ab_week_start(MONDAY_0 + 1) == MONDAY_0 + WEEK_MS


def test_settled_ab_week_starts_respects_payout_lag_and_settle_margin() -> None:
    # Mid-way through week 1: 0 settled, 1 unsettled.
    settled, unsettled = settled_ab_week_starts(MONDAY_0, now_ms=MONDAY_0 + WEEK_MS - 1, max_weeks=8)
    assert settled == []
    assert unsettled == 1

    # 1 ms before week 1 settles: week 1 is awaiting payout settle AND week 2 has started.
    week1_settled_at = MONDAY_0 + WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    settled, unsettled = settled_ab_week_starts(MONDAY_0, now_ms=week1_settled_at - 1, max_weeks=8)
    assert settled == []
    assert unsettled == 2

    settled, unsettled = settled_ab_week_starts(MONDAY_0, now_ms=week1_settled_at, max_weeks=8)
    assert settled == [MONDAY_0]
    assert unsettled == 1  # week 2 has started (30h in) and is not settled yet


def test_credit_lifetimes_deduplicates_and_prefixes_loans() -> None:
    ended_credit = FundingCreditRecord(
        credit_id=101, symbol="fUST", side=1, mts_create=MONDAY_0 + 1000,
        mts_update=MONDAY_0 + 2000, amount=Decimal("200"), status="CLOSED",
        rate=Decimal("0"), period_days=2, mts_opening=MONDAY_0,
        mts_last_payout=MONDAY_0 + MS_PER_DAY,
    )
    ended_unsettled = FundingCreditRecord(
        credit_id=102, symbol="fUST", side=1, mts_create=MONDAY_0,
        mts_update=MONDAY_0, amount=Decimal("200"), status="ACTIVE",
        rate=Decimal("0"), period_days=2, mts_opening=MONDAY_0,
        mts_last_payout=None,
    )
    ended_loan = FundingCreditRecord(
        credit_id=101, symbol="fUST", side=1, mts_create=MONDAY_0,
        mts_update=MONDAY_0 + 1000, amount=Decimal("200"), status="CLOSED",
        rate=Decimal("0"), period_days=2, mts_opening=MONDAY_0,
        mts_last_payout=MONDAY_0 + 1000,
    )
    active_dup = ActiveFundingCredit(
        credit_id="101", symbol="fUST", amount=Decimal("200"), rate=0.0,
        period_days=2, status="ACTIVE", mts_created=MONDAY_0 + 1000, mts_opening=MONDAY_0,
    )
    active_new = ActiveFundingCredit(
        credit_id="202", symbol="fUST", amount=Decimal("150"), rate=0.0,
        period_days=2, status="ACTIVE", mts_created=MONDAY_0 + MS_PER_DAY,
        mts_opening=MONDAY_0 + MS_PER_DAY,
    )
    active_other_sym = ActiveFundingCredit(
        credit_id="303", symbol="fUSD", amount=Decimal("150"), rate=0.0,
        period_days=2, status="ACTIVE", mts_created=MONDAY_0, mts_opening=MONDAY_0,
    )

    lifetimes = credit_lifetimes_from_venue(
        ended_credits=[ended_credit, ended_unsettled],
        ended_loans=[ended_loan],
        active_credits=[active_dup, active_new, active_other_sym],
        active_loans=[],
        symbol="fUST",
    )
    ids = {c.credit_id for c in lifetimes}
    assert ids == {"101", "loan:101", "202"}
    # Loan ended at +1000ms, credit created at +1000ms -> zero overlap in held_ms.
    by_id = {c.credit_id: c for c in lifetimes}
    assert by_id["loan:101"].held_ms(MONDAY_0, MONDAY_0 + WEEK_MS, now_ms=MONDAY_0 + WEEK_MS) == 1000
    assert by_id["101"].start_ms == MONDAY_0 + 1000
    assert by_id["101"].held_ms(MONDAY_0, MONDAY_0 + WEEK_MS, now_ms=MONDAY_0 + WEEK_MS) == MS_PER_DAY - 1000


def test_bot_wins_when_both_denominators_ci_above_zero() -> None:
    a_aprs = [Decimal("9.5"), Decimal("9.2"), Decimal("10.0"), Decimal("9.8"),
              Decimal("9.4"), Decimal("9.6"), Decimal("9.9"), Decimal("9.7")]
    b_aprs = [Decimal("7.0"), Decimal("7.1"), Decimal("7.2"), Decimal("6.9"),
              Decimal("7.0"), Decimal("7.3"), Decimal("7.1"), Decimal("7.0")]
    a_rows, a_pay, b_cred, b_pay = _week_fixture(
        n_weeks=8, a_apr_pct=a_aprs, b_apr_pct=b_aprs,
        a_util=Decimal("0.95"), b_util=Decimal("0.75"),
    )
    now_ms = MONDAY_0 + 8 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    report = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS),
        inputs=AbInputs(a_rows, a_pay, b_cred, b_pay),
        now_ms=now_ms,
        bootstrap=BootstrapConfig(resamples=1000),
    )
    assert report.verdict.state is AbVerdictState.BOT_WINS
    assert report.realized.outcome is DenominatorOutcome.A_WINS
    assert report.budget.outcome is DenominatorOutcome.A_WINS
    assert report.realized.ci_low_pp is not None and report.realized.ci_low_pp > 0
    assert report.budget.ci_low_pp is not None and report.budget.ci_low_pp > 0
    assert report.b_mean_utilization is not None
    assert abs(report.b_mean_utilization - Decimal("0.75")) < Decimal("0.01")


def test_frr_wins_when_both_denominators_ci_below_zero() -> None:
    a_aprs = [Decimal("6.0"), Decimal("6.2"), Decimal("5.8"), Decimal("6.1"),
              Decimal("6.0"), Decimal("5.9"), Decimal("6.2"), Decimal("6.0")]
    b_aprs = [Decimal("8.5"), Decimal("8.4"), Decimal("8.8"), Decimal("8.6"),
              Decimal("8.7"), Decimal("8.3"), Decimal("8.5"), Decimal("8.6")]
    a_rows, a_pay, b_cred, b_pay = _week_fixture(
        n_weeks=8, a_apr_pct=a_aprs, b_apr_pct=b_aprs,
        a_util=Decimal("0.90"), b_util=Decimal("0.95"),
    )
    now_ms = MONDAY_0 + 8 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    report = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS),
        inputs=AbInputs(a_rows, a_pay, b_cred, b_pay),
        now_ms=now_ms,
        bootstrap=BootstrapConfig(resamples=1000),
    )
    assert report.verdict.state is AbVerdictState.FRR_WINS
    assert report.realized.outcome is DenominatorOutcome.B_WINS
    assert report.budget.outcome is DenominatorOutcome.B_WINS


def test_straddling_zero_extends_at_8_weeks_and_is_inconclusive_at_12_weeks() -> None:
    # Alternating +1 and -1 pp diffs across weeks -> CI straddles 0.
    a_aprs = [Decimal("8.5"), Decimal("6.5")] * 6
    b_aprs = [Decimal("7.5"), Decimal("7.5")] * 6
    a_rows, a_pay, b_cred, b_pay = _week_fixture(
        n_weeks=12, a_apr_pct=a_aprs, b_apr_pct=b_aprs,
        a_util=Decimal("0.90"), b_util=Decimal("0.90"),
    )
    now_8 = MONDAY_0 + 8 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    r8 = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS),
        inputs=AbInputs(a_rows, a_pay, b_cred, b_pay),
        now_ms=now_8, bootstrap=BootstrapConfig(resamples=1000),
    )
    assert r8.verdict.state is AbVerdictState.EXTEND_4_WEEKS

    now_12 = MONDAY_0 + 12 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    r12 = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=EXTENDED_WEEKS),
        inputs=AbInputs(a_rows, a_pay, b_cred, b_pay),
        now_ms=now_12, bootstrap=BootstrapConfig(resamples=1000),
    )
    # ADR 2026-09-23 Amendment: never claim "non-inferior" when straddling 0 after extension.
    assert r12.verdict.state is AbVerdictState.INCONCLUSIVE
    assert "non-inferior" not in r12.verdict.reason.lower() or "no non-inferiority" in r12.verdict.reason.lower()


def test_denominators_disagreeing_never_declares_winner() -> None:
    # B arm gets higher deployed rate (10% vs 8%), but sits mostly idle (util 0.5 vs 1.0),
    # so budget APR is higher for A (8% vs 5%) while realized APR is higher for B (8% vs 10%).
    a_aprs = [Decimal("8.0")] * 8
    b_aprs = [Decimal("10.0")] * 8
    a_rows, a_pay, b_cred, b_pay = _week_fixture(
        n_weeks=8, a_apr_pct=a_aprs, b_apr_pct=b_aprs,
        a_util=Decimal("1.0"), b_util=Decimal("0.5"),
    )
    now_8 = MONDAY_0 + 8 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    report = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS),
        inputs=AbInputs(a_rows, a_pay, b_cred, b_pay),
        now_ms=now_8, bootstrap=BootstrapConfig(resamples=1000),
    )
    assert report.realized.outcome is DenominatorOutcome.B_WINS
    assert report.budget.outcome is DenominatorOutcome.A_WINS
    assert report.verdict.state is AbVerdictState.EXTEND_4_WEEKS


def test_insufficient_data_when_fewer_than_20_a_fills_or_fewer_than_target_weeks() -> None:
    a_aprs = [Decimal("9.5")] * 8
    b_aprs = [Decimal("7.0")] * 8
    a_rows, a_pay, b_cred, b_pay = _week_fixture(
        n_weeks=8, a_apr_pct=a_aprs, b_apr_pct=b_aprs, fills_per_week=2,  # 16 < 20
    )
    now_8 = MONDAY_0 + 8 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    low_fills = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS),
        inputs=AbInputs(a_rows, a_pay, b_cred, b_pay),
        now_ms=now_8, bootstrap=BootstrapConfig(resamples=1000),
    )
    assert low_fills.verdict.state is AbVerdictState.INSUFFICIENT_DATA
    assert low_fills.verdict.a_total_fills == 16

    now_4 = MONDAY_0 + 4 * WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    a_rows_ok, a_pay_ok, b_cred_ok, b_pay_ok = _week_fixture(
        n_weeks=4, a_apr_pct=a_aprs[:4], b_apr_pct=b_aprs[:4], fills_per_week=6,
    )
    short_window = evaluate_ab_frr(
        config=AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS),
        inputs=AbInputs(a_rows_ok, a_pay_ok, b_cred_ok, b_pay_ok),
        now_ms=now_4, bootstrap=BootstrapConfig(resamples=1000),
    )
    assert short_window.verdict.state is AbVerdictState.INSUFFICIENT_DATA
    assert short_window.verdict.settled_weeks == 4


def test_filters_non_funding_wallet_payouts_tracks_unattributed_and_uses_fallback_on_zero_fill() -> None:
    a_rows = [
        ArmAWeekRow("fUST_p2", MONDAY_0, 5, Decimal("1.0"), Decimal("3500")),
        ArmAWeekRow(UNATTRIBUTED, MONDAY_0, 1, Decimal("0.2"), Decimal("500")),
        ArmAWeekRow("fUSD_p2", MONDAY_0, 3, Decimal("9.0"), Decimal("3500")),  # different symbol
    ]
    a_pay = [
        InterestPayment(1, "UST", "funding", MONDAY_0 + PAYOUT_LAG_MS + 3_600_000,
                        Decimal("1.0"), Decimal("501.0"), "funding"),
        # Margin wallet payout must be ignored.
        InterestPayment(2, "UST", "margin", MONDAY_0 + PAYOUT_LAG_MS + 3_600_000,
                        Decimal("99.0"), Decimal("999.0"), "margin"),
    ]
    now_ms = MONDAY_0 + WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
    report = evaluate_ab_frr(
        config=AbConfig(
            symbol="fUST", start_ms=MONDAY_0, target_weeks=PRIMARY_WEEKS,
            b_capital_fallback=Decimal("300"), b_arm_period=7,
        ),
        inputs=AbInputs(a_rows, a_pay, [], []),
        now_ms=now_ms,
        bootstrap=BootstrapConfig(resamples=100),
    )
    assert len(report.weeks) == 1
    wk = report.weeks[0]
    assert wk.arm_a.capital_days == Decimal("3500")
    assert wk.arm_a.ledger_net_interest_usdt == Decimal("1.0")
    assert report.a_unattributed_capital_days == Decimal("500")
    assert wk.arm_b.budget_balance_usdt == Decimal("300")
    assert wk.arm_b.budget_apr_net_pct == Decimal("0")
    assert wk.arm_b.realized_apr_net_pct is None
    assert any("unattributed" in c.lower() for c in report.caveats)
    assert any("period" in c.lower() and "7" in c for c in report.caveats)

    md = render_ab_markdown(report)
    payload = ab_report_to_json(report)
    assert "bot vs frr" in md.lower()
    verdict_json = payload["verdict"]
    assert isinstance(verdict_json, dict)
    assert verdict_json["state"] == "INSUFFICIENT_DATA"


def test_write_permission_scopes_flags_any_write_capability() -> None:
    ro = KeyPermissions(scopes={"wallets": (True, False), "funding": (True, False)})
    assert write_permission_scopes(ro) == []
    rw = KeyPermissions(scopes={"wallets": (True, False), "funding": (True, True), "withdraw": (False, True)})
    assert write_permission_scopes(rw) == ["funding", "withdraw"]


@pytest.mark.parametrize("bad_weeks", [0, -1, 4])
def test_config_rejects_invalid_target_weeks(bad_weeks: int) -> None:
    with pytest.raises(ValueError, match="target_weeks"):
        AbConfig(symbol="fUST", start_ms=MONDAY_0, target_weeks=bad_weeks)
