"""Tests for the ETH/WBNB LP dashboard wiring."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any


ROOT = Path(__file__).parent.parent


class FakeColumn:
    def __init__(self) -> None:
        self.metrics: list[tuple[str, str]] = []

    def metric(self, label: str, value: str) -> None:
        self.metrics.append((label, value))


class FakeStreamlit(ModuleType):
    def __init__(self) -> None:
        super().__init__("streamlit")
        self.titles: list[str] = []
        self.infos: list[str] = []
        self.subheaders: list[str] = []
        self.writes: list[str] = []
        self.codes: list[str] = []
        self.columns_created: list[list[FakeColumn]] = []

    def title(self, value: str) -> None:
        self.titles.append(value)

    def info(self, value: str) -> None:
        self.infos.append(value)

    def subheader(self, value: str) -> None:
        self.subheaders.append(value)

    def write(self, value: str) -> None:
        self.writes.append(value)

    def code(self, value: str) -> None:
        self.codes.append(value)

    def columns(self, count: int) -> list[FakeColumn]:
        columns = [FakeColumn() for _ in range(count)]
        self.columns_created.append(columns)
        return columns


class FakeLPDashboardConfig:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def load_dashboard(monkeypatch):
    streamlit = FakeStreamlit()
    templates = ModuleType("almanak.framework.dashboard.templates")
    templates.LPDashboardConfig = FakeLPDashboardConfig
    templates.prepare_lp_session_state = lambda api_client, session_state, config, deployment_id: dict(session_state)
    templates.render_lp_dashboard = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "streamlit", streamlit)
    monkeypatch.setitem(sys.modules, "almanak.framework.dashboard.templates", templates)
    module_name = "eth_wbnb_dashboard_under_test"
    spec = importlib.util.spec_from_file_location(module_name, ROOT / "dashboard" / "ui.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module, streamlit, templates


def test_build_lp_config_uses_exact_bsc_pool(monkeypatch) -> None:
    dashboard, _, _ = load_dashboard(monkeypatch)
    config = json.loads((ROOT / "config.json").read_text())

    lp_config = dashboard.build_lp_config(config)

    assert lp_config.protocol == "uniswap_v3"
    assert lp_config.chain == "bsc"
    assert lp_config.token0 == "ETH"
    assert lp_config.token1 == "WBNB"
    assert lp_config.fee_tier == "0.05%"
    assert lp_config.pool_address == config["pool_address"]
    assert lp_config.token0_address == config["token0_address"]
    assert lp_config.token1_address == config["token1_address"]


def test_dashboard_renders_status_pool_risk_and_exits(monkeypatch) -> None:
    dashboard, streamlit, templates = load_dashboard(monkeypatch)
    config = json.loads((ROOT / "config.json").read_text())
    captured: dict[str, Any] = {}

    def prepare(api_client, session_state, config, deployment_id):
        captured["prepared_config"] = config
        captured["deployment_id"] = deployment_id
        return {
            "position_id": "42",
            "is_active": True,
            "in_range": True,
            "range_lower": "3.8",
            "range_upper": "4.2",
            "current_price": "2000",
            "total_value_usd": "1000",
        }

    def render(*args, **kwargs):
        captured["template_args"] = args
        captured["template_kwargs"] = kwargs

    templates.prepare_lp_session_state = prepare
    templates.render_lp_dashboard = render
    dashboard.prepare_lp_session_state = prepare
    dashboard.render_lp_dashboard = render

    dashboard.render_custom_dashboard("deployment-1", config, object(), {})

    assert streamlit.titles == ["ETH/WBNB BSC Uniswap V3 LP"]
    assert any("Active and in range" in message for message in streamlit.infos)
    assert config["pool_address"] in streamlit.codes
    assert {"Strategy status", "Exact pool and range", "Risk limits", "Exit configuration"} <= set(streamlit.subheaders)
    assert captured["prepared_config"].pool_address == config["pool_address"]
    assert captured["deployment_id"] == "deployment-1"
    assert captured["template_args"][0] == "deployment-1"
    assert captured["template_kwargs"]["api_client"] is not None
