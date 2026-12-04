"""美股接入的纯函数测试(不访问网络)。"""

import pytest

from mini_aladdin.data.fundamental import map_us_info_to_financials


class TestMapUsInfo:
    def test_growth_and_margins(self):
        info = {
            "totalRevenue": 100_000_000,
            "revenueGrowth": 0.177,     # Yahoo 小数口径:0.177 = 17.7%
            "earningsGrowth": 0.317,
            "grossMargins": 0.679,
            "researchDevelopment": 5_000_000,
            "operatingCashflow": 20_000_000,
            "netIncomeToCommon": 15_000_000,
            "debtToEquity": 29.118,     # 唯一例外:该字段已是百分数
            "returnOnEquity": 0.25,
        }
        m = map_us_info_to_financials(info)
        assert m["revenue_yoy"] == pytest.approx(17.7)
        assert m["profit_yoy"] == pytest.approx(31.7)
        assert m["gross_margin"] == pytest.approx(67.9)
        assert m["rd_intensity"] == pytest.approx(5.0)
        assert m["ocf_to_profit"] == pytest.approx(133.33)  # 映射层保留两位小数
        assert m["roe"] == pytest.approx(25.0)
        # D/E 29.118% -> 负债率 = 0.29118 / 1.29118 ≈ 22.55%
        assert m["debt_ratio"] == pytest.approx(22.55, abs=0.1)

    def test_missing_fields_are_none(self):
        m = map_us_info_to_financials({"totalRevenue": 100})
        assert m["revenue_yoy"] is None
        assert m["rd_intensity"] is None
        assert m["debt_ratio"] is None

    def test_negative_debt_to_equity_not_absurd(self):
        # 股东权益为负的公司(D/E 为负):负债率不计算,置 None
        m = map_us_info_to_financials({"debtToEquity": -50.0})
        assert m["debt_ratio"] is None
