"""DeploymentReconciler — the single writer for venue submits.

Called by PeriodicReconcile after each successful reconcile (ledger holds fresh
venue truth). Reads active standing quotes + global exposure, allocates the gap
toward target (= account cap), applies the full safety chain, and submits. The
signal layer no longer submits (single-writer; spec 2026-05-29).
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from math import isfinite
from typing import Any, Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bfx_funding_bot.core.errors import ExecutorAuthError
from bfx_funding_bot.core.telemetry import Phase
from bfx_funding_bot.external.bitfinex.auth_rest import ActiveFundingOffer
from bfx_funding_bot.external.bitfinex.funding_rules import (
    FundingAmountEvidence,
    FundingRuleProvider,
    submit_amount,
)
from bfx_funding_bot.external.bitfinex.submit_outcomes import (
    SubmitOutcomeKind,
    key_refused_on_submit,
)
from bfx_funding_bot.modules.execution.audit import AuditContext
from bfx_funding_bot.modules.execution.contracts import (
    BlockedExecution,
    BlockReason,
    ExecutionPolicy,
    NoRecommendation,
    ReadyToSubmit,
)
from bfx_funding_bot.modules.execution.deployment.eligibility import ExecutionGate
from bfx_funding_bot.modules.execution.deployment.fingerprinted_amount import (
    choose_fingerprinted_amount,
)
from bfx_funding_bot.modules.execution.deployment.ladder import LadderPolicy, spike_rungs
from bfx_funding_bot.modules.execution.deployment.period_pricing import (
    PeriodPricer,
    PriceBranch,
    PriceDecision,
)
from bfx_funding_bot.modules.execution.deployment.rate_optimizer import (
    OptimizationResult,
    OptimizerNoRecommendation,
    RateCandidate,
    RateOptimizer,
)
from bfx_funding_bot.modules.execution.deployment.reprice import (
    DEFAULT_MAX_CANCELS_PER_TICK,
    ProbeStepDownTracker,
    RepricePolicy,
    stale_offers,
    stale_offers_with_refs,
)
from bfx_funding_bot.modules.execution.deployment.sizing import (
    allocate_capital,
)
from bfx_funding_bot.modules.execution.deployment.standing_quote import (
    StandingQuote,
    StandingQuoteStore,
)
from bfx_funding_bot.modules.execution.deployment.submit_attempt import (
    SubmitAttemptRecorder,
)
from bfx_funding_bot.modules.execution.deployment.tenor import (
    LongTenorLoad,
    LongTenorPolicy,
    LongTenorState,
    TenorChoice,
    TenorInputs,
    choose_tenor,
    long_offers_to_withdraw,
)
from bfx_funding_bot.modules.execution.emit import emit_order_submit
from bfx_funding_bot.modules.execution.managed_cancel import ManagedOfferSweep
from bfx_funding_bot.modules.execution.protocols import (
    AccountContext,
    CancelPort,
    ExecutorPort,
    GuardResult,
    SubmittedOrder,
)
from bfx_funding_bot.modules.execution.reconcile_monitors import StoppedOffersMonitor
from bfx_funding_bot.modules.execution.safety.chain import DryRunReport
from bfx_funding_bot.modules.execution.safety.protection import (
    ProtectionPort,
    capital_block_trigger,
)
from bfx_funding_bot.modules.execution.safety.trading_state import HALTED
from bfx_funding_bot.modules.execution.safety.trading_state_store import read_current
from bfx_funding_bot.modules.ledger import (
    CapitalAuthority,
    CapitalAvailable,
    CapitalBlocked,
    ManagedOfferReader,
    ProvenanceConflict,
    Scope,
    UncertaintyReader,
)
from bfx_funding_bot.modules.lending.tracking.artifact import (
    FillModelEvidence,
    FillModelUnavailable,
)
from bfx_funding_bot.modules.market import (
    BookUnavailable,
    FundingBookProvider,
    MarketSnapshot,
    TradedRateProvider,
)
from bfx_funding_bot.modules.observability import alerts
from bfx_funding_bot.modules.strategy import (
    CellConfig,
    DecisionOutcome,
    DecisionPayload,
    StrategyName,
    configured_symbols,
)
from bfx_funding_bot.modules.trading import CapitalScope, fingerprint_of

log = logging.getLogger(__name__)

# "The database did not answer" (connection, pool, timeout), as opposed to an answer about
# this process's own statements or setup. It only picks the log level of a failed stop read.
_DATABASE_UNREACHABLE = (
    OperationalError, InterfaceError, DisconnectionError, PoolTimeoutError,
    ConnectionError, TimeoutError,
)

# A book that never qualified and a book that went stale are different faults
# with different operator responses; the event must say which.
_BOOK_BLOCK_REASONS: dict[BookUnavailable | None, BlockReason] = {
    BookUnavailable.NO_BASELINE: BlockReason.BOOK_NOT_INITIALIZED,
    BookUnavailable.SEQUENCE_GAP: BlockReason.BOOK_SEQUENCE_INVALID,
    BookUnavailable.CHECKSUM_MISMATCH: BlockReason.BOOK_CHECKSUM_INVALID,
    BookUnavailable.STALE: BlockReason.BOOK_STALE,
    BookUnavailable.VENUE_MAINTENANCE: BlockReason.BOOK_VENUE_MAINTENANCE,
}


class _CapitalReadBlocked(Exception):  # noqa: N818 - message is the authority's reason code
    """A capital read refused; its reason is the authority's code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _SafetyChainProtocol(Protocol):
    async def evaluate(
        self, decision: DecisionPayload, ctx: AccountContext,
    ) -> GuardResult: ...

    async def dry_evaluate(
        self, decision: DecisionPayload, ctx: AccountContext,
    ) -> DryRunReport: ...


class _EventSinkProtocol(Protocol):
    async def emit(self, event: dict[str, Any]) -> None: ...


class _AuditContextFactory(Protocol):
    def build(
        self, *, candidate: DecisionPayload, cell_id: str, reconcile_id: str,
    ) -> AuditContext: ...


class FillModelEvidenceProvider(Protocol):
    """Supplies evidence; absence is intentionally distinct from a score of one."""

    def estimate_fill(
        self,
        reference_rate: Decimal,
        offer_rate: Decimal,
        period_agg: str,
        horizon_h: int,
    ) -> FillModelEvidence | FillModelUnavailable | None: ...


@dataclass(slots=True)
class _Tick:
    """One deploy call: what every symbol and offer of the tick shares.

    ``now`` moves on as offers are judged. ``cancel_budget`` is one per-tick budget: the
    long-tenor withdrawal spends it first, E1 the rest. ``long_sent`` counts this tick's
    long submits.
    """

    now: int
    reconcile_id: str
    venue_offers: tuple[ActiveFundingOffer, ...]
    long_tenor: LongTenorState | None
    cancel_budget: int
    long_sent: LongTenorLoad = field(default_factory=LongTenorLoad)


@dataclass(frozen=True, slots=True)
class _SymbolPlan:
    """One symbol's capital read: each active cell's view and what it may place."""

    symbol: str
    views: dict[str, CapitalAvailable]
    held: set[int]
    min_fill: Decimal
    amount_evidence: FundingAmountEvidence
    fills: dict[str, Decimal]


@dataclass(frozen=True, slots=True)
class _Offer:
    """One offer being judged: its cell, final amount, audit id and book."""

    cell_id: str
    amount: Decimal
    decision_id: str
    cell_ctx: AccountContext
    snapshot: MarketSnapshot | None


@dataclass(frozen=True, slots=True)
class _GateInputs:
    """What the execution gate is given beyond the decision itself."""

    gate_price: PriceDecision | BlockedExecution
    fill_evidence: FillModelEvidence | FillModelUnavailable | None = None
    optimizer_evidence: Mapping[str, object] | None = None
    optimizer_block_reason: BlockReason | None = None


@dataclass(frozen=True, slots=True)
class _OfferPricing:
    """How a single offer was priced, including p75 probe state for 2-day offers."""

    decision: DecisionPayload
    price: PriceDecision | BlockedExecution
    tenor: TenorChoice | None
    traded_rate_mode: str | None = None
    is_probe: bool = False
    used_step_down: bool = False


class DeploymentReconciler:
    def __init__(  # noqa: PLR0913
        self,
        *,
        store: StandingQuoteStore,
        safety_chain: _SafetyChainProtocol,
        executor: ExecutorPort,
        account_ctx: AccountContext,
        capital: CapitalAuthority,
        offers: ManagedOfferReader,
        uncertainty: UncertaintyReader,
        scope: Scope,
        session_factory: async_sessionmaker[AsyncSession],
        cells: list[CellConfig],
        funding_rules: FundingRuleProvider | None,
        clock: Callable[[], int],
        event_sink: _EventSinkProtocol,
        phase: Phase,
        canceller: CancelPort | None = None,
        reprice: RepricePolicy | None = None,
        ladder: LadderPolicy | None = None,
        attempt_recorder: SubmitAttemptRecorder | None = None,
        book_provider: FundingBookProvider,
        execution_gate: ExecutionGate,
        execution_policy: ExecutionPolicy,
        period_pricer: PeriodPricer,
        traded_rates: TradedRateProvider | None = None,
        audit_context_factory: _AuditContextFactory,
        protection: ProtectionPort | None = None,
        fill_model_provider: FillModelEvidenceProvider | None = None,
        rate_optimizer: RateOptimizer | None = None,
        optimizer_fee_rate: Decimal | None = None,
        optimizer_horizon_h: int | None = None,
        managed_sweep: ManagedOfferSweep | None = None,
        long_tenor: LongTenorPolicy | None = None,
    ) -> None:
        self._store = store
        # Level-triggered: while the account is HALTED or a currency's policy is
        # disabled, the managed offers there converge to none (lending envelope
        # D3/D4); None only in tests that build the reconciler directly.
        self._managed_sweep = managed_sweep
        self._stopped_offers = StoppedOffersMonitor()
        self._safety = safety_chain
        self._executor = executor
        self._ctx = account_ctx
        self._cells = cells
        self._funding_rules = funding_rules
        if capital is None:
            raise ValueError("deployment requires explicit applied capital authority")
        self._capital = capital
        self._offers = offers
        self._uncertainty = uncertainty
        self._scope = scope
        self._session_factory = session_factory
        self._clock = clock
        self._event_sink = event_sink
        self._phase = phase
        self._canceller = canceller
        self._protection = protection
        self._reprice = reprice
        self._probe_tracker = ProbeStepDownTracker()
        self._ladder = ladder
        # The long-tenor rule prices on the exact-period book only: the optimizer's fill
        # model is fitted on the cell's own tenor and would score a long offer on it.
        if long_tenor is not None and execution_policy is ExecutionPolicy.OPTIMIZER_LIVE:
            raise ValueError("long tenor requires the book_guarded execution policy")
        # Quote-reference reprice compares every managed offer with the cell's quote,
        # whose tenor is the signal's: it would cancel a long offer as stale-high.
        if long_tenor is not None and reprice is not None and reprice.reference != "book":
            raise ValueError("long tenor requires BFX_REPRICE_REFERENCE=book")
        self._long_tenor = long_tenor
        self._book_provider = book_provider
        if execution_gate.policy is not execution_policy:
            raise ValueError("execution_gate policy must match execution_policy")
        self._execution_gate = execution_gate
        self._execution_policy = execution_policy
        self._period_pricer = period_pricer
        self._traded_rates = traded_rates
        self._audit_context_factory = audit_context_factory
        self._fill_model_provider = fill_model_provider
        self._rate_optimizer = rate_optimizer or RateOptimizer()
        if execution_policy is ExecutionPolicy.OPTIMIZER_LIVE and optimizer_fee_rate is None:
            raise ValueError("optimizer_live requires optimizer_fee_rate")
        if optimizer_horizon_h is not None and optimizer_horizon_h <= 0:
            raise ValueError("optimizer_horizon_h must be positive")
        self._optimizer_fee_rate = (
            optimizer_fee_rate if optimizer_fee_rate is not None else Decimal("0")
        )
        self._optimizer_horizon_h = optimizer_horizon_h
        # Optional (None only in tests that build the reconciler directly): mirrors each submit
        # outcome into a slot GET /admin/trading-status can read. Purely
        # observational — never consulted for a decision.
        self._attempts = attempt_recorder
        # cell_id → strategy, for the structured ORDER_SUBMIT event envelope.
        self._cell_strategy: dict[str, StrategyName] = {
            c.cell_id: c.strategy for c in cells
        }
        # cell_id → symbol (offer currency), threaded onto the per-offer decision
        # so the per-symbol guards (allocation cap / buying power) can read it, and
        # used for the per-symbol balance clamp.
        self._cell_symbol: dict[str, str] = {c.cell_id: c.symbol for c in cells}
        # (symbol, offer id) pairs whose provenance conflict was already alerted.
        self._conflict_alerted: set[tuple[str, str]] = set()
        self._cell_period_agg: dict[str, str] = {
            c.cell_id: c.period_agg for c in cells
        }

    async def _pull_if_stopped(self, symbol: str) -> bool:
        """Whether ``symbol`` must place nothing; if stopped, cancel its managed offers.

        The one place where the offers this bot placed are pulled when trading
        stops (D3 level 3, D4): the account is HALTED (an automatic protection
        or the operator; the operator's kill already sent a venue cancel-all),
        or the currency's applied policy is disabled. Level-triggered: every
        tick re-reads the state and cancels what is still open, so a cancel
        refused or failed on one tick is retried on the next. Foreign offers
        and taken loans are never touched. HALTED pulls whatever the policy
        read says; a refused policy on an account that is not halted is not
        "stopped" (the capital read below fails closed on it instead).

        A read that fails answers neither "stopped" nor "not stopped": this
        symbol places nothing and cancels nothing this tick, and the other
        currencies go on. Answering "not stopped" for a bug in this read once
        left a halted currency's offers standing behind a warning.
        """
        scope = self._scope
        try:
            async with self._session_factory() as session:
                state = await read_current(session, account_id=scope.exchange_account_id)
                applied = await self._capital.read_policy(session, scope, symbol)
        except Exception as exc:
            # The database not answering is expected now and then; anything else is a bug.
            level = logging.WARNING if isinstance(exc, _DATABASE_UNREACHABLE) else logging.ERROR
            log.log(level, "deployment_stop_state_unreadable symbol=%s", symbol, exc_info=True)
            self._stopped_offers.observe(
                symbol, venue_offer_ids=None, now_ms=self._clock(),
                reason=(alerts.STOP_STATE_UNREACHABLE if level == logging.WARNING
                        else alerts.STOP_STATE_FAILED))
            return True
        halted = state is not None and state.state == HALTED
        if not halted and (isinstance(applied, CapitalBlocked) or applied.policy.enabled):
            self._stopped_offers.observe(symbol, reason=None, venue_offer_ids=(),
                                         now_ms=self._clock())
            return False
        if self._managed_sweep is not None:
            why = "account HALTED" if halted else "disabled by policy"
            stop = alerts.STOP_HALTED if halted else alerts.STOP_DISABLED
            # What the monitor hears: the cancels that did not go through, or None
            # when this symbol's managed offers could not even be listed.
            not_pulled: tuple[str, ...] | None = None
            try:
                swept = await self._managed_sweep.cancel([symbol], reason=f"{symbol} {why}")
            except ProvenanceConflict as exc:
                # One contradictory offer must not stop the other currencies: the
                # sweep cannot tell which offers of this symbol are ours, so this
                # symbol places nothing and the next tick reads it again.
                self._report_provenance_conflict(symbol, exc.venue_offer_id)
            except ExecutorAuthError:
                raise  # the venue refused the key: the daemon's exit, not a stuck cancel
            except Exception:
                # Same isolation for any other failure of the sweep itself.
                log.exception("deployment_stop_sweep_failed symbol=%s", symbol)
            else:
                not_pulled = tuple(voi for voi, _ in swept.failed)
            self._stopped_offers.observe(symbol, reason=stop, venue_offer_ids=not_pulled,
                                         now_ms=self._clock())
            if not_pulled is not None:
                self._conflict_alerted.difference_update(
                    {key for key in self._conflict_alerted if key[0] == symbol}
                )
        return True

    def _report_provenance_conflict(self, symbol: str, venue_offer_id: str) -> None:
        key = (symbol, venue_offer_id)
        if key in self._conflict_alerted:
            return
        self._conflict_alerted.add(key)
        log.error(
            "deployment_symbol_provenance_conflict symbol=%s venue_offer_id=%s",
            symbol, venue_offer_id,
        )
        alerts.emit(alerts.PROVENANCE_CONFLICT, symbol=symbol, venue_offer_id=venue_offer_id)

    async def _fallback_uncertain(self, symbol: str) -> bool:
        """The durable uncertainty read for chains without a pre-sizing hook.

        An unreadable projection counts as uncertain (fail closed).
        """
        try:
            return await self._uncertainty.has_open(None, self._scope, symbol)
        except Exception:
            log.exception("deployment_uncertainty_unreadable symbol=%s", symbol)
            return True

    async def deploy(
        self, *, venue_offers: tuple[ActiveFundingOffer, ...] = (),
        long_tenor: LongTenorState | None = None,
    ) -> None:
        # long_tenor: the configured long tenor's exposure (plan 2026-11-22 seven-day
        # tenor); None when none is configured or the read failed, and then no offer
        # goes out at the long tenor.
        # venue_offers: threaded from PeriodicReconcile's reconcile snapshot
        # (E1 stale-offer reprice). Consumed by _reprice_sweep when a
        # RepricePolicy is configured (self._reprice is not None); otherwise
        # ignored — byte-identical to pre-E1 behavior.
        now = self._clock()
        if self._reprice is not None:
            self._probe_tracker.prune(
                live_offer_ids={o.venue_offer_id for o in venue_offers}, now_ms=now,
            )
        tick = _Tick(
            now=now, reconcile_id=f"reconcile:{now}", venue_offers=venue_offers,
            long_tenor=long_tenor,
            cancel_budget=(
                self._reprice.max_cancels_per_tick if self._reprice is not None
                else DEFAULT_MAX_CANCELS_PER_TICK
            ),
        )
        # Long-tenor withdrawal (plan 2026-11-22 seven-day tenor, step 3): before every
        # symbol's E1 so it spends the shared budget first, and before the stop,
        # uncertainty and capital reads, so neither a failed read, a missing quote nor
        # BFX_REPRICE_ENABLED keeps a timed-out long offer up.
        if long_tenor is not None and self._long_tenor is not None:
            tick.cancel_budget -= await self._withdraw_long_offers(
                symbol=self._long_tenor.symbol, state=long_tenor, now=now,
                budget=tick.cancel_budget,
            )
        # Phase 2: each configured currency is an INDEPENDENT gap pool. The
        # reconciler is the real-money sizing authority, so the sizing math runs
        # once per symbol against THAT symbol's cap[symbol] / buffer[symbol] /
        # exposure / reserved / available — fUST's gap never borrows fUSD's
        # balance and vice versa. Single-currency cells.yaml → one iteration with
        # cap/buffer resolving to the legacy scalars (byte-identical to Phase 1).
        for symbol in configured_symbols(self._cells):
            await self._deploy_symbol(symbol, tick)

    async def _deploy_symbol(self, symbol: str, tick: _Tick) -> None:
        if await self._pull_if_stopped(symbol):
            return
        # Uncertainty is a sizing-boundary invariant, not merely a
        # per-offer safety check.  The chain's explicit pre-sizing hook is
        # optional for compatibility with small test adapters and older
        # paper implementations.  When present it is the durable authority;
        # otherwise the uncertainty reader is read directly.
        authoritative_uncertainty_guard = (
            getattr(self._safety, "evaluate_before_sizing", None) is not None
        )
        if await self._uncertain_before_sizing(symbol):
            return
        symbol_cells = [c for c in self._cells if self._cell_symbol[c.cell_id] == symbol]
        plan = await self._plan_symbol(symbol, symbol_cells, now=tick.now)
        if plan is None:
            return
        # E1 reprice sweep：先於 allocation。cancel 的 release 由 WS foc /
        # 下次 reconcile 收斂（single-writer ledger），本 tick 的 gap 不變，
        # 釋放資金在下一個 ~90s tick 重掛 — 永不 same-tick double-commit。
        if self._reprice is not None and tick.venue_offers:
            tick.cancel_budget -= await self._reprice_sweep(
                symbol=symbol,
                symbol_cells=symbol_cells,
                venue_offers=tick.venue_offers,
                now=tick.now,
                budget=tick.cancel_budget,
            )
        # No gap to fill is an empty `fills`; other symbols still deploy.
        for cell_id, amount in plan.fills.items():
            tick.now = self._clock()
            # Chains without the hook re-check the reader.  DB-backed chains
            # instead re-evaluate their uncertainty guard for each offer
            # (in _deploy_offer), which catches an UNKNOWN opened by the prior submit.
            if (
                not authoritative_uncertainty_guard
                and await self._fallback_uncertain(symbol)
            ):
                log.error(
                    "deployment_symbol_blocked_uncertain_after_submit "
                    "account=%s symbol=%s cell=%s",
                    self._ctx.account_id, symbol, cell_id,
                )
                break
            await self._deploy_offer(tick, plan, cell_id, amount)

    async def _uncertain_before_sizing(self, symbol: str) -> bool:
        """Whether an open uncertainty stops this symbol before any sizing."""
        evaluate_before_sizing = getattr(self._safety, "evaluate_before_sizing", None)
        if evaluate_before_sizing is not None:
            pre_sizing_result = await evaluate_before_sizing(symbol, self._ctx)
            if not pre_sizing_result.allowed:
                log.error(
                    "deployment_symbol_blocked_uncertain_pre_sizing "
                    "account=%s symbol=%s guard=%s reason=%s",
                    self._ctx.account_id,
                    symbol,
                    pre_sizing_result.guard_name,
                    pre_sizing_result.reason,
                )
            return not pre_sizing_result.allowed
        # A post-transport UNKNOWN is an account/symbol-wide command gate:
        # even if the residual cap gap is positive, submitting another
        # offer could duplicate the request that may already exist at the
        # venue.  Chains without the database pre-sizing hook use the
        # uncertainty reader as their fail-closed authority.
        if await self._fallback_uncertain(symbol):
            log.error(
                "deployment_symbol_blocked_uncertain account=%s symbol=%s",
                self._ctx.account_id, symbol,
            )
            return True
        return False

    async def _plan_symbol(
        self, symbol: str, symbol_cells: list[CellConfig], *, now: int,
    ) -> _SymbolPlan | None:
        """Read the symbol's capital and size each active cell; None when it cannot be read."""
        active = [c.cell_id for c in symbol_cells
                  if self._store.get_active(c.cell_id, now_ms=now) is not None]
        try:
            if self._funding_rules is None:
                raise ValueError("funding_rule_unavailable")
            amount_evidence = await self._funding_rules.observe(symbol)
            # One account lock and transaction for the whole symbol's plan.
            async with self._session_factory() as session:
                views: dict[str, CapitalAvailable] = {}
                for cell in active:
                    read = await self._capital.read(
                        CapitalScope(self._scope.exchange_account_id, symbol, cell),
                        now_ms=self._clock(), session=session,
                    )
                    if isinstance(read, CapitalBlocked):
                        raise _CapitalReadBlocked(read.reason)
                    views[cell] = read
                # D3a: the amount fingerprints this symbol's live commitments
                # already hold, read in the same session as the budget.
                held = set(await self._offers.fingerprints_in_use(
                    session, self._scope, symbol,
                ))
            min_fill = submit_amount(amount_evidence, symbol=symbol, now_ms=self._clock())
            fills = allocate_capital(views=views, min_fill=min_fill)
        except Exception as exc:  # noqa: BLE001
            log.warning("deployment_capital_unavailable symbol=%s reason=%s", symbol, exc)
            trigger = (capital_block_trigger(exc.reason)
                       if isinstance(exc, _CapitalReadBlocked) else None)
            if trigger is not None and self._protection is not None:
                self._protection.trip(trigger, f"planner capital read for {symbol}: {exc}")
            return None
        return _SymbolPlan(
            symbol=symbol, views=views, held=held, min_fill=min_fill,
            amount_evidence=amount_evidence, fills=fills,
        )

    async def _deploy_offer(
        self, tick: _Tick, plan: _SymbolPlan, cell_id: str, planned: Decimal,
    ) -> None:
        symbol = plan.symbol
        quote = self._store.get_active(cell_id, now_ms=tick.now)
        if quote is None:  # defensive: TTL could lapse between checks
            return
        amount = self._fingerprinted_amount(tick, plan, quote, planned)
        if amount is None:
            return
        signal = DecisionPayload(
            decision_outcome=DecisionOutcome.POST,
            signal_correlation_id=quote.signal_correlation_id,
            offer_rate=quote.rate,
            offer_amount_usdt=amount,
            offer_duration_days=quote.period_days,
            symbol=self._cell_symbol[cell_id],
        )
        tick.now = self._clock()
        offer = _Offer(
            cell_id=cell_id, amount=amount,
            decision_id=str(uuid5(
                NAMESPACE_URL,
                f"{tick.reconcile_id}:{cell_id}:{signal.signal_correlation_id}:{amount}",
            )),
            cell_ctx=replace(self._ctx, capital_cell_id=cell_id),
            snapshot=self._book_provider.snapshot(symbol, now_ms=tick.now),
        )
        pricing = await self._tenor_and_price(tick, plan, offer, signal)
        decision, price, tenor = pricing.decision, pricing.price, pricing.tenor
        optimized = self._optimized(decision, price, offer, now=tick.now)
        gate_price = optimized.gate_price
        expected_horizon_h, expected_model_version, expected_artifact_hash = (
            self._optimizer_scope()
        )
        # The guards judge the rate that will be sent, not the signal rate: the
        # book can price an offer well below the signal, and the envelope's
        # rate floor has to turn that into an ordinary skip here instead of a
        # refusal inside the command gate after the decision was audited READY.
        guard = await self._safety.evaluate(
            (decision.model_copy(update={"offer_rate": gate_price.rate})
             if isinstance(gate_price, PriceDecision) else decision),
            offer.cell_ctx,
        )
        outcome = await self._execution_gate.prepare(
            decision,
            decision_id=offer.decision_id,
            reconcile_id=tick.reconcile_id,
            snapshot=offer.snapshot,
            price=gate_price,
            fill_evidence=optimized.fill_evidence,
            safety=guard,
            audit_context=replace(self._audit_context_factory.build(
                candidate=decision, cell_id=cell_id, reconcile_id=tick.reconcile_id,
            ), strategy=self._cell_strategy[cell_id].value),
            optimizer_evidence={
                **(optimized.optimizer_evidence or {}),
                "funding_amount": plan.amount_evidence.payload(),
                **({"tenor": tenor.evidence} if tenor else {}),
                **({"traded_rate_mode": pricing.traded_rate_mode}
                   if pricing.traded_rate_mode is not None else {}),
            },
            optimizer_block_reason=optimized.optimizer_block_reason,
            expected_period_agg=self._cell_period_agg[cell_id],
            expected_horizon_h=expected_horizon_h,
            expected_model_version=expected_model_version,
            expected_artifact_hash=expected_artifact_hash,
        )
        if not isinstance(outcome, ReadyToSubmit):
            self._record_not_ready(symbol, offer, guard, outcome)
            return
        self._log_ladder(offer, price, outcome)
        # A long submit counts for the rest of the tick whatever its result, an UNKNOWN
        # or failed one included, before the next offer is judged.
        if tenor is not None and tenor.decision is not None:
            tick.long_sent = tick.long_sent.plus(amount)
        try:
            outcome = replace(outcome, capital_view=plan.views[cell_id],
                              funding_amount_evidence=plan.amount_evidence)
            result = await self._executor.submit(outcome, offer.cell_ctx)
        except Exception as exc:
            log.exception("deployment_submit_error cell=%s amount=%s", cell_id, amount)
            if self._attempts is not None:
                self._attempts.record_error(
                    cell=cell_id, symbol=symbol, amount=amount, reason=repr(exc),
                )
            return
        self._update_probe_tracker(symbol, pricing, result, now=tick.now)
        await self._record_result(tick, symbol, offer, outcome, result)

    def _fingerprinted_amount(
        self, tick: _Tick, plan: _SymbolPlan, quote: StandingQuote, planned: Decimal,
    ) -> Decimal | None:
        """Finalise the amount before anything durable names it.

        The audit row, the intent, the attempt payload and the venue request all carry
        this exact fingerprinted value.
        """
        cell_id = quote.cell_id
        amount = choose_fingerprinted_amount(
            planned,
            seed_key=f"{tick.reconcile_id}:{cell_id}:{quote.signal_correlation_id}",
            in_use=plan.held, minimum=plan.min_fill,
            maximum=plan.views[cell_id].applied.policy.max_offer_amount,
        )
        if amount is None:
            log.warning(
                "deployment_skip_no_amount_fingerprint cell=%s symbol=%s planned=%s "
                "held=%d", cell_id, plan.symbol, planned, len(plan.held),
            )
            return None
        plan.held.add(cast(int, fingerprint_of(amount)))
        return amount

    async def _tenor_and_price(
        self, tick: _Tick, plan: _SymbolPlan, offer: _Offer, signal: DecisionPayload,
    ) -> _OfferPricing:
        """The decision to send and its book price: the long tenor's when it is chosen."""
        symbol, snapshot = plan.symbol, offer.snapshot
        envelope = plan.views[offer.cell_id].applied.policy.envelope
        tenor = choose_tenor(self._long_tenor, signal, TenorInputs(
            envelope_max_period_days=(
                envelope.max_period_days if envelope is not None else 0),
            state=tick.long_tenor, this_tick=tick.long_sent, now_ms=tick.now,
            snapshot=snapshot,
        ), self._period_pricer)
        tenor = await self._guard_long(tenor, offer.cell_ctx)
        if tenor is not None and tenor.decision is not None and tenor.price is not None:
            return _OfferPricing(decision=tenor.decision, price=tenor.price, tenor=tenor)
        if snapshot is None:
            unavailable = self._book_provider.unavailable_reason(symbol, now_ms=tick.now)
            return _OfferPricing(
                decision=signal,
                price=BlockedExecution(
                    decision_id=offer.decision_id,
                    candidate=signal,
                    reason=_BOOK_BLOCK_REASONS.get(unavailable, BlockReason.BOOK_STALE),
                    failed_dependency="market_snapshot",
                    evidence={
                        "symbol": symbol,
                        "book_state": unavailable.value if unavailable else "unknown",
                    },
                ),
                tenor=tenor,
            )
        return self._price_for_deploy(signal, snapshot, tenor=tenor, now=tick.now)

    def _price_for_deploy(
        self,
        signal: DecisionPayload,
        snapshot: MarketSnapshot,
        *,
        tenor: TenorChoice | None,
        now: int,
    ) -> _OfferPricing:
        """Price a non-long-tenor offer, probing p75 on fresh 2-day offers when enabled."""
        days = signal.offer_duration_days
        if not self._follows_trades or days is None or signal.symbol is None:
            price = self._period_pricer.price(candidate=signal, snapshot=snapshot)
            return _OfferPricing(decision=signal, price=price, tenor=tenor)
        base_traded = self._traded_rate(signal.symbol, days, now)
        base_price = self._period_pricer.price_offer(
            candidate=signal, snapshot=snapshot, traded_rate=base_traded,
        )
        if base_traded is None:
            return _OfferPricing(
                decision=signal, price=base_price, tenor=tenor,
                traded_rate_mode="book_only",
            )
        if self._can_probe_trades and days == 2:
            return self._price_2d_with_probe(
                signal, snapshot, base_price, tenor=tenor, now=now,
            )
        return _OfferPricing(
            decision=signal, price=base_price, tenor=tenor, traded_rate_mode="base_p50",
        )

    def _price_2d_with_probe(
        self,
        signal: DecisionPayload,
        snapshot: MarketSnapshot,
        base_price: PriceDecision | BlockedExecution,
        *,
        tenor: TenorChoice | None,
        now: int,
    ) -> _OfferPricing:
        symbol = signal.symbol
        if self._probe_tracker.is_stepped_down(symbol, now_ms=now):
            return _OfferPricing(
                decision=signal, price=base_price, tenor=tenor,
                traded_rate_mode="step_down_p50", used_step_down=True,
            )
        p75 = self._probe_rate(symbol, 2, now)
        if p75 is not None and isinstance(base_price, PriceDecision):
            probe_price = self._period_pricer.price_offer(
                candidate=signal, snapshot=snapshot, traded_rate=p75,
            )
            if isinstance(probe_price, PriceDecision) and probe_price.rate > base_price.rate:
                return _OfferPricing(
                    decision=signal, price=probe_price, tenor=tenor,
                    traded_rate_mode="probe_p75", is_probe=True,
                )
        return _OfferPricing(
            decision=signal, price=base_price, tenor=tenor, traded_rate_mode="base_p50",
        )

    def _price_offer(
        self, candidate: DecisionPayload, snapshot: MarketSnapshot, *, now: int,
    ) -> PriceDecision | BlockedExecution:
        """Baseline p50 pricing for book-mode E1 reprice references.

        `optimizer_live` keeps the book-only rule its fill model is fitted on. A long
        offer never gets here: `choose_tenor` prices it, by that same rule, and no quote
        has its tenor to reprice it by.
        """
        days = candidate.offer_duration_days
        if not self._follows_trades or days is None or candidate.symbol is None:
            return self._period_pricer.price(candidate=candidate, snapshot=snapshot)
        return self._period_pricer.price_offer(
            candidate=candidate, snapshot=snapshot,
            traded_rate=self._traded_rate(candidate.symbol, days, now),
        )

    @property
    def _follows_trades(self) -> bool:
        return (self._traded_rates is not None
                and self._execution_policy is not ExecutionPolicy.OPTIMIZER_LIVE)

    @property
    def _can_probe_trades(self) -> bool:
        """Fail-closed gate for p75 probing (ADR 2026-12-26 D1)."""
        return (
            self._follows_trades
            and self._reprice is not None
            and self._reprice.enabled
            and self._reprice.reference == "book"
            and self._canceller is not None
        )

    def _traded_rate(self, symbol: str, period_days: int, now: int) -> Decimal | None:
        if self._traded_rates is None:
            return None
        return self._traded_rates.rate(symbol, period_days=period_days, now_ms=now)

    def _probe_rate(self, symbol: str, period_days: int, now: int) -> Decimal | None:
        if self._traded_rates is None:
            return None
        return self._traded_rates.probe_rate(symbol, period_days=period_days, now_ms=now)

    def _update_probe_tracker(
        self, symbol: str, pricing: _OfferPricing, result: SubmittedOrder, *, now: int,
    ) -> None:
        """Update probe and step-down state after a submit outcome (ADR 2026-12-26 D2/D3)."""
        if result.outcome_kind is SubmitOutcomeKind.ACKNOWLEDGED:
            if pricing.used_step_down:
                self._probe_tracker.consume_step_down(symbol, now_ms=now)
            elif pricing.is_probe and result.venue_offer_id:
                self._probe_tracker.mark_probe(result.venue_offer_id)
        elif result.outcome_kind is SubmitOutcomeKind.UNKNOWN and pricing.used_step_down:
            self._probe_tracker.consume_step_down(symbol, now_ms=now)

    def _on_reprice_cancelled(
        self, symbol: str, offer: ActiveFundingOffer, *, now: int,
    ) -> None:
        if self._can_probe_trades and offer.period_days == 2:
            self._probe_tracker.mark_repriced(symbol, offer.venue_offer_id, now_ms=now)

    def _optimized(
        self, decision: DecisionPayload, price: PriceDecision | BlockedExecution,
        offer: _Offer, *, now: int,
    ) -> _GateInputs:
        """Under optimizer_live, let the optimizer pick the rate the gate will see."""
        if not (
            isinstance(price, PriceDecision)
            and self._execution_policy is ExecutionPolicy.OPTIMIZER_LIVE
        ):
            return _GateInputs(gate_price=price)
        period_agg = self._cell_period_agg[offer.cell_id]
        # Evidence is estimated per candidate price: the exact-period
        # book price gates the submit, the signal price competes in the
        # optimizer on its own estimate.
        fill_evidence = self._fill_evidence_for(
            candidate=decision,
            snapshot=offer.snapshot,
            price=price,
            offer_rate=price.rate,
            now_ms=now,
            period_agg=period_agg,
        )
        signal_evidence = self._fill_evidence_for(
            candidate=decision,
            snapshot=offer.snapshot,
            price=price,
            offer_rate=_offer_rate(decision),
            now_ms=now,
            period_agg=period_agg,
        )
        try:
            optimization = self._optimize(
                candidate=decision,
                price=price,
                signal_evidence=signal_evidence,
                price_evidence=fill_evidence,
            )
        except Exception:
            log.exception(
                "optimizer_failed symbol=%s cell=%s", decision.symbol, offer.cell_id,
            )
            optimization = OptimizerNoRecommendation(
                reason="optimizer_error", candidates=(),
            )
        optimizer_evidence = _optimizer_evidence(optimization, price, fill_evidence)
        if isinstance(optimization, OptimizationResult):
            # The submit gate must see the evidence of the price it
            # is about to send, not the book price's.
            selected_evidence = optimization.selected.fill_evidence
            return _GateInputs(
                gate_price=PriceDecision(
                    rate=optimization.selected.rate,
                    branch=price.branch,
                    evidence=price.evidence,
                ),
                fill_evidence=(
                    selected_evidence if selected_evidence is not None else fill_evidence),
                optimizer_evidence=optimizer_evidence,
            )
        return _GateInputs(
            gate_price=price, fill_evidence=fill_evidence,
            optimizer_evidence=optimizer_evidence,
            # Never reinterpret a failed optimizer as an implicit signal
            # fallback.  Valid fill evidence remains visible in audit.
            optimizer_block_reason=(
                None if isinstance(fill_evidence, FillModelUnavailable)
                else BlockReason.OPTIMIZER_UNAVAILABLE),
        )

    def _record_not_ready(
        self, symbol: str, offer: _Offer, guard: GuardResult,
        outcome: BlockedExecution | NoRecommendation,
    ) -> None:
        if not isinstance(outcome, BlockedExecution):
            log.info(
                "deployment_no_recommendation cell=%s amount=%s reason=%s",
                offer.cell_id, offer.amount, outcome.reason.value,
            )
            return
        log.info(
            "deployment_skip cell=%s amount=%s dependency=%s reason=%s",
            offer.cell_id, offer.amount, outcome.failed_dependency, outcome.reason.value,
        )
        if self._attempts is not None:
            self._attempts.record_blocked(
                cell=offer.cell_id, symbol=symbol, amount=offer.amount,
                guard_name=(
                    guard.guard_name
                    if not guard.allowed
                    else outcome.failed_dependency
                ),
                reason=(guard.reason if not guard.allowed else outcome.reason.value),
            )

    def _log_ladder(
        self, offer: _Offer, price: PriceDecision | BlockedExecution, outcome: ReadyToSubmit,
    ) -> None:
        if self._ladder is None or not isinstance(price, PriceDecision):
            return
        ask_rate = price.evidence.get("ask_rate")
        if not isinstance(ask_rate, str):
            return
        rungs = spike_rungs(
            amount=float(offer.amount), ask=float(ask_rate), policy=self._ladder,
        )
        if rungs:
            log.info(
                "ladder_would_post cell=%s base_rate=%s rungs=%s ask=%s",
                offer.cell_id, outcome.decision.offer_rate,
                [(round(a, 2), r) for a, r in rungs], ask_rate,
            )

    async def _record_result(
        self, tick: _Tick, symbol: str, offer: _Offer, outcome: ReadyToSubmit,
        result: SubmittedOrder,
    ) -> None:
        cell_id, amount, reconcile_id = offer.cell_id, offer.amount, tick.reconcile_id
        # Only an explicit ACK is recorded as submitted.  REJECTED/NOT_SENT
        # are capital-neutral; UNKNOWN is pessimistic and must remain
        # blocked until reconcile evidence resolves it.  In particular,
        # UNKNOWN must never fall through the old string-status success
        # branch.
        if result.outcome_kind is SubmitOutcomeKind.UNKNOWN:
            log.error(
                "deployment_submit_unknown cell=%s amount=%s reason=%s",
                cell_id, amount, getattr(result.outcome, "reason", "unknown"),
            )
            if self._attempts is not None:
                self._attempts.record_error(
                    cell=cell_id, symbol=symbol, amount=amount,
                    reason=getattr(result.outcome, "reason", "submit_outcome_unknown"),
                )
            await self._emit_submit(cell_id, outcome, result, reconcile_id)
            # The venue refused the key itself (10100): every further submit on it
            # would add another UNKNOWN. Stop now, as a refused read does: the daemon
            # exits 78 and boots into credential recovery mode. The attempt is
            # already durable as UNKNOWN (the command gate wrote it).
            refused = key_refused_on_submit(result.outcome)
            if refused is not None:
                log.critical("deployment_submit_key_refused cell=%s amount=%s",
                             cell_id, amount)
                raise refused
            return
        if result.outcome_kind in {
            SubmitOutcomeKind.REJECTED,
            SubmitOutcomeKind.NOT_SENT,
        }:
            self._record_refused(symbol, offer, result)
            await self._emit_submit(cell_id, outcome, result, reconcile_id)
            return
        log.info("deployment_submitted cell=%s amount=%s", cell_id, amount)
        if self._attempts is not None:
            self._attempts.record_submitted(
                cell=cell_id, symbol=symbol, amount=amount,
            )
        await self._emit_submit(cell_id, outcome, result, reconcile_id)

    def _record_refused(self, symbol: str, offer: _Offer, result: SubmittedOrder) -> None:
        """A submit the venue rejected or that never left: capital-neutral, but visible."""
        cell_id, amount = offer.cell_id, offer.amount
        rejected = result.outcome_kind is SubmitOutcomeKind.REJECTED
        log.warning(
            "deployment_submit_rejected cell=%s amount=%s outcome=%s",
            cell_id, amount, result.outcome_kind.value,
        )
        if self._attempts is not None and rejected:
            # Guards passed and the venue supplied explicit
            # rejection evidence; keep this distinct from a
            # pre-transport validation failure.
            self._attempts.record_rejected(
                cell=cell_id, symbol=symbol, amount=amount,
                reason=getattr(result.outcome, "reason", "venue_rejected"),
            )
        elif self._attempts is not None:
            self._attempts.record_error(
                cell=cell_id, symbol=symbol, amount=amount,
                reason="local_pre_transport",
            )
        if rejected:
            # A rejection does not halt the symbol, so a venue that
            # keeps refusing would repeat every tick unseen.
            alerts.emit(
                alerts.VENUE_SUBMIT_REJECTED, symbol=symbol, cell=cell_id,
                reason=getattr(result.outcome, "reason", "venue_rejected"),
            )

    async def _guard_long(
        self, tenor: TenorChoice | None, cell_ctx: AccountContext,
    ) -> TenorChoice | None:
        """A long offer the guards would refuse falls back to the signal tenor.

        The envelope's floor and period checks differ by tenor; without this a refused
        long offer would leave the cell idle every tick while the exposure stays put.
        """
        if tenor is None or tenor.decision is None or tenor.price is None:
            return tenor
        # A trial, not a blocked offer: `evaluate` would emit a safety_trigger for every
        # refused trial (each tick while the envelope's floor differs by tenor) and bury
        # the real blocks. The offer that is sent is judged by `evaluate` below as before.
        trial = await self._safety.dry_evaluate(
            tenor.decision.model_copy(update={"offer_rate": tenor.price.rate}), cell_ctx,
        )
        if trial.would_submit:
            return tenor
        # A guard that timed out or raised did not judge the offer's terms; the evidence
        # says so, or a guard failing only on the long tenor would look like a refusal.
        could_not_judge = any(
            outcome.internal_error for outcome in trial.guards
            if outcome.name == trial.blocked_by
        )
        if could_not_judge:
            log.error("long_tenor_trial_guard_error guard=%s", trial.blocked_by)
        return TenorChoice(evidence={
            **tenor.evidence, "selected_days": None, "failed_condition": 7,
            "why": "guard_error" if could_not_judge else "guard",
            "guard": trial.blocked_by,
        })

    def _fill_evidence_for(  # noqa: PLR0913
        self,
        *,
        candidate: DecisionPayload,
        snapshot: object,
        price: PriceDecision,
        offer_rate: Decimal,
        now_ms: int,
        period_agg: str,
    ) -> FillModelEvidence | FillModelUnavailable | None:
        if self._fill_model_provider is None:
            return None
        horizon_h, _model_version, _artifact_hash = self._optimizer_scope()
        requested_horizon_h = horizon_h if horizon_h is not None else 1
        signal_rate = _offer_rate(candidate)
        reference_rate = _reference_rate(price, fallback=signal_rate)
        try:
            evidence = self._fill_model_provider.estimate_fill(
                reference_rate=reference_rate,
                offer_rate=offer_rate,
                period_agg=period_agg,
                horizon_h=requested_horizon_h,
            )
            if isinstance(evidence, FillModelEvidence) and horizon_h is None:
                return FillModelUnavailable("scope_mismatch")
            return evidence
        except Exception:
            log.exception("fill_model_provider_failed symbol=%s", candidate.symbol)
            return FillModelUnavailable("missing")

    def _optimizer_scope(self) -> tuple[int | None, str | None, str | None]:
        artifact = getattr(self._fill_model_provider, "artifact", None)
        horizon_h = self._optimizer_horizon_h
        if horizon_h is None:
            artifact_horizon_h = getattr(artifact, "horizon_h", None)
            if isinstance(artifact_horizon_h, int):
                horizon_h = artifact_horizon_h
        model_version = getattr(artifact, "model_version", None)
        if not isinstance(model_version, str):
            model_version = None
        artifact_hash = getattr(artifact, "artifact_hash", None)
        if not isinstance(artifact_hash, str):
            artifact_hash = None
        return horizon_h, model_version, artifact_hash

    def _optimize(
        self,
        *,
        candidate: DecisionPayload,
        price: PriceDecision,
        signal_evidence: FillModelEvidence | FillModelUnavailable | None,
        price_evidence: FillModelEvidence | FillModelUnavailable | None,
    ) -> OptimizationResult | OptimizerNoRecommendation | None:
        if not isinstance(signal_evidence, FillModelEvidence):
            return None
        fill_evidence = signal_evidence
        exact_period_evidence = (
            price_evidence if isinstance(price_evidence, FillModelEvidence) else None
        )
        signal_rate = _offer_rate(candidate)
        book_evidence = {
            "snapshot_id": price.evidence.get("snapshot_id"),
            "branch": price.branch.value,
            "exact_period": dict(price.evidence),
        }
        exact_period_candidate = RateCandidate(
            rate=price.rate,
            source=("taker" if price.branch is PriceBranch.TAKER else "maker"),
            fill_evidence=exact_period_evidence,
            book_evidence=book_evidence,
        ) if price.branch in {PriceBranch.TAKER, PriceBranch.UNDERCUT} else None
        return self._rate_optimizer.select(
            signal_rate,
            maker=(
                exact_period_candidate
                if price.branch is PriceBranch.UNDERCUT
                else None
            ),
            taker=(
                exact_period_candidate
                if price.branch is PriceBranch.TAKER
                else None
            ),
            fill_evidence=fill_evidence,
            fee_rate=self._optimizer_fee_rate,
        )

    async def _emit_submit(
        self,
        cell_id: str,
        ready: ReadyToSubmit,
        result: SubmittedOrder,
        reconcile_id: str,
    ) -> None:
        """Structured ORDER_SUBMIT event for the live deploy path — parity with
        SIGNAL/DECISION + the paper executor, so a structured-event dashboard can
        see live deploys (and venue rejects), not just plain log lines. The
        reconciler is the single live writer (built only when not simulated), so
        is_simulated is always False here."""
        # OrderSubmitPayload requires a failure_reason whenever status != submitted.
        failure_reason = (
            None if result.status == "submitted"
            else getattr(result.outcome, "reason", None) or "submit_outcome_unknown"
        )
        await emit_order_submit(
            event_sink=self._event_sink,
            phase=self._phase,
            strategy=self._cell_strategy[cell_id],
            cell=cell_id,
            ready=ready,
            ctx=self._ctx,
            offer_id=result.venue_offer_id,
            is_simulated=False,
            status=result.status,
            failure_reason=failure_reason,
        )
        if result.status != "submitted":
            return
        emit_execution_event = getattr(self._event_sink, "emit_execution_event", None)
        if not callable(emit_execution_event):
            return
        try:
            await emit_execution_event(
                "funding.execution.submitted",
                level="info",
                decision_id=ready.decision_id,
                reconcile_id=reconcile_id,
                symbol=ready.decision.symbol,
                cell=cell_id,
                policy=ready.policy.value,
                outcome="ready",
                reason_code=None,
                evidence={"snapshot_id": ready.market_snapshot_id},
            )
        except Exception:
            log.debug("execution_submitted_event_failed", exc_info=True)

    def _book_reprice_references(
        self,
        *,
        symbol: str,
        quotes: list[StandingQuote],
        offers: list[ActiveFundingOffer],
        now: int,
    ) -> dict[str, float]:
        snapshot = self._book_provider.snapshot(symbol, now_ms=now)
        if snapshot is None:
            log.info(
                "reprice_reference_unavailable symbol=%s reason=%s",
                symbol, self._book_provider.unavailable_reason(symbol, now_ms=now),
            )
            return {}
        refs: dict[str, float] = {}
        for offer in offers:
            if self._follows_trades and self._traded_rate(symbol, offer.period_days, now) is None:
                # The offer may rest at the traded rate; the book alone would call it stale.
                continue
            ref_rate = _book_reprice_reference_for(
                price_of=lambda candidate: self._price_offer(candidate, snapshot, now=now),
                symbol=symbol,
                quotes=quotes, offer=offer,
            )
            if ref_rate is not None:
                refs[offer.venue_offer_id] = ref_rate
        return refs

    async def _envelope_max_period_days(self, symbol: str) -> int | None:
        """The applied envelope's longest period; None when the policy cannot be read.

        A policy without an envelope allows no long tenor (0), as in the tenor choice.
        """
        try:
            async with self._session_factory() as session:
                applied = await self._capital.read_policy(session, self._scope, symbol)
        except Exception:  # a failed read only narrows the withdrawal to the timeout
            log.warning("long_tenor_envelope_unreadable symbol=%s", symbol, exc_info=True)
            return None
        if isinstance(applied, CapitalBlocked):
            log.warning("long_tenor_envelope_blocked symbol=%s reason=%s",
                        symbol, applied.reason)
            return None
        envelope = applied.policy.envelope
        return envelope.max_period_days if envelope is not None else 0

    async def _withdraw_long_offers(
        self, *, symbol: str, state: LongTenorState, now: int, budget: int,
    ) -> int:
        """Cancel the long offers that timed out or the envelope no longer allows.

        Returns the cancels sent to the venue, an unacknowledged one included (the
        budget bounds venue calls). Any error but auth is logged and the tick goes on.
        """
        assert self._long_tenor is not None
        if not state.withdrawable or self._canceller is None:
            return 0
        envelope_days = await self._envelope_max_period_days(symbol)
        due = long_offers_to_withdraw(
            self._long_tenor, state.withdrawable, now_ms=now,
            envelope_max_period_days=envelope_days,
        )
        issued = 0
        for offer, why in due:
            if issued >= budget:
                log.info("long_tenor_withdraw_budget_exhausted symbol=%s deferred=%d",
                         symbol, len(due) - issued)
                break
            try:
                correlation = UUID(offer.signal_correlation_id)
            except (TypeError, ValueError):
                log.error("long_tenor_withdraw_no_correlation voi=%s", offer.venue_offer_id)
                continue
            try:
                result = await self._canceller.cancel(
                    venue_offer_id=offer.venue_offer_id,
                    signal_correlation_id=correlation,
                    account_id=self._ctx.account_id,
                    ctx=self._ctx,
                )
            except ExecutorAuthError:
                raise
            except Exception:
                # It may have reached the venue: counts against the budget all the same.
                log.exception("long_tenor_withdraw_error voi=%s", offer.venue_offer_id)
                issued += 1
                continue
            issued += 1
            log.info("long_tenor_withdraw voi=%s symbol=%s why=%s age_s=%d outcome=%s",
                     offer.venue_offer_id, symbol, why, (now - offer.mts_created) // 1000,
                     result.outcome.value)
        return issued

    async def _reprice_sweep(
        self,
        *,
        symbol: str,
        symbol_cells: list[CellConfig],
        venue_offers: tuple[ActiveFundingOffer, ...],
        now: int,
        budget: int,
    ) -> int:
        """砍掉 rate 已 stale-high 的 resting offers（policy 見 reprice.py）。

        回傳送到 venue 的 cancel 數（observe mode 恆 0），venue 沒確認的也算：
        額度限制的是對 venue 的呼叫次數。沒確認的不記成 cancelled，offer 仍在，
        下一輪再判斷。任何非 auth 錯誤只 log 不擋部署（sweep 是 best-effort
        最佳化，deploy 才是主線）。
        """
        assert self._reprice is not None
        quotes = [
            q for q in (
                self._store.get_active(c.cell_id, now_ms=now) for c in symbol_cells
            )
            if q is not None and q.rate is not None
        ]
        if not quotes:
            # 無 active POST quote：resting 高價單 = 免費 spike option，留著。
            # 下一個 POST quote 出現時本 sweep 自然會 reprice-down。
            return 0
        ref = max(quotes, key=lambda q: q.rate or Decimal(0))
        assert ref.rate is not None  # POST quote 的 rate 必非 None
        symbol_offers = [o for o in venue_offers if o.symbol == symbol]
        ref_by_offer: dict[str, float]
        if self._reprice.reference == "book":
            ref_by_offer = self._book_reprice_references(
                symbol=symbol, quotes=quotes, offers=symbol_offers, now=now,
            )
            if not ref_by_offer:
                return 0
            candidates = stale_offers_with_refs(
                offers=symbol_offers, ref_rate_by_offer=ref_by_offer,
                now_ms=now, policy=self._reprice,
                probe_offer_ids=self._probe_tracker.probe_offer_ids,
            )
        else:
            # The reprice heuristic compares against float venue offer rates.
            ref_by_offer = {o.venue_offer_id: float(ref.rate) for o in symbol_offers}
            candidates = stale_offers(
                offers=symbol_offers, ref_rate=float(ref.rate), now_ms=now, policy=self._reprice,
            )
        issued = 0
        for offer in candidates:
            ref_rate = ref_by_offer[offer.venue_offer_id]
            age_min = (now - offer.mts_created) / 60_000
            if not self._reprice.enabled or self._canceller is None:
                log.info(
                    "reprice_would_cancel voi=%s symbol=%s offer_rate=%s "
                    "ref_rate=%s age_min=%.0f",
                    offer.venue_offer_id, symbol, offer.rate, ref_rate, age_min,
                )
                continue
            if issued >= budget:
                log.info(
                    "reprice_budget_exhausted symbol=%s deferred=%d",
                    symbol, len(candidates) - issued,
                )
                break
            try:
                result = await self._canceller.cancel(
                    venue_offer_id=offer.venue_offer_id,
                    signal_correlation_id=ref.signal_correlation_id,
                    account_id=self._ctx.account_id,
                    ctx=self._ctx,
                )
            except ExecutorAuthError:
                raise  # auth 壞掉必須讓 daemon fail-safe 退出，不可吞
            except Exception:
                log.exception("reprice_cancel_error voi=%s", offer.venue_offer_id)
                continue
            issued += 1
            if not result.outcome.acknowledged:
                log.warning("reprice_cancel_unacknowledged voi=%s outcome=%s",
                            offer.venue_offer_id, result.outcome.value)
                continue
            self._on_reprice_cancelled(symbol, offer, now=now)
            log.info(
                "reprice_cancelled voi=%s symbol=%s offer_rate=%s ref_rate=%s "
                "age_min=%.0f",
                offer.venue_offer_id, symbol, offer.rate, ref_rate, age_min,
            )
        return issued


def _offer_rate(candidate: DecisionPayload) -> Decimal:
    """A POST candidate's exact signal rate (the schema guarantees it is set)."""
    if candidate.offer_rate is None:
        raise ValueError("POST candidate requires offer_rate")
    return candidate.offer_rate


def _book_reprice_reference_for(
    *,
    price_of: Callable[[DecisionPayload], PriceDecision | BlockedExecution],
    symbol: str,
    quotes: list[StandingQuote],
    offer: ActiveFundingOffer,
) -> float | None:
    """The rate the bot would post now for this offer's period and remaining amount:
    max over the active quotes of that period, priced by the same rule that
    prices submissions. None when nothing prices (no quote for the period, or the
    book blocks every candidate) — and None means "do not cancel"."""
    priced: list[float] = []
    for quote in quotes:
        if quote.period_days != offer.period_days or quote.rate is None:
            continue
        candidate = DecisionPayload(
            decision_outcome=DecisionOutcome.POST,
            signal_correlation_id=quote.signal_correlation_id,
            offer_rate=quote.rate,
            offer_amount_usdt=offer.amount,
            offer_duration_days=offer.period_days,
            symbol=symbol,
        )
        price = price_of(candidate)
        if isinstance(price, PriceDecision):
            priced.append(float(price.rate))
    return max(priced) if priced else None


def _optimizer_evidence(
    optimization: OptimizationResult | OptimizerNoRecommendation | None,
    price: PriceDecision,
    fill_evidence: FillModelEvidence | FillModelUnavailable | None,
) -> Mapping[str, object]:
    exact_period_book = _json_evidence(price.evidence)
    if isinstance(optimization, OptimizationResult):
        return {
            "outcome": "selected",
            "selected_source": optimization.selected.source,
            "candidate_scores": {
                source: str(score) for source, score in optimization.scores.items()
            },
            "model_version": optimization.model_version,
            "artifact_hash": optimization.artifact_hash,
            "exact_period_book": exact_period_book,
            "candidates": [
                {
                    "source": candidate.source,
                    "rate": str(candidate.rate),
                    "fill_evidence": _fill_evidence_for_audit(candidate.fill_evidence),
                    "book_evidence": _json_evidence(candidate.book_evidence),
                }
                for candidate in optimization.candidates
            ],
        }
    return {
        "outcome": "no_recommendation",
        "reason": _optimizer_reason(optimization, fill_evidence),
        "exact_period_book": exact_period_book,
    }


def _optimizer_reason(
    optimization: OptimizationResult | OptimizerNoRecommendation | None,
    fill_evidence: FillModelEvidence | FillModelUnavailable | None = None,
) -> str:
    if isinstance(optimization, OptimizerNoRecommendation):
        return optimization.reason
    if isinstance(fill_evidence, FillModelUnavailable):
        return f"fill_model_{fill_evidence.reason}"
    return "fill_model_missing"


def _fill_evidence_for_audit(evidence: FillModelEvidence | None) -> Mapping[str, object]:
    if evidence is None:
        return {}
    return {
        "fill_probability": str(evidence.fill_prob),
        "expected_ttf_ms": evidence.expected_ttf_ms,
        "n_samples": evidence.n_samples,
        "symbol": evidence.symbol,
        "period_agg": evidence.period_agg,
        "horizon_h": evidence.horizon_h,
        "cutoff_ms": evidence.cutoff_ms,
    }


def _json_evidence(value: object) -> object:
    if isinstance(value, Mapping):
        copied: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("evidence keys must be strings")
            copied[key] = _json_evidence(item)
        return copied
    if isinstance(value, tuple | list):
        return [_json_evidence(item) for item in value]
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise TypeError("evidence decimal must be finite")
        return str(value)
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise TypeError("evidence float must be finite")
        return value
    raise TypeError(f"unsupported JSON evidence value: {type(value).__name__}")


def _reference_rate(price: PriceDecision, *, fallback: Decimal) -> Decimal:
    for key in ("bid_rate", "ask_rate"):
        value = price.evidence.get(key)
        if isinstance(value, str):
            try:
                rate = Decimal(value)
            except ArithmeticError:  # decimal.InvalidOperation on a malformed string
                continue
            if rate.is_finite() and rate > 0:
                return rate
    return fallback
