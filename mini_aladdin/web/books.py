"""两套框架:老狗仓(长期)与赌博机(短线)。分数不合成。"""

from __future__ import annotations

from ..config import load_config
from ..db import get_db

# 老狗仓只收已经有行情、且更接近稳定现金流的行业。
# 煤炭、白酒、新能源不放进来:利润会随周期晃,不适合当底仓。
DOG_SECTORS = ("银行", "电力", "公路铁路", "通信运营", "家用电器")
DOG_EXCLUDE = {"002050"}  # 三花智控被标成家电,实际不是稳定底仓
DOG_ALSO = {"600406"}  # 国电南瑞行业是电网设备,也按老狗仓长期规则看

# 赌博机按五层各取市场上该层市值最前的 10 家,不用行业标签整包放进来。
# 能源层不含已经放进老狗仓的公用事业。芯片层含全球龙头,否则名单会漏掉英伟达。
# 市值口径:A 股为 2026-12-04 东财行业市值排序;美股/港股按该层公认龙头补入。
GAMBLE_LAYERS = (
    ("能源", [
        "300750", "600406", "300274", "601727", "605117",
        "600089", "300014", "002028", "601012", "600875",
    ]),
    ("芯片", [
        "NVDA", "TSM", "AVGO", "AMD", "688825",
        "688981", "688256", "688041", "002371", "688012",
    ]),
    ("基础设施", [
        "601138", "300308", "300502", "601869", "000063",
        "301666", "603019", "600487", "002281", "000977",
    ]),
    ("大模型", [
        "MSFT", "GOOGL", "META", "AMZN", "ORCL",
        "9988.HK", "002230", "300418", "601360", "688111",
    ]),
    ("应用", [
        "AAPL", "002475", "002415", "300124", "002920",
        "002236", "600570", "600588", "002747", "300033",
    ]),
)
GAMBLE_LAYER_OF = {code: layer for layer, codes in GAMBLE_LAYERS for code in codes}
GAMBLE_CODES = set(GAMBLE_LAYER_OF)

DOG_CAPITAL = 0.80
GAMBLE_CAPITAL = 0.20
DOG_BUY_LINE = 80
DOG_RULES = (
    "资金占 80%。这是底仓，不是把观察股凑进来。",
    "只用长期分：75% 基本面 + 20% 估值 + 5% 时机。赌博机的热度不写进这张卡。",
    "80 分以上、标签是买入、且没有红色或橙色否决，才考虑分批长期拿。",
    "一天到一两个月的涨跌，不作为卖出理由。季报变了，或标签连续换档，再复核。",
    "底仓行业是电力、家电、银行、公路铁路、通信运营。银行负债率不触发橙色否决。",
)
GAMBLE_WINDOW = 10
GAMBLE_MAX_DAYS = 20
GAMBLE_STOP = 0.08


def pool_maps(cfg: dict | None = None) -> dict[str, dict]:
    cfg = cfg or load_config()
    return {s["code"]: s for s in cfg["stock_pool"]}


def books_of(stock: dict) -> set[str]:
    """一只股票可以同时在两个门。在哪边,就用哪边的规则。"""
    code = stock.get("code") or ""
    sector = stock.get("sector") or ""
    books = set()
    if code in GAMBLE_CODES:
        books.add("gamble")
    if code not in DOG_EXCLUDE and (sector in set(DOG_SECTORS) or code in DOG_ALSO):
        books.add("dog")
    return books


def book_of(stock: dict) -> str | None:
    books = books_of(stock)
    if len(books) == 1:
        return next(iter(books))
    return None if not books else "both"


def codes_for(book: str, cfg: dict | None = None) -> list[str]:
    cfg = cfg or load_config()
    return [s["code"] for s in cfg["stock_pool"] if book in books_of(s)]


def _mom(ret: float | None, sweet: float, hot: float) -> float | None:
    """温和上涨得分高,暴涨不追,大跌直接低分。ret 是小数。"""
    if ret is None:
        return None
    pct = ret * 100
    if pct <= -8:
        return 15
    if pct < 0:
        return 38
    if pct <= sweet:
        return 78
    if pct <= hot:
        return 86
    return 40


def tape_score(closes: list[float], volumes: list[float] | None = None) -> dict | None:
    """短线热度。只看价格和量,不使用老狗仓的长期分。"""
    if len(closes) < 21 or closes[-1] <= 0:
        return None

    def ret(n: int) -> float | None:
        base = closes[-1 - n]
        if base is None or base <= 0:
            return None
        return closes[-1] / base - 1

    r5, r10, r20 = ret(5), ret(10), ret(20)
    high_10 = max(closes[-10:])
    dd10 = closes[-1] / high_10 - 1 if high_10 else None
    m5 = _mom(r5, 8, 12)
    m10 = _mom(r10, 12, 22)
    stopped = (dd10 is not None and dd10 <= -0.08) or (r10 is not None and r10 <= -0.08)
    mdd = (15 if stopped else 80) if dd10 is not None else None
    parts: list[tuple[float, float]] = []
    for value, weight in ((m5, 0.50), (m10, 0.30), (mdd, 0.20)):
        if value is not None:
            parts.append((value, weight))
    if not parts:
        return None
    score = sum(v * w for v, w in parts) / sum(w for _, w in parts)
    note = None
    if stopped:
        score = min(score, 54)
        note = "回撤或近 10 天跌超 8%，热度封顶到卖出档。"
    score = int(round(score))
    # 数字档和老狗仓同一条线,含义仍是短线热度,不是长期质量。
    if score >= 80:
        label, action = "短线候选", "热度 80 以上,且没有涨过头。只授权 5 到 10 个交易日。"
    elif score >= 65:
        label, action = "观察", "热度 65 到 79。走势还行,但不够干净,先别进。"
    elif score >= 55:
        label, action = "等待", "热度 55 到 64。先不动。"
    elif score >= 40:
        label, action = "卖出", "热度 40 到 54。短线理由变差,已拿的先减。"
    else:
        label, action = "回避", "热度不到 40。这几天不看。"

    vol_note = None
    if volumes and len(volumes) >= 21 and volumes[-1]:
        base = [v for v in volumes[-21:-1] if v]
        if base:
            ratio = volumes[-1] / (sum(base) / len(base))
            vol_note = round(ratio, 2)

    return {
        "score": score,
        "label": label,
        "action": action,
        "note": note,
        "r5": None if r5 is None else round(r5 * 100, 1),
        "r10": None if r10 is None else round(r10 * 100, 1),
        "r20": None if r20 is None else round(r20 * 100, 1),
        "dd10": None if dd10 is None else round(dd10 * 100, 1),
        "vol_ratio": vol_note,
        "window": GAMBLE_WINDOW,
        "max_days": GAMBLE_MAX_DAYS,
        "stop_pct": int(GAMBLE_STOP * 100),
        "bars": [
            {"label": "近5天", "score": None if m5 is None else round(m5)},
            {"label": "近10天", "score": None if m10 is None else round(m10)},
            {"label": "离高点", "score": None if mdd is None else round(mdd)},
        ],
        "as_of": None,
    }


def _path_leg(ret: float | None) -> float | None:
    """3 到 6 个月的涨跌。温和上涨高分,暴涨不追,大跌低分。"""
    if ret is None:
        return None
    pct = ret * 100
    if pct <= -25:
        return 22
    if pct <= -10:
        return 42
    if pct < 0:
        return 58
    if pct <= 25:
        return 84
    if pct <= 50:
        return 72
    return 46


def medium_score(closes: list[float], fundamental: float | None,
                 valuation: float | None) -> dict | None:
    """3 到 6 个月分。质量、估值、走势都算,不是几天热度,也不是老狗仓长期分。"""
    if len(closes) < 61 or closes[-1] <= 0:
        return None

    def ret(n: int) -> float | None:
        if len(closes) <= n or not closes[-1 - n]:
            return None
        return closes[-1] / closes[-1 - n] - 1

    r60, r120 = ret(60), ret(120) if len(closes) > 120 else ret(60)
    window = closes[-min(120, len(closes)):]
    dd = closes[-1] / max(window) - 1
    p60, p120 = _path_leg(r60), _path_leg(r120)
    path_parts = [(v, w) for v, w in ((p120, 0.60), (p60, 0.40)) if v is not None]
    path = sum(v * w for v, w in path_parts) / sum(w for _, w in path_parts)
    deep = dd <= -0.20
    if deep:
        path = min(path, 45)
    parts: list[tuple[float, float]] = []
    if fundamental is not None:
        parts.append((float(fundamental), 0.40))
    if valuation is not None:
        parts.append((float(valuation), 0.20))
    parts.append((path, 0.40))
    score = sum(v * w for v, w in parts) / sum(w for _, w in parts)
    note = None
    if fundamental is None or valuation is None:
        score = min(score, 64)
        note = "基本面或估值缺失,最高停在等待。"
    if deep:
        score = min(score, 54)
        note = "近半年回撤超过 20%，分数封顶到卖出档。"
    score = round(score, 1)
    if score >= 80:
        label, action = "中期候选", "80 以上。可以考虑进,拿 3 到 6 个月。不叫买入。"
    elif score >= 65:
        label, action = "观察", "65 到 79。还行,先别进。"
    elif score >= 55:
        label, action = "等待", "55 到 64。先不动。"
    elif score >= 40:
        label, action = "卖出", "40 到 54。这段走势或质量变差,已拿的先减。"
    else:
        label, action = "回避", "不到 40。这半年先不看。"
    return {
        "score": score,
        "label": label,
        "action": action,
        "note": note,
        "r60": None if r60 is None else round(r60 * 100, 1),
        "r120": None if r120 is None else round(r120 * 100, 1),
        "dd": round(dd * 100, 1),
        "bars": [
            {"label": "基本面", "score": None if fundamental is None else round(float(fundamental), 1)},
            {"label": "估值", "score": None if valuation is None else round(float(valuation), 1)},
            {"label": "走势", "score": round(path, 1)},
        ],
        "window": 90,
        "max_days": 180,
        "stop_pct": 20,
        "as_of": None,
    }


def _latest_fv(conn, code: str) -> tuple[float | None, float | None]:
    row = conn.execute(
        "SELECT fundamental, json_extract(detail_json,'$.v22.modules.valuation') "
        "FROM scores WHERE code=? ORDER BY trade_date DESC LIMIT 1",
        (code,),
    ).fetchone()
    if not row:
        return None, None
    f = row[0]
    v = row[1]
    return (None if f is None else float(f), None if v is None else float(v))


def gamble_rows() -> list[dict]:
    """赌博机列表。3 到 6 个月分,不用老狗仓的长期综合分。"""
    cfg = load_config()
    stocks = [s for s in cfg["stock_pool"] if "gamble" in books_of(s)]
    rows = []
    with get_db() as conn:
        for s in stocks:
            quotes = conn.execute(
                "SELECT trade_date, close FROM daily_quotes "
                "WHERE code=? ORDER BY trade_date DESC LIMIT 140",
                (s["code"],),
            ).fetchall()
            quotes = list(reversed(quotes))
            closes = [r["close"] for r in quotes if r["close"]]
            fundamental, valuation = _latest_fv(conn, s["code"])
            tape = medium_score(closes, fundamental, valuation)
            if tape is not None:
                tape["as_of"] = quotes[-1]["trade_date"] if quotes else None
            rows.append({
                "code": s["code"],
                "name": s["name"],
                "sector": s.get("sector") or "",
                "layer": GAMBLE_LAYER_OF.get(s["code"], ""),
                "market": s.get("market") or "a_share",
                "tape": tape,
            })
    rows.sort(key=lambda r: -((r["tape"] or {}).get("score") if r.get("tape") else -1))
    return rows
