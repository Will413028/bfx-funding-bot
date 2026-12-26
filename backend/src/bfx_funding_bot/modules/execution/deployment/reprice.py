"""Stale-offer reprice policy (E1).

純 policy：哪些 resting venue offer 該 cancel，讓 reserved 資金能以現行
standing quote 重掛。執行（venue call）由 DeploymentReconciler 負責
（single-writer）；本模組零 I/O。

Policy = reprice-DOWN only，anti-chase by construction：
  cancel iff offer.rate > ref_rate * (1 + tolerance_pct)
       and (now_ms - offer.mts_created) >= min_age_ms
ref_rate 依 `reference` 而定：
  quote — 該 symbol 所有 active POST quote 的最高 rate（只要還有任何 cell
          願意掛到那個價位，offer 就不算 stale）。
  book  — 把每個 active POST quote 以 PeriodPricer 對當下 exact-period book
          重新定價（同 symbol、同期限、該 offer 的剩餘金額），取最高者。
          送單價本來就由 book 定（E2），參考價若仍用 signal quote，會在
          市場沒動時把 book 定出的合法價位當 stale 砍掉。book 或對應期限的
          quote 不可用時不砍。
低於參考價的 offer 會自然成交，不砍；配合 min_age 使 spike 當小時不會自追。
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from bfx_funding_bot.external.bitfinex.auth_rest import ActiveFundingOffer

REFERENCE_MODES = ("quote", "book")
# The per-tick cancel budget when none is configured; the long-tenor withdrawal
# (plan 2026-11-22 seven-day tenor, step 3) shares it with E1 and spends it first.
DEFAULT_MAX_CANCELS_PER_TICK = 3
# How long a step-down slot survives waiting for the cancelled offer's funds to
# re-enter spendable on the next reconcile tick (ADR 2026-12-26).
STEP_DOWN_TTL_MS = 15 * 60_000


@dataclass(frozen=True, slots=True)
class RepricePolicy:
    enabled: bool               # False = observe-only（log would_cancel，不打 venue）
    tolerance_pct: float        # 0.10 = offer rate 高於參考價 10% 以上才砍
    min_age_ms: int             # 齡低於此值一律不砍（anti-chase）
    max_cancels_per_tick: int   # 跨 symbol 的每 tick 上限（churn bound）
    reference: str = "quote"    # "quote"（現行）| "book"（PeriodPricer 對當下 book 重定價）

    def __post_init__(self) -> None:
        if self.reference not in REFERENCE_MODES:
            raise ValueError(f"reprice reference must be one of {REFERENCE_MODES}")


def policy_from_env(environ: Mapping[str, str]) -> RepricePolicy:
    """從 env 建 policy；全部未設定 = observe-only、quote 參考的安全預設。"""
    return RepricePolicy(
        enabled=environ.get("BFX_REPRICE_ENABLED", "false").lower() in ("1", "true", "yes"),
        tolerance_pct=float(environ.get("BFX_REPRICE_TOLERANCE_PCT", "0.10")),
        min_age_ms=int(float(environ.get("BFX_REPRICE_MIN_AGE_S", "1800")) * 1000),
        max_cancels_per_tick=int(environ.get("BFX_REPRICE_MAX_CANCELS_PER_TICK", str(DEFAULT_MAX_CANCELS_PER_TICK))),
        reference=environ.get("BFX_REPRICE_REFERENCE", "quote").strip().lower(),
    )


def stale_offers(
    *,
    offers: list[ActiveFundingOffer],
    ref_rate: float,
    now_ms: int,
    policy: RepricePolicy,
) -> list[ActiveFundingOffer]:
    """回傳 stale-high 且夠老的 offers，最超價的排最前（cancel budget 先救
    卡最多收益的資金）。嚴格大於 threshold 才算 stale。"""
    threshold = ref_rate * (1.0 + policy.tolerance_pct)
    out = [
        o for o in offers
        if o.rate > threshold and (now_ms - o.mts_created) >= policy.min_age_ms
    ]
    out.sort(key=lambda o: o.rate, reverse=True)
    return out


def stale_offers_with_refs(
    *,
    offers: list[ActiveFundingOffer],
    ref_rate_by_offer: Mapping[str, float],
    now_ms: int,
    policy: RepricePolicy,
    probe_offer_ids: Collection[str] = (),
) -> list[ActiveFundingOffer]:
    """Same predicate as `stale_offers`, but each offer is judged against its own
    reference (book mode prices per offer: period and remaining amount differ).
    Offers without a reference are never stale — no evidence, no cancel.

    Offers in `probe_offer_ids` (placed at p75 to probe upward demand, ADR 2026-12-26)
    step down with zero tolerance once they reach `min_age_ms`: any rate strictly above
    the current p50 reference is cancelled so the replacement can rest at p50.
    """
    probes = frozenset(probe_offer_ids)
    out: list[ActiveFundingOffer] = []
    for o in offers:
        ref = ref_rate_by_offer.get(o.venue_offer_id)
        if ref is None or (now_ms - o.mts_created) < policy.min_age_ms:
            continue
        threshold = ref if o.venue_offer_id in probes else ref * (1.0 + policy.tolerance_pct)
        if o.rate > threshold:
            out.append(o)
    out.sort(key=lambda o: o.rate, reverse=True)
    return out


class ProbeStepDownTracker:
    """In-memory tracker for 2-day p75 probe offers and their step-down slots.

    Pure state (no I/O, explicit timestamps). Tracks which resting venue offers were
    placed above the p50 base to probe p75 demand, and holds short-lived per-symbol
    step-down slots after E1 cancels an offer so the replacement rests at p50 instead
    of looping back to p75 (ADR 2026-12-26).
    """

    def __init__(self, *, ttl_ms: int = STEP_DOWN_TTL_MS) -> None:
        self._ttl_ms = ttl_ms
        self._probe_ids: set[str] = set()
        self._step_down_slots: dict[str, list[int]] = {}

    @property
    def probe_offer_ids(self) -> frozenset[str]:
        return frozenset(self._probe_ids)

    def prune(self, *, live_offer_ids: Collection[str], now_ms: int) -> None:
        """Drop probes no longer resting on the venue and expired step-down slots."""
        self._probe_ids.intersection_update(live_offer_ids)
        for symbol in list(self._step_down_slots):
            live = [exp for exp in self._step_down_slots[symbol] if exp > now_ms]
            if live:
                self._step_down_slots[symbol] = live
            else:
                del self._step_down_slots[symbol]

    def mark_probe(self, venue_offer_id: str) -> None:
        self._probe_ids.add(venue_offer_id)

    def mark_repriced(self, symbol: str, venue_offer_id: str, *, now_ms: int) -> None:
        self._probe_ids.discard(venue_offer_id)
        self._step_down_slots.setdefault(symbol, []).append(now_ms + self._ttl_ms)

    def is_stepped_down(self, symbol: str, *, now_ms: int) -> bool:
        return any(exp > now_ms for exp in self._step_down_slots.get(symbol, ()))

    def consume_step_down(self, symbol: str, *, now_ms: int) -> bool:
        slots = [exp for exp in self._step_down_slots.get(symbol, ()) if exp > now_ms]
        if not slots:
            self._step_down_slots.pop(symbol, None)
            return False
        slots.pop(0)
        if slots:
            self._step_down_slots[symbol] = slots
        else:
            self._step_down_slots.pop(symbol, None)
        return True
