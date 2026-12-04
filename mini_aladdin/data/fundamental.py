"""财务数据采集:新浪财务指标为主;Tushare Pro(用户配 token 后)补充明细。

新浪 stock_financial_analysis_indicator 列名可能随年度变化,做模糊列匹配;
拿不到的指标置 None,打分层按"行业中位数的80%"规则处理并标注。
"""

from __future__ import annotations

import json
import logging

import akshare as ak
import pandas as pd

from ..config import load_config
from ..db import get_db
from ._net import FINANCIAL_TIMEOUT, call_with_timeout

log = logging.getLogger(__name__)

# 目标指标 -> 新浪指标表列名关键词(模糊匹配,取第一个命中列)
FIELD_KEYWORDS = {
    "revenue_yoy": ["主营业务收入增长率"],
    "profit_yoy": ["净利润增长率"],
    "gross_margin": ["销售毛利率"],
    "ocf_to_profit": ["经营现金净流量与净利润的比率"],
    "debt_ratio": ["资产负债率"],
    "roe": ["净资产收益率(%)", "加权净资产收益率"],
}


def _match_col(columns: list[str], keywords: list[str]) -> str | None:
    for kw in keywords:
        for col in columns:
            if kw in col:
                return col
    return None


def _to_float(v) -> float | None:
    try:
        f = float(v)
        return None if pd.isna(f) else f
    except (TypeError, ValueError):
        return None


# V2.4:新浪源 ROE 是"累计口径"(600900 实测 Q1 2.97/H1 6.83/Q3 11.53/FY 15.59),
# 按报告期月份年化:3月×4、6月×2、9月×4/3、12月×1。
# 只对 A股新浪源生效(美股 yfinance、港股东财 ROE_AVG 已是年化口径,不动)。
_ROE_ANNUALIZE_BY_MONTH = {3: 4.0, 6: 2.0, 9: 4.0 / 3.0, 12: 1.0}


def _annualize_sina_roe(report_date: str, roe: float | None) -> float | None:
    """新浪源累计 ROE -> 年化;无法解析报告期月份(或非 3/6/9/12 月)时原样返回。"""
    if roe is None:
        return None
    try:
        month = int(str(report_date)[:10][5:7])
    except (ValueError, TypeError, IndexError):
        return roe
    factor = _ROE_ANNUALIZE_BY_MONTH.get(month)
    return round(roe * factor, 2) if factor else roe


def map_us_info_to_financials(info: dict) -> dict:
    """yfinance .info -> 标准化财务指标(纯函数,便于测试)。

    Yahoo 口径(2026-09-20 实测):growth/利润率字段是**小数**(0.177 = 17.7%,
    1.059 = 105.9%),统一 ×100 转成与 A 股源相同的"百分数数值";
    唯一例外是 debtToEquity,Yahoo 给的是百分数(29.118 = 29.118%),原样保留。
    revenue_growth/earnings_growth 为最近报告期同比,与 A 股口径一致。
    """
    rev = _to_float(info.get("totalRevenue"))
    def _pct(v) -> float | None:  # 小数 -> 百分数
        f = _to_float(v)
        return None if f is None else round(f * 100, 2)
    def _ratio(num: float | None, den: float | None) -> float | None:
        return round(num * 100 / den, 2) if num is not None and den else None

    dte = _to_float(info.get("debtToEquity"))  # 该字段已是百分数
    debt_ratio = None
    if dte is not None and dte > 0:  # 股东权益为负时 D/E 无意义,不计算
        d = dte / 100
        debt_ratio = round(d / (1 + d) * 100, 2)

    return {
        "revenue_yoy": _pct(info.get("revenueGrowth")),
        "profit_yoy": _pct(info.get("earningsGrowth")),
        "gross_margin": _pct(info.get("grossMargins")),
        "rd_intensity": _ratio(_to_float(info.get("researchDevelopment")), rev),
        "ocf_to_profit": _ratio(_to_float(info.get("operatingCashflow")),
                                _to_float(info.get("netIncomeToCommon"))),
        "debt_ratio": debt_ratio,
        "roe": _pct(info.get("returnOnEquity")),
    }


def _fetch_us_financials(ticker: str) -> tuple[pd.DataFrame, str]:
    """yfinance 美股/港股财务:单期(最近报告期),与 A 股多期表结构对齐入库。

    注意:yfinance 只取最近一期快照,历史季度暂未接入——回测的时点财务
    因此把美股/港股排除在样本外(backtest 内按市场过滤),避免用当期数据回算历史。
    港股直接传 ".HK" 后缀代码,与美股同路径。
    """
    import yfinance as yf

    def _pull():
        return yf.Ticker(ticker).info

    info = call_with_timeout(_pull, timeout=FINANCIAL_TIMEOUT,
                             what=f"美股财务{ticker}")
    m = map_us_info_to_financials(info)
    m["raw_json"] = json.dumps({k: info.get(k) for k in (
        "mostRecentQuarter", "totalRevenue", "revenueGrowth", "earningsGrowth",
        "grossMargins", "researchDevelopment", "operatingCashflow",
        "netIncomeToCommon", "debtToEquity", "returnOnEquity")},
        ensure_ascii=False)
    quarter = info.get("mostRecentQuarter")
    if isinstance(quarter, (int, float)) and quarter > 0:
        import datetime as _dt
        m["report_date"] = _dt.datetime.fromtimestamp(quarter).strftime("%Y-%m-%d")
    else:
        raise RuntimeError(f"yfinance 未返回 {ticker} 的报告期,无法入库")
    return pd.DataFrame([m]), "yfinance"


def _fetch_hk_financials_em(ticker: str) -> tuple[pd.DataFrame, str]:
    """东财港股年度财务指标(yfinance 的回退源),与 _fetch_us_financials 输出同构。

    stock_financial_hk_analysis_indicator_em 按年度返回、一行一个报告期;
    OPERATE_INCOME_YOY/HOLDER_PROFIT_YOY/GROSS_PROFIT_RATIO/ROE_AVG/
    DEBT_ASSET_RATIO 已是百分数口径(308.76 即 308.76%),原样保留;
    ocf_to_profit 由 OCF_SALES ÷ NET_PROFIT_RATIO × 100 推算(净利率 ≤0
    或缺失时置 None);港股源无研发强度字段,rd_intensity 置 None。
    """
    symbol = ticker[:-3].zfill(5)
    df = call_with_timeout(
        ak.stock_financial_hk_analysis_indicator_em, symbol=symbol, indicator="年度",
        timeout=FINANCIAL_TIMEOUT, what=f"东财港股财务{ticker}")
    if df is None or df.empty:
        raise RuntimeError(f"东财港股财务接口未返回 {ticker} 数据")
    rows = []
    for _, r in df.iterrows():
        rd = r.get("REPORT_DATE")
        report_date = str(rd)[:10] if pd.notna(rd) else None
        if not report_date:
            continue  # 无报告期的行无法入库(主键),跳过
        np_ratio = _to_float(r.get("NET_PROFIT_RATIO"))
        ocf_sales = _to_float(r.get("OCF_SALES"))
        ocf_to_profit = None
        if ocf_sales is not None and np_ratio is not None and np_ratio > 0:
            ocf_to_profit = round(ocf_sales / np_ratio * 100, 2)
        rows.append({
            "report_date": report_date,
            "revenue_yoy": _to_float(r.get("OPERATE_INCOME_YOY")),
            "profit_yoy": _to_float(r.get("HOLDER_PROFIT_YOY")),
            "gross_margin": _to_float(r.get("GROSS_PROFIT_RATIO")),
            "rd_intensity": None,
            "ocf_to_profit": ocf_to_profit,
            "debt_ratio": _to_float(r.get("DEBT_ASSET_RATIO")),
            "roe": _to_float(r.get("ROE_AVG")),
            "raw_json": json.dumps(
                {c: (None if pd.isna(r[c]) else str(r[c])) for c in df.columns},
                ensure_ascii=False),
        })
    if not rows:
        raise RuntimeError(f"东财港股财务接口未返回 {ticker} 有效报告期")
    return pd.DataFrame(rows), "eastmoney_hk"


def fetch_financials(code: str, start_year: str = "2023") -> pd.DataFrame:
    """返回标准化财务指标,每行一个报告期。"""
    raw = call_with_timeout(ak.stock_financial_analysis_indicator, symbol=code,
                            start_year=start_year, timeout=FINANCIAL_TIMEOUT,
                            what=f"财务指标{code}")
    if raw is None or raw.empty:
        # 接口返回空表:cols[0] 会 IndexError,且空 DataFrame 无 report_date 列无法排序
        log.warning("新浪财务指标为空 %s", code)
        return pd.DataFrame(columns=["report_date", *FIELD_KEYWORDS, "rd_intensity", "raw_json"])
    cols = list(raw.columns)
    date_col = _match_col(cols, ["日期"]) or cols[0]
    out_rows = []
    for _, row in raw.iterrows():
        rec: dict = {"report_date": str(row[date_col])}
        for field, kws in FIELD_KEYWORDS.items():
            col = _match_col(cols, kws)
            rec[field] = _to_float(row[col]) if col else None
        # V2.4:新浪 ROE 累计口径 -> 年化(见 _annualize_sina_roe;只改本新浪路径,
        # tushare/yfinance/eastmoney_hk 的年化口径各自保持不动)
        rec["roe"] = _annualize_sina_roe(rec["report_date"], rec["roe"])
        rec["rd_intensity"] = None  # 研发强度需年报/Tushare,后续补
        rec["raw_json"] = json.dumps(
            {c: (None if pd.isna(row[c]) else str(row[c])) for c in cols}, ensure_ascii=False
        )
        out_rows.append(rec)
    df = pd.DataFrame(out_rows)
    return df.sort_values("report_date")


def _fetch_with_fallback(code: str, use_tushare: bool) -> tuple[pd.DataFrame, str]:
    """优先 Tushare(token 已配时),失败/空表降级新浪。返回 (df, 来源标识)。"""
    if use_tushare:
        try:
            from . import tushare_source
            df = tushare_source.fetch_financials(code)
            if len(df) == 0:
                # tushare 对无权限/无数据代码返回空表而非抛错(审计发现):
                # 空表当成功会导致 result[code]=0 且旧数据永不更新,静默停在旧报告期
                raise RuntimeError("Tushare 返回空表")
            return df, "tushare"
        except Exception as e:  # noqa: BLE001 - 降级到新浪
            log.warning("Tushare 财务拉取失败 %s,降级新浪: %s", code, e)
    return fetch_financials(code), "sina"


def sync_pool_financials(cfg: dict | None = None) -> dict[str, int]:
    cfg = cfg or load_config()
    use_tushare = bool(cfg["data"].get("tushare_token"))
    with get_db() as conn:
        result: dict[str, int] = {}
        for stock in cfg["stock_pool"]:
            code = stock["code"]
            try:
                if stock.get("market") == "us":
                    df, source = _fetch_us_financials(code)
                elif stock.get("market") == "hk":
                    try:
                        df, source = _fetch_us_financials(code)
                    except Exception as e:  # noqa: BLE001 - yfinance 失败回退东财
                        log.warning("yfinance 港股财务拉取失败 %s,回退东财: %s", code, e)
                        df, source = _fetch_hk_financials_em(code)
                else:
                    df, source = _fetch_with_fallback(code, use_tushare)
            except Exception as e:  # noqa: BLE001 - 单票失败不阻断全池
                log.warning("财务数据拉取失败 %s: %s", code, e)
                result[code] = 0
                continue
            rows = [
                (code, r["report_date"], r["revenue_yoy"], r["profit_yoy"], r["gross_margin"],
                 r["rd_intensity"], r["ocf_to_profit"], r["debt_ratio"], r.get("roe"), r["raw_json"], source)
                for _, r in df.iterrows()
            ]
            conn.executemany("INSERT OR REPLACE INTO financials VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()  # 逐股提交:与 market.sync_pool_quotes 同理,写锁不能跨下一次网络拉取持有
            result[code] = len(rows)
            log.info("%s 财务指标入库 %d 期", code, len(rows))
    return result


def load_latest_financials(code: str) -> dict | None:
    """取最近一个报告期的标准化指标。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM financials WHERE code=? ORDER BY report_date DESC LIMIT 1", (code,)
        ).fetchone()
    return dict(row) if row else None
