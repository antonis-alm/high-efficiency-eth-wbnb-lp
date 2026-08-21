"""Focused unit tests for the approved BSC ETH/WBNB LP lifecycle."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from almanak.framework.market.models import TokenBalance
from almanak.framework.market.testing import seeded
from strategy import HighEfficiencyEthWbnbLpStrategy

T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def config() -> dict:
    return json.loads((Path(__file__).parent.parent / "config.json").read_text())


@pytest.fixture
def strategy(config: dict) -> HighEfficiencyEthWbnbLpStrategy:
    return HighEfficiencyEthWbnbLpStrategy(
        config=config,
        chain="bsc",
        wallet_address="0x" + "1" * 40,
    )


def market_at(
    timestamp: datetime = T0,
    eth_balance: Decimal = Decimal("10"),
    wbnb_balance: Decimal = Decimal("100"),
):
    return seeded(
        chain="bsc",
        wallet_address="0x" + "1" * 40,
        prices={
            "0x2170ed0880ac9a755fd29b2688956bd959f933f8": Decimal("2000"),
            "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c": Decimal("500"),
        },
        balances={
            "0x2170ed0880ac9a755fd29b2688956bd959f933f8": TokenBalance(symbol="ETH", balance=eth_balance, balance_usd=eth_balance * Decimal("2000")),
            "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c": TokenBalance(symbol="WBNB", balance=wbnb_balance, balance_usd=wbnb_balance * Decimal("500")),
        },
        timestamp=timestamp,
    )


def seed_exact_pool_price(monkeypatch, market, price: Decimal = Decimal("4")) -> None:
    monkeypatch.setattr(
        market,
        "pool_price",
        lambda pool_address, chain=None: SimpleNamespace(price=price),
    )


def establish_position(strategy, market, position_id: int = 77) -> None:
    from almanak.framework.intents import Intent

    strategy._pending_entry_value_usd = Decimal("1000")
    strategy._pending_entry_timestamp = market.timestamp
    open_intent = Intent.lp_open(
        pool=strategy.pool_address,
        amount0=Decimal("0.1"),
        amount1=Decimal("0.4"),
        range_lower=Decimal("3.8"),
        range_upper=Decimal("4.2"),
        protocol=strategy.protocol,
        chain=strategy.chain,
        fee_tier_units=strategy.fee_tier_units,
    )
    strategy.on_intent_executed(open_intent, True, SimpleNamespace(position_id=position_id))


def seed_lp_value(monkeypatch, market, total_usd: Decimal) -> None:
    monkeypatch.setattr(
        market,
        "lp_position_value",
        lambda *args, **kwargs: SimpleNamespace(total_usd=total_usd),
    )


def test_open_uses_exact_pool_and_capped_two_sided_allocation(strategy, monkeypatch) -> None:
    market = market_at()
    seed_exact_pool_price(monkeypatch, market)

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_OPEN"
    assert intent.pool == "0x0f338Ec12d3f7C3D77A4B9fcC1f95F3FB6AD0EA6"
    assert intent.protocol == "uniswap_v3"
    assert intent.chain == "bsc"
    assert intent.fee_tier_units == 500
    assert intent.max_slippage == Decimal("0.005")
    assert intent.require_two_sided_minimums is True
    deployed_usd = intent.amount0 * Decimal("2000") + intent.amount1 * Decimal("500")
    total_usd = Decimal("70000")
    assert deployed_usd == total_usd * Decimal("0.025")
    assert deployed_usd <= total_usd * Decimal("0.05")
    assert deployed_usd <= Decimal("10000")


def test_below_minimum_target_holds(strategy, monkeypatch) -> None:
    market = market_at(eth_balance=Decimal("0.01"), wbnb_balance=Decimal("0.1"))
    seed_exact_pool_price(monkeypatch, market)

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"
    assert "min_position_usd" in intent.reason


def test_insufficient_two_sided_inventory_holds(strategy, monkeypatch) -> None:
    market = market_at(eth_balance=Decimal("0.01"), wbnb_balance=Decimal("100"))
    seed_exact_pool_price(monkeypatch, market)

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"
    assert "two-sided" in intent.reason


def test_stop_loss_closes_at_approved_boundary(strategy, monkeypatch) -> None:
    market = market_at()
    establish_position(strategy, market)
    seed_lp_value(monkeypatch, market, Decimal("850"))

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_CLOSE"
    assert intent.position_id == "77"
    assert intent.pool == strategy.pool_address
    assert intent.collect_fees is True


def test_take_profit_and_time_horizon_close(strategy, monkeypatch) -> None:
    market = market_at()
    establish_position(strategy, market)
    seed_lp_value(monkeypatch, market, Decimal("1200"))
    assert strategy.decide(market).intent_type.value == "LP_CLOSE"

    later = market_at(timestamp=T0 + timedelta(hours=168))
    establish_position(strategy, later, position_id=78)
    strategy._entry_timestamp = T0
    seed_lp_value(monkeypatch, later, Decimal("1000"))
    assert strategy.decide(later).intent_type.value == "LP_CLOSE"


def test_persistence_and_swap_free_teardown(strategy, config, monkeypatch) -> None:
    market = market_at()
    establish_position(strategy, market)
    state = strategy.get_persistent_state()

    restored = HighEfficiencyEthWbnbLpStrategy(config=config, chain="bsc", wallet_address="0x" + "1" * 40)
    restored.load_persistent_state(state)
    assert restored.get_persistent_state() == state

    teardown = restored.generate_teardown_intents()
    assert len(teardown) == 1
    assert teardown[0].intent_type.value == "LP_CLOSE"
    assert all(intent.intent_type.value != "SWAP" for intent in teardown)
    assert restored.get_teardown_profile().preferred_asset_policy.value == "keep_outputs"

    snapshot = market_at()
    seed_lp_value(monkeypatch, snapshot, Decimal("1000"))
    monkeypatch.setattr(restored, "create_market_snapshot", lambda: snapshot)
    positions = restored.get_open_positions().positions
    assert len(positions) == 1
    assert positions[0].position_id == "77"


def test_force_actions_never_create_swaps(strategy, monkeypatch) -> None:
    strategy.force_action = "open"
    market = market_at()
    seed_exact_pool_price(monkeypatch, market)
    assert strategy.decide(market).intent_type.value == "LP_OPEN"

    establish_position(strategy, market)
    strategy.force_action = "close"
    assert strategy.decide(market).intent_type.value == "LP_CLOSE"
