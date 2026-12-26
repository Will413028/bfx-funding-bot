"""Bot vs FRR auto-renew sub-account A/B evaluation (ADR 2026-09-22).

Pure, I/O-free math and report rendering.

- A arm (bot on master account): deployed ``capital_days`` and ``net_interest`` from
  ``attribution_weekly`` for the target symbol's cells; whole-wallet net interest
  and funding-wallet balance from ``funding_interest_payments`` (venue ledger).
- B arm (FRR auto-renew on an isolated sub-account): deployed ``capital_days`` from
  the sub-account's venue credit/loan history and active credits/loans (Bitfinex
  marks FRR credits with rate=0, so net interest and funding-wallet balance come
  from the sub-account's venue ledger category 28 funding payouts).
- Both arms are aligned to the same settled UTC calendar weeks (starting at the
  first Monday 00:00 UTC on or after ``start_ms``) with the same one-day ledger
  payout shift (``PAYOUT_LAG_MS``) and settlement margin (``PAYOUT_SETTLE_MS``).
- Verdict follows ADR 2026-09-22 D2 and its 2026-09-23 Amendment: paired weekly
  differences (A - B) with 95% percentile bootstrap CI on both denominators; after
  the single allowed 4-week extension (12 weeks total), straddling zero closes as
  ``INCONCLUSIVE`` (never "non-inferior": no non-inferiority margin is set).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum

from bfx_funding_bot.external.bitfinex.auth_rest import (
    LOAN_ID_PREFIX,
    ActiveFundingCredit,
    FundingCreditRecord,
    InterestPayment,
    KeyPermissions,
)
from bfx_funding_bot.modules.live_validation.credit_attribution import (
    PAYOUT_LAG_MS,
    PAYOUT_SETTLE_MS,
    RECONCILE_ABS_TOL,
    RECONCILE_REL_TOL,
    UNATTRIBUTED,
    CreditLifetime,
)
from bfx_funding_bot.modules.live_validation.interest_ledger import (
    MS_PER_DAY,
    funding_currency,
    summarize_interest,
    wallet_balance_basis,
)
from bfx_funding_bot.modules.live_validation.weekly_attribution import (
    WEEK_MS,
    calendar_week_start,
)
from bfx_funding_bot.modules.performance.oos_profitability import bootstrap_ci

PRIMARY_WEEKS = 8
EXTENDED_WEEKS = 12
ALLOWED_TARGET_WEEKS = frozenset({PRIMARY_WEEKS, EXTENDED_WEEKS})
MIN_A_FILLS = 20
DEFAULT_BOOTSTRAP_RESAMPLES = 10_000
DEFAULT_BOOTSTRAP_SEED = 12345

_ZERO = Decimal("0")
_DAYS_PER_WEEK = Decimal("7")
_DAYS_PER_YEAR = Decimal("365")
_HUNDRED = Decimal("100")
_MS_PER_DAY = Decimal(MS_PER_DAY)
_MAX_UTILIZATION_TOL = Decimal("1.05")

BASE_CAVEATS: tuple[str, ...] = (
    "Small-capital, single-symbol A/B; results do not extrapolate linearly to large capital.",
    "B arm uses Bitfinex auto-renew at FRR with fixed period=2 days, which is not fully "
    "isomorphic to multi-tenor FRR matching.",
    "Per ADR 2026-09-22 Amendment (2026-09-23), no non-inferiority margin is registered: "
    "a 95% CI straddling zero after the 4-week extension closes as INCONCLUSIVE, never "
    "'not worse than FRR'.",
    "B-arm FRR credits carry rate=0 in Bitfinex credit history, so B-arm net interest and "
    "wallet balance come from venue ledger category 28 funding payouts; this assumes the "
    "sub-account funding wallet holds only B-arm FRR lending for this currency.",
)


class DenominatorOutcome(StrEnum):
    A_WINS = "A_WINS"
    B_WINS = "B_WINS"
    STRADDLES_ZERO = "STRADDLES_ZERO"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class AbVerdictState(StrEnum):
    BOT_WINS = "BOT_WINS"
    FRR_WINS = "FRR_WINS"
    EXTEND_4_WEEKS = "EXTEND_4_WEEKS"
    INCONCLUSIVE = "INCONCLUSIVE"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    UNRELIABLE = "UNRELIABLE"


@dataclass(frozen=True)
class AbConfig:
    symbol: str
    start_ms: int
    target_weeks: int = PRIMARY_WEEKS
    min_a_fills: int = MIN_A_FILLS
    a_capital_fallback: Decimal | None = None
    b_capital_fallback: Decimal | None = None
    subaccount_label: str | None = None
    b_arm_period: int | None = None

    def __post_init__(self) -> None:
        if self.target_weeks not in ALLOWED_TARGET_WEEKS:
            raise ValueError(
                f"target_weeks must be one of {sorted(ALLOWED_TARGET_WEEKS)}, "
                f"got {self.target_weeks}"
            )
        if self.min_a_fills < 0:
            raise ValueError(f"min_a_fills must be non-negative, got {self.min_a_fills}")
        funding_currency(self.symbol)


@dataclass(frozen=True)
class ArmAWeekRow:
    """Projected row from ``attribution_weekly`` for one cell and calendar week."""

    cell: str
    week_start_ms: int
    n_fills: int
    net_interest_usdt: Decimal
    capital_days: Decimal


@dataclass(frozen=True)
class AbInputs:
    """Read-only data loaded for both arms before evaluation."""

    a_attribution_rows: Sequence[ArmAWeekRow]
    a_payments: Sequence[InterestPayment]
    b_credits: Sequence[CreditLifetime]
    b_payments: Sequence[InterestPayment]


@dataclass(frozen=True)
class BootstrapConfig:
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES
    seed: int = DEFAULT_BOOTSTRAP_SEED


@dataclass(frozen=True)
class ArmWeekMetrics:
    n_fills: int | None
    capital_days: Decimal
    net_interest_usdt: Decimal
    ledger_net_interest_usdt: Decimal
    ledger_payouts: int
    budget_balance_usdt: Decimal | None
    realized_apr_net_pct: Decimal | None
    budget_apr_net_pct: Decimal | None
    utilization: Decimal | None


@dataclass(frozen=True)
class PairedWeek:
    week_start_ms: int
    week_end_ms: int
    arm_a: ArmWeekMetrics
    arm_b: ArmWeekMetrics
    realized_diff_pp: Decimal | None
    budget_diff_pp: Decimal | None


@dataclass(frozen=True)
class DenominatorSummary:
    name: str
    n_paired_weeks: int
    mean_a_pct: Decimal | None
    mean_b_pct: Decimal | None
    mean_diff_pp: Decimal | None
    ci_low_pp: Decimal | None
    ci_high_pp: Decimal | None
    outcome: DenominatorOutcome


@dataclass(frozen=True)
class AbVerdict:
    state: AbVerdictState
    reason: str
    settled_weeks: int
    target_weeks: int
    a_total_fills: int
    min_a_fills: int


@dataclass(frozen=True)
class AbFrrReport:
    config: AbConfig
    as_of_ms: int
    weeks: tuple[PairedWeek, ...]
    unsettled_weeks: int
    a_unattributed_capital_days: Decimal
    b_mean_utilization: Decimal | None
    realized: DenominatorSummary
    budget: DenominatorSummary
    verdict: AbVerdict
    anomalies: tuple[str, ...]
    caveats: tuple[str, ...]


def first_ab_week_start(start_ms: int) -> int:
    """Week 1 starts at the first UTC Monday 00:00 on or after ``start_ms``."""
    monday = calendar_week_start(start_ms)
    return monday if monday == start_ms else monday + WEEK_MS


def settled_ab_week_starts(
    start_ms: int, *, now_ms: int, max_weeks: int,
) -> tuple[list[int], int]:
    """Return ``(settled_week_starts, unsettled_started_weeks)`` capped to ``max_weeks``.

    A week ``[wk, wk + WEEK_MS)`` is settled once its one-day-shifted ledger payout
    window plus ``PAYOUT_SETTLE_MS`` has elapsed.
    """
    wk = first_ab_week_start(start_ms)
    settled: list[int] = []
    unsettled = 0
    while len(settled) < max_weeks and wk < now_ms:
        settled_at = wk + WEEK_MS + PAYOUT_LAG_MS + PAYOUT_SETTLE_MS
        if now_ms >= settled_at:
            settled.append(wk)
        else:
            unsettled += 1
        wk += WEEK_MS
    return settled, unsettled


def write_permission_scopes(perms: KeyPermissions) -> list[str]:
    """Sorted Bitfinex API scopes that have write enabled (must be empty for B arm)."""
    return sorted(scope for scope, (_, can_write) in perms.scopes.items() if can_write)


def _record_to_lifetime(rec: FundingCreditRecord, *, is_loan: bool) -> CreditLifetime | None:
    if rec.mts_last_payout is None:
        return None
    prefix = LOAN_ID_PREFIX if is_loan else ""
    return CreditLifetime(
        credit_id=f"{prefix}{rec.credit_id}",
        symbol=rec.symbol,
        amount=abs(rec.amount),
        rate=rec.rate,
        period_days=rec.period_days,
        mts_create=rec.mts_create,
        opened_ms=rec.mts_opening,
        closed_ms=rec.mts_last_payout,
    )


def _active_to_lifetime(active: ActiveFundingCredit, *, is_loan: bool) -> CreditLifetime | None:
    created = active.mts_created if active.mts_created is not None else active.mts_opening
    opened = active.mts_opening if active.mts_opening is not None else active.mts_created
    if created is None or opened is None:
        return None
    cid = active.credit_id
    if is_loan and not cid.startswith(LOAN_ID_PREFIX):
        cid = f"{LOAN_ID_PREFIX}{cid}"
    return CreditLifetime(
        credit_id=cid,
        symbol=active.symbol,
        amount=abs(active.amount),
        rate=Decimal(str(active.rate)),
        period_days=active.period_days,
        mts_create=int(created),
        opened_ms=int(opened),
        closed_ms=None,
    )


def credit_lifetimes_from_venue(
    *,
    ended_credits: Sequence[FundingCreditRecord],
    ended_loans: Sequence[FundingCreditRecord],
    active_credits: Sequence[ActiveFundingCredit],
    active_loans: Sequence[ActiveFundingCredit],
    symbol: str,
) -> list[CreditLifetime]:
    """Merge ended and active credits/loans for ``symbol``, deduplicated by id."""
    seen: set[str] = set()
    out: list[CreditLifetime] = []

    def _add(item: CreditLifetime | None) -> None:
        if item is None or item.symbol != symbol or item.credit_id in seen:
            return
        seen.add(item.credit_id)
        out.append(item)

    for rec in ended_credits:
        _add(_record_to_lifetime(rec, is_loan=False))
    for rec in ended_loans:
        _add(_record_to_lifetime(rec, is_loan=True))
    for active in active_credits:
        _add(_active_to_lifetime(active, is_loan=False))
    for active in active_loans:
        _add(_active_to_lifetime(active, is_loan=True))
    return out


def _funding_payments(payments: Sequence[InterestPayment], currency: str) -> list[InterestPayment]:
    return [
        p for p in payments
        if p.currency == currency and p.wallet in (None, "funding")
    ]


def _ledger_week_budget(
    payments: Sequence[InterestPayment],
    *,
    currency: str,
    week_start_ms: int,
    fallback_balance: Decimal | None,
) -> tuple[Decimal, int, Decimal | None, Decimal | None]:
    lo = week_start_ms + PAYOUT_LAG_MS
    hi = lo + WEEK_MS
    summary = summarize_interest(payments, currency=currency, start_ms=lo, end_ms=hi)
    balance = summary.mean_balance
    if balance is None:
        # Look forward as well as backward so a zero-payout Week 1 before the first
        # payout in Week 2 gets 0% budget APR rather than being dropped.
        basis = wallet_balance_basis(payments, currency=currency)
        if basis is not None:
            candidate = basis(lo, hi)
            if candidate > _ZERO:
                balance = candidate
    if balance is None and fallback_balance is not None and fallback_balance > _ZERO:
        balance = fallback_balance
    apr = (
        summary.net_interest / balance / _DAYS_PER_WEEK * _DAYS_PER_YEAR * _HUNDRED
        if balance is not None and balance > _ZERO else None
    )
    return summary.net_interest, summary.payouts, balance, apr


def _utilization(capital_days: Decimal, balance: Decimal | None) -> Decimal | None:
    if balance is None or balance <= 0:
        return None
    return capital_days / (balance * _DAYS_PER_WEEK)


def _arm_a_week(
    *,
    week_start_ms: int,
    rows: Sequence[ArmAWeekRow],
    payments: Sequence[InterestPayment],
    currency: str,
    fallback_balance: Decimal | None,
) -> ArmWeekMetrics:
    n_fills = sum(r.n_fills for r in rows)
    capital_days = sum((r.capital_days for r in rows), _ZERO)
    net_interest = sum((r.net_interest_usdt for r in rows), _ZERO)
    realized_apr = (
        net_interest / capital_days * _DAYS_PER_YEAR * _HUNDRED
        if capital_days > 0 else None
    )
    ledger_net, payouts, balance, budget_apr = _ledger_week_budget(
        payments, currency=currency, week_start_ms=week_start_ms,
        fallback_balance=fallback_balance,
    )
    return ArmWeekMetrics(
        n_fills=n_fills,
        capital_days=capital_days,
        net_interest_usdt=net_interest,
        ledger_net_interest_usdt=ledger_net,
        ledger_payouts=payouts,
        budget_balance_usdt=balance,
        realized_apr_net_pct=realized_apr,
        budget_apr_net_pct=budget_apr,
        utilization=_utilization(capital_days, balance),
    )


def _arm_b_week(
    *,
    week_start_ms: int,
    config: AbConfig,
    credits: Sequence[CreditLifetime],
    payments: Sequence[InterestPayment],
    now_ms: int,
) -> ArmWeekMetrics:
    week_end = week_start_ms + WEEK_MS
    currency = funding_currency(config.symbol)
    capital_days = sum(
        (
            c.amount * Decimal(c.held_ms(week_start_ms, week_end, now_ms=now_ms)) / _MS_PER_DAY
            for c in credits if c.symbol == config.symbol
        ),
        _ZERO,
    )
    ledger_net, payouts, balance, budget_apr = _ledger_week_budget(
        payments, currency=currency, week_start_ms=week_start_ms,
        fallback_balance=config.b_capital_fallback,
    )
    # Bitfinex marks FRR credits with rate=0; ledger net interest is the true numerator.
    realized_apr = (
        ledger_net / capital_days * _DAYS_PER_YEAR * _HUNDRED
        if capital_days > 0 else None
    )
    return ArmWeekMetrics(
        n_fills=None,
        capital_days=capital_days,
        net_interest_usdt=ledger_net,
        ledger_net_interest_usdt=ledger_net,
        ledger_payouts=payouts,
        budget_balance_usdt=balance,
        realized_apr_net_pct=realized_apr,
        budget_apr_net_pct=budget_apr,
        utilization=_utilization(capital_days, balance),
    )


def _mean(xs: list[Decimal]) -> Decimal:
    return sum(xs, _ZERO) / Decimal(len(xs))


def _summarize_denominator(
    name: str,
    pairs: Sequence[tuple[Decimal, Decimal]],
    *,
    resamples: int,
    seed: int,
) -> DenominatorSummary:
    if not pairs:
        return DenominatorSummary(
            name=name, n_paired_weeks=0, mean_a_pct=None, mean_b_pct=None,
            mean_diff_pp=None, ci_low_pp=None, ci_high_pp=None,
            outcome=DenominatorOutcome.INSUFFICIENT_DATA,
        )
    a_vals = [a for a, _ in pairs]
    b_vals = [b for _, b in pairs]
    diffs = [a - b for a, b in pairs]
    mean_a = _mean(a_vals)
    mean_b = _mean(b_vals)
    mean_diff = _mean(diffs)
    if len(diffs) < 2:
        return DenominatorSummary(
            name=name, n_paired_weeks=len(diffs), mean_a_pct=mean_a, mean_b_pct=mean_b,
            mean_diff_pp=mean_diff, ci_low_pp=None, ci_high_pp=None,
            outcome=DenominatorOutcome.INSUFFICIENT_DATA,
        )
    ci_low, ci_high = bootstrap_ci(diffs, _mean, n_resamples=resamples, seed=seed)
    if ci_low > _ZERO:
        outcome = DenominatorOutcome.A_WINS
    elif ci_high < _ZERO:
        outcome = DenominatorOutcome.B_WINS
    else:
        outcome = DenominatorOutcome.STRADDLES_ZERO
    return DenominatorSummary(
        name=name, n_paired_weeks=len(diffs), mean_a_pct=mean_a, mean_b_pct=mean_b,
        mean_diff_pp=mean_diff, ci_low_pp=ci_low, ci_high_pp=ci_high,
        outcome=outcome,
    )


def _check_week_anomalies(wk: PairedWeek) -> list[str]:
    """Independent anchor checks for one settled week (refuse verdict if broken)."""
    label = _fmt_date(wk.week_start_ms)
    issues: list[str] = []

    # A arm: attribution_weekly bot-cell net interest vs venue ledger net interest.
    a_diff = abs(wk.arm_a.net_interest_usdt - wk.arm_a.ledger_net_interest_usdt)
    a_tol = max(RECONCILE_REL_TOL * abs(wk.arm_a.ledger_net_interest_usdt), RECONCILE_ABS_TOL)
    if a_diff > a_tol:
        issues.append(
            f"week {label}: A-arm attribution net ({wk.arm_a.net_interest_usdt:.6f}) "
            f"diverges from venue ledger ({wk.arm_a.ledger_net_interest_usdt:.6f}) "
            f"by {a_diff:.6f} (> tol {a_tol:.6f})"
        )

    # B arm: credit history capital_days vs venue ledger payouts consistency.
    if wk.arm_b.ledger_net_interest_usdt > RECONCILE_ABS_TOL and wk.arm_b.capital_days <= _ZERO:
        issues.append(
            f"week {label}: B-arm ledger paid {wk.arm_b.ledger_net_interest_usdt:.6f} "
            "with 0 credit capital-days (missing credit/loan history)"
        )
    if wk.arm_b.capital_days > _ZERO and wk.arm_b.ledger_payouts == 0:
        issues.append(
            f"week {label}: B-arm has {wk.arm_b.capital_days:.2f} credit capital-days "
            "with 0 settled ledger payouts (missing ledger data)"
        )
    if wk.arm_b.utilization is not None and wk.arm_b.utilization > _MAX_UTILIZATION_TOL:
        issues.append(
            f"week {label}: B-arm utilization {wk.arm_b.utilization:.2f} exceeds "
            f"{_MAX_UTILIZATION_TOL} (possible double-counted credits or stale balance)"
        )
    return issues


def _insufficient_reason(
    *,
    settled_weeks: int,
    config: AbConfig,
    a_total_fills: int,
    realized: DenominatorSummary,
    budget: DenominatorSummary,
) -> str | None:
    if settled_weeks < config.target_weeks:
        return f"only {settled_weeks} of {config.target_weeks} settled weeks available"
    if a_total_fills < config.min_a_fills:
        return f"A-arm fills ({a_total_fills}) below ADR minimum ({config.min_a_fills})"
    if realized.n_paired_weeks < config.target_weeks:
        return (
            f"realized_apr has only {realized.n_paired_weeks} of "
            f"{config.target_weeks} paired weeks"
        )
    if budget.n_paired_weeks < config.target_weeks:
        return (
            f"budget_apr has only {budget.n_paired_weeks} of "
            f"{config.target_weeks} paired weeks"
        )
    return None


def _decide_ab_verdict(
    *,
    config: AbConfig,
    weeks: Sequence[PairedWeek],
    realized: DenominatorSummary,
    budget: DenominatorSummary,
    anomalies: Sequence[str],
) -> AbVerdict:
    settled_weeks = len(weeks)
    a_total_fills = sum(wk.arm_a.n_fills or 0 for wk in weeks)

    def _verdict(state: AbVerdictState, reason: str) -> AbVerdict:
        return AbVerdict(
            state=state, reason=reason, settled_weeks=settled_weeks,
            target_weeks=config.target_weeks, a_total_fills=a_total_fills,
            min_a_fills=config.min_a_fills,
        )

    if anomalies:
        return _verdict(
            AbVerdictState.UNRELIABLE,
            f"{len(anomalies)} anchor reconciliation failure(s): {anomalies[0]}",
        )
    shortfall = _insufficient_reason(
        settled_weeks=settled_weeks, config=config, a_total_fills=a_total_fills,
        realized=realized, budget=budget,
    )
    if shortfall is not None:
        return _verdict(AbVerdictState.INSUFFICIENT_DATA, shortfall)
    if (
        realized.outcome is DenominatorOutcome.A_WINS
        and budget.outcome is DenominatorOutcome.A_WINS
    ):
        return _verdict(
            AbVerdictState.BOT_WINS,
            "95% CI strictly above 0 on both realized_apr and budget_apr",
        )
    if (
        realized.outcome is DenominatorOutcome.B_WINS
        and budget.outcome is DenominatorOutcome.B_WINS
    ):
        return _verdict(
            AbVerdictState.FRR_WINS,
            "95% CI strictly below 0 on both realized_apr and budget_apr",
        )
    detail = (
        f"denominators disagree (realized={realized.outcome.value}, "
        f"budget={budget.outcome.value})"
        if realized.outcome != budget.outcome
        else "95% CI straddles 0"
    )
    if settled_weeks < EXTENDED_WEEKS:
        return _verdict(
            AbVerdictState.EXTEND_4_WEEKS,
            f"{detail} at {settled_weeks} weeks; extend once by 4 weeks (to {EXTENDED_WEEKS})",
        )
    return _verdict(
        AbVerdictState.INCONCLUSIVE,
        f"{detail} after {settled_weeks} weeks; closed INCONCLUSIVE "
        "(no non-inferiority margin registered per ADR 2026-09-23 Amendment)",
    )


def _group_arm_a_rows(
    rows: Sequence[ArmAWeekRow], *, symbol: str, settled: Sequence[int],
) -> tuple[dict[int, list[ArmAWeekRow]], Decimal]:
    cell_prefix = f"{symbol}_"
    settled_set = set(settled)
    by_week: dict[int, list[ArmAWeekRow]] = {wk: [] for wk in settled}
    unattributed_days = _ZERO
    for row in rows:
        if row.week_start_ms not in settled_set:
            continue
        if row.cell == UNATTRIBUTED:
            unattributed_days += row.capital_days
        elif row.cell.startswith(cell_prefix):
            by_week[row.week_start_ms].append(row)
    return by_week, unattributed_days


def _build_caveats(config: AbConfig, *, unattributed_days: Decimal) -> tuple[str, ...]:
    caveats = list(BASE_CAVEATS)
    if unattributed_days > _ZERO:
        caveats.append(
            f"Master account had {unattributed_days:.2f} account-wide unattributed "
            "capital-days in attribution_weekly (not broken down by symbol); any "
            "material mismatch on this currency is flagged by the A-arm anchor check."
        )
    if config.b_arm_period is not None and config.b_arm_period != 2:
        caveats.append(
            f"B-arm auto-renew period recorded as {config.b_arm_period} days, deviating "
            "from ADR 2026-09-22 D2 (period=2)."
        )
    return tuple(caveats)


def _pair_week(
    *,
    wk: int,
    config: AbConfig,
    a_rows: Sequence[ArmAWeekRow],
    inputs: AbInputs,
    now_ms: int,
) -> PairedWeek:
    currency = funding_currency(config.symbol)
    arm_a = _arm_a_week(
        week_start_ms=wk, rows=a_rows, payments=inputs.a_payments,
        currency=currency, fallback_balance=config.a_capital_fallback,
    )
    arm_b = _arm_b_week(
        week_start_ms=wk, config=config, credits=inputs.b_credits,
        payments=inputs.b_payments, now_ms=now_ms,
    )
    r_diff = (
        arm_a.realized_apr_net_pct - arm_b.realized_apr_net_pct
        if arm_a.realized_apr_net_pct is not None and arm_b.realized_apr_net_pct is not None
        else None
    )
    b_diff = (
        arm_a.budget_apr_net_pct - arm_b.budget_apr_net_pct
        if arm_a.budget_apr_net_pct is not None and arm_b.budget_apr_net_pct is not None
        else None
    )
    return PairedWeek(
        week_start_ms=wk, week_end_ms=wk + WEEK_MS,
        arm_a=arm_a, arm_b=arm_b,
        realized_diff_pp=r_diff, budget_diff_pp=b_diff,
    )


def evaluate_ab_frr(
    *,
    config: AbConfig,
    inputs: AbInputs,
    now_ms: int,
    bootstrap: BootstrapConfig | None = None,
) -> AbFrrReport:
    """Compute weekly A-vs-B paired comparison and ADR 2026-09-22 verdict."""
    boot = bootstrap if bootstrap is not None else BootstrapConfig()
    currency = funding_currency(config.symbol)
    filtered = AbInputs(
        a_attribution_rows=inputs.a_attribution_rows,
        a_payments=_funding_payments(inputs.a_payments, currency),
        b_credits=inputs.b_credits,
        b_payments=_funding_payments(inputs.b_payments, currency),
    )
    settled, unsettled = settled_ab_week_starts(
        config.start_ms, now_ms=now_ms, max_weeks=config.target_weeks,
    )
    by_week, unattributed_days = _group_arm_a_rows(
        filtered.a_attribution_rows, symbol=config.symbol, settled=settled,
    )
    weeks = tuple(
        _pair_week(wk=wk, config=config, a_rows=by_week[wk], inputs=filtered, now_ms=now_ms)
        for wk in settled
    )
    realized_pairs = [
        (wk.arm_a.realized_apr_net_pct, wk.arm_b.realized_apr_net_pct)
        for wk in weeks
        if wk.arm_a.realized_apr_net_pct is not None and wk.arm_b.realized_apr_net_pct is not None
    ]
    budget_pairs = [
        (wk.arm_a.budget_apr_net_pct, wk.arm_b.budget_apr_net_pct)
        for wk in weeks
        if wk.arm_a.budget_apr_net_pct is not None and wk.arm_b.budget_apr_net_pct is not None
    ]
    b_utils = [wk.arm_b.utilization for wk in weeks if wk.arm_b.utilization is not None]

    realized = _summarize_denominator(
        "realized_apr", realized_pairs, resamples=boot.resamples, seed=boot.seed,
    )
    budget = _summarize_denominator(
        "budget_apr", budget_pairs, resamples=boot.resamples, seed=boot.seed,
    )
    anomalies = tuple(issue for wk in weeks for issue in _check_week_anomalies(wk))
    verdict = _decide_ab_verdict(
        config=config, weeks=weeks, realized=realized, budget=budget, anomalies=anomalies,
    )
    return AbFrrReport(
        config=config,
        as_of_ms=now_ms,
        weeks=weeks,
        unsettled_weeks=unsettled,
        a_unattributed_capital_days=unattributed_days,
        b_mean_utilization=_mean(b_utils) if b_utils else None,
        realized=realized,
        budget=budget,
        verdict=verdict,
        anomalies=anomalies,
        caveats=_build_caveats(config, unattributed_days=unattributed_days),
    )


def _fmt_pct(value: Decimal | None, *, signed: bool = False) -> str:
    if value is None:
        return "-"
    return f"{value:+.2f}%" if signed else f"{value:.2f}%"


def _fmt_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def _denom_line(d: DenominatorSummary) -> str:
    ci = (
        f"[{_fmt_pct(d.ci_low_pp, signed=True)}, {_fmt_pct(d.ci_high_pp, signed=True)}]"
        if d.ci_low_pp is not None and d.ci_high_pp is not None else "-"
    )
    return (
        f"| {d.name} | {d.n_paired_weeks} | {_fmt_pct(d.mean_a_pct)} | {_fmt_pct(d.mean_b_pct)} "
        f"| {_fmt_pct(d.mean_diff_pp, signed=True)} | {ci} | {d.outcome.value} |"
    )


def render_ab_markdown(report: AbFrrReport) -> str:
    v = report.verdict
    util_text = _fmt_pct(
        report.b_mean_utilization * _HUNDRED if report.b_mean_utilization is not None else None
    )
    lines = [
        f"# Bot vs FRR auto-renew A/B ({report.config.symbol})",
        "",
        f"- **As of (UTC)**: {datetime.fromtimestamp(report.as_of_ms / 1000, tz=UTC).isoformat()}",
        f"- **Week 1 start (UTC)**: {_fmt_date(first_ab_week_start(report.config.start_ms))}",
        f"- **Verdict**: **{v.state.value}** — {v.reason}",
        f"- **Progress**: {v.settled_weeks}/{v.target_weeks} settled weeks "
        f"({report.unsettled_weeks} unsettled); A-arm fills: {v.a_total_fills} (min {v.min_a_fills})",
        f"- **B-arm mean utilization**: {util_text}",
    ]
    if report.config.subaccount_label:
        lines.append(f"- **B-arm sub-account label**: `{report.config.subaccount_label}`")
    lines += [
        "",
        "## Paired summary (A − B, net of 15% fee)",
        "",
        "| denominator | paired weeks | mean A | mean B | mean diff (A−B) | 95% bootstrap CI | outcome |",
        "|---|---:|---:|---:|---:|---|---|",
        _denom_line(report.realized),
        _denom_line(report.budget),
        "",
        "## Weekly breakdown",
        "",
        "| week (UTC) | A fills | A realized | B realized | diff (realized) "
        "| A budget | B budget | diff (budget) | B util |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for wk in report.weeks:
        b_util = (
            wk.arm_b.utilization * _HUNDRED if wk.arm_b.utilization is not None else None
        )
        lines.append(
            f"| {_fmt_date(wk.week_start_ms)} | {wk.arm_a.n_fills or 0} "
            f"| {_fmt_pct(wk.arm_a.realized_apr_net_pct)} | {_fmt_pct(wk.arm_b.realized_apr_net_pct)} "
            f"| {_fmt_pct(wk.realized_diff_pp, signed=True)} "
            f"| {_fmt_pct(wk.arm_a.budget_apr_net_pct)} | {_fmt_pct(wk.arm_b.budget_apr_net_pct)} "
            f"| {_fmt_pct(wk.budget_diff_pp, signed=True)} | {_fmt_pct(b_util)} |"
        )
    if report.anomalies:
        lines += ["", "## Anchor reconciliation failures", "", *(f"- {a}" for a in report.anomalies)]
    lines += ["", "## Caveats", "", *(f"- {c}" for c in report.caveats)]
    return "\n".join(lines) + "\n"


def _arm_to_json(m: ArmWeekMetrics) -> dict[str, object]:
    return {
        "n_fills": m.n_fills,
        "capital_days": str(m.capital_days),
        "net_interest_usdt": str(m.net_interest_usdt),
        "ledger_net_interest_usdt": str(m.ledger_net_interest_usdt),
        "ledger_payouts": m.ledger_payouts,
        "budget_balance_usdt": str(m.budget_balance_usdt) if m.budget_balance_usdt is not None else None,
        "realized_apr_net_pct": str(m.realized_apr_net_pct) if m.realized_apr_net_pct is not None else None,
        "budget_apr_net_pct": str(m.budget_apr_net_pct) if m.budget_apr_net_pct is not None else None,
        "utilization": str(m.utilization) if m.utilization is not None else None,
    }


def _denom_to_json(d: DenominatorSummary) -> dict[str, object]:
    return {
        "name": d.name,
        "n_paired_weeks": d.n_paired_weeks,
        "mean_a_pct": str(d.mean_a_pct) if d.mean_a_pct is not None else None,
        "mean_b_pct": str(d.mean_b_pct) if d.mean_b_pct is not None else None,
        "mean_diff_pp": str(d.mean_diff_pp) if d.mean_diff_pp is not None else None,
        "ci_low_pp": str(d.ci_low_pp) if d.ci_low_pp is not None else None,
        "ci_high_pp": str(d.ci_high_pp) if d.ci_high_pp is not None else None,
        "outcome": d.outcome.value,
    }


def ab_report_to_json(report: AbFrrReport) -> dict[str, object]:
    return {
        "symbol": report.config.symbol,
        "start_ms": report.config.start_ms,
        "first_week_start_ms": first_ab_week_start(report.config.start_ms),
        "as_of_ms": report.as_of_ms,
        "target_weeks": report.config.target_weeks,
        "min_a_fills": report.config.min_a_fills,
        "subaccount_label": report.config.subaccount_label,
        "b_arm_period": report.config.b_arm_period,
        "unsettled_weeks": report.unsettled_weeks,
        "a_unattributed_capital_days": str(report.a_unattributed_capital_days),
        "b_mean_utilization": (
            str(report.b_mean_utilization) if report.b_mean_utilization is not None else None
        ),
        "verdict": {
            "state": report.verdict.state.value,
            "reason": report.verdict.reason,
            "settled_weeks": report.verdict.settled_weeks,
            "target_weeks": report.verdict.target_weeks,
            "a_total_fills": report.verdict.a_total_fills,
            "min_a_fills": report.verdict.min_a_fills,
        },
        "denominators": {
            "realized_apr": _denom_to_json(report.realized),
            "budget_apr": _denom_to_json(report.budget),
        },
        "weeks": [
            {
                "week_start_ms": wk.week_start_ms,
                "week_end_ms": wk.week_end_ms,
                "week_start_utc": _fmt_date(wk.week_start_ms),
                "arm_a": _arm_to_json(wk.arm_a),
                "arm_b": _arm_to_json(wk.arm_b),
                "realized_diff_pp": str(wk.realized_diff_pp) if wk.realized_diff_pp is not None else None,
                "budget_diff_pp": str(wk.budget_diff_pp) if wk.budget_diff_pp is not None else None,
            }
            for wk in report.weeks
        ],
        "anomalies": list(report.anomalies),
        "caveats": list(report.caveats),
    }
