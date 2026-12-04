"""盘后市场数据(东财公开接口,零鉴权):龙虎榜、资金流、券商研报、筹码分布。

接口与解析逻辑源自 GitHub simonlin1212/a-stock-data(Apache-2.0, v3.8.0),
按 mini-aladdin 规范适配:
- 网络调用统一走 _net.call_with_timeout:挂死抛 FetchTimeout,调用方降级,
  不残留僵尸线程(与行情/政策/财务各源同口径);
- em_get 串行限流(东财风控:高频会封 IP)+ 复用 session;
- 入库幂等(INSERT OR REPLACE / OR IGNORE),单票失败不阻断全池。

时点说明(与"当天 K 线发布延迟"备忘同源):
- 龙虎榜盘后约 18:00 发布,15:45 流水线固定拿到 T-1;首轮按 lhb_backfill_days 回填;
- 资金流取日级(klt=101),当日收盘后为终值;
- 筹码分布无公开接口,由本地行情(换手率衰减递推)推演,东财/同花顺口径同源。

用法:uv run python -m mini_aladdin.data.astock --sync
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import random
import re
import time

import numpy as np
import pandas as pd
import requests

from ..config import load_config
from ..db import get_db, init_db
from ._net import ASTOCK_TIMEOUT, call_with_timeout
from .market import load_quotes

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT_API = "https://reportapi.eastmoney.com/report/list"
FFLOW_API = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
SINA_MONEYFLOW = ("https://vip.stock.finance.sina.com.cn/quotes_service/"
                  "api/json_v2.php/MoneyFlow.ssl_qsfx_lscjfb")

_TICKER_RE = re.compile(r"^\d{6}$")

# 东财防封:两次请求最小间隔 + session 复用(源 skill 实测:>5次/秒会临时封 IP)
EM_MIN_INTERVAL = 1.0
_EM_SESSION = requests.Session()
_EM_SESSION.headers.update({"User-Agent": UA})
_em_last = [0.0]


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _em_secid(code: str) -> str:
    """东财 secid:沪=1,深/北=0。

    注意 9 开头有两个含义:900 段是沪 B 股(沪市,m=1),920 段是北交所(m=0)。
    只按首字符判会像源 skill 记录过的旧写法那样把 ETF/北交所路由错市场。
    """
    code = str(code).strip()
    if not _TICKER_RE.match(code):
        raise ValueError(f"非法股票代码: {code!r}")
    mkt = 1 if code[0] == "6" or (code[0] == "9" and not code.startswith("92")) else 0
    return f"{mkt}.{code}"


def em_get(url: str, params: dict | None = None, headers: dict | None = None,
           timeout: int = 15, **kwargs) -> requests.Response:
    """东财统一请求入口:串行限流 + session 复用。所有东财接口都走它。"""
    wait = EM_MIN_INTERVAL - (time.time() - _em_last[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.1, 0.5))
    try:
        return _EM_SESSION.get(url, params=params, headers=headers, timeout=timeout, **kwargs)
    finally:
        _em_last[0] = time.time()


def eastmoney_datacenter(report_name: str, filter_str: str = "", page_size: int = 100,
                         sort_columns: str = "", sort_types: str = "-1",
                         max_pages: int = 20) -> list[dict]:
    """东财数据中心统一查询(龙虎榜/解禁/融资融券共用),自动翻页。挂死抛 FetchTimeout。

    风控/限流时东财返回 HTTP 200 + success:false —— 必须显式抛错,
    否则被当"当天无数据"静默吞掉,回填窗口滑过后就是永久缺口(审计发现)。
    """
    out = []
    for page in range(1, max_pages + 1):
        def _go(page=page):
            r = em_get(DATACENTER_URL, params={
                "reportName": report_name, "columns": "ALL", "filter": filter_str,
                "pageNumber": str(page), "pageSize": str(page_size),
                "sortColumns": sort_columns, "sortTypes": sort_types,
                "source": "WEB", "client": "WEB",
            }, timeout=15)
            d = r.json()
            if d.get("success") is False:
                raise RuntimeError(f"东财数据中心拒绝请求: {str(d.get('message') or '')[:80]}")
            res = d.get("result") or {}
            return res.get("data") or [], (res.get("pages") or 0)

        rows, pages = call_with_timeout(_go, timeout=ASTOCK_TIMEOUT, what=f"em:{report_name}")
        out.extend(rows)
        if page >= pages or len(rows) < page_size:
            break
    return out


def fetch_lhb_market(trade_dates: list[str], codes: set[str] | None = None) -> dict[str, dict]:
    """按交易日拉全市场龙虎榜(3 请求/日),过滤到池内代码;多日上榜保留最新一天。

    返回 {code: {date, reason, net_buy, turnover, buy_seats, sell_seats,
                 inst_buy, inst_sell}},seats 为 JSON 字符串,金额单位万元。
    """
    out: dict[str, dict] = {}
    for td in trade_dates:
        rows = eastmoney_datacenter(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            filter_str=f"(TRADE_DATE='{td}')", page_size=500,
            sort_columns="SECURITY_CODE", sort_types="1")
        buy_rows = eastmoney_datacenter(
            "RPT_BILLBOARD_DAILYDETAILSBUY",
            filter_str=f"(TRADE_DATE='{td}')", page_size=500,
            sort_columns="BUY", sort_types="-1")
        sell_rows = eastmoney_datacenter(
            "RPT_BILLBOARD_DAILYDETAILSSELL",
            filter_str=f"(TRADE_DATE='{td}')", page_size=500,
            sort_columns="SELL", sort_types="-1")
        buy_by_code: dict[str, list] = {}
        sell_by_code: dict[str, list] = {}
        for row in buy_rows:
            c = str(row.get("SECURITY_CODE", ""))
            if c and (codes is None or c in codes):
                buy_by_code.setdefault(c, []).append(row)
        for row in sell_rows:
            c = str(row.get("SECURITY_CODE", ""))
            if c and (codes is None or c in codes):
                sell_by_code.setdefault(c, []).append(row)
        for row in rows:
            c = str(row.get("SECURITY_CODE", ""))
            if not c or (codes is not None and c not in codes) or c in out:
                continue
            seats = lambda rows_: [  # noqa: E731 - 局部小助手
                {"name": r.get("OPERATEDEPT_NAME", ""), "buy": round(_num(r.get("BUY")) / 1e4, 1),
                 "sell": round(_num(r.get("SELL")) / 1e4, 1), "net": round(_num(r.get("NET")) / 1e4, 1)}
                for r in rows_[:5]]
            inst = {"buy": 0.0, "sell": 0.0}
            # OPERATEDEPT_CODE="0" 为机构专用席位
            for side_rows, side in [(buy_by_code.get(c, []), "buy"), (sell_by_code.get(c, []), "sell")]:
                for r in side_rows:
                    if str(r.get("OPERATEDEPT_CODE", "")) == "0":
                        inst[side] += _num(r.get("BUY") if side == "buy" else r.get("SELL"))
            out[c] = {
                "date": td,
                "reason": str(row.get("EXPLANATION", "")),
                "net_buy": round(_num(row.get("BILLBOARD_NET_AMT")) / 1e4, 1),
                "turnover": round(_num(row.get("TURNOVERRATE")), 2),
                "buy_seats": json.dumps(seats(buy_by_code.get(c, [])), ensure_ascii=False),
                "sell_seats": json.dumps(seats(sell_by_code.get(c, [])), ensure_ascii=False),
                "inst_buy": round(inst["buy"] / 1e4, 1),
                "inst_sell": round(inst["sell"] / 1e4, 1),
            }
    return out


def _sina_symbol(code: str) -> str | None:
    """新浪代码前缀:6/9 -> sh,其余 sz。北交所(4/8/92 段)新浪无资金流,返回 None。"""
    code = str(code).strip()
    if not _TICKER_RE.match(code):
        raise ValueError(f"非法股票代码: {code!r}")
    if code.startswith(("4", "8", "92")):
        return None
    return f"{'sh' if code[0] in '69' else 'sz'}{code}"


def fetch_moneyflow_sina(code: str) -> dict | None:
    """新浪个股资金流(元,主力口径):主力/特大/大/中/小单净流入,最近一根日线。

    主源(与行情主源同源);push2 fflow 对高频采集会掐 IP(实测约 7 次后断连),
    只作备胎。无数据返回 None。
    """

    def _go():
        sym = _sina_symbol(code)
        if not sym:
            return []
        r = requests.get(SINA_MONEYFLOW, params={
            "page": "1", "num": "1", "sort": "opendate", "asc": "0", "daima": sym,
        }, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}, timeout=10)
        return r.json()

    rows = call_with_timeout(_go, timeout=ASTOCK_TIMEOUT, what=f"sina:moneyflow:{code}")
    if not rows or not rows[0].get("opendate"):
        return None
    r = rows[0]
    return {"date": r["opendate"], "main_net": _num(r.get("netamount")),
            "super_net": _num(r.get("r0_net")), "large_net": _num(r.get("r1_net")),
            "mid_net": _num(r.get("r2_net")), "small_net": _num(r.get("r3_net"))}


def fetch_moneyflow_daily(code: str) -> dict | None:
    """个股日级资金流最近一根(元):主力/超大/大/中/小单净流入。push2 备胎,无数据返回 None。"""

    def _go():
        r = em_get(FFLOW_API, params={
            "lmt": "1", "klt": "101", "secid": _em_secid(code),
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
        }, headers={"Referer": "https://quote.eastmoney.com/"}, timeout=10)
        return (r.json().get("data") or {}).get("klines") or []

    lines = call_with_timeout(_go, timeout=ASTOCK_TIMEOUT, what=f"em:moneyflow:{code}")
    if not lines:
        return None
    p = lines[-1].split(",")
    if len(p) < 6:
        return None
    return {"date": p[0], "main_net": _num(p[1]), "small_net": _num(p[2]),
            "mid_net": _num(p[3]), "large_net": _num(p[4]), "super_net": _num(p[5])}


def fetch_broker_reports(code: str, max_pages: int = 1, page_size: int = 50) -> list[dict]:
    """券商研报列表(发布日倒序):机构/评级/未来三年 EPS 预测。"""

    def _go(page: int):
        r = em_get(REPORT_API, params={
            "industryCode": "*", "pageSize": str(page_size), "industry": "*",
            "rating": "*", "ratingChange": "*",
            "beginTime": "2020-01-01",
            # 曾硬编码 2030-01-01:到点后静默返回空列表,属时间炸弹
            "endTime": (dt.date.today() + dt.timedelta(days=30)).isoformat(),
            "pageNo": str(page), "fields": "",
            "qType": "0", "code": code,
        }, headers={"Referer": "https://data.eastmoney.com/"}, timeout=30)
        return r.json()

    out = []
    for page in range(1, max_pages + 1):
        d = call_with_timeout(_go, page, timeout=ASTOCK_TIMEOUT, what=f"em:reports:{code}")
        rows = d.get("data") or []
        if not rows:
            break
        for r in rows:
            out.append({
                "pub_date": str(r.get("publishDate", ""))[:10],
                "org": str(r.get("orgSName", "")),
                "title": str(r.get("title", "")),
                "rating": str(r.get("emRatingName", "")),
                "eps_this": _num(r.get("predictThisYearEps")),
                "eps_next": _num(r.get("predictNextYearEps")),
                "eps_next2": _num(r.get("predictNextTwoYearEps")),
            })
        if page >= (d.get("TotalPage", 1) or 1):
            break
    return out


def _triangular_weights(grid: np.ndarray, low: float, high: float, avg: float) -> np.ndarray:
    """当日筹码在价格网格上的三角分布权重(峰值在均价,面积归一)。源自源 skill。"""
    w = np.zeros_like(grid)
    if not np.isfinite([low, high, avg]).all() or high < low:
        return w
    if high - low < 1e-9:  # 一字板:全部堆在一个价位
        w[np.argmin(np.abs(grid - low))] = 1.0
        return w
    avg = min(max(avg, low), high)
    left = (grid >= low) & (grid <= avg)
    right = (grid > avg) & (grid <= high)
    if avg - low > 1e-9:
        w[left] = (grid[left] - low) / (avg - low)
    else:
        w[left] = 1.0
    if high - avg > 1e-9:
        w[right] = (high - grid[right]) / (high - avg)
    else:
        w[right] = 1.0
    total = w.sum()
    if total > 0:
        return w / total
    # 兜底:当日振幅窄于网格步长时,映射到最近网格点(否则该日的换手衰减一并丢失)
    w[np.argmin(np.abs(grid - avg))] = 1.0
    return w


def chip_distribution(high, low, close, turnover_pct, grid_size: int = 300,
                      decay: float = 1.0) -> dict | None:
    """筹码分布本地推演(东财无公开 CYQ 接口,业界通行口径)。

    参数为等长数组,**按日期升序**;turnover_pct 为百分数(1.39 表示 1.39%)。
    返回 {profit_ratio, avg_cost, p10, p90, peak_price};样本不足 30 日返回 None。
    算法要点:首日播种全部流通盘,其后按换手率衰减旧筹码、按三角分布撒入当日成交,
    避免"从零起步"把少量换手归一化成 100%。
    """
    n = len(close)
    if n < 30:
        return None
    lo, hi = float(np.nanmin(low)), float(np.nanmax(high))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi < lo:
        return None
    pad = (hi - lo) * 0.02 or max(lo * 0.02, 0.01)
    grid = np.linspace(lo - pad, hi + pad, grid_size)
    chips = None
    for i in range(n):
        h, l, c, t = high[i], low[i], close[i], turnover_pct[i]
        if not np.isfinite([h, l, c, t]).all() or h < l:
            continue
        t = min(max(float(t) / 100.0 * decay, 0.0), 1.0)
        avg = (h + l + c) / 3.0
        w = _triangular_weights(grid, float(l), float(h), avg)
        if w.sum() <= 0:
            continue
        if chips is None:
            chips = w.copy()
            continue
        chips = chips * (1.0 - t) + w * t
    if chips is None or chips.sum() <= 0:
        return None
    chips = chips / chips.sum()
    cum = np.cumsum(chips)
    price = float(close[-1])
    return {
        "profit_ratio": round(float(np.interp(price, grid, cum)) * 100, 1),
        "avg_cost": round(float(np.sum(grid * chips)), 2),
        "p10": round(float(np.interp(0.10, cum, grid)), 2),
        "p90": round(float(np.interp(0.90, cum, grid)), 2),
        "peak_price": round(float(grid[int(np.argmax(chips))]), 2),
    }


# ---------- 入库与读取 ----------

def sync_pool_astock(cfg: dict | None = None) -> dict[str, int]:
    """盘后数据同步(幂等)。返回 {code: 写入行数}。

    龙虎榜按市场级请求(3 请求/交易日)过滤池内代码,不逐票打接口;
    资金流/研报逐票、筹码本地推演。采集阶段不占数据库连接(全部网络请求
    完成后一次短事务写入),避免历史上"网络挂死占着 SQLite 写锁"的故障模式。
    """
    cfg = cfg or load_config()
    init_db()
    # 盘后数据(龙虎榜/资金流/研报/筹码)全部是 A 股接口,美股/港股不参与
    pool = [s for s in cfg["stock_pool"] if s.get("market") not in ("us", "hk")]
    codes = [s["code"] for s in pool]
    stats = {c: 0 for c in codes}
    rows_lhb, rows_mf, rows_reports, rows_chips = [], [], [], []

    # 1) 龙虎榜:只回填"库内行情日 - 已入库日"的缺口(旧实现每轮固定重拉
    # 10 个交易日 × 3 接口,对"高频会封 IP"的东财纯属自找风控;审计发现)
    backfill = int(cfg["data"].get("lhb_backfill_days", 10))
    with get_db() as conn:
        quote_days = [r["d"] for r in conn.execute(
            "SELECT DISTINCT trade_date d FROM daily_quotes "
            "ORDER BY trade_date DESC LIMIT ?", (backfill,)).fetchall()]
        have = {r["d"] for r in conn.execute(
            "SELECT DISTINCT trade_date d FROM lhb_events").fetchall()}
    dates = [d for d in quote_days if d not in have]
    if dates:
        try:
            for c, row in fetch_lhb_market(dates, set(codes)).items():
                rows_lhb.append((c, row["date"], row["reason"], row["net_buy"], row["turnover"],
                                 row["buy_seats"], row["sell_seats"], row["inst_buy"], row["inst_sell"]))
                stats[c] += 1
        except Exception as e:  # noqa: BLE001 - 盘后数据失败不阻断主流水线
            log.warning("龙虎榜同步失败: %s", e)

    # 2) 资金流 + 3) 研报(逐票,单票失败只记日志;资金流新浪主源,push2 备胎)
    now_sh = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    for s in pool:
        c = s["code"]
        try:
            mf = fetch_moneyflow_sina(c) or fetch_moneyflow_daily(c)
            if mf and mf.get("date"):
                # 盘中快照不落库:新浪接口盘中返回"截至当前"的当日累计值,
                # (code, trade_date) 主键会把半日数据固化(审计实测库里已有
                # 09-18 半日行)。15:30 前跳过当日行,收盘后由 15:45 流水线覆盖。
                if (mf["date"] == now_sh.date().isoformat()
                        and now_sh.hour * 60 + now_sh.minute < 15 * 60 + 30):
                    continue
                rows_mf.append((c, mf["date"], mf["main_net"], mf["super_net"],
                                mf["large_net"], mf["mid_net"], mf["small_net"]))
                stats[c] += 1
            else:
                log.warning("资金流 %s 两源均无数据(风控/代码无覆盖),跳过", c)
        except Exception as e:  # noqa: BLE001
            log.warning("资金流 %s 失败: %s", c, e)
        try:
            for r in fetch_broker_reports(c):
                rows_reports.append((c, r["pub_date"], r["org"], r["title"], r["rating"],
                                     r["eps_this"], r["eps_next"], r["eps_next2"]))
                stats[c] += 1
        except Exception as e:  # noqa: BLE001
            log.warning("研报 %s 失败: %s", c, e)

    # 4) 筹码(本地推演,换手率为小数口径,转百分数)
    for s in pool:
        try:
            q = load_quotes(s["code"], limit=500)
            if len(q) < 30:
                continue
            ch = chip_distribution(
                q["high"].to_numpy(float), q["low"].to_numpy(float),
                q["close"].to_numpy(float),
                pd.to_numeric(q["turnover"], errors="coerce").to_numpy(float) * 100)
            if ch:
                rows_chips.append((s["code"], q["trade_date"].iloc[-1], ch["profit_ratio"],
                                   ch["avg_cost"], ch["p10"], ch["p90"], ch["peak_price"]))
                stats[s["code"]] += 1
        except Exception as e:  # noqa: BLE001
            log.warning("筹码 %s 失败: %s", s["code"], e)

    with get_db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO lhb_events(code,trade_date,reason,net_buy,turnover_rate,"
            "buy_seats,sell_seats,inst_buy,inst_sell) VALUES(?,?,?,?,?,?,?,?,?)", rows_lhb)
        conn.executemany(
            "INSERT OR REPLACE INTO moneyflow(code,trade_date,main_net,super_net,large_net,"
            "mid_net,small_net) VALUES(?,?,?,?,?,?,?)", rows_mf)
        conn.executemany(
            # OR REPLACE 而非 OR IGNORE:同键研报(同日/同机构/同标题)重抓时
            # 覆盖最新评级与 EPS —— 旧写法已入库行永不更新,一致预期停留在首抓值
            "INSERT OR REPLACE INTO broker_reports(code,pub_date,org,title,rating,"
            "eps_this,eps_next,eps_next2) VALUES(?,?,?,?,?,?,?,?)", rows_reports)
        conn.executemany(
            "INSERT OR REPLACE INTO chips(code,trade_date,profit_ratio,avg_cost,p10,p90,peak_price)"
            " VALUES(?,?,?,?,?,?,?)", rows_chips)
        conn.commit()
    log.info("盘后数据同步完成: 龙虎榜 %d 行, 资金流 %d 行, 研报 %d 行, 筹码 %d 行",
             len(rows_lhb), len(rows_mf), len(rows_reports), len(rows_chips))
    return stats


def load_lhb(code: str, limit: int = 8) -> list[dict]:
    """最近龙虎榜记录(席位 JSON 已解析)。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM lhb_events WHERE code=? ORDER BY trade_date DESC LIMIT ?",
            (code, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["buy_seats"] = json.loads(d["buy_seats"] or "[]")
        d["sell_seats"] = json.loads(d["sell_seats"] or "[]")
        out.append(d)
    return out


def load_moneyflow(code: str, limit: int = 10) -> list[dict]:
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM moneyflow WHERE code=? ORDER BY trade_date DESC LIMIT ?",
            (code, limit)).fetchall()]


def load_broker_reports(code: str, limit: int = 8) -> list[dict]:
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM broker_reports WHERE code=? ORDER BY pub_date DESC LIMIT ?",
            (code, limit)).fetchall()]


def load_chips(code: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM chips WHERE code=? ORDER BY trade_date DESC LIMIT 1",
            (code,)).fetchone()
    return dict(row) if row else None


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--sync", action="store_true", help="同步池内股票的盘后数据")
    args = ap.parse_args()
    if args.sync:
        st = sync_pool_astock()
        done = sum(1 for v in st.values() if v > 0)
        print(f"完成: {done}/{len(st)} 只有新数据写入")


if __name__ == "__main__":
    main()
