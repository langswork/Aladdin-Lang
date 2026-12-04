"""估值数据采集(V2.2 文档第7节 Market/Valuation 字典;V2.3 起含股息率维度)。

A股: 百度股市通估值接口(stock_zh_valuation_baidu),拿 PE(TTM) 日频历史,
     支持"自身5年历史分位"与池内同行分位。
     股息率:东方财富分红送配接口(stock_fhps_em,按报告期全量截面)取最近一个
     已披露年报年度的"现金分红-股息率"(小数×100 转百分比),并入最新一条
     估值行入库,source 记 eastmoney_fhps;失败吞异常返回 None,不阻塞估值主流程。
美股: yfinance .info 的 trailingPE/forwardPE + freeCashflow/marketCap(FCF 收益率)
     与股息率(优先每股股利÷现价;dividendYield 按 normalize_dividend_yield 归一,
     不再无条件 ×100),同一快照写入;
     Yahoo 不提供 5 年 PE 历史,历史分位 N/A(置信度随之降低)。
     A 股市净率在 sync 末尾由 backfill_a_pb 回填,否则 utility 的 PB 历史分位没有数据。

表 valuations(code, trade_date, pe_ttm, pe_forward, pb, fcf_yield, dividend_yield, source):
A股每票全量历史入库(约 600~3000 行/票),美股只入最近一行快照。
dividend_yield 为 V2.3 新增列;db.py 的 SCHEMA 不在本模块写范围,老库由
migrate_valuations_schema() 幂等补齐(PRAGMA table_info 检查后 ALTER,
惯例同 db.init_db 的 MIGRATIONS)。
"""

from __future__ import annotations

import logging
import sqlite3

import akshare as ak
import pandas as pd

from ..config import load_config
from ..db import get_db
from ._net import FINANCIAL_TIMEOUT, QUOTE_TIMEOUT, call_with_timeout
from .yield_unit import normalize_dividend_yield

log = logging.getLogger(__name__)

# V2.3 股息率列迁移:老库补列(SQLite 无列级 IF NOT EXISTS,先 PRAGMA 检查)
_MIGRATE_DIVIDEND_YIELD = "ALTER TABLE valuations ADD COLUMN dividend_yield REAL"


def migrate_valuations_schema() -> None:
    """幂等迁移(V2.3):valuations 表补齐 dividend_yield 列。

    pipeline.run_pipeline 在 init_db() 后调用;sync_pool_valuations 写路径
    亦防御性调用。新库由 db.SCHEMA 建表(无该列)后同路径补齐,老库直接补列。
    """
    with get_db() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(valuations)")}
        if not cols:
            return  # 表尚未创建(db.init_db 负责建表;下次调用即会补列)
        if "dividend_yield" in cols:
            return
        try:
            conn.execute(_MIGRATE_DIVIDEND_YIELD)
            conn.commit()
            log.info("valuations 表已迁移:新增列 dividend_yield")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise  # DB locked 等真实错误不能当"列已存在"吞掉(同 db.init_db 惯例)


def sync_pool_valuations(cfg: dict | None = None) -> dict[str, int]:
    """股票池估值同步(幂等,INSERT OR REPLACE)。返回 {code: 行数}。"""
    cfg = cfg or load_config()
    # V2.3: A股股息率全量当日截面一次拉取(失败不阻断,股息维度留空);美股/港股不参与
    a_codes = [s["code"] for s in cfg["stock_pool"] if s.get("market") not in ("us", "hk")]
    div_snap = _fetch_a_dividend_snapshot(a_codes)
    migrate_valuations_schema()
    with get_db() as conn:
        result: dict[str, int] = {}
        for stock in cfg["stock_pool"]:
            code = stock["code"]
            try:
                if stock.get("market") == "us":
                    rows = _fetch_us_valuation(code)
                elif stock.get("market") == "hk":
                    try:
                        rows = _fetch_us_valuation(code)
                    except Exception as e:  # noqa: BLE001 - yfinance 失败回退百度港股估值
                        log.warning("yfinance 港股估值拉取失败 %s,回退百度港股估值: %s", code, e)
                        rows = _fetch_hk_valuation_baidu(code)
                        # V2.4:回退只补主路径缺失日期——同日已有行(此前 yfinance
                        # 快照写入的 pb/pe_forward/fcf_yield/dividend_yield)
                        # 不被百度源(仅 pe_ttm)覆盖,避免冲掉唯一来源的字段
                        existing = {r["trade_date"] for r in conn.execute(
                            "SELECT trade_date FROM valuations WHERE code=?",
                            (code,)).fetchall()}
                        rows = [r for r in rows if r["trade_date"] not in existing]
                else:
                    rows = _fetch_a_valuation(code)
                    _merge_dividend_yield(rows, div_snap.get(_norm_a_code(code) or code))
            except Exception as e:  # noqa: BLE001 - 单票失败不阻断
                log.warning("估值拉取失败 %s: %s", code, e)
                result[code] = 0
                continue
            if not rows:
                result[code] = 0
                continue
            conn.executemany(
                "INSERT OR REPLACE INTO valuations"
                "(code, trade_date, pe_ttm, pe_forward, pb, fcf_yield, dividend_yield, source) "
                "VALUES(?,?,?,?,?,?,?,?)",
                [(code, r["trade_date"], r.get("pe_ttm"), r.get("pe_forward"),
                  r.get("pb"), r.get("fcf_yield"), r.get("dividend_yield"),
                  r["source"]) for r in rows],
            )
            conn.commit()  # 逐股提交,写锁不跨网络调用
            result[code] = len(rows)
            log.info("%s 估值入库 %d 行", code, len(rows))
    # V2.7:A 股市净率不在百度 PE 接口里。不回填的话,V2.6 的 utility 历史分位
    # 永远走不到 PB(库里 A 股 pb 全是 NULL)。单票失败不阻断。
    try:
        pb_updated = backfill_a_pb(a_codes)
        filled = sum(1 for n in pb_updated.values() if n)
        log.info("A股市净率回填: %d/%d 只有更新", filled, len(a_codes))
    except Exception as e:  # noqa: BLE001
        log.warning("市净率回填失败,受管制资产本轮仍用 PE 历史分位: %s", e)
    repaired = repair_yfinance_dividend_units()
    if repaired:
        log.info("修正 yfinance 股息率单位 %d 行(>15%% 除以 100)", repaired)
    return result


def _fetch_a_valuation(code: str) -> list[dict]:
    """A股:百度股市通 PE(TTM) 日频历史(支持5年历史分位)。"""
    df = call_with_timeout(
        ak.stock_zh_valuation_baidu, symbol=code, indicator="市盈率(TTM)",
        period="全部", timeout=FINANCIAL_TIMEOUT, what=f"A股估值{code}")
    rows = []
    for _, r in df.iterrows():
        v = float(r["value"]) if pd.notna(r["value"]) else None
        if v is None or v <= 0:
            continue  # 亏损期 PE 无意义,不入库(分位计算会剔除)
        rows.append({"trade_date": str(r["date"])[:10], "pe_ttm": v,
                     "pe_forward": None, "pb": None, "fcf_yield": None,
                     "dividend_yield": None, "source": "baidu"})
    return rows


def _fetch_a_pb(code: str) -> list[dict]:
    """A股市净率日频(百度股市通)。受管制资产的估值锚,PE 历史分位会误杀。"""
    df = call_with_timeout(
        ak.stock_zh_valuation_baidu, symbol=code, indicator="市净率",
        period="全部", timeout=FINANCIAL_TIMEOUT, what=f"A股市净率{code}")
    rows = []
    for _, r in df.iterrows():
        v = _num(r.get("value"))
        if v is None or v <= 0:
            continue
        rows.append({"trade_date": str(r["date"])[:10], "pb": round(v, 4)})
    return rows


def backfill_a_pb(codes: list[str] | None = None) -> dict[str, int]:
    """把百度市净率按日期并入已有估值行。不新建只有 PB 的行,避免冲掉 PE。

    返回 {code: 更新行数}。单票失败不阻断。
    """
    cfg = load_config()
    if codes is None:
        codes = [s["code"] for s in cfg["stock_pool"]
                 if s.get("market") not in ("us", "hk")]
    updated: dict[str, int] = {}
    with get_db() as conn:
        for code in codes:
            try:
                rows = _fetch_a_pb(code)
            except Exception as e:  # noqa: BLE001
                log.warning("市净率拉取失败 %s: %s", code, e)
                updated[code] = 0
                continue
            n = 0
            for r in rows:
                cur = conn.execute(
                    "UPDATE valuations SET pb=? WHERE code=? AND trade_date=? AND pb IS NULL",
                    (r["pb"], code, r["trade_date"]))
                n += cur.rowcount
            conn.commit()
            updated[code] = n
            log.info("%s 市净率回填 %d 行", code, n)
    return updated


def _num(v) -> float | None:
    """防御性数值转换:None/NaN/非数值 -> None。"""
    try:
        f = float(v)
        return None if pd.isna(f) else f
    except (TypeError, ValueError):
        return None


def _norm_a_code(code) -> str | None:
    """A股代码归一为 6 位纯数字字符串(兼容 sh/sz/bj 前缀、整型/浮点型、去前导零)。"""
    if code is None:
        return None
    if isinstance(code, float) and code.is_integer():
        code = int(code)  # pandas 混入 NaN 时 code 列可能变 float
    s = str(code).strip().lower()
    for p in ("sh", "sz", "bj"):
        if s.startswith(p):
            s = s[len(p):]
            break
    if not s.isdigit() or len(s) > 6:
        return None
    return s.zfill(6)


def _fetch_a_dividend_direct(codes: list[str]) -> dict[str, float | None] | None:
    """按代码向东财取分红方案。全失败返回 None,让调用方回退全量截面。"""
    from datetime import date

    from .dividend_em import dividend_yield_pct

    today = date.today()
    out: dict[str, float | None] = {}
    hits = 0
    with get_db() as conn:
        for code in codes:
            norm = _norm_a_code(code)
            if not norm:
                continue
            row = conn.execute(
                "SELECT close FROM daily_quotes WHERE code=? ORDER BY trade_date DESC LIMIT 1",
                (norm,)).fetchone()
            close = row["close"] if row else None
            y = dividend_yield_pct(norm, close, today)
            out[norm] = y
            if y is not None:
                hits += 1
    if not hits:
        return None
    log.info("A股股息率按代码重算 %d/%d 只", hits, len(out))
    return out


def _fetch_a_dividend_snapshot(codes: list[str]) -> dict[str, float | None]:
    """东财分红送配截面(按报告期全量) -> {code: 股息率%}。

    V2.4 口径修复:原实现直接取"现金分红-股息率"列——该列按**预案公告日股价**
    计算(实测 601088 2025 年报方案:1.03 元 ÷ 预案日股价 42.04 = 2.45%,而现价
    50.86,Ttm 应为 ~5.9%),导致高股息股被系统性低估。改为:每股股利
    DPS = "现金分红-现金分红比例"(每10股派X元)/10,汇总"最近完整财年
    (年报+中报)+ 本年中报"三期方案的 DPS,再用 daily_quotes 最新收盘价重算:
    股息率% = ΣDPS ÷ 最新收盘价 × 100。DPS 缺失时回退旧股息率列(×100,
    陈旧口径但可用);再缺失 None。接口失败/结构变化不阻塞估值主流程。
    """
    if not codes:
        return {}
    direct = _fetch_a_dividend_direct(codes)
    if direct:
        return direct
    log.warning("按代码拉分红没有结果,回退东财全量截面")
    want = {_norm_a_code(c) for c in codes}
    want.discard(None)
    today = pd.Timestamp.today()
    # 最近一个已披露年报的财年:5 月后取上一年,1~4 月年报季取再上一年
    fy = today.year - 1 if today.month >= 5 else today.year - 2
    dps_sum: dict[str, float] = {}
    stale_dv: dict[str, float] = {}
    for period in (f"{fy}1231", f"{fy}0630", f"{fy + 1}0630"):
        try:
            df = call_with_timeout(ak.stock_fhps_em, date=period,
                                   timeout=FINANCIAL_TIMEOUT, what=f"A股分红截面{period}")
        except Exception as e:  # noqa: BLE001 - 股息维度失败不阻塞主流程
            log.warning("A股分红截面 %s 获取失败: %s", period, e)
            continue
        if df is None or getattr(df, "empty", True):
            continue
        code_col = "代码" if "代码" in df.columns else None
        dps_col = "现金分红-现金分红比例" if "现金分红-现金分红比例" in df.columns else None
        dy_col = "现金分红-股息率" if "现金分红-股息率" in df.columns else None
        if code_col is None or (dps_col is None and dy_col is None):
            log.warning("A股分红截面 %s 缺少 代码/分红 列(接口结构变化?),跳过", period)
            continue
        for _, r in df.iterrows():
            c = _norm_a_code(r.get(code_col))
            if c is None or c not in want:
                continue
            dps = _num(r.get(dps_col)) if dps_col else None
            if dps is not None and dps > 0:
                dps_sum[c] = dps_sum.get(c, 0.0) + dps / 10.0  # 每10股派X元 -> 每股
            else:
                dv = _num(r.get(dy_col)) if dy_col else None
                if c not in stale_dv and dv is not None:
                    stale_dv[c] = round(dv * 100, 2)
    # 早期年度回退(旧股息率列口径):只补上面三期都没披露方案的代码
    missing = [c for c in want if c not in dps_sum and c not in stale_dv]
    for year in range(fy - 1, fy - 4, -1):
        if not missing:
            break
        period = f"{year}1231"
        try:
            df = call_with_timeout(ak.stock_fhps_em, date=period,
                                   timeout=FINANCIAL_TIMEOUT, what=f"A股分红截面{period}")
        except Exception as e:  # noqa: BLE001
            log.warning("A股分红截面 %s 获取失败: %s", period, e)
            continue
        if df is None or getattr(df, "empty", True):
            continue
        code_col = "代码" if "代码" in df.columns else None
        dy_col = "现金分红-股息率" if "现金分红-股息率" in df.columns else None
        if code_col is None or dy_col is None:
            continue
        for _, r in df.iterrows():
            c = _norm_a_code(r.get(code_col))
            if c in missing:
                dv = _num(r.get(dy_col))
                if dv is not None:
                    stale_dv[c] = round(dv * 100, 2)
                    missing.remove(c)
    # 最新收盘价作为重算分母(逐码取 daily_quotes 最新一行)
    closes: dict[str, float | None] = {}
    if dps_sum:
        with get_db() as conn:
            for c in dps_sum:
                row = conn.execute(
                    "SELECT close FROM daily_quotes WHERE code=? "
                    "ORDER BY trade_date DESC LIMIT 1", (c,)).fetchone()
                closes[c] = row["close"] if row else None
    snapshot: dict[str, float | None] = {}
    for c in want:
        d = dps_sum.get(c)
        if d:
            close = closes.get(c)
            snapshot[c] = round(d / close * 100, 2) if close else stale_dv.get(c)
        else:
            snapshot[c] = stale_dv.get(c)
    filled = sum(1 for v in snapshot.values() if v is not None)
    if not filled:
        log.warning("A股分红截面未匹配到池内任何代码,本轮股息维度缺失")
    else:
        log.info("A股股息率截面匹配 %d/%d 只(DPS×最新收盘价重算)", filled, len(want))
    return snapshot


def _merge_dividend_yield(rows: list[dict], dv: float | None) -> None:
    """把当日股息率并入最新一条估值行(与 pe_ttm 同一行入库,source 记 eastmoney_fhps)。"""
    if not rows or dv is None:
        return
    latest = max(rows, key=lambda r: r["trade_date"])
    latest["dividend_yield"] = dv
    latest["source"] = "eastmoney_fhps"


def repair_yfinance_dividend_units() -> int:
    """修正已入库的 yfinance 股息率。>15% 的行除以 100。幂等。

    只动 source='yfinance'。A 股走 DPS÷收盘价,不在这里。
    """
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE valuations SET dividend_yield = ROUND(dividend_yield / 100.0, 2) "
            "WHERE source = 'yfinance' AND dividend_yield > 15"
        )
        conn.commit()
        return cur.rowcount


def _fetch_us_valuation(ticker: str) -> list[dict]:
    """美股/港股:yfinance .info 快照(只入最近一行;历史 PE 待接入)。V2.3 增加股息率。

    港股直接传 ".HK" 后缀代码,与美股同路径。股息率优先用
    每股股利÷现价,避免 dividendYield 在 yfinance 1.x 里已经是百分数却再 ×100。
    """
    import yfinance as yf

    def _pull():
        return yf.Ticker(ticker).info

    info = call_with_timeout(_pull, timeout=FINANCIAL_TIMEOUT,
                             what=f"美股/港股估值{ticker}")

    def _f(v) -> float | None:
        try:
            f = float(v)
            return None if pd.isna(f) else f
        except (TypeError, ValueError):
            return None

    fcf_yield = None
    fcf, mcap = _f(info.get("freeCashflow")), _f(info.get("marketCap"))
    if fcf is not None and mcap:
        fcf_yield = round(fcf / mcap * 100, 2)
    rate = _f(info.get("trailingAnnualDividendRate"))
    if rate is None:
        rate = _f(info.get("dividendRate"))
    price = (_f(info.get("currentPrice")) or _f(info.get("regularMarketPrice"))
             or _f(info.get("previousClose")))
    if rate is not None and price and price > 0 and rate >= 0:
        dividend_yield = round(rate / price * 100, 2)
        if dividend_yield > 15:
            dividend_yield = round(dividend_yield / 100, 2)
    else:
        dividend_yield = normalize_dividend_yield(_f(info.get("dividendYield")))
    return [{
        "trade_date": pd.Timestamp.today().strftime("%Y-%m-%d"),
        "pe_ttm": _f(info.get("trailingPE")),
        "pe_forward": _f(info.get("forwardPE")),
        "pb": _f(info.get("priceToBook")),
        "fcf_yield": fcf_yield,
        "dividend_yield": dividend_yield,
        "source": "yfinance",
    }]


def _fetch_hk_valuation_baidu(code: str) -> list[dict]:
    """港股:百度股市通 PE(TTM)(yfinance 的回退源),与 _fetch_a_valuation 输出同构。

    stock_hk_valuation_baidu 返回 date/value 两列日频序列;pe_forward/pb/
    fcf_yield/dividend_yield 港股源暂无,置 None(股息率走 yfinance 主路径)。
    """
    symbol = code[:-3].zfill(5) if code.upper().endswith(".HK") else str(code).zfill(5)
    df = call_with_timeout(
        ak.stock_hk_valuation_baidu, symbol=symbol, indicator="市盈率(TTM)",
        period="近一年", timeout=FINANCIAL_TIMEOUT, what=f"百度港股估值{code}")
    rows = []
    for _, r in df.iterrows():
        v = float(r["value"]) if pd.notna(r["value"]) else None
        if v is None or v <= 0:
            continue  # 亏损期 PE 无意义,不入库(分位计算会剔除)
        rows.append({"trade_date": str(r["date"])[:10], "pe_ttm": v,
                     "pe_forward": None, "pb": None, "fcf_yield": None,
                     "dividend_yield": None, "source": "baidu_hk"})
    return rows


def load_latest_valuation(code: str) -> dict | None:
    """最近一行估值。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM valuations WHERE code=? ORDER BY trade_date DESC LIMIT 1",
            (code,),
        ).fetchone()
    return dict(row) if row else None


def load_pe_history(code: str, limit: int = 1500) -> list[float]:
    """PE(TTM) 历史序列(升序),用于自身历史分位。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT pe_ttm FROM (SELECT pe_ttm, trade_date FROM valuations "
            "WHERE code=? ORDER BY trade_date DESC LIMIT ?) ORDER BY trade_date ASC",
            (code, limit),
        ).fetchall()
    return [r["pe_ttm"] for r in rows if r["pe_ttm"] is not None]


def load_pb_history(code: str, limit: int = 1500) -> list[float]:
    """市净率历史序列(升序)。受管制资产用它做历史分位,不用 PE。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT pb FROM (SELECT pb, trade_date FROM valuations "
            "WHERE code=? AND pb IS NOT NULL ORDER BY trade_date DESC LIMIT ?) "
            "ORDER BY trade_date ASC",
            (code, limit),
        ).fetchall()
    return [r["pb"] for r in rows if r["pb"] is not None]
