"""Bot vs FRR auto-renew sub-account A/B report (ADR 2026-09-22).

Strictly read-only. Never touches the money path or writes to Bitfinex.

- A arm (bot on master account): reads ``attribution_weekly`` and
  ``funding_interest_payments`` from Postgres in a read-only transaction.
- B arm (FRR auto-renew on isolated sub-account): reads ``/v2/auth/r/permissions``
  (refusing keys with any write scope by default), ``funding/credits/{symbol}/hist``,
  ``funding/loans/{symbol}/hist``, active credits/loans, and ``ledgers/{ccy}/hist``
  (category 28 funding wallet payouts) over Bitfinex authenticated REST.

Reads sub-account settings from ``backend/.env.ab-subaccount.local`` (written by
``scripts/ab-frr-subaccount-wizard.sh``) with environment and CLI overrides. Never
prints or writes API credentials into the report, JSON, or run record.

Run from ``backend/``::

    uv run python -m scripts.report_ab_frr \\
        --registry-entry "bot vs FRR auto-renew A/B (sub-account B 臂)" \\
        --output /reports/2026-12-26-ab-frr-baseline.md

Writes ``<output>.json`` and ``<output>.run.json`` alongside the markdown report.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from bfx_funding_bot.core.db import make_engine, make_session_factory
from bfx_funding_bot.core.settings import Settings
from bfx_funding_bot.external.bitfinex.auth_rest import (
    BitfinexAuthREST,
    InterestPayment,
)
from bfx_funding_bot.external.bitfinex.credentials import Credentials
from bfx_funding_bot.modules.backtest.run_record import InputFingerprint
from bfx_funding_bot.modules.live_validation.ab_frr import (
    ALLOWED_TARGET_WEEKS,
    DEFAULT_BOOTSTRAP_RESAMPLES,
    DEFAULT_BOOTSTRAP_SEED,
    MIN_A_FILLS,
    PRIMARY_WEEKS,
    AbConfig,
    AbInputs,
    ArmAWeekRow,
    BootstrapConfig,
    ab_report_to_json,
    credit_lifetimes_from_venue,
    evaluate_ab_frr,
    first_ab_week_start,
    render_ab_markdown,
    write_permission_scopes,
)
from bfx_funding_bot.modules.live_validation.credit_attribution import CreditLifetime
from bfx_funding_bot.modules.live_validation.credit_history import CREDIT_RESYNC_MS
from bfx_funding_bot.modules.live_validation.interest_ledger import MS_PER_DAY, funding_currency
from bfx_funding_bot.modules.live_validation.tables import (
    AttributionWeeklyRow,
    FundingInterestPaymentRow,
)
from scripts.research_run_record import (
    RunStart,
    registry_entry_arg,
    report_path_arg,
    write_research_run_record,
)

logger = logging.getLogger("report_ab_frr")

DEFAULT_ENV_FILE = Path(".env.ab-subaccount.local")
_LEDGER_LOOKBACK_MS = 30 * MS_PER_DAY
_HIST_LIMIT = 500
_HIST_MAX_PAGES = 20
_HIST_MAX_ROWS = _HIST_LIMIT * _HIST_MAX_PAGES


@dataclass(frozen=True, slots=True)
class _SubAccountContext:
    credentials: Credentials


@dataclass(frozen=True)
class SubAccountFetch:
    credentials: Credentials
    symbol: str
    first_week_start_ms: int
    now_ms: int
    allow_writable_key: bool = False


@dataclass(frozen=True)
class ResolvedSettings:
    config: AbConfig
    exchange_account_id: UUID
    subaccount_credentials: Credentials
    allow_writable_key: bool
    bootstrap: BootstrapConfig


LoadArmAFn = Callable[[UUID, str], Awaitable[tuple[list[ArmAWeekRow], list[InterestPayment]]]]
LoadArmBFn = Callable[[SubAccountFetch], Awaitable[tuple[list[CreditLifetime], list[InterestPayment]]]]


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` lines from a local wizard env file."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def _pick(
    cli_value: str | None,
    key: str,
    *,
    environ: Mapping[str, str],
    env_file: Mapping[str, str],
) -> str | None:
    if cli_value is not None and cli_value.strip():
        return cli_value.strip()
    from_env = environ.get(key, "").strip()
    if from_env:
        return from_env
    from_file = env_file.get(key, "").strip()
    return from_file or None


def _optional_decimal(raw: str | None, name: str) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise SystemExit(f"{name} must be a decimal number, got {raw!r}") from exc
    if value <= 0:
        raise SystemExit(f"{name} must be positive, got {raw!r}")
    return value


def _optional_int(raw: str | None, name: str) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from exc


def _required_str(value: str | None, name: str) -> str:
    if value is None:
        raise SystemExit(f"{name} is required (pass CLI flag, env var, or wizard --env-file)")
    return value


def resolve_settings(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str],
    env_file_values: Mapping[str, str],
) -> ResolvedSettings:
    raw_account = _required_str(
        _pick(
            args.exchange_account_id, "BFX_EXCHANGE_ACCOUNT_ID",
            environ=environ, env_file=env_file_values,
        ),
        "--exchange-account-id / BFX_EXCHANGE_ACCOUNT_ID",
    )
    raw_start = _required_str(
        _pick(
            str(args.start_ms) if args.start_ms is not None else None,
            "BFX_AB_START_MS", environ=environ, env_file=env_file_values,
        ),
        "--start-ms / BFX_AB_START_MS",
    )
    api_key = _required_str(
        _pick(None, "BFX_AB_SUBACCOUNT_API_KEY", environ=environ, env_file=env_file_values),
        "BFX_AB_SUBACCOUNT_API_KEY",
    )
    api_secret = _required_str(
        _pick(None, "BFX_AB_SUBACCOUNT_API_SECRET", environ=environ, env_file=env_file_values),
        "BFX_AB_SUBACCOUNT_API_SECRET",
    )
    a_cap = _optional_decimal(
        _pick(args.a_capital, "BFX_AB_A_ARM_TARGET_UST", environ=environ, env_file=env_file_values),
        "BFX_AB_A_ARM_TARGET_UST",
    )
    b_cap = _optional_decimal(
        _pick(args.b_capital, "BFX_AB_B_ARM_AMOUNT_UST", environ=environ, env_file=env_file_values),
        "BFX_AB_B_ARM_AMOUNT_UST",
    )
    label = _pick(None, "BFX_AB_SUBACCOUNT_LABEL", environ=environ, env_file=env_file_values)
    b_period = _optional_int(
        _pick(None, "BFX_AB_B_ARM_PERIOD", environ=environ, env_file=env_file_values),
        "BFX_AB_B_ARM_PERIOD",
    )
    try:
        account_uuid = UUID(raw_account)
    except ValueError as exc:
        raise SystemExit(f"invalid exchange account UUID: {raw_account!r}") from exc
    start_ms = _optional_int(raw_start, "BFX_AB_START_MS")
    assert start_ms is not None

    config = AbConfig(
        symbol=args.symbol,
        start_ms=start_ms,
        target_weeks=args.weeks,
        min_a_fills=args.min_a_fills,
        a_capital_fallback=a_cap,
        b_capital_fallback=b_cap,
        subaccount_label=label,
        b_arm_period=b_period,
    )
    return ResolvedSettings(
        config=config,
        exchange_account_id=account_uuid,
        subaccount_credentials=Credentials(api_key=api_key, api_secret=api_secret),
        allow_writable_key=bool(args.allow_writable_key),
        bootstrap=BootstrapConfig(resamples=args.resamples, seed=args.seed),
    )


async def load_arm_a_from_session(
    session: AsyncSession, *, account_id: UUID, symbol: str,
) -> tuple[list[ArmAWeekRow], list[InterestPayment]]:
    """Load A-arm weekly attribution and ledger payouts (read-only)."""
    currency = funding_currency(symbol)
    attr_rows = (
        await session.scalars(
            select(AttributionWeeklyRow)
            .where(AttributionWeeklyRow.exchange_account_id == account_id)
            .order_by(AttributionWeeklyRow.week_start_ms, AttributionWeeklyRow.cell)
        )
    ).all()
    a_rows = [
        ArmAWeekRow(
            cell=r.cell,
            week_start_ms=int(r.week_start_ms),
            n_fills=int(r.n_fills),
            net_interest_usdt=Decimal(r.net_interest_usdt),
            capital_days=Decimal(r.capital_days),
        )
        for r in attr_rows
    ]
    pay_rows = (
        await session.scalars(
            select(FundingInterestPaymentRow)
            .where(
                FundingInterestPaymentRow.exchange_account_id == account_id,
                FundingInterestPaymentRow.currency == currency,
            )
            .order_by(FundingInterestPaymentRow.mts, FundingInterestPaymentRow.ledger_id)
        )
    ).all()
    a_payments = [
        InterestPayment(
            ledger_id=int(r.ledger_id),
            currency=r.currency,
            wallet="funding",
            mts=int(r.mts),
            amount=Decimal(r.amount),
            balance=Decimal(r.balance),
            description=r.description,
        )
        for r in pay_rows
    ]
    return a_rows, a_payments


async def _default_load_arm_a(
    account_id: UUID, symbol: str,
) -> tuple[list[ArmAWeekRow], list[InterestPayment]]:
    engine = make_engine(Settings())
    try:
        async with make_session_factory(engine)() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            return await load_arm_a_from_session(
                session, account_id=account_id, symbol=symbol,
            )
    finally:
        await engine.dispose()


def _assert_not_truncated(rows: Sequence[object], *, label: str) -> None:
    if len(rows) >= _HIST_MAX_ROWS:
        raise RuntimeError(
            f"B-arm {label} hit pagination cap ({_HIST_MAX_ROWS} rows); "
            "refusing potentially truncated history"
        )


async def load_arm_b_via_rest(
    *, rest: BitfinexAuthREST, request: SubAccountFetch,
) -> tuple[list[CreditLifetime], list[InterestPayment]]:
    """Fetch B-arm credits/loans and funding-wallet ledger payouts via read-only REST."""
    ctx = _SubAccountContext(credentials=request.credentials)
    perms = await rest.get_key_permissions(ctx=ctx)
    writable = write_permission_scopes(perms)
    if writable and not request.allow_writable_key:
        raise RuntimeError(
            "refusing sub-account API key that is not read-only; "
            f"write scopes enabled: {', '.join(writable)}"
        )

    currency = funding_currency(request.symbol)
    credit_start = max(0, request.first_week_start_ms - CREDIT_RESYNC_MS)
    ledger_start = max(0, request.first_week_start_ms - _LEDGER_LOOKBACK_MS)

    # Fetch active rows BEFORE history so a credit closing between the two calls
    # appears in both (and deduplicates in favor of the settled history row) rather
    # than falling through the gap between calls.
    active_credits = await rest.get_active_funding_credits(ctx=ctx, symbol=request.symbol)
    active_loans = await rest.get_active_funding_loans(ctx=ctx, symbol=request.symbol)
    ended_credits = await rest.get_funding_credit_history(
        ctx=ctx, symbol=request.symbol, start_ms=credit_start, end_ms=request.now_ms,
        kind="credit", limit=_HIST_LIMIT, max_pages=_HIST_MAX_PAGES,
    )
    ended_loans = await rest.get_funding_credit_history(
        ctx=ctx, symbol=request.symbol, start_ms=credit_start, end_ms=request.now_ms,
        kind="loan", limit=_HIST_LIMIT, max_pages=_HIST_MAX_PAGES,
    )
    payments = await rest.get_interest_payments(
        ctx=ctx, currency=currency, start_ms=ledger_start, end_ms=request.now_ms,
        limit=_HIST_LIMIT, max_pages=_HIST_MAX_PAGES,
    )
    _assert_not_truncated(ended_credits, label="credit history")
    _assert_not_truncated(ended_loans, label="loan history")
    _assert_not_truncated(payments, label="interest ledger")

    lifetimes = credit_lifetimes_from_venue(
        ended_credits=ended_credits,
        ended_loans=ended_loans,
        active_credits=active_credits,
        active_loans=active_loans,
        symbol=request.symbol,
    )
    # Category 28 also carries margin interest; only the funding wallet is lending
    # (same filter as InterestLedgerSync._sync).
    funding_payments = [p for p in payments if p.wallet == "funding"]
    return lifetimes, funding_payments


async def _default_load_arm_b(
    request: SubAccountFetch,
) -> tuple[list[CreditLifetime], list[InterestPayment]]:
    async with httpx.AsyncClient() as http:
        rest = BitfinexAuthREST(http=http)
        return await load_arm_b_via_rest(rest=rest, request=request)


def _fingerprint_rows(
    name: str, kind: str, rows: Sequence[tuple[str, ...]],
) -> InputFingerprint:
    h = hashlib.sha256()
    for row in rows:
        h.update("\t".join(row).encode("utf-8"))
        h.update(b"\n")
    first = rows[0][0] if rows else None
    last = rows[-1][0] if rows else None
    return InputFingerprint(
        name=name, kind=kind, sha256=h.hexdigest(), items=len(rows),
        first=first, last=last,
    )


def _input_fingerprints(inputs: AbInputs, symbol: str) -> list[InputFingerprint]:
    a_attr = sorted(
        (str(r.week_start_ms), r.cell, str(r.n_fills), str(r.capital_days), str(r.net_interest_usdt))
        for r in inputs.a_attribution_rows
    )
    a_pay = sorted(
        (str(p.mts), str(p.ledger_id), p.currency, str(p.amount), str(p.balance))
        for p in inputs.a_payments
    )
    b_cred = sorted(
        (str(c.opened_ms), c.credit_id, str(c.amount), str(c.rate), str(c.period_days),
         str(c.mts_create), str(c.closed_ms))
        for c in inputs.b_credits
    )
    b_pay = sorted(
        (str(p.mts), str(p.ledger_id), p.currency, str(p.amount), str(p.balance))
        for p in inputs.b_payments
    )
    return [
        _fingerprint_rows(f"arm_a:attribution_weekly:{symbol}", "rows", a_attr),
        _fingerprint_rows(f"arm_a:funding_interest_payments:{symbol}", "rows", a_pay),
        _fingerprint_rows(f"arm_b:venue_credits:{symbol}", "rows", b_cred),
        _fingerprint_rows(f"arm_b:venue_ledgers:{symbol}", "rows", b_pay),
    ]


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--registry-entry", required=True, type=registry_entry_arg,
                   help="the strategy-registry row this A/B run belongs to")
    p.add_argument("--output", required=True, type=report_path_arg,
                   help="markdown output path (.json and .run.json siblings auto)")
    p.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE,
                   help="local wizard env file (default: .env.ab-subaccount.local)")
    p.add_argument("--symbol", default="fUST", help="funding symbol (default: fUST)")
    p.add_argument("--weeks", type=int, default=PRIMARY_WEEKS,
                   choices=sorted(ALLOWED_TARGET_WEEKS),
                   help="settled weeks required before adjudication (8 primary, 12 extended)")
    p.add_argument("--min-a-fills", type=int, default=MIN_A_FILLS,
                   help="minimum A-arm fills required per ADR 2026-09-22 (default: 20)")
    p.add_argument("--start-ms", type=int, default=None,
                   help="A/B start marker in ms (default: BFX_AB_START_MS)")
    p.add_argument("--exchange-account-id", default=None,
                   help="master account UUID (default: BFX_EXCHANGE_ACCOUNT_ID)")
    p.add_argument("--a-capital", default=None,
                   help="fallback A-arm capital when ledger has no earlier payout")
    p.add_argument("--b-capital", default=None,
                   help="fallback B-arm capital when ledger has no earlier payout")
    p.add_argument("--resamples", type=int, default=DEFAULT_BOOTSTRAP_RESAMPLES)
    p.add_argument("--seed", type=int, default=DEFAULT_BOOTSTRAP_SEED)
    p.add_argument("--allow-writable-key", action="store_true",
                   help="bypass read-only API key permission check (not recommended)")
    args = p.parse_args(list(argv))
    if args.resamples <= 0:
        p.error("--resamples must be positive")
    if args.min_a_fills < 0:
        p.error("--min-a-fills must be non-negative")
    return args


async def _amain(
    argv: Sequence[str],
    *,
    load_a: LoadArmAFn = _default_load_arm_a,
    load_b: LoadArmBFn = _default_load_arm_b,
    now_ms: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args(argv)
    start = RunStart.begin(args.registry_entry, "report_ab_frr")
    env = os.environ if environ is None else environ
    env_file_values = parse_env_file(args.env_file)
    resolved = resolve_settings(args, environ=env, env_file_values=env_file_values)

    effective_now = now_ms if now_ms is not None else int(time.time() * 1000)
    first_week = first_ab_week_start(resolved.config.start_ms)

    a_rows, a_payments = await load_a(resolved.exchange_account_id, resolved.config.symbol)
    b_credits, b_payments = await load_b(SubAccountFetch(
        credentials=resolved.subaccount_credentials,
        symbol=resolved.config.symbol,
        first_week_start_ms=first_week,
        now_ms=effective_now,
        allow_writable_key=resolved.allow_writable_key,
    ))
    inputs = AbInputs(
        a_attribution_rows=a_rows,
        a_payments=a_payments,
        b_credits=b_credits,
        b_payments=b_payments,
    )
    report = evaluate_ab_frr(
        config=resolved.config,
        inputs=inputs,
        now_ms=effective_now,
        bootstrap=resolved.bootstrap,
    )

    out: Path = args.output
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_ab_markdown(report), encoding="utf-8")
    out.with_suffix(".json").write_text(
        json.dumps(ab_report_to_json(report), indent=2), encoding="utf-8",
    )
    record = write_research_run_record(
        out,
        start,
        params={
            "symbol": resolved.config.symbol,
            "start_ms": resolved.config.start_ms,
            "target_weeks": resolved.config.target_weeks,
            "min_a_fills": resolved.config.min_a_fills,
            "exchange_account_id": str(resolved.exchange_account_id),
            "subaccount_label": resolved.config.subaccount_label,
            "b_arm_period": resolved.config.b_arm_period,
            "a_capital_fallback": resolved.config.a_capital_fallback,
            "b_capital_fallback": resolved.config.b_capital_fallback,
            "allow_writable_key": resolved.allow_writable_key,
            "resamples": resolved.bootstrap.resamples,
            "seed": resolved.bootstrap.seed,
        },
        inputs=_input_fingerprints(inputs, resolved.config.symbol),
    )
    logger.info(
        "wrote %s, %s and %s (verdict=%s)",
        out, out.with_suffix(".json"), record, report.verdict.state.value,
    )
    return 0


def main() -> None:
    sys.exit(asyncio.run(_amain(sys.argv[1:])))


if __name__ == "__main__":
    main()
