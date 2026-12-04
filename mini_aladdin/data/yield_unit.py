"""股息率口径。纯函数,不依赖 pandas / akshare。"""

from __future__ import annotations


def normalize_dividend_yield(raw: float | None) -> float | None:
    """把 yfinance dividendYield 归一成百分数。

    yfinance 1.7 的 info['dividendYield'] 已经是百分数(微软原始值 0.80,
    旧代码再 ×100 入库成 80%,并触发股息陷阱否决)。更早的版本是小数(0.008 = 0.8%)。
    判别:
      raw > 15  → 已被多乘 100,除回去(本池没有真实股息率超过 15% 的标的)
      raw > 1   → 已经是百分数
      0.15 < raw <= 1 → 按百分数保留(0.80 = 0.80%;小数口径的 0.15 已是 15%)
      raw <= 0.15 → 旧版小数,×100
    """
    if raw is None:
        return None
    try:
        raw = float(raw)
    except (TypeError, ValueError):
        return None
    if raw != raw or raw < 0:  # NaN
        return None
    if raw > 15:
        return round(raw / 100.0, 2)
    if raw > 0.15:
        return round(raw, 2)
    return round(raw * 100.0, 2)


def dividend_periods(year: int, month: int) -> list[str]:
    """最近完整财年的年报、中报,加上本年中报。5 月起年报季已过,用上一年。"""
    fy = year - 1 if month >= 5 else year - 2
    return [f"{fy}-12-31", f"{fy}-06-30", f"{fy + 1}-06-30"]


def trailing_dps(plans: list[dict], periods: list[str]) -> float | None:
    """把东财分红方案收成每股股利。

    plans: [{report_date, pretax_per_10, progress}]。pretax_per_10 是每 10 股派 X 元。
    同一报告期优先「实施分配」,否则用预案。三期相加,不把年报漏掉。
    """
    chosen: dict[str, tuple[int, float]] = {}
    for plan in plans:
        rd = str(plan.get("report_date") or "")[:10]
        if rd not in periods:
            continue
        pretax = plan.get("pretax_per_10")
        try:
            pretax = float(pretax)
        except (TypeError, ValueError):
            continue
        if pretax != pretax or pretax <= 0:
            continue
        progress = str(plan.get("progress") or "")
        rank = 2 if "实施" in progress else 1
        prev = chosen.get(rd)
        if prev is None or rank >= prev[0]:
            chosen[rd] = (rank, pretax / 10.0)
    if not chosen:
        return None
    return round(sum(v for _, v in chosen.values()), 4)
