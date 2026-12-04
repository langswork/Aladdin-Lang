"""行情数据采集:新浪源为主,东方财富自动降级备选;美股/港股走 yfinance,
yfinance 不可用(如 Yahoo 封 IP)时回退东财美股/港股接口。

东财接口在部分网络环境(海外 IP)会拒绝连接,新浪接口更稳;
北向资金等东财独有数据不可用时标记缺失,打分层做中性处理。
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from functools import lru_cache

import akshare as ak
import pandas as pd

from ..config import load_config
from ..db import get_db
from ._net import BENCHMARK_TIMEOUT, QUOTE_TIMEOUT, call_with_timeout

log = logging.getLogger(__name__)

STD_COLS = ["trade_date", "open", "high", "low", "close", "volume", "amount", "turnover"]

# 美股成交额折算成人民币口径:与 A 股的成交额/流动性百分位可比。
# 汇率不是日频敏感量,定期更新即可(2026-09 参考价)。
_FX_USDCNY = 7.2

# 港股成交额折算成人民币口径(2026-09 参考价:HKD≈0.92 CNY)
_FX_HKDCNY = 0.92

# 美股日线起点:覆盖回测 3 年窗口 + 余量(全量历史对 10 只票没有额外成本)
_US_START = "2019-01-01"


def _sina_symbol(code: str) -> str:
    if code.startswith(("6", "9")):  # "688" 已被 "6" 覆盖,属死条件,移除
        return f"sh{code}"
    if code.startswith(("4", "8")):
        return f"bj{code}"
    return f"sz{code}"


def _ak(name: str, *aliases: str):
    """akshare 1.20.46 起一批行情函数改名。优先新名,旧环境回退旧名。"""
    last = None
    for n in (name, *aliases):
        try:
            fn = getattr(ak, n)
        except AttributeError as e:
            last = e
            continue
        if callable(fn):
            return fn
    raise AttributeError(f"akshare 没有 {name}") from last


def _fetch_sina(code: str, start: str, end: str) -> pd.DataFrame:
    fn = _ak("stock_zh_a_hist_sina", "stock_zh_a_daily")
    df = call_with_timeout(
        fn, symbol=_sina_symbol(code), start_date=start, end_date=end,
        adjust="qfq", timeout=QUOTE_TIMEOUT, what=f"sina日线{code}")
    df = df.rename(columns={"date": "trade_date"})
    if "amount" not in df.columns:
        df["amount"] = df["close"] * df["volume"]
    if "turnover" not in df.columns:
        df["turnover"] = None
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    return df[STD_COLS]


def _fetch_eastmoney(code: str, start: str, end: str) -> pd.DataFrame:
    fn = _ak("stock_zh_a_hist_em", "stock_zh_a_hist")
    df = call_with_timeout(
        fn, symbol=code, period="daily", start_date=start, end_date=end,
        adjust="qfq", timeout=QUOTE_TIMEOUT, what=f"东财日线{code}")
    df = df.rename(columns={
        "日期": "trade_date", "开盘": "open", "最高": "high", "最低": "low",
        "收盘": "close", "成交量": "volume", "成交额": "amount", "换手率": "turnover",
    })
    # 东财换手率是百分数(1.39 表示 1.39%),新浪源是小数(0.0139)。
    # 统一小数口径入库:否则降级切换后筹码推演会把换手放大 100 倍(审计发现)
    df["turnover"] = df["turnover"] / 100
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    return df[STD_COLS]


def fetch_daily(code: str, start: str, end: str, primary: str = "sina",
                market: str | None = None) -> pd.DataFrame:
    """按主源拉日线,失败自动切换备源;两源都失败抛出最后一个异常。

    market in ("us", "hk") 时先走 yfinance(代码 .HK 直接可用),失败回退
    东财美股/港股接口;start 收紧到 _US_START 之后。source 列标记实际来源。
    """
    if market in ("us", "hk"):
        us_start = max(start, _US_START)
        fx_rate = _FX_HKDCNY if market == "hk" else _FX_USDCNY
        try:
            df = _fetch_us_daily(code, us_start, end, fx_rate=fx_rate)
            df["source"] = "yfinance"
            return df
        except Exception as e:  # noqa: BLE001 - yfinance 失败回退东财,两源都失败才抛
            log.warning("yfinance %s 拉取失败,回退东财: %s", code, e)
            df = _fetch_em_overseas(code, us_start, end, market, fx_rate)
            df["source"] = "eastmoney"
            return df
    fetchers = {"sina": _fetch_sina, "eastmoney": _fetch_eastmoney}
    order = [primary] + [s for s in fetchers if s != primary]
    last_err: Exception | None = None
    for source in order:
        for attempt in range(2):
            try:
                df = fetchers[source](code, start, end)
                df["source"] = source
                return df
            except Exception as e:  # noqa: BLE001 - 数据源异常统一降级
                last_err = e
                log.warning("%s 拉取 %s 失败(第%d次): %s", source, code, attempt + 1, e)
                time.sleep(1)
    raise RuntimeError(f"所有数据源均无法获取 {code} 行情") from last_err


def _fetch_us_daily(ticker: str, start: str, end: str,
                    fx_rate: float = _FX_USDCNY) -> pd.DataFrame:
    """yfinance 美股/港股日线,归一化到与 A 股相同的 STD_COLS 口径。

    - 用复权收盘(auto_adjust=True,分红/拆股已回填),与 A 股前复权口径一致;
    - amount 用 close×volume 再乘汇率折算成人民币,与 A 股成交额可比
      (风险面的流动性百分位是池内横向比较,单位必须统一);
    - yfinance 不提供换手率,turnover 置空(风险面不依赖该项)。
    港股直接传 ".HK" 后缀代码(如 9992.HK),与美股同路径,仅汇率不同。
    """
    import yfinance as yf

    def _iso(d: str) -> str:
        # A 股接口用 YYYYMMDD,yfinance 要 ISO 格式
        return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else d

    def _pull():
        return yf.Ticker(ticker).history(start=_iso(start), end=_iso(end),
                                         auto_adjust=True)

    df = call_with_timeout(_pull, timeout=QUOTE_TIMEOUT + 30,
                           what=f"美股/港股日线{ticker}")
    if df is None or df.empty:
        raise RuntimeError(f"yfinance 未返回 {ticker} 行情(检查代码是否有效)")
    df = df.reset_index().rename(columns={
        "Date": "trade_date", "Open": "open", "High": "high",
        "Low": "low", "Close": "close", "Volume": "volume",
    })
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    # 时区字段(如 2026-09-17 00:00:00-04:00)to_datetime 后直接取日期即可
    df["amount"] = (df["close"] * df["volume"] * fx_rate).round(0)
    df["turnover"] = None
    return df[STD_COLS]


def _ymd8(d: str) -> str:
    """akshare 东财接口要 YYYYMMDD;ISO 输入(如 _US_START)转同格式。"""
    return d if len(d) == 8 else f"{d[:4]}{d[4:6]}{d[6:]}"


def _fetch_em_overseas(code: str, start: str, end: str, market: str,
                       fx_rate: float) -> pd.DataFrame:
    """东财美股/港股日线(yfinance 的回退源),归一化到 STD_COLS 口径。

    - 美股:东财代码 = 市场前缀 + 点 + 裸代码,按 105(纳斯达克)/106(纽交所)/
      107(美交所)依次试;裸代码不带前缀会报 TypeError,三个前缀全失败抛错。
    - 港股:code 去掉 ".HK" 后缀后 zfill(5)(如 9992.HK -> 09992)。
    - 列名映射同 _fetch_eastmoney;换手率是百分数,除 100 统一小数口径;
      amount 是外币口径,乘 fx_rate 折算人民币,与池内流动性百分位可比。
    """
    start, end = _ymd8(start), _ymd8(end)
    if market == "us":
        last_err: Exception | None = None
        df = None
        for prefix in ("105", "106", "107"):
            try:
                df = call_with_timeout(
                    ak.stock_us_hist, symbol=f"{prefix}.{code}", period="daily",
                    start_date=start, end_date=end, adjust="qfq",
                    timeout=QUOTE_TIMEOUT + 30, what=f"东财美股{code}")
            except Exception as e:  # noqa: BLE001 - 逐个前缀试,全失败才抛
                last_err = e
                continue
            if df is not None and not df.empty:
                break
        if df is None or df.empty:
            raise RuntimeError(f"东财美股接口无法获取 {code} 行情") from last_err
    else:  # market == "hk"
        df = call_with_timeout(
            ak.stock_hk_hist, symbol=code[:-3].zfill(5), period="daily",
            start_date=start, end_date=end, adjust="qfq",
            timeout=QUOTE_TIMEOUT + 30, what=f"东财港股{code}")
        if df is None or df.empty:
            raise RuntimeError(f"东财港股接口未返回 {code} 行情")
    df = df.rename(columns={
        "日期": "trade_date", "开盘": "open", "最高": "high", "最低": "low",
        "收盘": "close", "成交量": "volume", "成交额": "amount", "换手率": "turnover",
    })
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    df["amount"] = (pd.to_numeric(df["amount"], errors="coerce") * fx_rate).round(0)
    # 东财换手率是百分数(0.24 表示 0.24%),与 A 股东财源同口径转小数入库
    df["turnover"] = pd.to_numeric(df["turnover"], errors="coerce") / 100
    return df.sort_values("trade_date")[STD_COLS]


_bench_cache: dict[str, tuple[str, pd.DataFrame]] = {}


def _fetch_benchmark_full(symbol: str) -> pd.DataFrame:
    """基准指数全量历史(新浪源),按天缓存。

    接口只支持整段下载,start/end 只能本地过滤;此前每次调用都全量重下
    (pipeline / 回测 / 晨报三处一天可重复下载多次,单次挂起会拖慢页面)。
    旧实现用 lru_cache 键只含 symbol:web 进程常驻数周,基准冻结在进程启动日,
    而 RS 按位置对齐拿冻结基准对比最新个股,超额收益系统性错算(审计发现)。
    改按天缓存:同一天内复用,次日自动重拉。
    """
    today = dt.date.today().isoformat()
    hit = _bench_cache.get(symbol)
    if hit and hit[0] == today:
        return hit[1]
    fn = _ak("index_zh_daily_sina", "stock_zh_index_daily")
    df = call_with_timeout(fn, symbol=symbol,
                           timeout=BENCHMARK_TIMEOUT, what=f"基准指数{symbol}")
    df = df.rename(columns={"date": "trade_date"})
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    _bench_cache[symbol] = (today, df)
    return df


def fetch_benchmark(symbol: str, start: str, end: str) -> pd.DataFrame:
    """基准指数日线切片。symbol 形如 sh000300、.IXIC(纳斯达克)或 ^HSI(恒指)。"""
    if symbol.startswith("."):  # 新浪美股指数
        df = _fetch_benchmark_us(symbol)
        mask = (df["trade_date"] >= f"{start[:4]}-{start[4:6]}-{start[6:]}") & (
            df["trade_date"] <= f"{end[:4]}-{end[4:6]}-{end[6:]}"
        )
        return df.loc[mask, ["trade_date", "open", "high", "low", "close", "volume"]].copy()
    if symbol.startswith("^"):  # yfinance 港股指数(恒指等)
        df = _fetch_benchmark_hk(symbol)
        mask = (df["trade_date"] >= f"{start[:4]}-{start[4:6]}-{start[6:]}") & (
            df["trade_date"] <= f"{end[:4]}-{end[4:6]}-{end[6:]}"
        )
        return df.loc[mask, ["trade_date", "open", "high", "low", "close", "volume"]].copy()
    df = _fetch_benchmark_full(symbol)
    mask = (df["trade_date"] >= f"{start[:4]}-{start[4:6]}-{start[6:]}") & (
        df["trade_date"] <= f"{end[:4]}-{end[4:6]}-{end[6:]}"
    )
    # 返回副本:缓存的是共享对象,调用方原地改列会污染缓存
    return df.loc[mask, ["trade_date", "open", "high", "low", "close", "volume"]].copy()


def _fetch_benchmark_us(symbol: str) -> pd.DataFrame:
    """新浪美股指数(如 .IXIC 纳斯达克),按天缓存,与 A 股基准同口径。"""
    today = dt.date.today().isoformat()
    hit = _bench_cache.get(symbol)
    if hit and hit[0] == today:
        return hit[1]
    fn = _ak("index_us_daily_sina", "index_us_stock_sina")
    df = call_with_timeout(fn, symbol=symbol,
                           timeout=BENCHMARK_TIMEOUT, what=f"美股指数{symbol}")
    df = df.rename(columns={"date": "trade_date"})
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    _bench_cache[symbol] = (today, df)
    return df


def _fetch_benchmark_hk(symbol: str) -> pd.DataFrame:
    """港股基准指数(如 ^HSI 恒指),按天缓存,与 A 股基准同口径。

    先试 yfinance(Yahoo 封 IP 时抛错),失败回退东财 stock_hk_index_daily_em
    (symbol 去 "^" 前缀,latest 列即收盘)。列名归一化与 _fetch_benchmark_us
    一致;调用方只取 [trade_date, open, high, low, close, volume] 切片。
    """
    today = dt.date.today().isoformat()
    hit = _bench_cache.get(symbol)
    if hit and hit[0] == today:
        return hit[1]

    def _pull():
        import yfinance as yf
        return yf.Ticker(symbol).history(period="max", auto_adjust=True)

    try:
        df = call_with_timeout(_pull, timeout=BENCHMARK_TIMEOUT + 30,
                               what=f"港股指数{symbol}")
        if df is None or df.empty:
            raise RuntimeError(f"yfinance 未返回 {symbol} 行情")
        df = df.reset_index().rename(columns={
            "Date": "trade_date", "Open": "open", "High": "high",
            "Low": "low", "Close": "close", "Volume": "volume",
        })
    except Exception as e:  # noqa: BLE001 - yfinance 失败回退东财
        log.warning("yfinance %s 拉取失败,回退东财港股指数: %s", symbol, e)
        df = call_with_timeout(
            ak.stock_hk_index_daily_em, symbol=symbol[1:],
            timeout=BENCHMARK_TIMEOUT + 30, what=f"东财港股指数{symbol}")
        df = df.rename(columns={"date": "trade_date", "latest": "close"})
        # 东财港股指数无成交量列;基准量能下游不消费,置空保持一致结构
        df["volume"] = None
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    _bench_cache[symbol] = (today, df)
    return df


def sync_pool_quotes(cfg: dict | None = None) -> dict[str, int]:
    """拉取股票池全部日线并入库,返回 {code: 行数}。"""
    cfg = cfg or load_config()
    days = cfg["data"].get("history_days", 420)
    end = dt.date.today()
    start = end - dt.timedelta(days=int(days * 1.6))  # 留足非交易日余量
    start_s, end_s = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    primary = cfg["data"].get("primary_source", "sina")

    with get_db() as conn:
        result: dict[str, int] = {}
        for stock in cfg["stock_pool"]:
            code, name = stock["code"], stock["name"]
            conn.execute(
                "INSERT INTO stocks(code, name, sector) VALUES(?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET name=excluded.name, sector=excluded.sector",
                (code, name, stock.get("sector")),
            )
            conn.commit()  # 立刻提交:下面的网络拉取可能挂起,不能占着写锁等它
            try:
                df = fetch_daily(code, start_s, end_s, primary,
                                 market=stock.get("market"))
            except Exception as e:  # noqa: BLE001 - 单票失败不阻断全池
                log.error("行情拉取失败 %s %s: %s", code, name, e)
                result[code] = 0
                continue
            rows = [
                (code, r.trade_date, r.open, r.high, r.low, r.close, r.volume, r.amount, r.turnover, r.source)
                for r in df.itertuples()
            ]
            conn.executemany(
                "INSERT OR REPLACE INTO daily_quotes VALUES(?,?,?,?,?,?,?,?,?,?)", rows
            )
            conn.commit()  # 逐股提交,而非 53 只拉完再提交(写锁持有期间会阻塞全库写方)
            result[code] = len(rows)
            log.info("%s %s 入库 %d 行", code, name, len(rows))
    return result


def load_quotes(code: str, limit: int = 420) -> pd.DataFrame:
    """从库中读取某股最近 limit 个交易日,按日期升序。"""
    with get_db() as conn:
        df = pd.read_sql_query(
            "SELECT * FROM (SELECT * FROM daily_quotes WHERE code=? ORDER BY trade_date DESC LIMIT ?) "
            "ORDER BY trade_date ASC",
            conn, params=(code, limit),
        )
    return df
