"""盘后数据模块确定性用例:纯函数与解析逻辑,monkeypatch 网络,不触网。

筹码分布算法源自 a-stock-data(Apache-2.0),此处只锁住行为契约:
- 上涨趋势 -> 获利比例高、平均成本低于现价;
- 下跌趋势 -> 相反;
- 一字板/样本不足 -> 不返回错误结果。
"""

import json
import sqlite3

import numpy as np
import pytest

from mini_aladdin.data.astock import (
    _em_secid,
    _sina_symbol,
    chip_distribution,
    fetch_broker_reports,
    fetch_lhb_market,
    fetch_moneyflow_daily,
    fetch_moneyflow_sina,
)


def _series(n=120, start=10.0, drift=0.05, spread=0.3, turn=2.0):
    closes = start * (1 + drift) ** np.arange(n)
    high = closes * (1 + spread)
    low = closes * (1 - spread)
    return high, low, closes, np.full(n, turn)


class TestEmSecid:
    def test_mapping(self):
        assert _em_secid("600519") == "1.600519"
        assert _em_secid("688256") == "1.688256"
        assert _em_secid("300750") == "0.300750"
        assert _em_secid("000001") == "0.000001"
        assert _em_secid("920982") == "0.920982"   # 北交所:9 开头但 m=0
        assert _em_secid("900901") == "1.900901"   # 沪 B 股:m=1

    def test_rejects_bad_codes(self):
        for bad in ("60051", "6005190", "abc", "SH600519", ""):
            with pytest.raises(ValueError):
                _em_secid(bad)


class TestChipDistribution:
    def test_basic_sane(self):
        r = chip_distribution(*_series())
        assert r is not None
        assert 0 <= r["profit_ratio"] <= 100
        assert r["p10"] <= r["p90"]
        assert r["avg_cost"] > 0

    def test_uptrend_mostly_profitable(self):
        high, low, close, turn = _series(drift=0.10)
        r = chip_distribution(high, low, close, turn)
        assert r["profit_ratio"] > 90
        assert r["avg_cost"] < close[-1]

    def test_downtrend_loses(self):
        high, low, close, turn = _series(drift=-0.08)
        r = chip_distribution(high, low, close, turn)
        assert r["profit_ratio"] < 50
        assert r["avg_cost"] > close[-1]

    def test_short_input_none(self):
        assert chip_distribution(*_series(n=10)) is None

    def test_limit_up_single_price(self):
        # 一字板全程单一价格:分布应收敛在该价位,不能崩
        n = 60
        price = np.full(n, 10.0)
        turn = np.full(n, 1.0)
        r = chip_distribution(price, price, price, turn)
        assert r is not None
        assert abs(r["peak_price"] - 10.0) < 0.1
        assert abs(r["avg_cost"] - 10.0) < 0.1

    def test_turnover_NaN_rows_skipped(self):
        high, low, close, turn = _series()
        turn[:3] = np.nan  # 前几日换手率缺失应被跳过而不是崩溃
        r = chip_distribution(high, low, close, turn)
        assert r is not None


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class TestFetchParsers:
    def test_sina_symbol(self):
        assert _sina_symbol("688256") == "sh688256"
        assert _sina_symbol("600519") == "sh600519"
        assert _sina_symbol("300750") == "sz300750"
        assert _sina_symbol("000001") == "sz000001"
        assert _sina_symbol("920982") is None   # 北交所新浪无资金流
        assert _sina_symbol("830799") is None

    def test_moneyflow_sina_parse(self, monkeypatch):
        seen = {}

        def fake_get(url, params=None, headers=None, timeout=10, **kw):
            seen.update(params or {})
            return _Resp([{"opendate": "2026-09-17", "netamount": "-1332058420.4",
                           "r0_net": "-1301307995.41", "r1_net": "-32086509.47",
                           "r2_net": "1407869.49", "r3_net": "-71785.01"}])

        monkeypatch.setattr("mini_aladdin.data.astock.requests.get", fake_get)
        r = fetch_moneyflow_sina("688256")
        assert r["date"] == "2026-09-17"
        assert r["main_net"] == -1332058420.4
        assert r["super_net"] == -1301307995.41
        assert r["large_net"] == -32086509.47
        assert r["mid_net"] == 1407869.49
        assert r["small_net"] == -71785.01
        assert seen["daima"] == "sh688256"

    def test_moneyflow_sina_empty(self, monkeypatch):
        monkeypatch.setattr(
            "mini_aladdin.data.astock.requests.get",
            lambda *a, **k: _Resp(None))
        assert fetch_moneyflow_sina("688256") is None

    def test_moneyflow_push2_parse(self, monkeypatch):
        seen = {}

        def fake_em_get(url, params=None, headers=None, timeout=15, **kw):
            seen.update(params or {})
            return _Resp({"data": {"klines": [
                "2026-09-17,-1234567.0,88888.0,99999.0,77777.0,-2222222.0"]}})

        monkeypatch.setattr("mini_aladdin.data.astock.em_get", fake_em_get)
        r = fetch_moneyflow_daily("688256")
        assert r["date"] == "2026-09-17"
        assert r["main_net"] == -1234567.0
        assert r["small_net"] == 88888.0
        assert r["mid_net"] == 99999.0
        assert r["large_net"] == 77777.0
        assert r["super_net"] == -2222222.0
        assert seen["secid"] == "1.688256"
        assert seen["klt"] == "101"

    def test_moneyflow_empty_data_none(self, monkeypatch):
        monkeypatch.setattr(
            "mini_aladdin.data.astock.em_get",
            lambda *a, **k: _Resp({"data": None}))
        assert fetch_moneyflow_daily("688256") is None

    def test_lhb_parse_filter_and_seats(self, monkeypatch):
        canned = {
            "RPT_DAILYBILLBOARD_DETAILSNEW": [
                {"SECURITY_CODE": "688256", "EXPLANATION": "日涨幅达到15%的前5只证券",
                 "BILLBOARD_NET_AMT": 123450000, "TURNOVERRATE": 5.67},
                {"SECURITY_CODE": "999999", "EXPLANATION": "池外代码",
                 "BILLBOARD_NET_AMT": 1, "TURNOVERRATE": 1.0},
            ],
            "RPT_BILLBOARD_DAILYDETAILSBUY": [
                {"SECURITY_CODE": "688256", "OPERATEDEPT_NAME": "机构专用", "OPERATEDEPT_CODE": "0",
                 "BUY": 50000000, "SELL": 0, "NET": 50000000},
                {"SECURITY_CODE": "688256", "OPERATEDEPT_NAME": "华泰证券深圳益田路", "OPERATEDEPT_CODE": "1",
                 "BUY": 30000000, "SELL": 1000000, "NET": 29000000},
            ],
            "RPT_BILLBOARD_DAILYDETAILSSELL": [
                {"SECURITY_CODE": "688256", "OPERATEDEPT_NAME": "中信证券北京", "OPERATEDEPT_CODE": "1",
                 "BUY": 0, "SELL": 20000000, "NET": -20000000},
            ],
        }

        def fake_dc(report_name, filter_str="", page_size=100, sort_columns="", sort_types="-1"):
            return canned.get(report_name, [])

        monkeypatch.setattr("mini_aladdin.data.astock.eastmoney_datacenter", fake_dc)
        out = fetch_lhb_market(["2026-09-17"], codes={"688256"})
        assert set(out) == {"688256"}
        r = out["688256"]
        assert r["date"] == "2026-09-17"
        assert r["net_buy"] == 12345.0          # 元 -> 万元
        assert r["turnover"] == 5.67
        assert r["inst_buy"] == 5000.0          # 机构专用席位
        assert r["inst_sell"] == 0.0
        buy = json.loads(r["buy_seats"])
        assert len(buy) == 2 and buy[0]["name"] == "机构专用"
        sell = json.loads(r["sell_seats"])
        assert len(sell) == 1 and sell[0]["sell"] == 2000.0

    def test_reports_parse(self, monkeypatch):
        monkeypatch.setattr(
            "mini_aladdin.data.astock.em_get",
            lambda *a, **k: _Resp({"hits": 2, "TotalPage": 1, "data": [
                {"publishDate": "2026-09-15 00:00:00", "orgSName": "中信证券",
                 "title": "寒武纪深度报告", "emRatingName": "买入",
                 "predictThisYearEps": 1.23, "predictNextYearEps": 2.34,
                 "predictNextTwoYearEps": 3.45},
                {"publishDate": "2026-09-10 00:00:00", "orgSName": "华泰证券",
                 "title": "季报点评", "emRatingName": "增持",
                 "predictThisYearEps": None, "predictNextYearEps": None,
                 "predictNextTwoYearEps": None},
            ]}))
        out = fetch_broker_reports("688256")
        assert len(out) == 2
        assert out[0]["pub_date"] == "2026-09-15"
        assert out[0]["rating"] == "买入"
        assert out[0]["eps_this"] == 1.23
        assert out[1]["eps_this"] == 0.0        # 缺失 EPS 归一为 0,不存 None


def test_schema_creates_astock_tables():
    from mini_aladdin.db import SCHEMA
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"lhb_events", "moneyflow", "broker_reports", "chips"} <= tables
