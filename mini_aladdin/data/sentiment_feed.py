"""个股新闻抓取:A 股走东财个股新闻接口;美股/港股走东财资讯搜索 API 的关键词搜索
(搜索接口与个股接口是不同域名,本网络均可访问;港股按 news_keyword 中文名搜索)。

每股每次拉最新约100条(A股)/20条(美股/港股),按 (code, title, pub_date) 去重入库。
"""

from __future__ import annotations

import json
import logging
import re
import time

import akshare as ak
import requests

from ..config import load_config
from ..db import get_db
from ._net import NEWS_TIMEOUT, call_with_timeout

log = logging.getLogger(__name__)


def _fetch_us_news(keyword: str, num: int = 20) -> list[dict]:
    """东财资讯搜索 API,按关键词搜美股个股新闻(中文语料)。

    新浪 roll 接口的 k= 参数实测被忽略(任何词返回同一批滚动新闻),
    东财搜索接口(search-api-web.eastmoney.com)是真关键词搜索,
    返回财联社/央视财经等财经媒体标题+正文,质量可用。

    返回 [{title, pub_date, url, raw_text}]。关键词是中文名(如 英伟达)。
    """
    param = {
        "uid": "", "keyword": keyword, "type": ["cmsArticleWebOld"],
        "client": "web", "clientType": "web", "clientVersion": "curr",
        "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "default",
                                       "pageIndex": 1, "pageSize": num,
                                       "preTag": "<em>", "postTag": "</em>"}},
    }
    r = call_with_timeout(
        requests.get,
        "https://search-api-web.eastmoney.com/search/jsonp",
        params={"cb": "cb", "param": json.dumps(param, ensure_ascii=False)},
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        timeout=NEWS_TIMEOUT, what=f"美股新闻{keyword}")
    r.raise_for_status()
    m = re.search(r"cb\((.*)\)", r.text, re.S)
    data = json.loads(m.group(1)) if m else {}
    arts = (data.get("result") or {}).get("cmsArticleWebOld") or []
    items = []
    for a in arts:
        title = re.sub(r"</?em>", "", str(a.get("title") or "")).strip()
        if not title:
            continue
        items.append({
            "title": title,
            "pub_date": (str(a.get("date") or ""))[:10],
            "url": str(a.get("url") or ""),
            "raw_text": re.sub(r"</?em>", "", str(a.get("content") or ""))[:2000],
        })
    return items


def sync_pool_news(cfg: dict | None = None) -> dict[str, int]:
    cfg = cfg or load_config()
    with get_db() as conn:
        result: dict[str, int] = {}
        for stock in cfg["stock_pool"]:
            code = stock["code"]
            if stock.get("market") in ("us", "hk"):
                result[code] = _sync_us_news(conn, code, stock.get("news_keyword", ""))
                continue
            try:
                df = call_with_timeout(ak.stock_news_em, symbol=code,
                                       timeout=NEWS_TIMEOUT, what=f"个股新闻{code}")
            except Exception as e:  # noqa: BLE001 - 单票失败不阻断
                log.warning("个股新闻拉取失败 %s: %s", code, e)
                result[code] = 0
                continue
            # 批量取该股已有 (title, pub_date) 集合,内存判重——
            # 每股 ~100 条新闻,逐行 SELECT 1 是 N+1 查询,全池一次同步数千次 SQL
            existing = {(r["title"], r["pub_date"]) for r in conn.execute(
                "SELECT title, pub_date FROM news_sentiment WHERE code=?", (code,)
            ).fetchall()}
            added = 0
            for _, row in df.iterrows():
                title = str(row.get("新闻标题", ""))
                pub = str(row.get("发布时间", ""))[:10]
                if (title, pub) in existing:
                    continue
                conn.execute(
                    "INSERT INTO news_sentiment(code, title, source, pub_date, url, raw_text) "
                    "VALUES(?,?,?,?,?,?)",
                    (code, title, str(row.get("文章来源", "")), pub,
                     str(row.get("新闻链接", "")), str(row.get("新闻内容", ""))[:2000]),
                )
                existing.add((title, pub))
                added += 1
            conn.commit()
            result[code] = added
            log.info("%s 新闻入库 %d 条(新增)", code, added)
    return result


def _sync_us_news(conn, code: str, keyword: str) -> int:
    """美股:东财资讯搜索关键词入库,去重逻辑与 A 股一致。

    空结果重试一次,且每股之间 sleep,避免 10 只票连续请求触发限流。
    """
    if not keyword:
        log.warning("美股/港股 %s 未配置 news_keyword,跳过新闻采集", code)
        return 0
    items: list[dict] = []
    try:
        items = _fetch_us_news(keyword)
        if not items:
            time.sleep(2)
            items = _fetch_us_news(keyword)
    except Exception as e:  # noqa: BLE001 - 单票失败不阻断
        log.warning("美股新闻拉取失败 %s(%s): %s", code, keyword, e)
        return 0
    time.sleep(0.6)  # 限流保护:两只票之间留间隔
    existing = {(r["title"], r["pub_date"]) for r in conn.execute(
        "SELECT title, pub_date FROM news_sentiment WHERE code=?", (code,)
    ).fetchall()}
    added = 0
    for it in items:
        if (it["title"], it["pub_date"]) in existing or not it["pub_date"]:
            continue
        conn.execute(
            "INSERT INTO news_sentiment(code, title, source, pub_date, url, raw_text) "
            "VALUES(?,?,?,?,?,?)",
            (code, it["title"], "东财资讯", it["pub_date"], it["url"], it["raw_text"]),
        )
        existing.add((it["title"], it["pub_date"]))
        added += 1
    conn.commit()
    log.info("%s 美股新闻入库 %d 条(新增,关键词 %s)", code, added, keyword)
    return added


def load_news(code: str, days: int = 30) -> list[dict]:
    import datetime as dt
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, title, source, pub_date, raw_text FROM news_sentiment "
            "WHERE code=? AND pub_date >= ? ORDER BY pub_date DESC",
            (code, cutoff),
        ).fetchall()
    return [dict(r) for r in rows]
