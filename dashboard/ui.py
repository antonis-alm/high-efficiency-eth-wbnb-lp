"""Dashboard for the BSC ETH/WBNB Uniswap V3 LP strategy."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

import streamlit as st
from almanak.framework.dashboard.templates import (
    LPDashboardConfig,
    prepare_lp_session_state,
    render_lp_dashboard,
)

_FEE_BPS_TO_PCT = {
    "100": "0.01%",
    "500": "0.05%",
    "3000": "0.30%",
    "10000": "1.00%",
}


def _decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


def _format_decimal(value: Any, places: int = 4) -> str:
    amount = _decimal(value)
    return f"{amount:,.{places}f}"


def _format_percent(value: Any) -> str:
    return f"{_decimal(value) * Decimal('100'):,.2f}%"


def _format_fee_tier(value: Any) -> str:
    if isinstance(value, str) and value.endswith("%"):
        return value
    try:
        return _FEE_BPS_TO_PCT.get(str(int(value)), f"{Decimal(str(value)) / Decimal('10000'):.2%}")
    except (InvalidOperation, TypeError, ValueError):
        return "0.05%"


def build_lp_config(strategy_config: dict[str, Any]) -> LPDashboardConfig:
    """Build the template configuration from the strategy's exact-pool config."""
    return LPDashboardConfig(
        protocol=str(strategy_config.get("protocol", "uniswap_v3")),
        token0=str(strategy_config.get("token0_symbol", "ETH")),
        token1=str(strategy_config.get("token1_symbol", "WBNB")),
        fee_tier=_format_fee_tier(strategy_config.get("fee_tier_units", 500)),
        chain=str(strategy_config.get("chain", "bsc")),
        pool_address=str(strategy_config.get("pool_address", "")) or None,
        token0_address=str(strategy_config.get("token0_address", "")) or None,
        token1_address=str(strategy_config.get("token1_address", "")) or None,
    )


def _position_status(session_state: dict[str, Any]) -> tuple[str, str]:
    if not session_state.get("is_active", session_state.get("position_id") is not None):
        return "No active position", "The strategy is waiting for a qualifying two-sided ETH/WBNB allocation."
    if session_state.get("in_range") is True:
        return "Active and in range", "The active LP position is earning within its configured price range."
    if session_state.get("in_range") is False:
        return "Active but out of range", "The active LP position is outside its configured price range."
    return "Active; range pending", "The position is active, but current range data is not available."


def _render_strategy_summary(strategy_config: dict[str, Any], session_state: dict[str, Any]) -> None:
    config = build_lp_config(strategy_config)
    status, status_detail = _position_status(session_state)
    st.subheader("Strategy status")
    st.info(f"{status}: {status_detail}")

    position_id = session_state.get("position_id", "Not opened")
    lower = session_state.get("range_lower")
    upper = session_state.get("range_upper")
    current = session_state.get("current_price")
    position_value = session_state.get("total_value_usd", Decimal("0"))
    first, second, third = st.columns(3)
    first.metric("Position", str(position_id))
    second.metric("Position value", f"${_format_decimal(position_value, 2)}")
    third.metric("Current ETH price", f"${_format_decimal(current, 2)}")

    st.subheader("Exact pool and range")
    st.write(f"**Pool:** {config.token0}/{config.token1} · {config.fee_tier} · {config.protocol} on {config.chain.upper()}")
    st.code(config.pool_address or "Pool address unavailable")
    range_columns = st.columns(2)
    range_columns[0].metric("Range lower", _format_decimal(lower, 6) if lower is not None else "Pending")
    range_columns[1].metric("Range upper", _format_decimal(upper, 6) if upper is not None else "Pending")

    st.subheader("Risk limits")
    risk_columns = st.columns(4)
    risk_columns[0].metric("Target allocation", _format_percent(strategy_config.get("portfolio_pct", "0")))
    risk_columns[1].metric("Maximum exposure", _format_percent(strategy_config.get("max_exposure_pct", "0")))
    risk_columns[2].metric("Maximum position", f"${_format_decimal(strategy_config.get('max_position_usd', 0), 2)}")
    risk_columns[3].metric("Maximum slippage", f"{_decimal(strategy_config.get('max_slippage_bps', 0)) / Decimal('100'):.2f}%")

    st.subheader("Exit configuration")
    take_profits = ", ".join(_format_percent(value) for value in strategy_config.get("take_profit_pcts", [])) or "Not configured"
    exit_columns = st.columns(3)
    exit_columns[0].metric("Stop loss", _format_percent(strategy_config.get("stop_loss_pct", "0")))
    exit_columns[1].metric("Take profit levels", take_profits)
    exit_columns[2].metric("Maximum holding period", f"{_format_decimal(strategy_config.get('time_horizon_hours', 0), 0)} hours")


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    st.title("ETH/WBNB BSC Uniswap V3 LP")
    config = build_lp_config(strategy_config)
    live_state = prepare_lp_session_state(
        api_client,
        session_state=session_state,
        config=config,
        deployment_id=deployment_id,
    )
    _render_strategy_summary(strategy_config, live_state)
    render_lp_dashboard(deployment_id, strategy_config, live_state, config, api_client=api_client)
