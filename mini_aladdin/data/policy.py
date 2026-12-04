"""政策文本抓取:新闻联播全文(官方政策口径的可靠代理)。

政府网站(国务院/工信部/发改委)公告抓取待后续补充;
新闻联播接口逐日拉取较慢(每天约30秒),默认回溯 config.policy.news_days 天,
已入库日期自动跳过;超过一周的空档由 backfill_days/backfill_per_run 逐步补回。
"""

from __future__ import annotations

import datetime as dt
import logging

import akshare as ak

from ..config import load_config
from ..db import get_db
from ._net import POLICY_TIMEOUT, call_with_timeout

log = logging.getLogger(__name__)


def missing_dates(existing: set[str], today: dt.date,
                  days: int = 7, backfill_days: int = 90, backfill_per_run: int = 5) -> list[str]:
    """要拉取的日期 = 常规窗口缺失 + 更早空档(最近优先,按每轮上限截断)。

    纯函数,便于测试。常规窗口外的缺失日期:服务停跑超过 news_days 天时,
    空档永远不会被常规窗口再请求到,靠回填窗口逐步补回,与 90 天评分窗口对齐。
    """
    todo = []
    for i in range(1, days + 1):
        ds = (today - dt.timedelta(days=i)).isoformat()
        if ds not in existing:
            todo.append(ds)
    stale = []
    for i in range(days + 1, backfill_days + 1):
        ds = (today - dt.timedelta(days=i)).isoformat()
        if ds not in existing:
            stale.append(ds)
    todo += stale[:backfill_per_run]
    return todo


def sync_policy_events(cfg: dict | None = None) -> int:
    cfg = cfg or load_config()
    days = cfg["policy"].get("news_days", 7)
    backfill_days = cfg["policy"].get("backfill_days", 90)
    backfill_per_run = cfg["policy"].get("backfill_per_run", 5)
    with get_db() as conn:
        added = 0
        existing = {r["pub_date"] for r in conn.execute(
            "SELECT DISTINCT pub_date FROM policy_events WHERE source='新闻联播'")}
        todo = missing_dates(existing, dt.date.today(), days, backfill_days, backfill_per_run)
        for ds in todo:
            try:
                df = call_with_timeout(ak.news_cctv, date=ds.replace("-", ""),
                                       timeout=POLICY_TIMEOUT, what=f"新闻联播{ds}")
            except Exception as e:  # noqa: BLE001 - 单日失败不阻断
                log.warning("新闻联播 %s 拉取失败: %s", ds, e)
                continue
            for _, row in df.iterrows():
                conn.execute(
                    "INSERT INTO policy_events(title, source, pub_date, url, raw_text) VALUES(?,?,?,?,?)",
                    (str(row.get("title", "")), "新闻联播", ds, "", str(row.get("content", ""))),
                )
                added += 1
            conn.commit()
            log.info("新闻联播 %s 入库 %d 条", ds, len(df))
    return added


def load_policy_events(days: int = 90) -> list[dict]:
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT title, source, pub_date, raw_text FROM policy_events WHERE pub_date >= ?", (cutoff,)
        ).fetchall()
    return [dict(r) for r in rows]
