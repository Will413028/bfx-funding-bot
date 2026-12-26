# tests/modules/execution/deployment/test_reprice.py
from decimal import Decimal

import pytest

from bfx_funding_bot.external.bitfinex.auth_rest import ActiveFundingOffer
from bfx_funding_bot.modules.execution.deployment.reprice import (
    STEP_DOWN_TTL_MS,
    ProbeStepDownTracker,
    RepricePolicy,
    policy_from_env,
    stale_offers,
    stale_offers_with_refs,
)

_NOW = 10_000_000
_POLICY = RepricePolicy(
    enabled=True, tolerance_pct=0.10, min_age_ms=1_800_000, max_cancels_per_tick=3,
)


def _offer(
    voi: str = "1", rate: float = 0.001, age_ms: int = 3_600_000, symbol: str = "fUST",
) -> ActiveFundingOffer:
    return ActiveFundingOffer(
        venue_offer_id=voi, symbol=symbol, amount=Decimal("200"), rate=rate,
        period_days=2, mts_created=_NOW - age_ms, status="ACTIVE",
    )


def test_overpriced_old_offer_is_stale():
    # ref 0.0002, offer 0.001 = 5x → 遠超 +10% tolerance，齡 60min ≥ 30min
    got = stale_offers(offers=[_offer()], ref_rate=0.0002, now_ms=_NOW, policy=_POLICY)
    assert [o.venue_offer_id for o in got] == ["1"]


def test_within_tolerance_not_stale():
    # offer 僅高於 ref 5%（tolerance 10%）→ 留著
    got = stale_offers(
        offers=[_offer(rate=0.00021)], ref_rate=0.0002, now_ms=_NOW, policy=_POLICY,
    )
    assert got == []


def test_exactly_at_threshold_not_stale():
    # 邊界：恰等於 ref*(1+tol) 不砍（嚴格大於才砍）
    got = stale_offers(
        offers=[_offer(rate=0.00022)], ref_rate=0.0002, now_ms=_NOW, policy=_POLICY,
    )
    assert got == []


def test_below_quote_never_stale():
    # 低於現行 quote 的 offer 即將被市場吃掉，不砍
    got = stale_offers(
        offers=[_offer(rate=0.0001)], ref_rate=0.0002, now_ms=_NOW, policy=_POLICY,
    )
    assert got == []


def test_young_offer_not_stale():
    # anti-chase：spike 當小時（齡 10min < 30min）即使超價也不砍
    got = stale_offers(
        offers=[_offer(age_ms=600_000)], ref_rate=0.0002, now_ms=_NOW, policy=_POLICY,
    )
    assert got == []


def test_sorted_most_overpriced_first():
    got = stale_offers(
        offers=[_offer(voi="a", rate=0.0005), _offer(voi="b", rate=0.002)],
        ref_rate=0.0002, now_ms=_NOW, policy=_POLICY,
    )
    assert [o.venue_offer_id for o in got] == ["b", "a"]


def test_policy_from_env_defaults():
    p = policy_from_env({})
    assert p == RepricePolicy(
        enabled=False, tolerance_pct=0.10, min_age_ms=1_800_000, max_cancels_per_tick=3,
    )


def test_policy_from_env_enabled_variants():
    for truthy in ("1", "true", "TRUE", "yes"):
        assert policy_from_env({"BFX_REPRICE_ENABLED": truthy}).enabled is True
    assert policy_from_env({"BFX_REPRICE_ENABLED": "false"}).enabled is False


def test_policy_from_env_overrides():
    p = policy_from_env({
        "BFX_REPRICE_TOLERANCE_PCT": "0.05",
        "BFX_REPRICE_MIN_AGE_S": "600",
        "BFX_REPRICE_MAX_CANCELS_PER_TICK": "1",
    })
    assert p.tolerance_pct == 0.05
    assert p.min_age_ms == 600_000
    assert p.max_cancels_per_tick == 1


def test_with_refs_judges_each_offer_against_its_own_reference():
    offers = [_offer(voi="a", rate=0.001), _offer(voi="b", rate=0.001), _offer(voi="c", rate=0.001)]
    refs = {"a": 0.0002, "b": 0.00095}  # c has no reference -> no evidence, no cancel
    got = stale_offers_with_refs(
        offers=offers, ref_rate_by_offer=refs, now_ms=_NOW, policy=_POLICY,
    )
    assert [o.venue_offer_id for o in got] == ["a"]


def test_policy_from_env_reference_defaults_to_quote_and_validates():
    assert policy_from_env({}).reference == "quote"
    assert policy_from_env({"BFX_REPRICE_REFERENCE": "Book"}).reference == "book"
    with pytest.raises(ValueError):
        policy_from_env({"BFX_REPRICE_REFERENCE": "ticker"})


def test_probe_offer_steps_down_above_ref_even_within_tolerance_after_min_age():
    # ref 0.00020; offer 0.00021 is only +5% (within normal 10% tolerance).
    # Normal offer stays; probe offer steps down at >= 30m, not before 30m, and not if <= ref.
    offers = [
        _offer(voi="probe-due", rate=0.00021, age_ms=1_800_000),
        _offer(voi="probe-young", rate=0.00025, age_ms=1_799_999),
        _offer(voi="probe-at-ref", rate=0.00020, age_ms=3_600_000),
        _offer(voi="normal-within", rate=0.00021, age_ms=3_600_000),
        _offer(voi="normal-over", rate=0.00025, age_ms=3_600_000),
    ]
    refs = {o.venue_offer_id: 0.00020 for o in offers}
    got = stale_offers_with_refs(
        offers=offers,
        ref_rate_by_offer=refs,
        now_ms=_NOW,
        policy=_POLICY,
        probe_offer_ids={"probe-due", "probe-young", "probe-at-ref"},
    )
    assert [o.venue_offer_id for o in got] == ["normal-over", "probe-due"]


def test_probe_step_down_tracker_lifecycle_and_ttl():
    tracker = ProbeStepDownTracker(ttl_ms=STEP_DOWN_TTL_MS)
    tracker.mark_probe("p1")
    tracker.mark_probe("p2")
    assert tracker.probe_offer_ids == frozenset({"p1", "p2"})

    # p2 filled and disappeared from live venue offers -> pruned; p1 remains.
    tracker.prune(live_offer_ids={"p1"}, now_ms=_NOW)
    assert tracker.probe_offer_ids == frozenset({"p1"})
    assert not tracker.is_stepped_down("fUST", now_ms=_NOW)

    # E1 cancels p1 -> leaves probe set and creates one step-down slot.
    tracker.mark_repriced("fUST", "p1", now_ms=_NOW)
    assert tracker.probe_offer_ids == frozenset()
    assert tracker.is_stepped_down("fUST", now_ms=_NOW + 60_000)
    assert not tracker.is_stepped_down("fUSD", now_ms=_NOW + 60_000)

    # Consuming one slot clears it; consuming again returns False.
    assert tracker.consume_step_down("fUST", now_ms=_NOW + 60_000) is True
    assert tracker.is_stepped_down("fUST", now_ms=_NOW + 60_000) is False
    assert tracker.consume_step_down("fUST", now_ms=_NOW + 60_000) is False

    # Slot expires after TTL.
    tracker.mark_repriced("fUST", "p3", now_ms=_NOW)
    assert tracker.is_stepped_down("fUST", now_ms=_NOW + STEP_DOWN_TTL_MS - 1) is True
    assert tracker.is_stepped_down("fUST", now_ms=_NOW + STEP_DOWN_TTL_MS) is False
