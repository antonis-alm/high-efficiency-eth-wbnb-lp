"""Exact-pool ETH/WBNB Uniswap V3 LP strategy for BSC."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from almanak.framework.intents import AnyIntent, Intent, IntentType
from almanak.framework.market import MarketSnapshot
from almanak.framework.market.errors import MarketSnapshotError
from almanak.framework.strategies import DecideResult, IntentStrategy, almanak_strategy

logger = logging.getLogger(__name__)


@almanak_strategy(
    name="high_efficiency_eth_wbnb_lp",
    description="Exact-pool ETH/WBNB concentrated-liquidity strategy on BSC Uniswap V3",
    version="1.0.0",
    author="Almanak",
    tags=["lp", "uniswap-v3", "bsc", "eth", "wbnb"],
    supported_chains=["bsc"],
    supported_protocols=["uniswap_v3"],
    intent_types=[IntentType.LP_OPEN, IntentType.LP_CLOSE, IntentType.HOLD],
    default_chain="bsc",
    quote_asset="USD",
)
class HighEfficiencyEthWbnbLpStrategy(IntentStrategy):
    """One-position ETH/WBNB LP with approved value/time exits and no swaps."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

        def get_config(key: str, default: Any) -> Any:
            return self.config.get(key, default) if isinstance(self.config, dict) else getattr(self.config, key, default)

        self.pool_address = str(get_config("pool_address", ""))
        self.protocol = str(get_config("protocol", "uniswap_v3"))
        self.token0_symbol = str(get_config("token0_symbol", "ETH"))
        self.token0_address = str(get_config("token0_address", ""))
        self.token1_symbol = str(get_config("token1_symbol", "WBNB"))
        self.token1_address = str(get_config("token1_address", ""))
        self.fee_tier_units = int(get_config("fee_tier_units", 500))
        self.portfolio_pct = Decimal(str(get_config("portfolio_pct", "0.025")))
        self.max_exposure_pct = Decimal(str(get_config("max_exposure_pct", "0.05")))
        self.max_position_usd = Decimal(str(get_config("max_position_usd", "10000")))
        self.min_position_usd = Decimal(str(get_config("min_position_usd", "100")))
        self.range_width_pct = Decimal(str(get_config("range_width_pct", "0.10")))
        self.max_slippage_bps = int(get_config("max_slippage_bps", 50))
        self.stop_loss_pct = Decimal(str(get_config("stop_loss_pct", "-0.15")))
        self.take_profit_pcts = tuple(Decimal(str(value)) for value in get_config("take_profit_pcts", ["0.20", "0.50"]))
        self.time_horizon_hours = Decimal(str(get_config("time_horizon_hours", 168)))
        self.force_action = str(get_config("force_action", "") or "").strip().lower()

        if self.protocol != "uniswap_v3" or self.chain != "bsc":
            raise ValueError("This strategy is restricted to Uniswap V3 on BSC")
        if not self.pool_address or not self.token0_address or not self.token1_address:
            raise ValueError("Exact pool and token addresses are required")
        if not (Decimal("0") < self.portfolio_pct <= self.max_exposure_pct <= Decimal("1")):
            raise ValueError("portfolio_pct and max_exposure_pct must satisfy 0 < portfolio <= exposure <= 1")
        if not (Decimal("0") < self.range_width_pct < Decimal("1")):
            raise ValueError("range_width_pct must be a fraction between 0 and 1")
        if self.max_slippage_bps < 0 or self.max_slippage_bps > 10_000:
            raise ValueError("max_slippage_bps must be between 0 and 10000")

        self._position_id: str | None = None
        self._entry_value_usd: Decimal | None = None
        self._entry_timestamp: datetime | None = None
        self._range_lower: Decimal | None = None
        self._range_upper: Decimal | None = None
        self._pending_entry_value_usd: Decimal | None = None
        self._pending_entry_timestamp: datetime | None = None

    @property
    def _max_slippage(self) -> Decimal:
        return Decimal(self.max_slippage_bps) / Decimal("10000")

    def decide(self, market: MarketSnapshot) -> DecideResult:
        """Open once, then close only for approved exits; never swap or rebalance."""
        try:
            if self.force_action:
                return self._forced_intent(market)
            if self._position_id is not None:
                return self._position_decision(market)
            return self._open_decision(market)
        except (MarketSnapshotError, ValueError, ArithmeticError) as exc:
            logger.warning("Decision data or validation unavailable: %s", exc)
            return Intent.hold(reason=f"Decision unavailable: {exc}")

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "open":
            if self._position_id is not None:
                return Intent.hold(reason="Force open requested while LP position exists")
            return self._open_decision(market)
        if self.force_action == "close":
            if self._position_id is None:
                return Intent.hold(reason="Force close requested without an open position")
            return self._create_close_intent(self._position_id)
        return Intent.hold(reason=f"Unsupported force_action: {self.force_action}")

    def _open_decision(self, market: MarketSnapshot) -> Intent:
        token0_price = Decimal(str(market.price(self.token0_address)))
        token1_price = Decimal(str(market.price(self.token1_address)))
        token0_balance = market.balance(self.token0_address)
        token1_balance = market.balance(self.token1_address)
        token0_usd = Decimal(str(token0_balance.balance_usd))
        token1_usd = Decimal(str(token1_balance.balance_usd))
        total_available_usd = token0_usd + token1_usd

        if token0_price <= 0 or token1_price <= 0 or token0_usd <= 0 or token1_usd <= 0:
            return Intent.hold(reason="Positive ETH/WBNB prices and two-sided balances are required")

        target_usd = min(
            total_available_usd * self.portfolio_pct,
            self.max_position_usd,
            total_available_usd * self.max_exposure_pct,
        )
        if target_usd < self.min_position_usd:
            return Intent.hold(reason="Target LP allocation is below min_position_usd")

        half_target = target_usd / Decimal("2")
        side_usd = min(half_target, token0_usd, token1_usd)
        effective_position_usd = side_usd * Decimal("2")
        if effective_position_usd < self.min_position_usd:
            return Intent.hold(reason="Insufficient two-sided ETH/WBNB inventory for min_position_usd")

        pool_price = Decimal(str(market.pool_price(self.pool_address, chain=self.chain).price))
        if pool_price <= 0:
            return Intent.hold(reason="Exact pool price is unavailable")
        half_width = self.range_width_pct / Decimal("2")
        range_lower = pool_price * (Decimal("1") - half_width)
        range_upper = pool_price * (Decimal("1") + half_width)
        if range_lower <= 0 or range_upper <= range_lower:
            return Intent.hold(reason="Exact-pool range calculation is invalid")

        self._pending_entry_value_usd = effective_position_usd
        self._pending_entry_timestamp = market.timestamp
        return Intent.lp_open(
            pool=self.pool_address,
            amount0=side_usd / token0_price,
            amount1=side_usd / token1_price,
            range_lower=range_lower,
            range_upper=range_upper,
            protocol=self.protocol,
            chain=self.chain,
            fee_tier_units=self.fee_tier_units,
            max_slippage=self._max_slippage,
            require_two_sided_minimums=True,
        )

    def _position_decision(self, market: MarketSnapshot) -> Intent:
        if self._entry_value_usd is None or self._entry_value_usd <= 0 or self._entry_timestamp is None:
            return Intent.hold(reason="Open LP position has no measurable entry baseline")
        valuation = market.lp_position_value(
            self._position_id,
            self.protocol,
            pool_address=self.pool_address,
            token0_symbol=self.token0_symbol,
            token1_symbol=self.token1_symbol,
        )
        if valuation is None:
            return Intent.hold(reason="LP valuation unavailable")
        total_usd = Decimal(str(valuation.total_usd))
        if total_usd <= 0:
            return Intent.hold(reason="LP valuation is non-positive")
        pnl_pct = (total_usd / self._entry_value_usd) - Decimal("1")
        elapsed_seconds = Decimal(str((market.timestamp - self._entry_timestamp).total_seconds()))
        elapsed_hours = elapsed_seconds / Decimal("3600")

        if pnl_pct <= self.stop_loss_pct:
            return self._create_close_intent(self._position_id)
        for threshold in self.take_profit_pcts:
            if pnl_pct >= threshold:
                return self._create_close_intent(self._position_id)
        if elapsed_hours >= self.time_horizon_hours:
            return self._create_close_intent(self._position_id)
        return Intent.hold(reason="LP position active within approved exit limits")

    def _create_close_intent(self, position_id: str) -> Intent:
        return Intent.lp_close(
            position_id=position_id,
            pool=self.pool_address,
            collect_fees=True,
            protocol=self.protocol,
            chain=self.chain,
        )

    def on_intent_executed(self, intent: AnyIntent, success: bool, result: Any) -> None:
        if not success:
            return
        intent_type = getattr(getattr(intent, "intent_type", None), "value", None)
        if intent_type == "LP_OPEN":
            position_id = getattr(result, "position_id", None)
            if position_id is None:
                logger.warning("LP open succeeded without a position ID; holding until state is reconciled")
                return
            self._position_id = str(position_id)
            self._range_lower = Decimal(str(intent.range_lower))
            self._range_upper = Decimal(str(intent.range_upper))
            self._entry_value_usd = self._pending_entry_value_usd
            self._entry_timestamp = self._pending_entry_timestamp
            self._pending_entry_value_usd = None
            self._pending_entry_timestamp = None
        elif intent_type == "LP_CLOSE":
            self._position_id = None
            self._entry_value_usd = None
            self._entry_timestamp = None
            self._range_lower = None
            self._range_upper = None
            self._pending_entry_value_usd = None
            self._pending_entry_timestamp = None

    def get_persistent_state(self) -> dict[str, str | None]:
        return {
            "position_id": self._position_id,
            "entry_value_usd": str(self._entry_value_usd) if self._entry_value_usd is not None else None,
            "entry_timestamp": self._entry_timestamp.isoformat() if self._entry_timestamp is not None else None,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
        }

    def load_persistent_state(self, state: dict[str, Any] | None) -> None:
        if not state:
            return
        self._position_id = str(state["position_id"]) if state.get("position_id") is not None else None
        self._entry_value_usd = Decimal(str(state["entry_value_usd"])) if state.get("entry_value_usd") is not None else None
        self._entry_timestamp = datetime.fromisoformat(state["entry_timestamp"]) if state.get("entry_timestamp") else None
        self._range_lower = Decimal(str(state["range_lower"])) if state.get("range_lower") is not None else None
        self._range_upper = Decimal(str(state["range_upper"])) if state.get("range_upper") is not None else None

    def get_open_positions(self):
        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions = []
        if self._position_id is not None:
            details: dict[str, Any] = {"pool": self.pool_address, "fee_tier_units": self.fee_tier_units}
            value_usd = Decimal("0")
            try:
                valuation = self.create_market_snapshot().lp_position_value(
                    self._position_id,
                    self.protocol,
                    pool_address=self.pool_address,
                    token0_symbol=self.token0_symbol,
                    token1_symbol=self.token1_symbol,
                )
                if valuation is None:
                    raise ValueError("LP valuation unavailable")
                value_usd = Decimal(str(valuation.total_usd))
            except (MarketSnapshotError, ValueError, ArithmeticError) as exc:
                logger.warning("Unable to value LP position for teardown: %s", exc)
                details["value_usd_unknown"] = True
                details["valuation_status"] = "no_path"
            positions.append(
                PositionInfo(
                    position_type=PositionType.LP,
                    position_id=self._position_id,
                    chain=self.chain,
                    protocol=self.protocol,
                    value_usd=value_usd,
                    details=details,
                )
            )
        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "high_efficiency_eth_wbnb_lp"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode: Any = None, market: MarketSnapshot | None = None) -> list[AnyIntent]:
        if self._position_id is None:
            return []
        return [self._create_close_intent(self._position_id)]

    def get_teardown_profile(self):
        from almanak.framework.teardown import TeardownAssetPolicy, TeardownProfile

        return TeardownProfile(
            natural_exit_assets=[self.token0_symbol, self.token1_symbol],
            original_entry_assets=[self.token0_symbol, self.token1_symbol],
            chains_involved=[self.chain],
            has_lp_positions=True,
            preferred_asset_policy=TeardownAssetPolicy.KEEP_OUTPUTS,
        )
