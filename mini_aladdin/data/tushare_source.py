"""Tushare Pro 数据源:财务指标(fina_indicator)+ 研发强度(income 表研发费用/营收)。

配置 config.data.tushare_token 后自动启用;失败时由 fundamental.py 降级到新浪源。
列名做防御性匹配:Tushare 字段偶有增改,取不到的指标置 None。
"""

from __future__ import annotations

import json
import logging

import pandas as pd

from ..config import load_config
from ._net import FINANCIAL_TIMEOUT, call_with_timeout

log = logging.getLogger(__name__)

_pro = None


def pro():
    global _pro
    if _pro is None:
        import tushare as ts
        token = load_config()["data"].get("tushare_token", "")
        if not token:
            raise RuntimeError("未配置 tushare_token")
        _pro = ts.pro_api(token)
    return _pro


def ts_code(code: str) -> str:
    if code.startswith(("6", "9")):
        return f"{code}.SH"
    if code.startswith(("4", "8")):
        return f"{code}.BJ"
    return f"{code}.SZ"


# 标准化指标 -> fina_indicator 候选列(按优先级)
FINA_FIELDS = {
    "revenue_yoy": ["or_yoy", "tr_yoy"],          # 营业收入同比 %
    "profit_yoy": ["netprofit_yoy", "q_profit_yoy"],
    "gross_margin": ["grossprofit_margin"],
    "ocf_to_profit": ["ocf_to_profit"],            # 经营现金流/净利润(部分账号无此列)
    "debt_ratio": ["debt_to_assets"],
    "roe": ["roe_waa", "roe"],
}


def _pick(row: pd.Series, candidates: list[str]) -> float | None:
    for c in candidates:
        if c in row.index and pd.notna(row[c]):
            return float(row[c])
    return None


def _call_with_ratelimit(fn, *args, **kwargs):
    """Tushare 免费档有每分钟调用上限,命中限流则等待一次后重试。

    tushare 底层 requests 不带超时,必须包 call_with_timeout(与 akshare 各源同口径)。
    """
    import time
    try:
        return call_with_timeout(fn, *args, timeout=FINANCIAL_TIMEOUT, what="tushare", **kwargs)
    except Exception as e:  # noqa: BLE001
        if "每分钟" in str(e) or "访问频率" in str(e):
            log.warning("Tushare 限流,等待60秒重试: %s", str(e)[:60])
            time.sleep(60)
            return call_with_timeout(fn, *args, timeout=FINANCIAL_TIMEOUT, what="tushare", **kwargs)
        raise


def fetch_financials(code: str, start_date: str = "20220101") -> pd.DataFrame:
    """返回与 sina 源同构的标准化财务指标 DataFrame(每行一个报告期)。"""
    tc = ts_code(code)
    fina = _call_with_ratelimit(pro().fina_indicator, ts_code=tc, start_date=start_date)
    income = _call_with_ratelimit(
        pro().income, ts_code=tc, start_date=start_date,
        fields="ts_code,end_date,report_type,total_revenue,revenue,rd_exp,n_income_attr_p")
    # 同一报告期可有多条(原始/调整/重述),按公告日取最新 —— 接口返回顺序
    # 不保证,旧写法 keep="first" 可能静默落到被重述覆盖的旧版数据(审计发现:
    # raw_json 里一直有 ann_date 却从未使用)
    if "ann_date" in fina.columns:
        fina = fina.sort_values("ann_date", ascending=False)
    if "ann_date" in income.columns:
        income = income.sort_values("ann_date", ascending=False)
    # 同一报告期可能多条(调整报表),各取最新公告一条
    fina = fina.drop_duplicates(subset="end_date", keep="first")
    # report_type 只留合并报表(1):统一转字符串比较,避免接口返回 "1"/1/NaN 类型漂移
    # 导致过滤结果静默变化(旧写法 isin(["1", 1, None]) 混用字符串与整数)
    rt = income["report_type"].astype(str)
    income = income[rt.isin(["1", "nan", "None", "<NA>"])]
    income = income.drop_duplicates(subset="end_date", keep="first").set_index("end_date")

    rows = []
    for _, r in fina.iterrows():
        end = r["end_date"]
        rec: dict = {"report_date": f"{end[:4]}-{end[4:6]}-{end[6:]}"}
        for field, cands in FINA_FIELDS.items():
            rec[field] = _pick(r, cands)
        # 研发强度 = 研发费用 / 营业总收入(累计口径)
        rec["rd_intensity"] = None
        if end in income.index:
            inc = income.loc[end]
            rd, rev = inc.get("rd_exp"), inc.get("total_revenue") or inc.get("revenue")
            if pd.notna(rd) and rev and pd.notna(rev) and float(rev) > 0:
                rec["rd_intensity"] = round(float(rd) / float(rev) * 100, 2)
        # ocf_to_profit 缺列时用 fina 的每股口径推算不可靠,保持 None 交由降级/缺失规则处理
        rec["raw_json"] = json.dumps(
            {k: (None if pd.isna(v) else str(v)) for k, v in r.items()}, ensure_ascii=False
        )
        rows.append(rec)
    if not rows:
        # 空 DataFrame 无 report_date 列,sort_values 会 KeyError
        return pd.DataFrame(columns=["report_date", *FINA_FIELDS, "rd_intensity", "raw_json"])
    df = pd.DataFrame(rows).sort_values("report_date")
    return df
