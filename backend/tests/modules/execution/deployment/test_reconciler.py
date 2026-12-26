import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from bfx_funding_bot.core.errors import ExecutorAuthError
from bfx_funding_bot.core.telemetry import EventType, Phase
from bfx_funding_bot.external.bitfinex.auth_rest import ActiveFundingOffer
from bfx_funding_bot.external.bitfinex.order_port import CancelOutcome, CancelResult
from bfx_funding_bot.external.bitfinex.submit_outcomes import (
    SubmitAcknowledged,
    SubmitOutcomeUnknown,
    SubmitRejected,
)
from bfx_funding_bot.modules.execution.contracts import (
    BlockReason,
    ExecutionPolicy,
    ReadyToSubmit,
)
from bfx_funding_bot.modules.execution.contracts import (
    DecisionOutcome as ExecutionDecisionOutcome,
)
from bfx_funding_bot.modules.execution.deployment.eligibility import ExecutionGate
from bfx_funding_bot.modules.execution.deployment.ladder import LadderPolicy
from bfx_funding_bot.modules.execution.deployment.period_pricing import PeriodPricer
from bfx_funding_bot.modules.execution.deployment.rate_optimizer import (
    OptimizationResult,
    OptimizerNoRecommendation,
    RateCandidate,
    RateOptimizer,
)
from bfx_funding_bot.modules.execution.deployment.reconciler import DeploymentReconciler
from bfx_funding_bot.modules.execution.deployment.reprice import RepricePolicy
from bfx_funding_bot.modules.execution.deployment.standing_quote import (
    StandingQuote,
    StandingQuoteStore,
)
from bfx_funding_bot.modules.execution.managed_cancel import SweepResult
from bfx_funding_bot.modules.execution.protocols import (
    AccountContext,
    Credentials,
    GuardResult,
    SubmittedOrder,
)
from bfx_funding_bot.modules.execution.reconcile_monitors import StoppedOffersMonitor
from bfx_funding_bot.modules.ledger import CapitalBlocked
from bfx_funding_bot.modules.lending.tracking.artifact import (
    FillModelEvidence,
    FillModelUnavailable,
)
from bfx_funding_bot.modules.market import BookUnavailable, MarketSnapshot
from bfx_funding_bot.modules.strategy import CellConfig, DecisionOutcome, StrategyName
from tests.external.bitfinex.test_funding_rules import FixedRules

D = Decimal


@pytest.fixture(autouse=True)
def no_recorded_trading_state(monkeypatch):
    """The planner's stop check reads the trading state with SQL; these tests have no
    database, so it answers what an account with no recorded decision answers."""
    async def read_current(session, *, account_id):
        return None

    monkeypatch.setattr(
        "bfx_funding_bot.modules.execution.deployment.reconciler.read_current", read_current,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "expensive", "headroom", "changed"])
async def test_planner_requires_current_adapter_amount_evidence(fault):
    from dataclasses import replace

    from tests.external.bitfinex.test_funding_rules import FixedRules, evidence
    rec, venue, *_ = _build(exposure=D("0"), quotes=[_post_quote("fUST_a30")])
    class Rules(FixedRules):
        async def observe(self, symbol):
            proof = evidence(rate="0.1" if fault == "headroom" else "1")
            if fault == "expensive":
                proof = replace(proof, requested_at_ms=-30000)
            if fault == "changed":
                proof = replace(proof, rule_digest="old")
            return proof
    rec._funding_rules = None if fault == "missing" else Rules()
    await rec.deploy()
    assert venue.ready_submissions == []


def _simulated_capital(ledger, *, cell_exposure=None, totals=None, reserves=None, envelope=None):
    """Explicit simulated policies/snapshots; never installed by application code.

    One object answers the planner's capital, managed-offer and uncertainty
    reads (``_capital_ports``); uncertainty is the fake ledger's.
    ``cell_exposure`` is each cell's existing exposure (absent cells hold 0).
    It owns no capital rule: the real ``evaluate_capital`` sizes each snapshot,
    and E_cell/U attribution is derive_capital's (tests/modules/trading/test_capital.py).
    """
    from bfx_funding_bot.modules.ledger import CapitalAvailable
    from bfx_funding_bot.modules.trading import (
        AppliedPolicy,
        CapitalPolicy,
        CapitalSnapshot,
        evaluate_capital,
    )
    totals = totals or {"fUST": D("570")}
    reserves = reserves or {"fUST": D("3")}
    cell_exposure = cell_exposure or {}

    @asynccontextmanager
    async def transaction():
        yield None

    class SimulatedCapital:
        session_factory = staticmethod(transaction)

        async def read(self, scope, *, now_ms, session=None):
            symbol, cell_id = scope.symbol, scope.cell_id
            total = totals[symbol]
            reserve = reserves.get(symbol, D("0"))
            policy = CapitalPolicy(enabled=total > 0, reserve_amount=reserve,
                                   max_cell_fraction=D("0.70"), envelope=envelope,
                                   max_offer_amount=D("200") if envelope else None)
            exposure = ledger.current_exposure(symbol)
            available = min(max(D("0"), total - exposure + reserve), ledger.available_balance(symbol))
            snapshot = CapitalSnapshot(available, D("0"), max(total + reserve, available),
                                       cell_exposure.get(cell_id, D("0")))
            applied = AppliedPolicy(scope.account_id, symbol, 1,
                                    "explicit-test-policy", UUID(int=1), policy)
            return CapitalAvailable(applied, snapshot, evaluate_capital(policy, snapshot),
                                    "1", {})

        async def read_policy(self, session, scope, symbol):
            total = totals[symbol]
            policy = CapitalPolicy(enabled=total > 0, reserve_amount=reserves.get(symbol, D("0")),
                                   max_cell_fraction=D("0.70"), envelope=envelope,
                                   max_offer_amount=D("200") if envelope else None)
            return AppliedPolicy(scope.exchange_account_id, symbol, 1,
                                 "explicit-test-policy", UUID(int=1), policy)

        async def fingerprints_in_use(self, session, scope, symbol):
            return frozenset()

        async def has_open(self, session, scope, symbol):
            return ledger.is_uncertain(symbol)

    return SimulatedCapital()


def _capital_ports(capital, *, offers=None, uncertainty=None, scope=None, session_factory=None):
    """The reconciler's read ports; one simulated object answers all of them."""
    from bfx_funding_bot.modules.ledger import Scope
    return {
        "capital": capital,
        "offers": offers if offers is not None else capital,
        "uncertainty": uncertainty if uncertainty is not None else capital,
        "scope": scope if scope is not None else Scope(UUID(int=7)),
        "session_factory": (session_factory if session_factory is not None
                            else capital.session_factory),
    }


def _planned(sent, planned: str) -> bool:
    """The planned amount as sent: fingerprinted (D3a), so below it by < 0.0001."""
    from bfx_funding_bot.modules.trading import fingerprint_of
    value = D(str(sent))
    return D(planned) - D("0.0001") < value <= D(planned) and bool(fingerprint_of(value))


class _CapturingSink:
    """Captures structured events emitted to the operational stdout port."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.execution_events: list[tuple[str, dict[str, object]]] = []

    async def emit(self, event: dict) -> None:
        self.events.append(event)

    async def emit_execution_event(self, event_name: str, **kwargs: object) -> None:
        self.execution_events.append((event_name, kwargs))


class _FakeLedger:
    def __init__(
        self, exposure: Decimal,
        available: Decimal | None = None,
        available_by_symbol: dict[str, Decimal] | None = None,
        exposures: dict[str, Decimal] | None = None,
        uncertain_symbols: set[str] | None = None,
    ) -> None:
        self._e = exposure
        # Default: effectively unbounded so existing cap-driven tests are unaffected.
        self._available = available if available is not None else Decimal("1000000")
        self._available_by_symbol = available_by_symbol or {}
        # Phase 2 multi-symbol: per-symbol exposure. When a symbol is absent it
        # falls back to the scalar (single-symbol parity).
        self._exposures = exposures or {}
        self._uncertain_symbols = (
            uncertain_symbols if uncertain_symbols is not None else set()
        )

    def current_exposure(self, symbol: str) -> Decimal:
        if symbol in self._exposures:
            return self._exposures[symbol]
        return self._e

    def available_balance(self, symbol: str) -> Decimal:
        if symbol in self._available_by_symbol:
            return self._available_by_symbol[symbol]
        return self._available

    def is_uncertain(self, symbol: str) -> bool:
        return symbol in self._uncertain_symbols


class _FakeSafety:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list = []

    async def evaluate(self, decision, ctx) -> GuardResult:
        self.calls.append(decision)
        return GuardResult(
            allowed=self.allowed, guard_name="fake",
            reason=None if self.allowed else "blocked",
        )

    async def dry_evaluate(self, decision, ctx):
        from bfx_funding_bot.modules.execution.safety.chain import DryRunReport
        return DryRunReport(would_submit=self.allowed,
                            blocked_by=None if self.allowed else "fake")


class _AuthoritativePreSizingSafety(_FakeSafety):
    async def evaluate_before_sizing(self, symbol, ctx) -> GuardResult:
        return GuardResult(allowed=True, guard_name="uncertainty", reason=None)


class _FakeExecutor:
    def __init__(self) -> None:
        self.submitted: list = []
        self.ready_submissions: list[ReadyToSubmit] = []
        self.cell_ids: list[str | None] = []

    async def submit(self, decision, ctx) -> SubmittedOrder:
        self.ready_submissions.append(decision)
        self.submitted.append(decision.decision)
        self.cell_ids.append(ctx.capital_cell_id)
        return SubmittedOrder(outcome=SubmitAcknowledged("x"))

    def acknowledged(self, cell_id: str) -> Decimal:
        """Sum of the acknowledged amounts submitted for ``cell_id``."""
        return sum(
            (d.offer_amount_usdt for d, c in zip(self.submitted, self.cell_ids, strict=True)
             if c == cell_id),
            D("0"),
        )


class _Audit:
    def __init__(self) -> None:
        self.last = None

    async def record(self, decision) -> None:
        self.last = decision


class _Readiness:
    def set_ready(self) -> None:
        pass

    def set_blocked(self, reason, dependency) -> None:
        pass


class _SnapshotProvider:
    def __init__(
        self,
        snapshot: MarketSnapshot | None,
        unavailable: BookUnavailable | None = BookUnavailable.STALE,
    ) -> None:
        self._snapshot = snapshot
        self._unavailable = unavailable

    def snapshot(self, symbol: str, *, now_ms: int) -> MarketSnapshot | None:
        return self._snapshot

    def unavailable_reason(self, symbol: str, *, now_ms: int) -> BookUnavailable | None:
        return None if self._snapshot is not None else self._unavailable


class _FillModelProvider:
    def __init__(self, evidence: FillModelEvidence | FillModelUnavailable | None) -> None:
        self._evidence = evidence

    def estimate_fill(
        self,
        reference_rate: Decimal,
        offer_rate: Decimal,
        period_agg: str,
        horizon_h: int,
    ) -> FillModelEvidence | FillModelUnavailable | None:
        return self._evidence


class _StructuralFillEvidence:
    """Looks structurally valid to the gate but is not the canonical contract."""

    fill_prob = D("0.95")
    expected_ttf_ms = 500
    n_samples = 100
    symbol = "fUST"
    period_agg = "p2"
    horizon_h = 1
    model_version = "fill-v1"
    artifact_hash = "sha256:model"
    cutoff_ms = 1_000


class _StructuralFillModelProvider:
    def estimate_fill(
        self,
        reference_rate: Decimal,
        offer_rate: Decimal,
        period_agg: str,
        horizon_h: int,
    ) -> object:
        return _StructuralFillEvidence()


class _NoRecommendationOptimizer(RateOptimizer):
    def select(
        self,
        signal_rate: Decimal,
        *,
        maker: RateCandidate | None,
        taker: RateCandidate | None,
        fill_evidence: FillModelEvidence,
        fee_rate: Decimal,
    ) -> OptimizationResult | OptimizerNoRecommendation:
        return OptimizerNoRecommendation(
            reason="no_eligible_candidate", candidates=(),
        )


class _ErrorOptimizer(RateOptimizer):
    def select(
        self,
        signal_rate: Decimal,
        *,
        maker: RateCandidate | None,
        taker: RateCandidate | None,
        fill_evidence: FillModelEvidence,
        fee_rate: Decimal,
    ) -> OptimizationResult | OptimizerNoRecommendation:
        raise ValueError("candidate evidence rejected")


class _AuditContexts:
    def build(self, *, candidate, cell_id: str, reconcile_id: str):
        from bfx_funding_bot.modules.execution.audit.model import AuditContext

        return AuditContext(
            account_id="default", reconcile_id=reconcile_id,
            cell_id=cell_id, symbol=candidate.symbol,
            signal_correlation_id=str(candidate.signal_correlation_id),
            service_version="test", config_hash="test",
        )


def _valid_snapshot() -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel

    return MarketSnapshot(
        snapshot_id="book-1", symbol="fUST",
        bids=(FundingBookLevel(rate=0.001, period=2, count=1, amount=-100_000),),
        asks=(), captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


def _ask_snapshot() -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel

    return MarketSnapshot(
        snapshot_id="book-ask", symbol="fUST", bids=(),
        asks=(FundingBookLevel(rate=0.00025, period=2, count=1, amount=100_000),),
        captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


def _bid_snapshot() -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel

    return MarketSnapshot(
        snapshot_id="book-bid", symbol="fUST",
        bids=(FundingBookLevel(rate=0.00013, period=2, count=1, amount=-100_000),),
        asks=(), captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


def _far_below_signal_snapshot() -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel

    return MarketSnapshot(
        snapshot_id="book-far-below", symbol="fUST", bids=(),
        asks=(FundingBookLevel(rate=0.0001, period=2, count=1, amount=100_000),),
        captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


def _raise_snapshot() -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel

    return MarketSnapshot(
        snapshot_id="book-raise", symbol="fUST", bids=(),
        asks=(FundingBookLevel(rate=0.00012, period=2, count=1, amount=100_000),),
        captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


def _eligibility_kwargs(
    *, audit=None, book_provider=None,
    gate_policy: ExecutionPolicy = ExecutionPolicy.BOOK_GUARDED,
    execution_policy: ExecutionPolicy = ExecutionPolicy.BOOK_GUARDED,
    fill_model_provider: _FillModelProvider | None = None,
) -> dict:
    return {
        "book_provider": book_provider or _SnapshotProvider(_valid_snapshot()),
        "execution_gate": ExecutionGate(
            policy=gate_policy,
            audit=audit or _Audit(), readiness=_Readiness(),
        ),
        "execution_policy": execution_policy,
        "period_pricer": PeriodPricer(tick=D("0.00000001")),
        "audit_context_factory": _AuditContexts(),
        "fill_model_provider": fill_model_provider,
    }


def _cell(symbol: str, period_agg: str) -> CellConfig:
    return CellConfig(
        strategy=StrategyName.MEAN_REVERSION, symbol=symbol, period_agg=period_agg,
        timeframe="1h",
        params={"threshold_sigma": 1.0, "ratio_sigma": 1.0, "ema_span": 10},
        reference_amount_usdt=150.0,
        staleness_budget_hours=48,
    )


def _ctx() -> AccountContext:
    return AccountContext(
        account_id="default",
        credentials=Credentials(api_key="k", api_secret="s"),
    )


def _post_quote(cell_id: str) -> StandingQuote:
    return StandingQuote(
        cell_id=cell_id, outcome=DecisionOutcome.POST, rate=0.00012,
        period_days=2, signal_correlation_id=uuid4(), created_at_ms=1_000,
    )


class _SeqSafety:
    """Safety fake whose allow/deny verdict is controlled per-call by a sequence."""

    def __init__(self, allowed_seq: list[bool]) -> None:
        self._seq = list(allowed_seq)
        self.calls: list = []

    async def evaluate(self, decision, ctx) -> GuardResult:
        self.calls.append(decision)
        allowed = self._seq.pop(0) if self._seq else True
        return GuardResult(
            allowed=allowed, guard_name="seq",
            reason=None if allowed else "blocked",
        )


def _build(*, exposure, quotes, safety_allowed=True, executor=None, safety=None,
           available=None, event_sink=None, canceller=None, reprice=None,
           ladder=None, cap=None,
           attempt_recorder=None, book_provider=None, audit=None,
           gate_policy=ExecutionPolicy.BOOK_GUARDED,
           execution_policy=ExecutionPolicy.BOOK_GUARDED,
           fill_model_provider: _FillModelProvider | None = None,
           optimizer_fee_rate: Decimal | None = None,
           optimizer_horizon_h: int | None = None,
           rate_optimizer: RateOptimizer | None = None,
           uncertain_symbols: set[str] | None = None,
           ledger: _FakeLedger | None = None, capital_ports=None,
           long_tenor=None, envelope=None, traded_rates=None):
    cells = [_cell("fUST", "a30"), _cell("fUST", "p2")]
    store = StandingQuoteStore(ttl_ms=3_900_000)
    for q in quotes:
        store.update(q)
    ex = executor or _FakeExecutor()
    safety = safety if safety is not None else _FakeSafety(allowed=safety_allowed)
    # cap override: only the ladder observe-log test needs a gap large enough
    # (>= min_rung_usdt / spike_fraction) to actually produce spike rungs; every
    # other caller keeps the default fUST capital total of 570.
    ctx = _ctx()
    optimizer_kwargs: dict[str, object] = {}
    if optimizer_horizon_h is not None:
        optimizer_kwargs["optimizer_horizon_h"] = optimizer_horizon_h
    fixture_ledger = ledger if ledger is not None else _FakeLedger(
        exposure, available=available, uncertain_symbols=uncertain_symbols,
    )
    rec = DeploymentReconciler(
        **(capital_ports or _capital_ports(_simulated_capital(
            fixture_ledger, totals={"fUST": cap if cap is not None else D("570")},
            envelope=envelope))),
        store=store,
        safety_chain=safety, executor=ex, account_ctx=ctx, cells=cells,
        funding_rules=FixedRules(),
        clock=lambda: 1_000,
        event_sink=event_sink if event_sink is not None else _CapturingSink(),
        phase=Phase.LIVE,
        canceller=canceller,
        reprice=reprice,
        **_eligibility_kwargs(
            audit=audit,
            book_provider=book_provider,
            gate_policy=gate_policy,
            execution_policy=execution_policy,
            fill_model_provider=fill_model_provider,
        ),
        ladder=ladder,
        traded_rates=traded_rates, long_tenor=long_tenor,
        attempt_recorder=attempt_recorder,
        rate_optimizer=rate_optimizer,
        optimizer_fee_rate=optimizer_fee_rate,
        **optimizer_kwargs,
    )
    return rec, ex, safety


def _fill_evidence() -> FillModelEvidence:
    return FillModelEvidence(
        model_version="fill-v1",
        artifact_hash="sha256:model",
        fill_prob=D("0.95"),
        expected_ttf_ms=500,
        n_samples=100,
        symbol="fUST",
        period_agg="p2",
        horizon_h=1,
        cutoff_ms=1_000,
    )


def test_reconciler_rejects_mismatched_execution_gate_policy() -> None:
    with pytest.raises(ValueError, match="execution_gate policy"):
        _build(
            exposure=D("370"),
            quotes=[_post_quote("fUST_a30")],
            execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
            optimizer_fee_rate=D("0.15"),
        )


async def test_unknown_symbol_is_fail_closed_and_never_resubmitted(caplog) -> None:
    rec, executor, _safety = _build(
        exposure=D("0"),
        quotes=[_post_quote("fUST_a30")],
        uncertain_symbols={"fUST"},
    )

    with caplog.at_level(logging.ERROR):
        await rec.deploy()

    assert executor.submitted == []
    assert "uncertain" in "\n".join(r.getMessage() for r in caplog.records)


async def test_db_pre_sizing_allow_is_authoritative_over_the_uncertainty_reader() -> None:
    """Once the durable pre-sizing guard allows, the planner submits: it never second-guesses
    PostgreSQL with another uncertainty read in the same tick."""
    ledger = _FakeLedger(D("0"), uncertain_symbols={"fUST"})
    rec, executor, _safety = _build(
        exposure=D("0"),
        quotes=[_post_quote("fUST_a30")],
        safety=_AuthoritativePreSizingSafety(),
        ledger=ledger,
    )

    await rec.deploy()

    assert executor.submitted


async def test_unknown_opens_gate_for_remaining_cells_in_same_tick() -> None:
    uncertain_symbols: set[str] = set()

    class _UnknownThenAck(_FakeExecutor):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def submit(self, decision, ctx) -> SubmittedOrder:
            self.calls += 1
            self.ready_submissions.append(decision)
            self.submitted.append(decision.decision)
            if self.calls == 1:
                uncertain_symbols.add("fUST")
                return SubmittedOrder(
                    venue_offer_id=None,
                    outcome=SubmitOutcomeUnknown("timeout", True),
                )
            return SubmittedOrder(outcome=SubmitAcknowledged("unexpected"))

    executor = _UnknownThenAck()
    rec, _executor, _safety = _build(
        exposure=D("0"),
        quotes=[_post_quote("fUST_a30"), _post_quote("fUST_p2")],
        executor=executor,
        uncertain_symbols=uncertain_symbols,
    )

    await rec.deploy()

    assert executor.calls == 1


@pytest.mark.parametrize(
    ("unavailable", "expected"),
    [
        (BookUnavailable.NO_BASELINE, BlockReason.BOOK_NOT_INITIALIZED),
        (BookUnavailable.SEQUENCE_GAP, BlockReason.BOOK_SEQUENCE_INVALID),
        (BookUnavailable.CHECKSUM_MISMATCH, BlockReason.BOOK_CHECKSUM_INVALID),
        (BookUnavailable.STALE, BlockReason.BOOK_STALE),
    ],
)
async def test_block_reason_names_which_book_fault_stopped_the_candidate(unavailable, expected):
    """One collapsed reason is what hid a permanent checksum fault as staleness."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        book_provider=_SnapshotProvider(None, unavailable), audit=audit,
    )

    await rec.deploy()

    assert executor.submitted == []
    assert audit.last.reason_code is expected


async def test_book_failure_never_submits_original_quote():
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        book_provider=_SnapshotProvider(None), audit=audit,
    )

    await rec.deploy()

    assert executor.submitted == []
    assert audit.last.outcome is ExecutionDecisionOutcome.BLOCKED
    assert audit.last.reason_code is BlockReason.BOOK_STALE


async def test_reconciler_releases_only_audited_ready_to_executor_and_event():
    audit = _Audit()
    sink = _CapturingSink()

    class _AuditAwareExecutor(_FakeExecutor):
        async def submit(self, ready, ctx) -> SubmittedOrder:
            assert isinstance(ready, ReadyToSubmit)
            assert audit.last is not None
            assert audit.last.outcome is ExecutionDecisionOutcome.READY
            return await super().submit(ready, ctx)

    executor = _AuditAwareExecutor()
    rec, _executor, _safety = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        executor=executor, event_sink=sink, audit=audit,
    )

    await rec.deploy()

    assert len(executor.ready_submissions) == 1
    ready = executor.ready_submissions[0]
    assert ready.decision_id == audit.last.decision_id
    assert audit.last.strategy == "mean_reversion"
    order_submit = next(event for event in sink.events if event["event_type"] == "order_submit")
    assert order_submit["payload"]["execution_decision_id"] == ready.decision_id


async def test_optimizer_live_uses_selected_exact_period_rate_only_after_audit():
    """Live optimizer selection remains behind the existing audit-before-submit gate."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(_ask_snapshot()),
        audit=audit,
        gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        fill_model_provider=_FillModelProvider(_fill_evidence()),
        optimizer_fee_rate=D("0.15"),
        optimizer_horizon_h=1,
        traded_rates=_Traded("0.0009"),  # the optimizer path must not read it
    )

    await rec.deploy()

    assert [decision.offer_rate for decision in executor.submitted] == [Decimal("0.00024999")]
    assert audit.last.outcome is ExecutionDecisionOutcome.READY
    assert audit.last.applied_rate == D("0.00024999")
    assert audit.last.model_evidence["optimizer"]["selected_source"] == "maker"


@pytest.mark.parametrize(
    "optimizer", [_NoRecommendationOptimizer(), _ErrorOptimizer()],
    ids=["no_recommendation", "error"],
)
async def test_optimizer_live_optimizer_failure_is_audited_blocked_without_submit(
    optimizer: RateOptimizer,
) -> None:
    """Valid fill evidence cannot turn an optimizer failure into signal fallback."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(_ask_snapshot()),
        audit=audit,
        gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        fill_model_provider=_FillModelProvider(_fill_evidence()),
        optimizer_fee_rate=D("0.15"),
        optimizer_horizon_h=1,
        rate_optimizer=optimizer,
    )

    await rec.deploy()

    assert executor.submitted == []
    assert audit.last.outcome is ExecutionDecisionOutcome.BLOCKED
    assert audit.last.reason_code is BlockReason.OPTIMIZER_UNAVAILABLE
    assert audit.last.failed_dependency == "optimizer"
    assert audit.last.model_evidence["fill_prob"] == "0.95"
    assert "unavailable_reason" not in audit.last.model_evidence
    assert audit.last.model_evidence["optimizer"]["outcome"] == "no_recommendation"


async def test_optimizer_live_structural_evidence_is_blocked_without_submit() -> None:
    """Gate-shaped non-canonical evidence cannot become a live optimizer fallback."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(_ask_snapshot()),
        audit=audit,
        gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        fill_model_provider=_StructuralFillModelProvider(),  # type: ignore[arg-type]
        optimizer_fee_rate=D("0.15"),
        optimizer_horizon_h=1,
    )

    await rec.deploy()

    assert executor.submitted == []
    assert audit.last.outcome is ExecutionDecisionOutcome.BLOCKED
    assert audit.last.reason_code is BlockReason.OPTIMIZER_UNAVAILABLE
    assert audit.last.failed_dependency == "optimizer"


async def test_optimizer_live_missing_fill_model_blocks_with_its_own_reason() -> None:
    """An unavailable fill model keeps its typed reason; it is not relabelled as an
    optimizer failure. Mutation: make the reconciler's ``elif not isinstance(fill_evidence,
    FillModelUnavailable)`` a plain ``else``."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(_ask_snapshot()),
        audit=audit,
        gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        fill_model_provider=_FillModelProvider(FillModelUnavailable("missing")),
        optimizer_fee_rate=D("0.15"),
        optimizer_horizon_h=1,
    )

    await rec.deploy()

    assert executor.submitted == []
    assert audit.last.outcome is ExecutionDecisionOutcome.BLOCKED
    assert audit.last.reason_code is BlockReason.FILL_MODEL_MISSING
    assert audit.last.failed_dependency == "fill_model"


async def test_optimizer_reconciler_passes_exact_period_taker_candidate() -> None:
    """TAKER is a real exact-period candidate and is never relabeled as maker."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(_bid_snapshot()),
        audit=audit,
        gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        fill_model_provider=_FillModelProvider(_fill_evidence()),
        optimizer_fee_rate=D("0.15"),
        optimizer_horizon_h=1,
    )

    await rec.deploy()

    assert [decision.offer_rate for decision in executor.submitted] == [Decimal("0.00012")]
    optimizer = audit.last.model_evidence["optimizer"]
    assert [candidate["source"] for candidate in optimizer["candidates"]] == [
        "signal", "taker",
    ]
    assert all(candidate["source"] != "maker" for candidate in optimizer["candidates"])


async def test_optimizer_live_requires_explicit_fee_rate() -> None:
    with pytest.raises(ValueError, match="fee"):
        _build(
            exposure=D("370"),
            quotes=[_post_quote("fUST_p2")],
            book_provider=_SnapshotProvider(_ask_snapshot()),
            gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
            execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
            fill_model_provider=_FillModelProvider(_fill_evidence()),
        )


async def test_safety_guards_judge_the_rate_that_will_be_submitted() -> None:
    """The envelope's rate floor must see the book price, not the hourly signal rate."""
    rec, executor, safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(_far_below_signal_snapshot()),
    )

    await rec.deploy()

    assert len(executor.submitted) == 1
    assert safety.calls[-1].offer_rate == D("0.00009999")
    assert executor.ready_submissions[-1].decision.offer_rate == D("0.00009999")


@pytest.mark.parametrize(
    "snapshot", [_raise_snapshot(), _far_below_signal_snapshot()],
    ids=["raise", "far_below_signal"],
)
async def test_optimizer_live_does_not_fabricate_maker_for_signal_semantics(
    snapshot: MarketSnapshot,
) -> None:
    """A book below the signal rate (raise pricing) gives no exact-period maker candidate."""
    audit = _Audit()
    rec, executor, _safety = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_p2")],
        book_provider=_SnapshotProvider(snapshot),
        audit=audit,
        gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
        fill_model_provider=_FillModelProvider(_fill_evidence()),
        optimizer_fee_rate=D("0.15"),
        optimizer_horizon_h=1,
    )

    await rec.deploy()

    assert len(executor.submitted) == 1
    optimizer = audit.last.model_evidence["optimizer"]
    assert optimizer["selected_source"] == "signal"
    assert [candidate["source"] for candidate in optimizer["candidates"]] == ["signal"]


async def test_deploys_gap_to_active_cell():
    rec, ex, _ = _build(exposure=D("370"), quotes=[_post_quote("fUST_a30")])
    await rec.deploy()
    assert len(ex.submitted) == 1
    d = ex.submitted[0]
    assert d.decision_outcome == DecisionOutcome.POST
    assert _planned(d.offer_amount_usdt, "200")   # gap 200, single active, under cap
    assert d.offer_rate == Decimal("0.00012")
    assert d.offer_duration_days == 2
    assert _planned(ex.acknowledged("fUST_a30"), "200")


async def test_no_active_quote_no_submit():
    rec, ex, _ = _build(exposure=D("0"), quotes=[])  # no quotes
    await rec.deploy()
    assert ex.submitted == []


async def test_safety_block_skips_submit():
    rec, ex, safety = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], safety_allowed=False,
    )
    await rec.deploy()
    assert ex.submitted == []
    assert len(safety.calls) == 1            # guard was consulted
    assert ex.acknowledged("fUST_a30") == D("0")  # nothing sent on block


async def test_full_gap_no_action():
    rec, ex, _ = _build(exposure=D("570"), quotes=[_post_quote("fUST_a30")])
    await rec.deploy()
    assert ex.submitted == []


async def test_submit_exception_does_not_escape_deploy():
    class _Boom(_FakeExecutor):
        calls = 0

        async def submit(self, decision, ctx):
            self.calls += 1
            raise RuntimeError("venue 500")

    boom = _Boom()
    rec, _ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], executor=boom,
    )
    await rec.deploy()  # must not raise
    assert boom.calls == 1
    assert boom.acknowledged("fUST_a30") == D("0")


async def test_per_cell_safety_block_does_not_stop_other_cell():
    # gap=570 -> a30=399 (blocked), p2=171 (allowed); exactly one submit
    seq_safety = _SeqSafety([False, True])
    rec, ex, safety = _build(
        exposure=D("0"),
        quotes=[_post_quote("fUST_a30"), _post_quote("fUST_p2")],
        safety=seq_safety,
    )
    await rec.deploy()
    assert len(ex.submitted) == 1
    assert _planned(ex.submitted[0].offer_amount_usdt, "171")
    assert ex.acknowledged("fUST_a30") == D("0")
    assert _planned(ex.acknowledged("fUST_p2"), "171")
    assert len(safety.calls) == 2  # both cells consulted


@pytest.mark.parametrize("http_status", [500, 403])
async def test_a_submit_refused_for_the_key_stops_the_tick_after_recording_its_unknown(
    http_status: int,
) -> None:
    """9g: the venue answering a submit with 10100 means the key itself is refused. The
    attempt stays UNKNOWN (recorded and emitted as any UNKNOWN), and the tick ends there by
    raising the rejection the periodic reconcile turns into exit 78: no second submit goes
    out on the refused key. Mutation: drop the raise -- the second cell is submitted.

    The rejection carries the HTTP status the outcome recorded (``http_status`` on the
    UNKNOWN); 403 tells reading it apart from the 500 default used when it is absent."""
    from bfx_funding_bot.external.bitfinex.errors import VenueCredentialRejectedError

    class _KeyRefusedThenAck(_FakeExecutor):
        async def submit(self, decision, ctx) -> SubmittedOrder:
            await super().submit(decision, ctx)
            if len(self.submitted) == 1:
                return SubmittedOrder(
                    outcome=SubmitOutcomeUnknown(
                        "http_5xx", True, venue_error_code=10100,
                        venue_error_message="apikey: invalid", http_status=http_status),
                )
            return SubmittedOrder(outcome=SubmitAcknowledged("unexpected"))

    sink = _CapturingSink()
    executor = _KeyRefusedThenAck()
    rec, _executor, _safety = _build(
        exposure=D("0"), quotes=[_post_quote("fUST_a30"), _post_quote("fUST_p2")],
        executor=executor, event_sink=sink,
    )

    with pytest.raises(VenueCredentialRejectedError) as raised:
        await rec.deploy()

    assert raised.value.venue_coded and raised.value.status_code == http_status
    assert "apikey" not in str(raised.value) and "apikey" not in (raised.value.raw or "")
    assert len(executor.submitted) == 1
    submits = [e for e in sink.events if e["event_type"] == "order_submit"]
    assert len(submits) == 1


@pytest.mark.parametrize("outcome", [
    SubmitOutcomeUnknown("http_5xx", True, venue_error_code=10001, venue_error_message="x"),
    SubmitOutcomeUnknown("timeout", True),
    SubmitRejected("venue_rejected:10100:apikey: invalid"),
], ids=["other_code", "no_answer", "rejected"])
async def test_any_other_submit_outcome_keeps_the_tick_going(outcome) -> None:
    class _OnceThenAck(_FakeExecutor):
        async def submit(self, decision, ctx) -> SubmittedOrder:
            await super().submit(decision, ctx)
            if len(self.submitted) == 1:
                return SubmittedOrder(outcome=outcome)
            return SubmittedOrder(outcome=SubmitAcknowledged("second"))

    executor = _OnceThenAck()
    rec, _executor, _safety = _build(
        exposure=D("0"), quotes=[_post_quote("fUST_a30"), _post_quote("fUST_p2")],
        executor=executor,
    )

    await rec.deploy()

    assert len(executor.submitted) == 2


class _RejectingExecutor:
    """Live-executor behaviour on a venue reject (e.g. 10001 not-enough-balance):
    returns a typed SubmitRejected rather than raising."""

    def __init__(self) -> None:
        self.submitted: list = []

    async def submit(self, decision, ctx) -> SubmittedOrder:
        self.submitted.append(decision)
        return SubmittedOrder(outcome=SubmitRejected("venue_rejected"))


class _UnknownExecutor:
    async def submit(self, decision, ctx) -> SubmittedOrder:
        return SubmittedOrder(
            venue_offer_id=None,
            outcome=SubmitOutcomeUnknown("timeout", True),
        )


async def test_venue_rejected_submit_is_attempted_once():
    # status="failed" (venue reject, no exception) is attempted once and must
    # NOT count as a deployment_submitted success (see the recorder and
    # ORDER_SUBMIT event tests below).
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], executor=_RejectingExecutor(),
    )
    await rec.deploy()
    assert len(ex.submitted) == 1            # attempted once


async def test_venue_rejected_submit_alerts_the_operator(monkeypatch):
    # A rejection settles without halting the symbol, so a venue that keeps
    # refusing (e.g. its balance view below the ledger's) would otherwise loop
    # quietly every tick; the alert de-duplicates on symbol and reason.
    from bfx_funding_bot.modules.observability import alerts

    emitted: list = []
    monkeypatch.setattr(alerts, "emit", lambda event, **fields: emitted.append((event, fields)))
    rec, _ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], executor=_RejectingExecutor(),
    )
    await rec.deploy()
    assert emitted == [(alerts.VENUE_SUBMIT_REJECTED, {
        "symbol": "fUST", "cell": "fUST_a30", "reason": "venue_rejected",
    })]


async def test_ambiguous_submit_not_reported_as_success():
    sink = _CapturingSink()
    rec, _ex, _ = _build(
        exposure=D("370"),
        quotes=[_post_quote("fUST_a30")],
        executor=_UnknownExecutor(),
        event_sink=sink,
    )

    await rec.deploy()

    submits = [e for e in sink.events if e["event_type"] == EventType.ORDER_SUBMIT.value]
    assert len(submits) == 1
    assert submits[0]["payload"]["status"] == "unknown"
    assert submits[0]["payload"]["failure_reason"] == "timeout"
    assert sink.execution_events == []


# ---------------------------------------------------------------------------
# #5 observability: the live submit path emits structured ORDER_SUBMIT events
# (parity with SIGNAL/DECISION and the paper executor) so a structured-event
# dashboard can see live deploys, not just plain log.info.
# ---------------------------------------------------------------------------


async def test_successful_submit_emits_order_submit_structured_event():
    sink = _CapturingSink()
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], event_sink=sink,
    )
    await rec.deploy()
    assert len(ex.submitted) == 1
    submits = [e for e in sink.events
               if e["event_type"] == EventType.ORDER_SUBMIT.value]
    assert len(submits) == 1
    ev = submits[0]
    assert ev["cell"] == "fUST_a30"
    payload = ev["payload"]
    assert payload["is_simulated"] is False  # live deploy, distinguishes from paper
    assert payload["status"] == "submitted"
    assert _planned(payload["offer_amount_usdt"], "200")
    assert "cid" not in payload
    assert payload["execution_decision_id"] == ex.ready_submissions[0].decision_id
    assert payload["offer_id"] == "x"
    assert [name for name, _ in sink.execution_events] == [
        "funding.execution.submitted",
    ]


async def test_venue_rejected_submit_emits_failed_order_submit_event():
    sink = _CapturingSink()
    rec, _ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        executor=_RejectingExecutor(), event_sink=sink,
    )
    await rec.deploy()
    submits = [e for e in sink.events
               if e["event_type"] == EventType.ORDER_SUBMIT.value]
    assert len(submits) == 1
    assert submits[0]["payload"]["status"] == "failed"
    assert submits[0]["payload"]["is_simulated"] is False


# ---------------------------------------------------------------------------
# Balance-aware cap gate: clamp deploy to available − buffer
# ---------------------------------------------------------------------------

async def test_clamps_deploy_to_available_minus_buffer():
    # cap gap = 570 - 406.89 = 163.11; available 150, buffer 3 -> headroom 147
    # < min_fill 153 -> sleep (the incident scenario).
    rec, ex, _ = _build(
        exposure=D("406.89"), quotes=[_post_quote("fUST_a30")], available=D("150"),
    )
    await rec.deploy()
    assert ex.submitted == []
    assert ex.acknowledged("fUST_a30") == D("0")


# ---------------------------------------------------------------------------
# Capital wiring. The rules are owned below: evaluate_capital (test_policy.py),
# derive_capital (test_capital.py) and allocate_capital (test_sizing.py);
# scripts/capital_mutation_gate.py checks each layer kills its own mutants.
# ---------------------------------------------------------------------------


async def test_cell_over_canonical_limit_cannot_spend_ample_balance(caplog):
    # A single active cell gets no relaxation: 9500 exceeds its 7000 limit,
    # even when the synthetic snapshot reports ample available cash.
    cells = [_cell("fUST", "a30"), _cell("fUST", "p2")]
    store = StandingQuoteStore(ttl_ms=3_900_000)
    store.update(_post_quote("fUST_a30"))  # only "a30" active; "p2" idle
    ledger = _FakeLedger(exposure=D("8000"), available=D("1000000"))
    ctx = AccountContext(
        account_id="default",
        credentials=Credentials(api_key="k", api_secret="s"),
    )
    rec = DeploymentReconciler(
        store=store,
        safety_chain=_FakeSafety(allowed=True), executor=_FakeExecutor(),
        **_capital_ports(_simulated_capital(
            ledger, cell_exposure={"fUST_a30": D("9500")}, totals={"fUST": D("10000")})),
        account_ctx=ctx, cells=cells, funding_rules=FixedRules(),
        clock=lambda: 1_000,
        event_sink=_CapturingSink(), phase=Phase.LIVE,
        **_eligibility_kwargs(),
    )
    with caplog.at_level(logging.INFO):
        await rec.deploy()
    assert rec._executor.submitted == []


class _RecordingCapital:
    """A capital port whose cells hold different exposures; it records every read.

    Each symbol has its own policy (``ceilings`` sets its max_offer_amount); every
    cell of a symbol sees the same cash, so the views of one symbol are consistent.
    """

    def __init__(self, exposures: dict[str, Decimal],
                 ceilings: dict[str, Decimal] | None = None) -> None:
        self._exposures = exposures
        self._ceilings = ceilings or {}
        self.reads: list = []
        self.returned: dict = {}

    @staticmethod
    @asynccontextmanager
    async def session_factory():
        yield None

    async def read_policy(self, session, scope, symbol):
        from bfx_funding_bot.modules.trading import AppliedPolicy, CapitalPolicy
        policy = CapitalPolicy(enabled=True, max_cell_fraction=D("0.5"),
                               max_offer_amount=self._ceilings.get(symbol))
        return AppliedPolicy(scope.exchange_account_id, symbol, 1, "digest", UUID(int=1), policy)

    async def read(self, scope, *, now_ms, session=None):
        from bfx_funding_bot.modules.ledger import CapitalAvailable
        from bfx_funding_bot.modules.trading import (
            AppliedPolicy,
            CapitalPolicy,
            CapitalSnapshot,
            evaluate_capital,
        )
        self.reads.append(scope)
        policy = CapitalPolicy(enabled=True, max_cell_fraction=D("0.5"),
                               max_offer_amount=self._ceilings.get(scope.symbol))
        applied = AppliedPolicy(scope.account_id, scope.symbol, 1, "digest",
                                UUID(int=1), policy)
        snapshot = CapitalSnapshot(D("1000"), D("0"), D("1000"), self._exposures[scope.cell_id])
        view = CapitalAvailable(applied, snapshot, evaluate_capital(policy, snapshot), "1")
        self.returned[scope.cell_id] = view
        return view

    async def fingerprints_in_use(self, session, scope, symbol):
        return frozenset()

    async def has_open(self, session, scope, symbol):
        return False


class _PerSymbolBook(_SnapshotProvider):
    """The valid book, answered under whichever symbol is asked for."""

    def __init__(self) -> None:
        super().__init__(_valid_snapshot())

    def snapshot(self, symbol: str, *, now_ms: int) -> MarketSnapshot | None:
        from dataclasses import replace
        return replace(_valid_snapshot(), symbol=symbol)


def _wired(capital, cells, *, executor=None):
    """A reconciler over ``cells`` (every cell POSTs) reading ``capital``."""
    store = StandingQuoteStore(ttl_ms=3_900_000)
    for cell in cells:
        store.update(_post_quote(cell.cell_id))
    return DeploymentReconciler(
        store=store, safety_chain=_FakeSafety(allowed=True),
        executor=executor if executor is not None else _FakeExecutor(),
        **_capital_ports(capital), account_ctx=_ctx(), cells=cells,
        funding_rules=FixedRules(), clock=lambda: 1_000,
        event_sink=_CapturingSink(), phase=Phase.LIVE,
        **_eligibility_kwargs(book_provider=_PerSymbolBook()),
    )


def _recording_allocator(monkeypatch, *, replace_with=None) -> list:
    """Record each allocate_capital call (views, min_fill, result) the reconciler makes."""
    from bfx_funding_bot.modules.execution.deployment import reconciler
    allocate = replace_with or reconciler.allocate_capital
    calls: list = []

    def recording_allocate(*, views, min_fill):
        result = allocate(views=views, min_fill=min_fill)
        calls.append((dict(views), min_fill, result))
        return result

    monkeypatch.setattr(reconciler, "allocate_capital", recording_allocate)
    return calls


async def test_each_active_cell_reads_its_own_capital_and_sends_the_allocation(monkeypatch):
    """Wiring only: the rules belong to evaluate_capital and allocate_capital."""
    from bfx_funding_bot.external.bitfinex.funding_rules import submit_amount
    from bfx_funding_bot.modules.trading import CapitalScope
    from tests.external.bitfinex.test_funding_rules import evidence
    capital = _RecordingCapital({"fUST_a30": D("100"), "fUST_p2": D("0"), "fUSD_a30": D("50")})
    calls = _recording_allocator(monkeypatch)
    executor = _FakeExecutor()
    rec = _wired(capital, [_cell("fUST", "a30"), _cell("fUST", "p2"), _cell("fUSD", "a30")],
                 executor=executor)
    await rec.deploy()

    # Every cell reads its own symbol and cell, once.
    assert sorted(capital.reads, key=lambda scope: scope.cell_id) == [
        CapitalScope(UUID(int=7), "fUSD", "fUSD_a30"),
        CapitalScope(UUID(int=7), "fUST", "fUST_a30"),
        CapitalScope(UUID(int=7), "fUST", "fUST_p2"),
    ]
    # One allocation per symbol, over exactly that symbol's views as read, at the
    # venue's submit minimum for that symbol.
    by_symbol = {next(iter(views.values())).applied.symbol: (views, min_fill, fills)
                 for views, min_fill, fills in calls}
    assert set(by_symbol) == {"fUST", "fUSD"} and len(calls) == 2
    for symbol, (views, min_fill, _fills) in by_symbol.items():
        assert views == {cell: view for cell, view in capital.returned.items()
                         if cell.startswith(symbol)}
        assert min_fill == submit_amount(evidence(symbol=symbol), symbol=symbol, now_ms=1_000)
    # Headrooms 500-100, 500-0 and 500-50 differ, so a wrong-cell read changes these.
    assert by_symbol["fUST"][2] == {"fUST_p2": D("500"), "fUST_a30": D("400")}
    assert by_symbol["fUSD"][2] == {"fUSD_a30": D("450")}
    sent = {cell: amount for _views, _min, fills in calls for cell, amount in fills.items()}
    assert sorted(executor.cell_ids) == sorted(sent)
    for cell, amount in sent.items():
        assert _planned(executor.acknowledged(cell), str(amount))


async def test_the_sent_amount_never_exceeds_the_policy_ceiling(monkeypatch):
    """The fingerprinted amount is bounded by max_offer_amount on its own, even if
    an allocation came back above it (defence in depth for the T9 ceiling)."""
    capital = _RecordingCapital({"fUST_a30": D("0")}, ceilings={"fUST": D("200")})
    _recording_allocator(monkeypatch, replace_with=lambda *, views, min_fill: {
        cell: D("200.5") for cell in views})
    executor = _FakeExecutor()
    await _wired(capital, [_cell("fUST", "a30")], executor=executor).deploy()
    # Every fingerprint of 200.5 lies in (200.4, 200.5], above the 200 ceiling.
    assert executor.submitted == []


# ---------------------------------------------------------------------------
# Cluster D: decision carries the cell symbol
# ---------------------------------------------------------------------------


async def test_decision_carries_cell_symbol():
    safety = _FakeSafety(allowed=True)
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], safety=safety,
    )
    await rec.deploy()
    assert len(ex.submitted) == 1
    # both the decision handed to safety AND to the executor carry the symbol
    assert safety.calls[0].symbol == "fUST"
    assert ex.submitted[0].symbol == "fUST"


# ---------------------------------------------------------------------------
# Phase 2 Task 8: independent per-symbol gap pools (reconciler is the real-money
# sizing authority — each currency is sized against ITS own cap[symbol], and a
# symbol with cap=0 ships dark, producing zero offers).
# ---------------------------------------------------------------------------


def _build_multi(*, cells, exposures, available_by_symbol, caps, buffers,
                 quotes=None, executor=None, safety=None, event_sink=None,
                 envelope=None, **extra):
    store = StandingQuoteStore(ttl_ms=3_900_000)
    if quotes is None:
        quotes = [_post_quote(c.cell_id) for c in cells]
    for q in quotes:
        store.update(q)
    ex = executor or _FakeExecutor()
    safety = safety if safety is not None else _FakeSafety(allowed=True)
    ledger = _FakeLedger(
        exposure=D("0"),
        exposures=exposures,
        available_by_symbol=available_by_symbol,
    )
    rec = DeploymentReconciler(
        store=store,
        safety_chain=safety, executor=ex, account_ctx=_ctx(), cells=cells,
        funding_rules=FixedRules(),
        **_capital_ports(_simulated_capital(ledger, totals=caps, reserves=buffers,
                                            envelope=envelope)),
        clock=lambda: 1_000,
        event_sink=event_sink if event_sink is not None else _CapturingSink(),
        phase=Phase.LIVE,
        **_eligibility_kwargs(),
        **extra,
    )
    return rec, ex, safety


async def test_independent_per_symbol_gap_pools():
    cells = [_cell("fUST", "a30"), _cell("fUSD", "a30")]   # TWO symbols
    rec, ex, _ = _build_multi(
        cells=cells,
        exposures={"fUST": D("0"), "fUSD": D("0")},
        available_by_symbol={"fUST": D("5000"), "fUSD": D("5000")},
        caps={"fUST": D("3000"), "fUSD": D("0")},  # fUSD disabled (dark)
        buffers={"fUST": D("3"), "fUSD": D("3")},
    )
    await rec.deploy()
    submitted = ex.submitted
    # fUST sized against its 3000 cap; fUSD cap=0 → skipped, zero offers.
    assert submitted, "expected fUST offers"
    assert all(s.symbol == "fUST" for s in submitted)
    # Lock that caps["fUST"]=3000 (the map) drives sizing, NOT the 570 _ctx() env
    # fallback — the precise global-cap divergence this task closes.
    assert sum(s.offer_amount_usdt for s in submitted) > 570


# ---------------------------------------------------------------------------
# E1: stale-offer reprice sweep (execution layer). Cancel wiring runs BEFORE
# allocation so freed exposure is visible to the reconciler's own reserved
# read next tick (release is reconciled elsewhere — WS foc / next reconcile —
# single-writer ledger; this sweep never touches ledger/position).
# ---------------------------------------------------------------------------


class _FakeCanceller:
    def __init__(self) -> None:
        self.cancelled: list[str] = []

    async def cancel(self, *, venue_offer_id, signal_correlation_id, account_id, ctx):
        self.cancelled.append(venue_offer_id)
        return CancelResult(CancelOutcome.SUCCESS)


def _venue_offer(
    voi: str, rate: float, age_ms: int = 3_600_000, symbol: str = "fUST",
) -> ActiveFundingOffer:
    # _build 的 clock 固定回 1_000（ms）；mts_created 允許負值（純 int 運算）
    return ActiveFundingOffer(
        venue_offer_id=voi, symbol=symbol, amount=D("200"), rate=rate,
        period_days=2, mts_created=1_000 - age_ms, status="ACTIVE",
    )


_REPRICE = RepricePolicy(
    enabled=True, tolerance_pct=0.10, min_age_ms=1_800_000, max_cancels_per_tick=3,
)


async def test_sweep_cancels_stale_offer_when_enabled():
    canc = _FakeCanceller()
    rec, _ex, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")],
        canceller=canc, reprice=_REPRICE,
    )
    # quote rate 0.00012；offer 0.001 遠超 +10% 且齡 60min
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert canc.cancelled == ["42"]


async def test_sweep_observe_mode_logs_but_does_not_cancel():
    canc = _FakeCanceller()
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        canceller=canc,
        reprice=RepricePolicy(
            enabled=False, tolerance_pct=0.10, min_age_ms=1_800_000,
            max_cancels_per_tick=3,
        ),
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert canc.cancelled == []
    assert len(ex.submitted) == 1  # observe mode 不影響正常部署


async def test_sweep_no_active_quote_no_cancel():
    canc = _FakeCanceller()
    rec, _, _ = _build(
        exposure=D("570"), quotes=[], canceller=canc, reprice=_REPRICE,
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert canc.cancelled == []  # SKIP/過期 → resting 高價單留作 spike option


async def test_sweep_respects_per_tick_budget():
    canc = _FakeCanceller()
    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")],
        canceller=canc,
        reprice=RepricePolicy(
            enabled=True, tolerance_pct=0.10, min_age_ms=1_800_000,
            max_cancels_per_tick=2,
        ),
    )
    offers = tuple(_venue_offer(str(i), 0.001 + i * 0.0001) for i in range(5))
    await rec.deploy(venue_offers=offers)
    assert len(canc.cancelled) == 2
    assert canc.cancelled == ["4", "3"]  # 最超價的先砍


async def test_sweep_cancel_error_does_not_block_deploy():
    class _BoomCanceller(_FakeCanceller):
        async def cancel(self, **kwargs) -> None:
            raise RuntimeError("venue 500")

    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        canceller=_BoomCanceller(), reprice=_REPRICE,
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert len(ex.submitted) == 1  # sweep 失敗不影響 gap 部署


async def test_sweep_auth_error_propagates():
    class _AuthBoom(_FakeCanceller):
        async def cancel(self, **kwargs) -> None:
            raise ExecutorAuthError("digest invalid")

    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")],
        canceller=_AuthBoom(), reprice=_REPRICE,
    )
    with pytest.raises(ExecutorAuthError):
        await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))


async def test_no_reprice_config_is_noop():
    # reprice=None（預設）→ 與現狀 byte-identical
    canc = _FakeCanceller()
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], canceller=canc,
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert canc.cancelled == []
    assert len(ex.submitted) == 1


# ---------------------------------------------------------------------------
# Observe-only spike-rung ladder uses the exact-period ask already selected by
# the period pricer; it keeps submit count unchanged.
# ---------------------------------------------------------------------------


_LADDER = LadderPolicy(spike_fraction=0.15, rung_multipliers=(1.5, 3.0), min_rung_usdt=153.0)


async def test_ladder_observe_logs_rungs_without_touching_submits(caplog):
    # One cell remains bounded to 7000. Observe-only rung budget=7000*0.15
    # yields two 525 rungs, each above the 153 minimum.
    rec, ex, _ = _build(
        exposure=D("0"), quotes=[_post_quote("fUST_p2")],
        cap=D("10000"), book_provider=_SnapshotProvider(_ask_snapshot()), ladder=_LADDER,
    )
    with caplog.at_level(logging.INFO):
        await rec.deploy()
    assert any("ladder_would_post" in r.getMessage() for r in caplog.records)
    # observe-only invariant: exactly the same submit as without a ladder —
    # one offer, at the exact-period maker price.
    assert len(ex.submitted) == 1
    assert ex.submitted[0].offer_rate == Decimal("0.00024999")


async def test_no_ladder_config_never_computes_rungs(caplog):
    # ladder=None (default) -> byte-identical to pre-Task-6: same submit, no
    # ladder_would_post log line, even with an identical exact-period ask/cap setup.
    rec, ex, _ = _build(
        exposure=D("0"), quotes=[_post_quote("fUST_p2")],
        cap=D("10000"), book_provider=_SnapshotProvider(_ask_snapshot()),
    )
    with caplog.at_level(logging.INFO):
        await rec.deploy()
    assert not any("ladder_would_post" in r.getMessage() for r in caplog.records)
    assert len(ex.submitted) == 1
    assert ex.submitted[0].offer_rate == Decimal("0.00024999")


# ---------------------------------------------------------------------------
# SubmitAttemptRecorder wiring (P0 trading-status)
#
# The reconciler already logs every one of these outcomes. These tests pin that
# the same facts also land somewhere the status endpoint can read, because on
# 2026-07-27 "is it placing orders?" was answerable only by grepping logs.
# ---------------------------------------------------------------------------


def _recorder():
    from bfx_funding_bot.modules.execution.deployment.submit_attempt import (
        SubmitAttemptRecorder,
    )
    return SubmitAttemptRecorder()


async def test_guard_block_is_recorded_as_the_last_attempt():
    rec_att = _recorder()
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], safety_allowed=False,
        attempt_recorder=rec_att,
    )
    await rec.deploy()
    assert ex.submitted == []
    assert rec_att.last is not None
    assert rec_att.last.outcome == "blocked"
    assert rec_att.last.guard_name == "fake"
    assert rec_att.last.reason == "blocked"
    assert rec_att.last.cell == "fUST_a30"
    assert rec_att.last.symbol == "fUST"
    assert _planned(rec_att.last.amount, "200")


async def test_successful_submit_is_recorded():
    rec_att = _recorder()
    rec, _ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], attempt_recorder=rec_att,
    )
    await rec.deploy()
    assert rec_att.last is not None
    assert rec_att.last.outcome == "submitted"
    assert _planned(rec_att.last.amount, "200")


async def test_venue_rejection_is_recorded_as_rejected_not_blocked():
    rec_att = _recorder()
    rec, _ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
        executor=_RejectingExecutor(), attempt_recorder=rec_att,
    )
    await rec.deploy()
    assert rec_att.last is not None
    assert rec_att.last.outcome == "rejected"


async def test_submit_exception_is_recorded_as_error():
    class _Boom(_FakeExecutor):
        async def submit(self, decision, ctx):
            raise RuntimeError("venue 500")

    rec_att = _recorder()
    rec, _ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")], executor=_Boom(),
        attempt_recorder=rec_att,
    )
    await rec.deploy()
    assert rec_att.last is not None
    assert rec_att.last.outcome == "error"
    assert "venue 500" in (rec_att.last.reason or "")


async def test_recorder_is_optional_and_absent_changes_nothing():
    # Default construction (attempt_recorder=None) must stay byte-identical:
    # every pre-existing test above builds without one.
    rec, ex, _ = _build(
        exposure=D("370"), quotes=[_post_quote("fUST_a30")],
    )
    await rec.deploy()
    assert len(ex.submitted) == 1
    assert _planned(ex.acknowledged("fUST_a30"), "200")


# ── E1 reprice reference = book (2026-09-22 strategy-correctness plan, item 2) ──


def _book_with_ask(rate: float) -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel

    return MarketSnapshot(
        snapshot_id="book-ask-ref", symbol="fUST", bids=(),
        asks=(FundingBookLevel(rate=rate, period=2, count=1, amount=100_000),),
        captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


_REPRICE_BOOK = RepricePolicy(
    enabled=True, tolerance_pct=0.10, min_age_ms=1_800_000, max_cancels_per_tick=3,
    reference="book",
)


async def test_book_reference_keeps_an_offer_the_book_would_price_today():
    # Signal quote 0.00012, but the exact-period book asks 0.0011: E2 itself would
    # post ~0.0011, so a resting 0.001 offer is not stale although it is 8x the quote.
    canc = _FakeCanceller()
    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")], canceller=canc,
        reprice=_REPRICE_BOOK, book_provider=_SnapshotProvider(_book_with_ask(0.0011)),
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert canc.cancelled == []


async def test_quote_reference_cancels_that_same_offer_although_the_market_did_not_move():
    canc = _FakeCanceller()
    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")], canceller=canc,
        reprice=_REPRICE, book_provider=_SnapshotProvider(_book_with_ask(0.0011)),
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.001),))
    assert canc.cancelled == ["42"]  # the inconsistency the book reference removes


async def test_book_reference_still_cancels_a_truly_stale_offer():
    canc = _FakeCanceller()
    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")], canceller=canc,
        reprice=_REPRICE_BOOK, book_provider=_SnapshotProvider(_book_with_ask(0.0011)),
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.002),))  # > 0.0011 x 1.10
    assert canc.cancelled == ["42"]


async def test_book_reference_without_a_book_never_cancels():
    canc = _FakeCanceller()
    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")], canceller=canc,
        reprice=_REPRICE_BOOK, book_provider=_SnapshotProvider(None),
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.002),))
    assert canc.cancelled == []


# ---------------------------------------------------------------------------
# D3a: amount fingerprints are chosen before anything durable names the amount
# ---------------------------------------------------------------------------


def _fingerprinting(rec, held):
    async def fingerprints_in_use(session, scope, symbol):
        assert symbol == "fUST"
        return frozenset(held)

    rec._offers.fingerprints_in_use = fingerprints_in_use


async def test_planner_fingerprints_the_amount_the_guards_audit_and_executor_all_see():
    from bfx_funding_bot.modules.execution.deployment.fingerprinted_amount import (
        FINGERPRINT_SPACE,
        fingerprint_seed,
    )
    from bfx_funding_bot.modules.trading import fingerprint_of
    quote = _post_quote("fUST_a30")
    safety = _FakeSafety(allowed=True)
    rec, ex, _ = _build(exposure=D("370"), quotes=[quote], safety=safety)
    seed = fingerprint_seed(f"reconcile:1000:fUST_a30:{quote.signal_correlation_id}")
    _fingerprinting(rec, {seed})  # the seed is held by a live commitment: probe on
    await rec.deploy()

    assert len(ex.submitted) == 1
    sent = ex.submitted[0].offer_amount_usdt
    assert isinstance(sent, D)
    assert fingerprint_of(sent) == seed % FINGERPRINT_SPACE + 1
    assert D("199.9999") < sent < D("200")
    assert safety.calls[0].offer_amount_usdt == sent
    assert ex.ready_submissions[0].decision.offer_amount_usdt == sent
    assert ex.acknowledged("fUST_a30") == sent


async def test_planner_skips_the_submit_when_no_fingerprint_fits():
    from bfx_funding_bot.modules.execution.deployment.fingerprinted_amount import FINGERPRINT_SPACE
    rec, ex, _ = _build(exposure=D("370"), quotes=[_post_quote("fUST_a30")])
    _fingerprinting(rec, range(1, FINGERPRINT_SPACE + 1))
    await rec.deploy()
    assert ex.submitted == []


def test_the_neutral_reconciler_keeps_no_authority_cache() -> None:
    """Mutation: a ``ledger`` parameter, an ``uncertainty_synced`` hook, or a ``getattr``
    convergence of a process-local cache, returns."""
    import inspect

    from bfx_funding_bot.modules.execution.deployment import reconciler

    parameters = inspect.signature(DeploymentReconciler.__init__).parameters
    assert "ledger" not in parameters and "uncertainty_synced" not in parameters
    source = inspect.getsource(reconciler)
    assert "uncertain_exposure" not in source and "clear_uncertainty" not in source
    assert "getattr(self._ledger" not in source


class _StopStateCapital:
    def __init__(self, answer) -> None:
        self._answer = answer

    async def read_policy(self, session, scope, symbol):
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


class _RecordingSweep:
    def __init__(self) -> None:
        self.cancelled: list = []

    async def cancel(self, symbols, *, reason):
        self.cancelled.append((list(symbols), reason))
        return SweepResult((), ())


def _stop_state_planner(answer) -> DeploymentReconciler:
    from bfx_funding_bot.modules.ledger import Scope

    @asynccontextmanager
    async def session_factory():
        yield object()

    planner = object.__new__(DeploymentReconciler)
    planner._scope = Scope(UUID(int=7))
    planner._session_factory = session_factory
    planner._capital = _StopStateCapital(answer)
    planner._managed_sweep = _RecordingSweep()
    planner._conflict_alerted = set()
    planner._stopped_offers, planner._clock = StoppedOffersMonitor(), lambda: 0
    return planner


def _stop_read_records(caplog) -> list[int]:
    return [r.levelno for r in caplog.records
            if r.getMessage() == "deployment_stop_state_unreadable symbol=fUST"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    TypeError("read_policy() got an unexpected keyword argument"),
    ProgrammingError("select x", {}, Exception("column x does not exist")),
    PermissionError("secret file unreadable"),
])
async def test_a_bug_in_the_stop_state_read_places_nothing_and_is_an_error(error, caplog) -> None:
    """A failed stop read is not "this currency is not stopped": that answer once left a
    halted currency's offers standing behind a warning. The currency places nothing, and
    nothing is cancelled on a state nobody could read."""
    planner = _stop_state_planner(error)
    with caplog.at_level(logging.WARNING):
        assert await planner._pull_if_stopped("fUST") is True
    assert planner._managed_sweep.cancelled == []
    assert _stop_read_records(caplog) == [logging.ERROR]


@pytest.mark.asyncio
async def test_a_bug_in_the_trading_state_read_places_nothing(monkeypatch, caplog) -> None:
    async def read_current(session, *, account_id, environment):
        return None

    monkeypatch.setattr(
        "bfx_funding_bot.modules.execution.deployment.reconciler.read_current", read_current,
    )
    planner = _stop_state_planner(CapitalBlocked("policy_missing"))
    with caplog.at_level(logging.WARNING):
        assert await planner._pull_if_stopped("fUST") is True
    assert _stop_read_records(caplog) == [logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    OperationalError("select 1", {}, ConnectionRefusedError("db down")),
    PoolTimeoutError("QueuePool limit reached"),
    ConnectionResetError("connection reset by peer"),
])
async def test_an_unreachable_database_reading_the_stop_state_places_nothing_as_a_warning(
    error, caplog,
) -> None:
    planner = _stop_state_planner(error)
    with caplog.at_level(logging.WARNING):
        assert await planner._pull_if_stopped("fUST") is True
    assert planner._managed_sweep.cancelled == []
    assert _stop_read_records(caplog) == [logging.WARNING]


@pytest.mark.asyncio
async def test_a_halted_account_pulls_its_offers_even_when_the_policy_is_refused(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    async def read_current(session, *, account_id):
        return SimpleNamespace(state="HALTED")

    monkeypatch.setattr(
        "bfx_funding_bot.modules.execution.deployment.reconciler.read_current", read_current,
    )
    planner = _stop_state_planner(CapitalBlocked("policy_rejected"))
    assert await planner._pull_if_stopped("fUST") is True
    assert planner._managed_sweep.cancelled == [(["fUST"], "fUST account HALTED")]


@pytest.mark.asyncio
async def test_a_refused_policy_on_an_account_that_is_not_halted_is_left_to_the_capital_read(
) -> None:
    planner = _stop_state_planner(CapitalBlocked("policy_missing"))
    assert await planner._pull_if_stopped("fUST") is False
    assert planner._managed_sweep.cancelled == []


@pytest.mark.asyncio
async def test_a_failed_stop_read_submits_nothing_for_that_currency(monkeypatch) -> None:
    async def broken(self, session, scope, symbol):
        raise TypeError("bug")

    rec, executor, *_ = _build(exposure=D("0"), quotes=[_post_quote("fUST_a30")])
    monkeypatch.setattr(type(rec._capital), "read_policy", broken)
    await rec.deploy()
    assert executor.ready_submissions == []


class _OutcomeCanceller:
    """Answers each cancel with the venue outcome the test names (acknowledged by default)."""

    def __init__(self, outcomes: dict[str, CancelOutcome] | None = None) -> None:
        self._outcomes = outcomes or {}
        self.attempted: list[str] = []

    async def cancel(self, *, venue_offer_id, signal_correlation_id, account_id, ctx):
        self.attempted.append(venue_offer_id)
        return CancelResult(self._outcomes.get(venue_offer_id, CancelOutcome.SUCCESS), "text")


class _LiveOffers:
    def __init__(self, *ids: str) -> None:
        self._ids = ids

    async def live(self, session, scope, symbols):
        from bfx_funding_bot.modules.ledger import LiveManagedOffer
        return tuple(LiveManagedOffer(i, "fUST", None) for i in self._ids)


def _sweep(canceller, *ids: str):
    from bfx_funding_bot.modules.execution.managed_cancel import ManagedOfferSweep

    @asynccontextmanager
    async def session_factory():
        yield object()

    return ManagedOfferSweep(session_factory=session_factory, account_id=UUID(int=7),
                             canceller=canceller, ctx=_ctx(), offers=_LiveOffers(*ids))


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    CancelOutcome.TRANSIENT_EXHAUSTED, CancelOutcome.OTHER_ERROR, CancelOutcome.FATAL,
])
async def test_a_cancel_the_venue_did_not_acknowledge_is_a_failed_cancel(outcome) -> None:
    result = await _sweep(_OutcomeCanceller({"102": outcome}), "101", "102").cancel(reason="x")
    assert result.acknowledged == ("101",)
    assert result.failed == (("102", f"{outcome.value}: text"),)


@pytest.mark.asyncio
async def test_a_reprice_cancel_the_venue_did_not_acknowledge_is_not_logged_as_cancelled(
    caplog,
) -> None:
    canc = _OutcomeCanceller({"4": CancelOutcome.TRANSIENT_EXHAUSTED})
    rec, _, _ = _build(
        exposure=D("570"), quotes=[_post_quote("fUST_a30")], canceller=canc,
        reprice=RepricePolicy(enabled=True, tolerance_pct=0.10, min_age_ms=1_800_000,
                              max_cancels_per_tick=2),
    )
    offers = tuple(_venue_offer(str(i), 0.001 + i * 0.0001) for i in range(5))
    with caplog.at_level(logging.INFO):
        await rec.deploy(venue_offers=offers)
    # The failed attempt still spends the tick's budget: it reached the venue.
    assert canc.attempted == ["4", "3"]
    assert "reprice_cancelled voi=3" in caplog.text
    assert "reprice_cancelled voi=4" not in caplog.text
    assert "reprice_cancel_unacknowledged voi=4 outcome=transient_exhausted" in caplog.text


@pytest.mark.asyncio
async def test_a_refused_key_ends_the_stop_sweep_instead_of_counting_as_a_failed_cancel() -> None:
    class _AuthBoom:
        async def cancel(self, **kwargs):
            raise ExecutorAuthError("apikey: invalid")

    with pytest.raises(ExecutorAuthError):
        await _sweep(_AuthBoom(), "101").cancel(reason="x")


@pytest.mark.asyncio
async def test_a_stop_sweep_that_cannot_list_the_offers_reports_them_as_unknown(
    monkeypatch, caplog,
) -> None:
    from types import SimpleNamespace

    async def read_current(session, *, account_id):
        return SimpleNamespace(state="HALTED")

    monkeypatch.setattr(
        "bfx_funding_bot.modules.execution.deployment.reconciler.read_current", read_current,
    )

    class _BrokenOffers:
        async def live(self, session, scope, symbols):
            raise AttributeError("schema drift")

    seen: list[tuple] = []
    planner = _stop_state_planner(CapitalBlocked("policy_rejected"))
    planner._managed_sweep = _sweep(_OutcomeCanceller(), "101")
    planner._managed_sweep._offers = _BrokenOffers()
    planner._stopped_offers = SimpleNamespace(
        observe=lambda symbol, **kw: seen.append((kw["reason"], kw["venue_offer_ids"])))
    with caplog.at_level(logging.ERROR):
        assert await planner._pull_if_stopped("fUST") is True
    assert seen == [("halted", None)]
    assert "deployment_stop_sweep_failed symbol=fUST" in caplog.text


@pytest.mark.asyncio
async def test_a_stopped_currency_reports_the_cancels_that_did_not_go_through(monkeypatch) -> None:
    from types import SimpleNamespace

    async def read_current(session, *, account_id):
        return SimpleNamespace(state="HALTED")

    monkeypatch.setattr(
        "bfx_funding_bot.modules.execution.deployment.reconciler.read_current", read_current,
    )
    seen: list[tuple] = []
    planner = _stop_state_planner(CapitalBlocked("policy_rejected"))
    planner._managed_sweep = _sweep(
        _OutcomeCanceller({"102": CancelOutcome.OTHER_ERROR}), "101", "102")
    planner._clock = lambda: 5_000
    planner._stopped_offers = SimpleNamespace(
        observe=lambda symbol, **kw: seen.append((symbol, kw)))
    assert await planner._pull_if_stopped("fUST") is True
    assert seen == [("fUST", {"reason": "halted", "venue_offer_ids": ("102",),
                              "now_ms": 5_000})]


@pytest.mark.asyncio
async def test_an_unreadable_stop_state_and_a_running_currency_are_reported_as_such() -> None:
    from types import SimpleNamespace

    seen: list[tuple] = []
    for answer in (TypeError("bug"), ConnectionResetError("db"), CapitalBlocked("policy_missing")):
        planner = _stop_state_planner(answer)
        planner._clock = lambda: 5_000
        planner._stopped_offers = SimpleNamespace(
            observe=lambda symbol, **kw: seen.append(kw["reason"]))
        await planner._pull_if_stopped("fUST")
    assert seen == ["stop_state_failed", "stop_state_unreachable", None]


# --- Long-tenor selection (plan 2026-11-22 seven-day tenor, step 2) ---------------------

def _long_policy(**overrides):
    from bfx_funding_bot.modules.execution.deployment.tenor import LongTenorPolicy
    fields = {
        "symbol": "fUST", "period_days": 7, "min_daily_rate": D("0.0002"),
        "max_amount": D("10000"), "max_offers_total": 30, "max_ended_credits": 20,
        "since_ms": -10_000, "until_ms": 10_000, "offer_timeout_s": 1800,
    }
    return LongTenorPolicy(**{**fields, **overrides})


def _envelope(max_period_days: int = 7):
    from bfx_funding_bot.modules.trading.policy import OfferEnvelope
    return OfferEnvelope(min_period_days=2, max_period_days=max_period_days,
                         max_open_offers=6, rate_floor_ratio=D("0.5"),
                         min_rate_apr=D("0.01"))


def _long_book() -> MarketSnapshot:
    from bfx_funding_bot.external.bitfinex.funding_book_level import FundingBookLevel
    return MarketSnapshot(
        snapshot_id="book-7", symbol="fUST", bids=(),
        asks=(FundingBookLevel(rate=0.0003, period=7, count=1, amount=100_000),
              FundingBookLevel(rate=0.00018, period=2, count=1, amount=100_000)),
        captured_at_ms=1_000, received_at_ms=1_000, source="ws",
        sequence_valid=True, checksum_valid=True, sequence=2,
    )


class _AllAudit(_Audit):
    def __init__(self) -> None:
        super().__init__()
        self.all: list = []

    async def record(self, decision) -> None:
        self.all.append(decision)
        await super().record(decision)


def _zero_exposure(resting_count: int = 0):
    from bfx_funding_bot.modules.execution.deployment.tenor import LongTenorLoad, LongTenorState
    from bfx_funding_bot.modules.ledger import LongTenorExposure
    return LongTenorState(LongTenorExposure.none(),
                          LongTenorLoad(resting_count, D(150) * resting_count))


def _build_long(**kwargs):
    audit = _AllAudit()
    defaults = {
        "exposure": D("0"), "quotes": [_post_quote("fUST_a30"), _post_quote("fUST_p2")],
        "book_provider": _SnapshotProvider(_long_book()), "audit": audit,
        "long_tenor": _long_policy(), "envelope": _envelope(),
    }
    rec, ex, _ = _build(**{**defaults, **kwargs})
    return rec, ex, audit


async def test_long_tenor_one_offer_per_tick_across_cells() -> None:
    rec, ex, audit = _build_long()
    await rec.deploy(long_tenor=_zero_exposure())
    assert len(ex.submitted) == 2
    durations = sorted(d.offer_duration_days for d in ex.submitted)
    assert durations == [2, 7]
    long_ready = next(r for r in ex.ready_submissions if r.decision.offer_duration_days == 7)
    assert long_ready.decision.offer_rate == D("0.00029999")
    tenors = [a.model_evidence["optimizer"]["tenor"] for a in audit.all]
    assert tenors[0]["selected_days"] == 7
    assert tenors[1] == {"selected_days": None, "failed_condition": 4,
                         "why": "one_at_a_time", "resting": 0}


async def test_long_tenor_envelope_at_two_days_keeps_two_days_and_records_why() -> None:
    rec, ex, audit = _build_long(envelope=_envelope(max_period_days=2))
    await rec.deploy(long_tenor=_zero_exposure())
    assert [d.offer_duration_days for d in ex.submitted] == [2, 2]
    assert audit.all[0].model_evidence["optimizer"]["tenor"]["failed_condition"] == 1


async def test_long_tenor_unread_exposure_places_no_long_offer() -> None:
    rec, ex, _ = _build_long()
    await rec.deploy(long_tenor=None)
    assert [d.offer_duration_days for d in ex.submitted] == [2, 2]


async def test_long_tenor_resting_offer_blocks_another() -> None:
    rec, ex, _ = _build_long()
    await rec.deploy(long_tenor=_zero_exposure(resting_count=1))
    assert all(d.offer_duration_days == 2 for d in ex.submitted)


class _TenorGuard:
    """A guard of the real chain that refuses the given tenors."""
    name = "offer_envelope"

    def __init__(self, *refused_days: int) -> None:
        self._refused = refused_days

    async def evaluate(self, decision, ctx) -> GuardResult:
        refused = decision.offer_duration_days in self._refused
        return GuardResult(allowed=not refused, guard_name=self.name,
                           reason="offer_rate < floor" if refused else None)


def _real_chain(guard: _TenorGuard):
    from bfx_funding_bot.core.health import HealthProbe
    from bfx_funding_bot.modules.execution.safety.chain import SafetyGuardChain
    diagnostics = _CapturingSink()
    chain = SafetyGuardChain(
        guards=[guard], probe=HealthProbe(), diagnostics=diagnostics, phase=Phase.LIVE,
        strategy=StrategyName.MEAN_REVERSION, cell="fUST_a30", account_id="default",
    )
    return chain, diagnostics


def _triggers(diagnostics: _CapturingSink) -> list[dict]:
    return [e for e in diagnostics.events if e["event_type"] == EventType.SAFETY_TRIGGER.value]


async def test_long_tenor_refused_by_the_guards_falls_back_to_the_signal_tenor() -> None:
    chain, diagnostics = _real_chain(_TenorGuard(7))
    rec, ex, audit = _build_long(safety=chain)
    await rec.deploy(long_tenor=_zero_exposure())
    assert [d.offer_duration_days for d in ex.submitted] == [2, 2]
    tenor = audit.all[0].model_evidence["optimizer"]["tenor"]
    assert tenor["failed_condition"] == 7
    assert tenor["guard"] == "offer_envelope"
    # Trying the long tenor is not a blocked offer: with the envelope's floor differing by
    # tenor it happens every tick, and would bury the real blocks in safety_trigger.
    assert _triggers(diagnostics) == []


async def test_long_tenor_trial_that_a_guard_could_not_judge_is_told_apart() -> None:
    """A guard that raised on the trial is not a refusal on the offer's terms."""
    class _BrokenOnLong(_TenorGuard):
        async def evaluate(self, decision, ctx) -> GuardResult:
            if decision.offer_duration_days == 7:
                raise RuntimeError("boom")
            return await super().evaluate(decision, ctx)

    chain, _ = _real_chain(_BrokenOnLong())
    rec, ex, audit = _build_long(safety=chain)
    await rec.deploy(long_tenor=_zero_exposure())
    assert [d.offer_duration_days for d in ex.submitted] == [2, 2]
    tenor = audit.all[0].model_evidence["optimizer"]["tenor"]
    assert (tenor["failed_condition"], tenor["why"], tenor["guard"]) == (
        7, "guard_error", "offer_envelope")


async def test_long_tenor_fallback_still_reports_a_block_of_the_offer_it_sends() -> None:
    chain, diagnostics = _real_chain(_TenorGuard(2, 7))
    rec, ex, _ = _build_long(safety=chain)
    await rec.deploy(long_tenor=_zero_exposure())
    assert ex.submitted == []
    blocked_days = [t["payload"]["decision_snapshot"]["offer_duration_days"]
                    for t in _triggers(diagnostics)]
    assert blocked_days == [2, 2]


class _Traded:
    """The traded rate for every period, so only the caller can keep it off a long offer."""

    def __init__(self, rate: str | None, *, probe: str | None = None) -> None:
        self._rate = None if rate is None else D(rate)
        self._probe = self._rate if probe is None else D(probe)

    def rate(self, symbol: str, *, period_days: int, now_ms: int) -> Decimal | None:
        return self._rate

    def probe_rate(self, symbol: str, *, period_days: int, now_ms: int) -> Decimal | None:
        return self._probe


async def test_offers_go_out_at_the_traded_rate() -> None:
    rec, ex, _ = _build_long(long_tenor=None, traded_rates=_Traded("0.00025"))
    await rec.deploy()
    assert [d.offer_rate for d in ex.submitted] == [D("0.00025"), D("0.00025")]


async def test_the_traded_rate_changes_neither_the_long_tenor_choice_nor_its_price() -> None:
    # 7-day ask 0.0003, 2-day ask 0.00018: a traded rate of 0.0005 as the 2-day price would
    # refuse the long offer, and as its floor would raise it. The running measurement must
    # see neither (registered 2026-11-22, conditions frozen).
    rec, ex, audit = _build_long(traded_rates=_Traded("0.0005"))
    await rec.deploy(long_tenor=_zero_exposure())
    assert [(d.offer_duration_days, d.offer_rate) for d in ex.submitted] == [
        (7, D("0.00029999")), (2, D("0.0005"))]
    tenor = audit.all[0].model_evidence["optimizer"]["tenor"]
    assert tenor["base_rate"] == "0.00017999"


@pytest.mark.parametrize(("traded", "cancelled"), [
    ("0.00025", []), ("0.00020", ["42"]),
    (None, []),  # unknown: the book alone cannot say an offer at the traded rate is stale
])
async def test_reprice_measures_an_offer_against_the_traded_rate(
    traded: str | None, cancelled: list[str],
) -> None:
    # The 2-day book alone would price 0.00018 and cancel a 0.00025 offer.
    canc = _FakeCanceller()
    rec, _, _ = _build_long(exposure=D("570"), canceller=canc, reprice=_REPRICE_BOOK,
                            long_tenor=None, traded_rates=_Traded(traded))
    await rec.deploy(venue_offers=(_venue_offer("42", 0.00025),))
    assert canc.cancelled == cancelled


class _SeqIdExecutor(_FakeExecutor):
    """Assigns sequential venue_offer_ids (offer-1, offer-2, ...) to acks."""

    def __init__(self) -> None:
        super().__init__()
        self._next_id = 0

    async def submit(self, decision, ctx) -> SubmittedOrder:
        await super().submit(decision, ctx)
        self._next_id += 1
        return SubmittedOrder(outcome=SubmitAcknowledged(f"offer-{self._next_id}"))


def _build_probe(
    *,
    clock: list[int],
    traded_rates: _Traded,
    exposure: Decimal | None = None,
    executor: _FakeExecutor | None = None,
    canceller: _FakeCanceller | None = None,
    reprice: RepricePolicy | None = _REPRICE_BOOK,
    long_tenor=None,
):
    ledger = _FakeLedger(D("370") if exposure is None else exposure)
    ex = executor if executor is not None else _SeqIdExecutor()
    canc = canceller if canceller is not None else _FakeCanceller()
    rec, _, audit = _build_long(
        ledger=ledger, executor=ex, canceller=canc, reprice=reprice,
        long_tenor=long_tenor, traded_rates=traded_rates,
    )
    rec._clock = lambda: clock[0]
    rec._funding_rules = FixedRules(clock=lambda: clock[0])
    store = StandingQuoteStore(ttl_ms=10_000_000)
    store.update(_post_quote("fUST_a30"))
    store.update(_post_quote("fUST_p2"))
    rec._store = store
    return rec, ex, audit, canc, ledger


async def test_new_2d_offer_probes_at_p75_then_steps_down_to_p50_after_30_min() -> None:
    # p50=0.00025, p75=0.000265 (+6%, strictly inside E1's normal 10% tolerance!).
    # Tick 1 (t=0): fresh offer probes at p75=0.000265 and is tracked as a probe.
    # Tick 2 (t=20m): probe < 30m -> NOT cancelled.
    # Tick 3 (t=30m): probe >= 30m and 0.000265 > p50 (0.00025) -> cancelled by E1!
    # Tick 4 (t=31m): replacement offer uses step-down slot -> rests at p50=0.00025 (no loop!).
    # Tick 5 (t=62m): replacement filled, fresh money arrives -> probes p75=0.000265 again!
    clock = [1_000]
    rec, ex, audit, canc, ledger = _build_probe(
        clock=clock, traded_rates=_Traded("0.00025", probe="0.000265"),
    )

    # Tick 1: fresh money -> probes at p75.
    await rec.deploy()
    assert len(ex.submitted) == 1
    assert ex.submitted[0].offer_rate == D("0.000265")
    assert audit.all[0].model_evidence["optimizer"]["traded_rate_mode"] == "probe_p75"
    probe_id = "offer-1"

    # Tick 2 (20 min later): still resting -> too young for 30-min step-down.
    placed_at = clock[0]
    clock[0] = placed_at + 1_200_000
    resting_probe = ActiveFundingOffer(
        venue_offer_id=probe_id, symbol="fUST", amount=D("200"), rate=0.000265,
        period_days=2, mts_created=placed_at, status="ACTIVE",
    )
    ledger._e = D("570")
    await rec.deploy(venue_offers=(resting_probe,))
    assert canc.cancelled == []

    # Tick 3 (30 min later): probe >= 30 min and > p50 -> E1 steps it down (0% tolerance).
    clock[0] = placed_at + 1_800_000
    await rec.deploy(venue_offers=(resting_probe,))
    assert canc.cancelled == [probe_id]

    # Tick 4 (31 min later): funds returned -> replacement MUST go out at p50, not p75.
    clock[0] = placed_at + 1_860_000
    ledger._e = D("370")
    await rec.deploy(venue_offers=())
    assert len(ex.submitted) == 2
    assert ex.submitted[1].offer_rate == D("0.00025")
    assert audit.all[1].model_evidence["optimizer"]["traded_rate_mode"] == "step_down_p50"

    # Tick 5 (next fresh lend after replacement filled): probes at p75 again.
    clock[0] = placed_at + 3_720_000
    await rec.deploy(venue_offers=())
    assert len(ex.submitted) == 3
    assert ex.submitted[2].offer_rate == D("0.000265")
    assert audit.all[2].model_evidence["optimizer"]["traded_rate_mode"] == "probe_p75"


async def test_no_p75_probe_when_book_reprice_is_disabled_or_missing() -> None:
    # Fail-closed (ADR 2026-12-26 D1): without book-mode E1 reprice, stay at p50.
    disabled = RepricePolicy(False, 0.10, 1_800_000, 3, reference="book")
    quote_ref = RepricePolicy(True, 0.10, 1_800_000, 3, reference="quote")
    for rep, canc in ((None, None), (disabled, _FakeCanceller()), (quote_ref, _FakeCanceller()),
                      (_REPRICE_BOOK, None)):
        rec, ex, audit = _build_long(
            exposure=D("370"), canceller=canc, reprice=rep, long_tenor=None,
            traded_rates=_Traded("0.00025", probe="0.00030"),
        )
        await rec.deploy()
        assert [d.offer_rate for d in ex.submitted] == [D("0.00025")]
        assert audit.all[0].model_evidence["optimizer"]["traded_rate_mode"] == "base_p50"


async def test_calm_market_p75_equal_p50_is_not_tagged_as_probe() -> None:
    # When p75 == p50, offer is base_p50 (not probe_p75), so E1 uses normal 10% tolerance.
    clock = [1_000]
    rec, ex, audit, canc, ledger = _build_probe(
        clock=clock, traded_rates=_Traded("0.00025", probe="0.00025"),
    )
    await rec.deploy()
    assert ex.submitted[0].offer_rate == D("0.00025")
    assert audit.all[0].model_evidence["optimizer"]["traded_rate_mode"] == "base_p50"

    # Market ticks down 4% to p50=0.00024: within 10% tolerance -> NOT cancelled.
    placed_at = clock[0]
    clock[0] = placed_at + 1_800_000
    rec._traded_rates = _Traded("0.00024", probe="0.00024")
    ledger._e = D("570")
    resting = ActiveFundingOffer(
        venue_offer_id="offer-1", symbol="fUST", amount=D("200"), rate=0.00025,
        period_days=2, mts_created=placed_at, status="ACTIVE",
    )
    await rec.deploy(venue_offers=(resting,))
    assert canc.cancelled == []


async def test_probe_not_cancelled_when_market_rises_to_or_above_probe_rate() -> None:
    # If p50 catches up to the resting probe by 30m, keep the offer resting (ADR D2).
    clock = [1_000]
    rec, ex, _, canc, ledger = _build_probe(
        clock=clock, traded_rates=_Traded("0.00025", probe="0.000265"),
    )
    await rec.deploy()
    assert ex.submitted[0].offer_rate == D("0.000265")

    placed_at = clock[0]
    clock[0] = placed_at + 1_800_000
    rec._traded_rates = _Traded("0.000265", probe="0.00028")
    ledger._e = D("570")
    resting = ActiveFundingOffer(
        venue_offer_id="offer-1", symbol="fUST", amount=D("200"), rate=0.000265,
        period_days=2, mts_created=placed_at, status="ACTIVE",
    )
    await rec.deploy(venue_offers=(resting,))
    assert canc.cancelled == []


async def test_rejected_submit_does_not_consume_step_down_slot() -> None:
    class _RejectOnceExecutor(_SeqIdExecutor):
        def __init__(self) -> None:
            super().__init__()
            self.reject_next = False

        async def submit(self, decision, ctx) -> SubmittedOrder:
            if self.reject_next:
                self.reject_next = False
                return SubmittedOrder(outcome=SubmitRejected("venue_busy", False))
            return await super().submit(decision, ctx)

    clock = [1_000]
    ex = _RejectOnceExecutor()
    rec, _, audit, canc, ledger = _build_probe(
        clock=clock, exposure=D("570"), executor=ex,
        traded_rates=_Traded("0.00020", probe="0.00026"),
    )
    # Trigger an E1 cancel to create a step-down slot.
    await rec.deploy(venue_offers=(_venue_offer("42", 0.00025),))
    assert canc.cancelled == ["42"]

    # Next tick: submit rejected -> slot must NOT be consumed.
    clock[0] += 90_000
    ledger._e = D("370")
    ex.reject_next = True
    await rec.deploy(venue_offers=())
    assert ex.submitted == []

    # Following tick: replacement still uses step-down p50!
    clock[0] += 90_000
    await rec.deploy(venue_offers=())
    assert [d.offer_rate for d in ex.submitted] == [D("0.00020")]
    assert audit.all[-1].model_evidence["optimizer"]["traded_rate_mode"] == "step_down_p50"


async def test_unknown_submit_consumes_step_down_slot() -> None:
    class _UnknownOnceExecutor(_SeqIdExecutor):
        def __init__(self) -> None:
            super().__init__()
            self.unknown_next = False

        async def submit(self, decision, ctx) -> SubmittedOrder:
            if self.unknown_next:
                self.unknown_next = False
                return SubmittedOrder(outcome=SubmitOutcomeUnknown("timeout", True))
            return await super().submit(decision, ctx)

    clock = [1_000]
    ex = _UnknownOnceExecutor()
    rec, _, audit, canc, ledger = _build_probe(
        clock=clock, exposure=D("570"), executor=ex,
        traded_rates=_Traded("0.00020", probe="0.00026"),
    )
    await rec.deploy(venue_offers=(_venue_offer("42", 0.00025),))
    assert canc.cancelled == ["42"]

    # Next tick: step-down offer sent at p50, outcome UNKNOWN -> slot consumed.
    clock[0] += 90_000
    ledger._e = D("370")
    ex.unknown_next = True
    await rec.deploy(venue_offers=())
    assert audit.all[-1].model_evidence["optimizer"]["traded_rate_mode"] == "step_down_p50"

    # Following tick (once resolved): fresh offer probes at p75 again.
    clock[0] += 90_000
    await rec.deploy(venue_offers=())
    assert [d.offer_rate for d in ex.submitted] == [D("0.00026")]
    assert audit.all[-1].model_evidence["optimizer"]["traded_rate_mode"] == "probe_p75"


async def test_multi_offer_tick_uses_one_step_down_slot_then_probes_second_offer() -> None:
    clock = [1_000]
    rec, ex, audit, canc, ledger = _build_probe(
        clock=clock, exposure=D("570"),
        traded_rates=_Traded("0.00020", probe="0.00026"),
    )
    # One E1 cancel creates exactly one step-down slot.
    await rec.deploy(venue_offers=(_venue_offer("42", 0.00025),))
    assert canc.cancelled == ["42"]

    # Next tick has room for 2 fills (exposure=0, cap=570): 1st steps down, 2nd probes p75.
    clock[0] += 90_000
    ledger._e = D("0")
    await rec.deploy(venue_offers=())
    assert [d.offer_rate for d in ex.submitted] == [D("0.00020"), D("0.00026")]
    assert [a.model_evidence["optimizer"]["traded_rate_mode"] for a in audit.all] == [
        "step_down_p50", "probe_p75",
    ]


async def test_missing_traded_rate_records_book_only_and_never_probes() -> None:
    clock = [1_000]
    rec, ex, audit, _, _ = _build_probe(
        clock=clock, traded_rates=_Traded(None),
    )
    await rec.deploy()
    assert [d.offer_rate for d in ex.submitted] == [D("0.00017999")]
    assert audit.all[0].model_evidence["optimizer"]["traded_rate_mode"] == "book_only"


async def test_p75_probe_does_not_affect_long_tenor_choice_or_price() -> None:
    # 7-day offer stays on PeriodPricer.price (book only, no traded_rate_mode key);
    # 2-day offer in the same tick still probes p75.
    clock = [1_000]
    rec, ex, audit, _, _ = _build_probe(
        clock=clock, exposure=D("0"), long_tenor=_long_policy(),
        traded_rates=_Traded("0.00025", probe="0.00040"),
    )
    await rec.deploy(long_tenor=_zero_exposure())
    assert [(d.offer_duration_days, d.offer_rate) for d in ex.submitted] == [
        (7, D("0.00029999")), (2, D("0.00040")),
    ]
    assert "traded_rate_mode" not in audit.all[0].model_evidence["optimizer"]
    assert audit.all[1].model_evidence["optimizer"]["traded_rate_mode"] == "probe_p75"


def test_long_tenor_refuses_quote_reference_reprice() -> None:
    with pytest.raises(ValueError, match="REPRICE_REFERENCE"):
        _build_long(reprice=RepricePolicy(True, 0.1, 1_800_000, 3, reference="quote"))
    _build_long(reprice=RepricePolicy(True, 0.1, 1_800_000, 3, reference="book"))


async def test_long_tenor_unknown_submit_still_counts_this_tick() -> None:
    class _UnknownExecutor(_FakeExecutor):
        async def submit(self, decision, ctx) -> SubmittedOrder:
            await super().submit(decision, ctx)
            return SubmittedOrder(outcome=SubmitOutcomeUnknown("timeout", True))

    ex = _UnknownExecutor()
    rec, _, _ = _build_long(executor=ex)
    await rec.deploy(long_tenor=_zero_exposure())
    assert [d.offer_duration_days for d in ex.submitted].count(7) == 1


async def test_without_long_tenor_policy_evidence_has_no_tenor_key() -> None:
    rec, ex, audit = _build_long(long_tenor=None)
    await rec.deploy(long_tenor=_zero_exposure())
    assert [d.offer_duration_days for d in ex.submitted] == [2, 2]
    assert all("tenor" not in a.model_evidence["optimizer"] for a in audit.all)


def test_long_tenor_refuses_the_optimizer_policy() -> None:
    with pytest.raises(ValueError, match="book_guarded"):
        _build_long(gate_policy=ExecutionPolicy.OPTIMIZER_LIVE,
                    execution_policy=ExecutionPolicy.OPTIMIZER_LIVE,
                    optimizer_fee_rate=D("0.15"))


# --- Long-tenor withdrawal (plan 2026-11-22 seven-day tenor, step 3) -------------------
# _build's clock is 1_000 ms; the policy's timeout is 1800 s.

_TIMED_OUT = 1_000 - 1_805_000  # timeout plus the venue clock tolerance
_YOUNG = 1_000 - 60_000


def _managed_long(voi: str, *, created: int = _TIMED_OUT, period: int | None = 7,
                  correlation: str | None = None):
    from bfx_funding_bot.modules.ledger import ManagedOffer
    return ManagedOffer(
        venue_offer_id=voi, symbol="fUST", amount_remaining=D("150"), attempt_id=uuid4(),
        decision_id="d", cell_id="fUST_a30",
        signal_correlation_id=correlation if correlation is not None else str(uuid4()),
        rate=D("0.0003"), rate_observed=True, period_days=period, mts_created=created,
        amount_original=D("150"), status="ACTIVE",
    )


def _resting_long(*offers):
    from bfx_funding_bot.modules.execution.deployment.tenor import LongTenorLoad, LongTenorState
    from bfx_funding_bot.modules.ledger import LongTenorExposure
    return LongTenorState(LongTenorExposure.none(),
                          LongTenorLoad(len(offers), D(150) * len(offers)), offers)


async def test_long_withdraw_leaves_a_young_offer() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc)
    await rec.deploy(long_tenor=_resting_long(_managed_long("y", created=_YOUNG)))
    assert canc.cancelled == []


async def test_long_withdraw_cancels_a_timed_out_offer() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc)
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old"]


async def test_long_withdraw_never_cancels_a_signal_tenor_offer() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc, envelope=_envelope(max_period_days=2))
    await rec.deploy(long_tenor=_resting_long(_managed_long("two", period=2),
                                              _managed_long("unknown", period=None)))
    assert canc.cancelled == []


async def test_long_withdraw_cancels_a_young_offer_once_the_envelope_is_back_at_two() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc, envelope=_envelope(max_period_days=2))
    await rec.deploy(long_tenor=_resting_long(_managed_long("y", created=_YOUNG)))
    assert canc.cancelled == ["y"]


async def test_long_withdraw_spends_the_budget_first_and_e1_gets_the_rest() -> None:
    canc = _FakeCanceller()
    reprice = RepricePolicy(True, 0.10, 1_800_000, 3, reference="book")
    rec, _, _ = _build_long(canceller=canc, reprice=reprice)
    stale = tuple(_venue_offer(f"s{i}", 0.01 + i * 0.001) for i in range(3))
    await rec.deploy(venue_offers=stale, long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old", "s2", "s1"]


async def test_long_withdraw_stops_when_the_budget_is_spent() -> None:
    canc = _FakeCanceller()
    reprice = RepricePolicy(True, 0.10, 1_800_000, 2, reference="book")
    rec, _, _ = _build_long(canceller=canc, reprice=reprice)
    stale = (_venue_offer("s0", 0.01),)
    offers = tuple(_managed_long(f"l{i}", created=_TIMED_OUT - i) for i in range(3))
    await rec.deploy(venue_offers=stale, long_tenor=_resting_long(*offers))
    assert canc.cancelled == ["l2", "l1"]  # oldest first; E1 got nothing


async def test_long_withdraw_budget_is_three_without_reprice() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc)
    offers = tuple(_managed_long(f"l{i}") for i in range(4))
    await rec.deploy(long_tenor=_resting_long(*offers))
    assert len(canc.cancelled) == 3


async def test_long_withdraw_runs_with_reprice_disabled() -> None:
    canc = _FakeCanceller()
    reprice = RepricePolicy(False, 0.10, 1_800_000, 3, reference="book")
    rec, _, _ = _build_long(canceller=canc, reprice=reprice)
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old"]


async def test_long_withdraw_runs_without_an_active_quote() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc, quotes=[])
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old"]


async def test_long_withdraw_runs_when_the_capital_read_fails() -> None:
    canc = _FakeCanceller()
    rec, ex, _ = _build_long(canceller=canc)

    async def broken(*args, **kwargs):
        raise RuntimeError("capital down")

    rec._capital.read = broken
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old"]
    assert ex.submitted == []


async def test_long_withdraw_runs_while_the_symbol_is_uncertain() -> None:
    canc = _FakeCanceller()
    rec, ex, _ = _build_long(canceller=canc, uncertain_symbols={"fUST"})
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old"]
    assert ex.submitted == []


async def test_long_withdraw_unreadable_envelope_only_times_out() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc, envelope=_envelope(max_period_days=2))
    calls = 0
    real = rec._capital.read_policy

    async def flaky(session, scope, symbol):
        nonlocal calls
        calls += 1
        if calls == 1:  # the withdrawal reads the envelope before the stop check
            raise RuntimeError("policy down")
        return await real(session, scope, symbol)

    rec._capital.read_policy = flaky
    await rec.deploy(long_tenor=_resting_long(_managed_long("y", created=_YOUNG),
                                              _managed_long("old")))
    assert canc.cancelled == ["old"]


async def test_long_withdraw_skips_an_offer_without_a_usable_correlation() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc)
    await rec.deploy(long_tenor=_resting_long(
        _managed_long("bad", correlation="not-a-uuid", created=_TIMED_OUT - 1),
        _managed_long("good")))
    assert canc.cancelled == ["good"]


async def test_long_withdraw_failure_does_not_stop_the_tick() -> None:
    class _Boom(_FakeCanceller):
        async def cancel(self, **kwargs):
            raise RuntimeError("venue 500")

    rec, ex, _ = _build_long(canceller=_Boom())
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert len(ex.submitted) == 2


async def test_long_withdraw_auth_error_propagates() -> None:
    class _Auth(_FakeCanceller):
        async def cancel(self, **kwargs):
            raise ExecutorAuthError("digest invalid")

    rec, _, _ = _build_long(canceller=_Auth())
    with pytest.raises(ExecutorAuthError):
        await rec.deploy(long_tenor=_resting_long(_managed_long("old")))


async def test_long_withdraw_needs_the_policy() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_long(canceller=canc, long_tenor=None)
    await rec.deploy(long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == []


async def test_long_withdraw_spends_the_budget_before_another_symbols_e1() -> None:
    canc = _FakeCanceller()
    rec, _, _ = _build_multi(
        cells=[_cell("fUSD", "a30"), _cell("fUST", "a30")],
        exposures={"fUST": D("0"), "fUSD": D("0")},
        available_by_symbol={"fUST": D("0"), "fUSD": D("0")},
        caps={"fUST": D("570"), "fUSD": D("570")}, buffers={"fUST": D("3"), "fUSD": D("3")},
        envelope=_envelope(), canceller=canc, long_tenor=_long_policy(),
        reprice=RepricePolicy(True, 0.10, 1_800_000, 1, reference="book"),
    )
    budgets: list[int] = []

    async def greedy_e1(*, symbol, symbol_cells, venue_offers, now, budget):
        budgets.append(budget)
        return budget

    rec._reprice_sweep = greedy_e1
    await rec.deploy(venue_offers=(_venue_offer("usd", 0.01, symbol="fUSD"),),
                     long_tenor=_resting_long(_managed_long("old")))
    assert canc.cancelled == ["old"]
    assert budgets[0] == 0  # fUSD's E1 came after the withdrawal and got what was left


async def test_long_withdraw_counts_a_cancel_that_raised() -> None:
    class _Boom(_FakeCanceller):
        async def cancel(self, *, venue_offer_id, **kwargs):
            self.cancelled.append(venue_offer_id)
            raise RuntimeError("timeout after send")

    canc = _Boom()
    rec, _, _ = _build_long(canceller=canc)
    await rec.deploy(long_tenor=_resting_long(*(_managed_long(f"l{i}") for i in range(4))))
    assert len(canc.cancelled) == 3


async def test_long_withdraw_runs_when_only_the_exposure_is_unreadable() -> None:
    from bfx_funding_bot.modules.execution.deployment.tenor import LongTenorLoad, LongTenorState
    canc = _FakeCanceller()
    rec, ex, _ = _build_long(canceller=canc)
    offer = _managed_long("old")
    await rec.deploy(long_tenor=LongTenorState(None, LongTenorLoad(1, D(150)), (offer,)))
    assert canc.cancelled == ["old"]
    assert [d.offer_duration_days for d in ex.submitted] == [2, 2]
