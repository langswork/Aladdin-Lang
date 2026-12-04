"""组合风险模块(需求第 8 节)确定性用例:纯函数,不触库。"""

import numpy as np
import pandas as pd

from mini_aladdin.risk.portfolio import (
    concentration_checks,
    correlation_pairs,
    portfolio_var,
    stop_loss_alerts,
    stress_test,
)


def test_var_single_asset_constant_loss():
    returns = pd.DataFrame({"A": [-0.02] * 100})
    assert portfolio_var(returns, {"A": 1.0}) == 2.0


def test_var_two_assets_weighted():
    returns = pd.DataFrame({"A": [0.01] * 100, "B": [-0.03] * 100})
    var = portfolio_var(returns, {"A": 0.5, "B": 0.5})
    assert abs(var - 1.0) < 1e-9


def test_var_insufficient_samples():
    returns = pd.DataFrame({"A": [-0.02] * 30})
    assert portfolio_var(returns, {"A": 1.0}) is None


def test_correlation_pairs_flags_clones_only():
    base = np.sin(np.arange(80))
    returns = pd.DataFrame({"A": base, "B": base * 2 + 0.001, "C": -base})
    pairs = correlation_pairs(returns, threshold=0.85)
    assert [(p["a"], p["b"]) for p in pairs] == [("A", "B")]
    assert pairs[0]["corr"] > 0.99


def test_concentration_checks():
    weights = {"688256": 0.20, "000977": 0.25, "300308": 0.10}
    sectors = {"688256": "算力芯片", "000977": "算力芯片", "300308": "光模块"}
    alerts = concentration_checks(weights, sectors, max_position_pct=0.15, max_sector_pct=0.40)
    types = {(a["type"], a["target"]) for a in alerts}
    assert ("单票超限", "688256") in types
    assert ("单票超限", "000977") in types
    assert ("赛道超限", "算力芯片") in types  # 0.45 > 0.40
    assert ("单票超限", "300308") not in types


def test_stress_test_scenarios():
    weights = {"688100": 0.5, "600100": 0.5}
    sectors = {"688100": "算力芯片", "600100": "白酒"}
    exit_days = {"688100": 3.0, "600100": 1.0}
    scenarios = {s["name"]: s["loss_pct"] for s in stress_test(weights, sectors, exit_days)}
    # 流动性:算力芯片多2天 * 0.5% * 权重0.5 = 0.5%
    assert scenarios["流动性冲击(急速清仓)"] == 0.5
    # 最坏赛道跌停:科创板算力芯片 0.5 * 20% = 10%
    assert scenarios["单日板块跌停(最坏赛道)"] == 10.0
    # 出口管制:0.5*15% + 0.5*3% = 9%
    assert scenarios["美国出口管制升级"] == 9.0


def test_stop_loss_alerts_individual_and_portfolio():
    positions = [{"code": "688256", "shares": 100, "avg_cost": 100.0}]
    alerts = stop_loss_alerts(positions, {"688256": 85.0},
                              stop_loss_pct=0.12, portfolio_dd_pct=0.08)
    types = [a["type"] for a in alerts]
    assert "个股止损" in types and "组合止损" in types


def test_stop_loss_no_alert_when_within_limits():
    positions = [{"code": "688256", "shares": 100, "avg_cost": 100.0}]
    alerts = stop_loss_alerts(positions, {"688256": 95.0},
                              stop_loss_pct=0.12, portfolio_dd_pct=0.08)
    assert alerts == []
