"""东财分红方案:按字段名取每股股利,不依赖 akshare 的列位置。"""

from __future__ import annotations

import json
import logging
from datetime import date
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .yield_unit import dividend_periods, trailing_dps

log = logging.getLogger(__name__)

_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def fetch_plans(code: str, timeout: float = 20) -> list[dict]:
    """一只 A 股的全部分红方案。失败返回空列表。"""
    query = urlencode({
        "reportName": "RPT_SHAREBONUS_DET",
        "columns": "SECURITY_CODE,REPORT_DATE,PRETAX_BONUS_RMB,ASSIGN_PROGRESS,IMPL_PLAN_PROFILE",
        "pageSize": "50",
        "pageNumber": "1",
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
        "source": "WEB",
        "client": "WEB",
        "filter": f'(SECURITY_CODE="{code}")',
    })
    req = Request(_URL + "?" + query, headers={"User-Agent": "mini-aladdin"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 - 单票失败不阻断
        log.warning("分红方案拉取失败 %s: %s", code, e)
        return []
    rows = ((payload.get("result") or {}).get("data")) or []
    plans = []
    for row in rows:
        plans.append({
            "report_date": str(row.get("REPORT_DATE") or "")[:10],
            "pretax_per_10": row.get("PRETAX_BONUS_RMB"),
            "progress": row.get("ASSIGN_PROGRESS") or "",
        })
    return plans


def dividend_yield_pct(code: str, close: float | None, today: date | None = None) -> float | None:
    """最近完整财年年报+中报,加本年中报,除以最新收盘价。"""
    if not close or close <= 0:
        return None
    today = today or date.today()
    dps = trailing_dps(fetch_plans(code), dividend_periods(today.year, today.month))
    if dps is None:
        return None
    return round(dps / close * 100, 2)
