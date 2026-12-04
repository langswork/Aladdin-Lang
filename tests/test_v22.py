"""V2.2/V2.3/V2.4 评测引擎确定性测试(纯函数,不访问网络)。"""

import pytest

from mini_aladdin.scoring import v22


class TestStatusBand:
    def test_bands(self):
        assert v22.status_band(90) == "买入"
        assert v22.status_band(85) == "买入"
        assert v22.status_band(80) == "买入"     # V2.4:buy 下移 85→80
        assert v22.status_band(79.9) == "观察"
        assert v22.status_band(70) == "观察"
        assert v22.status_band(65) == "观察"     # V2.4:observe 下移 70→65
        assert v22.status_band(64.9) == "等待"
        assert v22.status_band(55) == "等待"
        assert v22.status_band(40) == "卖出"
        assert v22.status_band(39.9) == "回避"


class TestFundamental:
    def test_absolute_strong_company(self):
        # V2.4 钟形:12% 增速最优(88 分);45%/50% 高增被 60 分封顶后不足 85
        m = {"revenue_yoy": 12, "profit_yoy": 12, "gross_margin": 60, "roe": 30,
             "ocf_to_profit": 1.5, "debt_ratio": 20, "rd_intensity": 18}
        s = v22.fundamental_absolute(m, "us")
        assert s > 85

    def test_absolute_weak_company(self):
        m = {"revenue_yoy": -10, "profit_yoy": -20, "gross_margin": 10, "roe": -5,
             "ocf_to_profit": -1, "debt_ratio": 80, "rd_intensity": 0.5}
        s = v22.fundamental_absolute(m, "us")
        assert s < 35

    def test_missing_renormalizes(self):
        m = {"revenue_yoy": 45, "profit_yoy": None, "gross_margin": None, "roe": 30,
             "ocf_to_profit": 1.5, "debt_ratio": 20, "rd_intensity": 18}
        s = v22.fundamental_absolute(m, "us")
        assert s is not None and 0 <= s <= 100

    def test_trend(self):
        cur = {"revenue_yoy": 30, "profit_yoy": 25, "gross_margin": 40, "roe": 18,
               "ocf_to_profit": 1.0, "debt_ratio": 40, "rd_intensity": 8}
        prev = {"revenue_yoy": 20, "profit_yoy": 30, "gross_margin": 40, "roe": 15,
                "ocf_to_profit": 0.8, "debt_ratio": 45, "rd_intensity": 7}
        t = v22.fundamental_trend(prev, cur, "us")
        assert t is not None and t > 60

    def test_trend_unreliable_with_few_metrics(self):
        cur = {"revenue_yoy": 30, "profit_yoy": None, "gross_margin": None, "roe": None,
               "ocf_to_profit": None, "debt_ratio": None, "rd_intensity": None}
        prev = {"revenue_yoy": 20}
        assert v22.fundamental_trend(prev, cur, "us") is None

    def test_module_blend(self):
        s, d = v22.fundamental_module(70, {"revenue_yoy": 45, "profit_yoy": 50,
                                            "gross_margin": 60, "roe": 30,
                                            "ocf_to_profit": 1.5, "debt_ratio": 20,
                                            "rd_intensity": 18}, None, "us")
        assert s is not None and 70 <= s <= 95
        assert d["trend"] is None  # 无前值,趋势重归一


class TestDividendYieldAnchors:
    """V2.3:dividend_yield 锚点——3-6% 最优,>8% 股息陷阱回落,无股息不重罚。"""

    @pytest.mark.parametrize("value,expected", [
        (12, 45), (10, 55), (8, 70), (6, 90), (5, 92), (4, 88),
        (3, 82), (2, 68), (1, 50), (0, 32), (-3, 25),
    ])
    def test_anchor_bands(self, value, expected):
        assert v22._anchor(value, v22._DIV_YIELD) == expected
        assert v22._metric_anchor("dividend_yield", value) == expected

    def test_spec_anchor_points(self):
        # 规格验收点:6%≈90、3%≈82、1%≈50、0≈32、12%≈45
        assert v22._anchor(6, v22._DIV_YIELD) == 90
        assert v22._anchor(3, v22._DIV_YIELD) == 82
        assert v22._anchor(1, v22._DIV_YIELD) == 50
        assert v22._anchor(0, v22._DIV_YIELD) == 32
        assert v22._anchor(12, v22._DIV_YIELD) == 45

    def test_dividend_lifts_a_share_cashflow_bucket(self):
        base = {"roe": 15, "gross_margin": 35, "ocf_to_profit": 1.0}
        without_div = v22.fundamental_absolute(dict(base, dividend_yield=None), "a_share")
        with_div = v22.fundamental_absolute(dict(base, dividend_yield=5), "a_share")
        assert with_div is not None and without_div is not None
        assert with_div > without_div  # 5% 股息抬高业绩现金流桶


class TestGrowthBell:
    """V2.4:成长锚点改钟形——峰值 10-12%,高增封顶 60 不再线性奖励,负增仍罚。"""

    def test_peak_and_caps(self):
        assert v22._anchor(10, v22._GROWTH) == 92
        assert v22._anchor(12, v22._GROWTH) == 88
        assert v22._anchor(8, v22._GROWTH) == 90
        assert v22._anchor(15, v22._GROWTH) == 80
        assert v22._anchor(25, v22._GROWTH) == 60  # 高增封顶
        assert v22._anchor(45, v22._GROWTH) == 60

    def test_no_linear_chase(self):
        # 峰值右侧单调下降:高增速得分低于 10-12% 最优区
        assert v22._anchor(25, v22._GROWTH) < v22._anchor(10, v22._GROWTH)
        assert v22._anchor(15, v22._GROWTH) < v22._anchor(10, v22._GROWTH)

    def test_negative_still_penalized(self):
        assert v22._anchor(-5, v22._GROWTH) == 45
        assert v22._anchor(-10, v22._GROWTH) == 38
        assert v22._anchor(-20, v22._GROWTH) == 25


class TestUtilitySector:
    """V2.3:公用事业低增速高股息组合不再被成长锚点系统性打压。"""
    M = {"revenue_yoy": 5, "profit_yoy": 4, "gross_margin": 55, "roe": 14,
         "ocf_to_profit": 1.4, "debt_ratio": 62, "dividend_yield": 3.5}

    def test_utility_absolute_beats_general(self):
        util = v22.fundamental_absolute(self.M, "a_share", sector="utility")
        general = v22.fundamental_absolute(self.M, "a_share")
        # 手工推导(V2.4 锚点):utility perf=86.8(roe14→80,gm55→92,ocf1.4→90,div3.5→82),
        # growth=72.0(rev5/profit4→72),权重 .85/.15 → 84.58 → 84.6;
        # general perf=82.8(roe14→60),growth=70.0,权重 .25/.25 重归一 → 76.4
        assert util == 84.6
        assert general == 76.4
        assert util > 65          # 规格:低增速公用事业组合绝对值 > 65
        assert util - general > 5  # 明显高于 general

    def test_utility_flows_through_module(self):
        s_util, _ = v22.fundamental_module(50, self.M, None, "a_share", sector="utility")
        s_gen, _ = v22.fundamental_module(50, self.M, None, "a_share")
        general = v22.fundamental_absolute(self.M, "a_share")
        # (0.15*50 + 0.65*84.6)/0.8 = 62.49/0.8 = 78.1125 → 78.1
        assert s_util == 78.1
        assert s_gen == round((0.15 * 50 + 0.65 * general) / 0.8, 1)
        assert s_util > s_gen

    def test_utility_anchor_tables(self):
        assert v22._anchor(4, v22._GROWTH_UTIL) == 72
        assert v22._anchor(0, v22._GROWTH_UTIL) == 52
        assert v22._anchor(-5, v22._GROWTH_UTIL) == 38
        assert v22._anchor(-7, v22._GROWTH_UTIL) == 22
        assert v22._anchor(14, v22._ROE_UTIL) == 80
        assert v22._anchor(10, v22._ROE_UTIL) == 72
        assert v22._anchor(62, v22._DEBT_UTIL) == 68
        assert v22._anchor(45, v22._DEBT_UTIL) == 85
        assert v22._anchor(90, v22._DEBT_UTIL) == 52  # V2.4:80 档 45→52

    def test_us_ignores_utility_sector(self):
        m = {"revenue_yoy": 45, "profit_yoy": 50, "gross_margin": 60, "roe": 30,
             "ocf_to_profit": 1.5, "debt_ratio": 20, "rd_intensity": 18,
             "dividend_yield": 4}
        assert (v22.fundamental_absolute(m, "us", sector="utility")
                == v22.fundamental_absolute(m, "us"))


class TestResourceSector:
    """V2.4:resources(煤炭/石油油气)——现金流桶权重 0.90,成长用周期曲线,roe/debt 复用通用锚点。"""
    M = {"revenue_yoy": 10, "profit_yoy": 8, "gross_margin": 30, "roe": 12,
         "ocf_to_profit": 1.0, "debt_ratio": 50, "dividend_yield": 6}

    def test_effective_weights(self):
        assert v22._effective_weights("a_share", "resources") == \
            v22.RESOURCE_BUCKET_WEIGHTS
        assert v22.RESOURCE_BUCKET_WEIGHTS == \
            {"performance_cashflow": 0.90, "growth_orders": 0.10}

    def test_growth_uses_resource_curve(self):
        assert v22._anchor(10, v22._GROWTH_RES) == 70
        assert v22._anchor(8, v22._GROWTH_RES) == 74
        assert v22._anchor(15, v22._GROWTH_RES) == 60  # 高增封顶(周期属性不强求成长)
        assert v22._metric_anchor("revenue_yoy", 10, sector="resources") == 70

    def test_roe_debt_reuse_generic_anchors(self):
        assert (v22._metric_anchor("roe", 12, sector="resources")
                == v22._metric_anchor("roe", 12, sector="general"))
        assert (v22._metric_anchor("debt_ratio", 50, sector="resources")
                == v22._metric_anchor("debt_ratio", 50, sector="general"))
        assert v22._anchor(50, v22._DEBT) == 62  # 资源股不享受公用事业高负债豁免

    def test_absolute_exact(self):
        # perf: roe12→60, gm30→64, ocf1.0→78, div6→90 → 0.2*60+0.2*64+0.4*78+0.2*90 = 74.0
        # growth: rev10→70, profit8→74 → 72.0;0.90*74.0 + 0.10*72.0 = 73.8
        s = v22.fundamental_absolute(self.M, "a_share", sector="resources")
        assert s == 73.8

    def test_module_exact(self):
        s, d = v22.fundamental_module(50, self.M, None, "a_share", sector="resources")
        assert d["absolute"] == 73.8
        assert s == round((0.15 * 50 + 0.65 * 73.8) / 0.8, 1)  # 55.47/0.8 = 69.3

    def test_us_ignores_resources_sector(self):
        assert (v22.fundamental_absolute(self.M, "us", sector="resources")
                == v22.fundamental_absolute(self.M, "us"))


class TestFundamentalBlendWeights:
    """V2.4:基本面模块 = 0.15×池内分位 + 0.65×绝对值 + 0.20×趋势(缺项重归一)。"""
    # us 全维度样例:profit_quality=91.0(gm60→92,roe30→92,ocf1.5→90,div4→88),
    # growth_quality=60.0(rev45/profit50→60,V2.4 钟形高增封顶),ai=90(rd18),risk=80(debt30)
    # abs = (0.25*91.0 + 0.25*60.0 + 0.20*90 + 0.10*80) / 0.80 = 63.75/0.8 = 79.6875 → 79.7
    M = {"revenue_yoy": 45, "profit_yoy": 50, "gross_margin": 60, "roe": 30,
         "ocf_to_profit": 1.5, "debt_ratio": 30, "rd_intensity": 18, "dividend_yield": 4}

    def test_exact_blend_with_all_parts(self):
        # prev == cur:全部指标零变化 → 每档趋势 65 → trend = 65.0
        s, d = v22.fundamental_module(70, self.M, self.M, "us")
        assert d["absolute"] == 79.7
        assert d["trend"] == 65.0
        # 0.15*70 + 0.65*79.7 + 0.2*65 = 10.5 + 51.805 + 13 = 75.305 → 75.3
        assert s == 75.3

    def test_exact_blend_renormalizes_without_trend(self):
        s, d = v22.fundamental_module(70, self.M, None, "us")
        assert d["trend"] is None
        # (0.15*70 + 0.65*79.7) / 0.8 = 62.305 / 0.8 = 77.88125 → 77.9
        assert s == 77.9


class TestHkMarketAsUs:
    """V2.3.1:港股数据走 yfinance(与美股同口径),评分上 hk 必须与 us 完全等同。"""
    M = {"revenue_yoy": 45, "profit_yoy": 50, "gross_margin": 60, "roe": 30,
         "ocf_to_profit": 1.5, "debt_ratio": 20, "rd_intensity": 18, "dividend_yield": 4}
    PREV = {"revenue_yoy": 30, "profit_yoy": 35, "gross_margin": 55, "roe": 25,
            "ocf_to_profit": 1.2, "debt_ratio": 25, "rd_intensity": 14, "dividend_yield": 3.5}

    def test_version(self):
        assert v22.MODEL_VERSION == "2.7.0"

    def test_absolute_hk_equals_us(self):
        assert (v22.fundamental_absolute(self.M, "hk")
                == v22.fundamental_absolute(self.M, "us"))

    def test_hk_uses_us_buckets_not_a_share(self):
        # debt_ratio 只进 us 财务风险桶(a_share 无该桶);debt=80 时若误落 a_share 结构分差明显
        m = dict(self.M, debt_ratio=80)
        hk = v22.fundamental_absolute(m, "hk")
        us = v22.fundamental_absolute(m, "us")
        a = v22.fundamental_absolute(m, "a_share")
        assert hk == us
        assert hk != a

    def test_module_hk_equals_us_and_ignores_sector(self):
        s_hk, d_hk = v22.fundamental_module(60, self.M, self.PREV, "hk")
        s_us, d_us = v22.fundamental_module(60, self.M, self.PREV, "us")
        assert s_hk == s_us and d_hk == d_us
        for sec in ("电力", "utility"):  # 任意 sector(hk 无 sector 维度)都被忽略
            s_sec, d_sec = v22.fundamental_module(60, self.M, self.PREV, "hk", sector=sec)
            assert s_sec == s_us and d_sec == d_us
        assert (v22.fundamental_absolute(self.M, "hk", sector="utility")
                == v22.fundamental_absolute(self.M, "hk"))

    def test_effective_weights_hk_equals_us(self):
        assert v22._effective_weights("hk", "general") == v22.BUCKET_WEIGHTS["us"]
        assert v22._effective_weights("hk", "utility") == v22.BUCKET_WEIGHTS["us"]

    def test_trend_hk_equals_us(self):
        assert (v22.fundamental_trend(self.PREV, self.M, "hk")
                == v22.fundamental_trend(self.PREV, self.M, "us"))
        assert (v22.fundamental_trend(self.PREV, self.M, "hk", sector="utility")
                == v22.fundamental_trend(self.PREV, self.M, "us"))


class TestValuation:
    def test_cheap_pe_scores_high(self):
        s, _ = v22.valuation_module(90, 85, None)
        assert s > 80

    def test_missing_subitems_renormalize(self):
        s, _ = v22.valuation_module(None, None, None)
        assert s is None

    def test_fcf_yield_anchor(self):
        s, _ = v22.valuation_module(60, None, 5.0)
        assert 55 < s < 85

    def test_dividend_lifts_expensive_pe(self):
        """V2.5:处在自身历史高 PE 分位(hist=4)的高股息资产,估值不能被 PE 单独压死。"""
        cheap_div, d = v22.valuation_module(50, 4, None, dividend_yield=5.9)
        no_div, _ = v22.valuation_module(50, 4, None, dividend_yield=None)
        assert d["dividend_abs"] == 92
        assert cheap_div > no_div + 15
        assert cheap_div > 45

    def test_utility_hist_uses_pb(self):
        """V2.6:受管制资产历史分位改用市净率。PE 处在历史高位不再单独压估值。"""
        pe_killed, d_pe = v22.valuation_module(40, 8, None, dividend_yield=2.5)
        pb_ok, d_pb = v22.valuation_module(
            40, 8, None, dividend_yield=2.5, pb=2.1, pb_hist_pct=62,
            sector="utility")
        assert d_pb["hist_basis"] == "pb"
        assert d_pb["hist_pct"] == 62
        assert d_pe["hist_basis"] == "pe"
        assert pb_ok > pe_killed + 8

    def test_utility_without_pb_falls_back(self):
        s, d = v22.valuation_module(40, 8, None, dividend_yield=2.5,
                                    sector="utility")
        assert d["hist_basis"] == "pe"
        assert d["hist_pct"] == 8
        assert s is not None

    def test_us_tech_keeps_dividend_anchor(self):
        s, d = v22.valuation_module(80, None, 5.0, allowed=["peer", "fcf"],
                                    dividend_yield=1.2)
        assert "div" in d["allowed"]
        assert d["dividend_abs"] is not None
        assert s is not None


class TestImpliedReturn:
    """V2.5:股息 + 截断增长对标 10%,调节 ±6,不奖励不可持续高增。"""

    def test_on_target(self):
        r = v22.implied_return(4.8, 7.4)  # 美的式:4.8+7.4=12.2,略超目标
        assert r["rate"] == 12.2
        assert r["adjustment"] > 0
        assert r["adjustment"] <= 6

    def test_high_growth_capped(self):
        wild = v22.implied_return(1.0, 184.0, 40.0)
        mild = v22.implied_return(6.0, 8.0, 6.0)
        assert wild["growth_used"] == 12.0          # 40% → 8 + 16 = 24,封顶 12
        assert wild["rate"] == 13.0
        assert mild["growth_used"] == 6.0           # 6% 在全额区间内
        assert mild["rate"] == 12.0

    def test_cyclical_profit_spike_not_sustainable(self):
        """利润脉冲 + 营收个位数:增长腿取较低者。"""
        r = v22.implied_return(6.3, 16.8, 4.0)
        assert r["growth_used"] == 4.0
        assert r["rate"] == 10.3
        assert abs(r["adjustment"]) < 1

    def test_double_digit_haircut(self):
        """营收利润都是 +14%:超出 8% 的部分减半,不能和 6% 股息合成 18%。"""
        r = v22.implied_return(6.3, 16.8, 13.8)
        assert r["growth_used"] == 10.9             # 8 + (13.8-8)*0.5
        assert r["rate"] == 17.2
        assert r["adjustment"] < 5

    def test_no_dividend_no_claim(self):
        r = v22.implied_return(None, 20)
        assert r["rate"] is None
        assert r["adjustment"] == 0.0

    def test_adjustment_does_not_bypass_veto(self):
        implied = v22.implied_return(6.0, 8.0)
        out = v22.evaluate_long(
            76, 70, 40, 90, 100,
            [{"event_code": "HIGH_VOLATILITY", "severity": "ORANGE", "claim": "vol"}],
            {"core_coverage_floor": 70, "facts_only": 50, "observe_cap": 70},
            {"fundamental_floor": 70, "coverage_floor": 80},
            implied=implied)
        long = out["horizons"]["long"]
        assert long["final_status"] != "买入"
        assert long["raw_score"] > long["unadjusted_raw"]
        assert any("目标对齐" in n for n in long["notes"])


class TestFiscalGrowth:
    """V2.7:增长腿用最近完整财年,不用最近一份中报。"""

    def test_dry_quarter_does_not_set_growth(self):
        rows = [
            {"report_date": "2024-12-31", "profit_yoy": 17.8, "revenue_yoy": 8.2},
            {"report_date": "2025-12-31", "profit_yoy": 6.13, "revenue_yoy": 2.07},
            {"report_date": "2026-09-30", "profit_yoy": -6.34, "revenue_yoy": -4.08},
        ]
        g = v22.fiscal_growth_legs(rows)
        assert g["profit_yoy"] == 6.13
        assert g["revenue_yoy"] == 2.07
        assert g["basis"] == "2025年报"
        r = v22.implied_return(3.81, g["profit_yoy"], g["revenue_yoy"], basis=g["basis"])
        assert r["growth_used"] == 2.07
        assert -3 < r["adjustment"] < 0
        assert "2025年报" in r["note"]
        # 若误用三季报 -6.3%,调节会顶满 -6,并把等待打成卖出
        bad = v22.implied_return(3.81, -6.34, -4.08)
        assert bad["adjustment"] == -6

    def test_no_fy_shrinks_interim(self):
        rows = [{"report_date": "2026-09-30", "profit_yoy": 20.0, "revenue_yoy": 10.0}]
        g = v22.fiscal_growth_legs(rows)
        assert g["profit_yoy"] == 10.0
        assert g["revenue_yoy"] == 5.0
        assert "减半" in g["basis"]

    def test_empty_history(self):
        g = v22.fiscal_growth_legs([])
        assert g["profit_yoy"] is None
        assert g["basis"] == "无财报"

    def test_compact_report_date(self):
        g = v22.fiscal_growth_legs([
            {"report_date": "20251231", "profit_yoy": 4.0, "revenue_yoy": 3.0},
            {"report_date": "20260930", "profit_yoy": -20.0, "revenue_yoy": -8.0},
        ])
        assert g["profit_yoy"] == 4.0
        assert g["basis"] == "2025年报"


class TestTokenDividend:
    """V2.7:不足 1% 的股息不进估值锚,避免比缺失更差。"""

    def test_token_yield_matches_missing(self):
        token, d = v22.valuation_module(50, 50, None, dividend_yield=0.26)
        missing, _ = v22.valuation_module(50, 50, None, dividend_yield=None)
        assert d["dividend_abs"] is None
        assert d["dividend_anchor_used"] is False
        assert d["dividend_yield"] == 0.26
        assert token == missing

    def test_real_yield_still_lifts(self):
        real, d = v22.valuation_module(50, 50, None, dividend_yield=3.8)
        missing, _ = v22.valuation_module(50, 50, None, dividend_yield=None)
        assert d["dividend_anchor_used"] is True
        assert real > missing


class TestTiming:
    def test_blend(self):
        s, d = v22.timing_module(80, 70, 25)
        assert s is not None and 65 <= s <= 85


class TestTimingConvexReturn:
    """V2.3:_RET_12M 凸形——温和上涨 10-20% 最优,大涨回落(不追高)。"""

    def test_ret_12m_convex_anchor(self):
        assert v22._anchor(40, v22._RET_12M) == 65   # 大涨回落
        assert v22._anchor(15, v22._RET_12M) == 88   # 温和上涨最优
        assert v22._anchor(40, v22._RET_12M) < v22._anchor(15, v22._RET_12M)

    def test_timing_module_does_not_chase(self):
        s40, _ = v22.timing_module(60, 60, 40)
        s15, _ = v22.timing_module(60, 60, 15)
        assert s40 < s15  # 涨40% 的时机分低于涨15%


class TestConfidence:
    def test_formula(self):
        c = v22.confidence(100, 100, 80, 55)
        assert c == round(35 + 20 + 20 + 11)


class TestEvaluate:
    GATES = {"core_coverage_floor": 70, "facts_only": 50, "observe_cap": 70}

    def test_long_buy_strong_stock(self):
        r = v22.evaluate(92, 65, 70, confidence_score=85, completeness=100, vetoes=None,
                         confidence_gates=self.GATES)
        assert r["horizons"]["long"]["final_status"] == "买入"
        assert r["horizons"]["long"]["raw_status"] == "买入"

    def test_red_veto_overrides_everything(self):
        r = v22.evaluate(95, 80, 80, confidence_score=95, completeness=100, vetoes=[{"severity": "RED", "event_code": "T", "source": "x"}],
                         confidence_gates=self.GATES)
        for h in r["horizons"].values():
            assert h["final_status"] == "回避"

    def test_low_confidence_caps_at_observe(self):
        r = v22.evaluate(95, 80, 80, confidence_score=60, completeness=100, vetoes=None,
                         confidence_gates=self.GATES)
        for h in r["horizons"].values():
            assert h["final_status"] in ("观察", "等待", "卖出", "回避")
            assert h["final_status"] != "买入"

    def test_low_coverage_blocks_strong_direction(self):
        r = v22.evaluate(20, 10, 10, confidence_score=60, completeness=40, vetoes=None,
                         confidence_gates=self.GATES)
        for h in r["horizons"].values():
            assert h["final_status"] in ("等待", "观察")

    def test_long_cap_when_fundamental_high_but_valuation_stretched(self):
        # 基本面≥85 且估值<35:长期最高观察(文档第18节)
        r = v22.evaluate(80, 30, 60, confidence_score=90, completeness=100, vetoes=None,
                         confidence_gates=self.GATES)
        assert r["horizons"]["long"]["final_status"] != "买入"
        assert r["horizons"]["long"]["final_status"] in ("观察", "等待")

    def test_long_no_buy_when_fundamental_below_55(self):
        r = v22.evaluate(75, 80, 90, confidence_score=90, completeness=100, vetoes=None,
                         confidence_gates=self.GATES)
        # long raw = .75*75+.20*80+.05*90 = 76.75 -> 观察;F=75>=55 不触发该规则
        r2 = v22.evaluate(50, 90, 90, confidence_score=90, completeness=100, vetoes=None,
                          confidence_gates=self.GATES)
        assert r2["horizons"]["long"]["final_status"] != "买入"

    def test_horizon_weights_short_is_timing_driven(self):
        r = v22.evaluate(70, 70, 90, confidence_score=90, completeness=100, vetoes=None,
                         confidence_gates=self.GATES)
        short = r["horizons"]["short"]["raw_score"]
        long = r["horizons"]["long"]["raw_score"]
        assert short > long  # 时机强时,短期权重 45% 把短周期分拉高


class TestPercentiles:
    def test_peer_valuation(self):
        # 越便宜(PE 越低)得分越高:a 最便宜 -> 100;d 最贵 -> 0
        pe = {"a": 10, "b": 20, "c": 30, "d": 40}
        assert v22.peer_valuation_percentile(pe, "a") == 75.0  # 3/4 同行更贵
        assert v22.peer_valuation_percentile(pe, "d") == 0.0

    def test_negative_pe_excluded(self):
        pe = {"a": -5, "b": 20, "c": 30}
        assert v22.peer_valuation_percentile(pe, "a") is None

    def test_history_percentile(self):
        # 当前 PE 处于历史低点 = 便宜 = 高分
        hist = list(range(1, 101))  # PE 1..100
        assert v22.pe_history_percentile(hist, 10) == 90.0
        assert v22.pe_history_percentile(hist, 95) == 5.0

    def test_history_too_short(self):
        assert v22.pe_history_percentile(list(range(1, 50)), 25) is None


class TestBuyGates:
    """V2.0 §10:买入附加条件——核心基本面≥70 且覆盖率≥80%。"""
    GATES = {"core_coverage_floor": 70, "facts_only": 50, "observe_cap": 70}
    BUY = {"fundamental_floor": 70, "coverage_floor": 80}

    def test_buy_requires_fundamental_floor(self):
        r = v22.evaluate(60, 80, 90, confidence_score=95, completeness=100,
                         vetoes=None, confidence_gates=self.GATES, buy_gates=self.BUY)
        # short raw = .35*60+.2*80+.45*90 = 77.5 -> 观察,未到买入带,不触发买入门槛
        assert r["horizons"]["short"]["final_status"] == "观察"
        # 触发场景:分数在买入带但基本面 <70
        r2 = v22.evaluate(95, 95, 95, confidence_score=95, completeness=100,
                          vetoes=None, confidence_gates=self.GATES, buy_gates=self.BUY)
        assert r2["horizons"]["long"]["final_status"] == "买入"  # F=95 达标
        r3 = v22.evaluate(65, 100, 100, confidence_score=95, completeness=100,
                          vetoes=None, confidence_gates=self.GATES, buy_gates=self.BUY)
        # short raw = .35*65+.2*100+.45*100 = 87.75 -> 进入买入带,但 F=65<70 被门槛拦下
        assert r3["horizons"]["short"]["raw_status"] == "买入"
        assert r3["horizons"]["short"]["final_status"] == "观察"
        assert any("基本面" in n for n in r3["horizons"]["short"]["notes"])

    def test_buy_requires_coverage(self):
        r = v22.evaluate(95, 95, 95, confidence_score=95, completeness=75,
                         vetoes=None, confidence_gates=self.GATES, buy_gates=self.BUY)
        assert r["horizons"]["long"]["final_status"] != "买入"
        assert any("覆盖率" in n for n in r["horizons"]["long"]["notes"])


class TestVetoSeverities:
    """V2.0 §8:红=回避;橙=上限等待;黄=短/中期降一级。"""
    GATES = {"core_coverage_floor": 70, "facts_only": 50, "observe_cap": 70}

    def test_orange_caps_at_wait(self):
        r = v22.evaluate(95, 95, 95, confidence_score=95, completeness=100,
                         vetoes=[{"severity": "ORANGE", "event_code": "X", "source": "t"}],
                         confidence_gates=self.GATES)
        for h in r["horizons"].values():
            assert h["final_status"] in ("等待", "卖出", "回避")

    def test_yellow_hits_all_horizons(self):
        # 2026-11-19 起黄色(拥挤度)对长期同样降一级:不追高的稳定投资要求
        r = v22.evaluate(90, 80, 80, confidence_score=95, completeness=100,
                         vetoes=[{"severity": "YELLOW", "event_code": "X", "source": "t"}],
                         confidence_gates=self.GATES)
        assert r["horizons"]["long"]["final_status"] == "观察"  # 黄色对长期降一级
        assert r["horizons"]["long"]["raw_status"] == "买入"    # 长期原始态未受干扰
        assert (v22.STATUS_ORDER[r["horizons"]["short"]["final_status"]]
                < v22.STATUS_ORDER[r["horizons"]["short"]["raw_status"]])

    def test_stability_veto_caps_long(self):
        # 2026-11-19 稳定投资否决:高波动/深回撤 -> 长期不得高于观察
        # (F=70 未达 V2.4 质量在售豁免线 F≥78:橙色封顶等待,稳定规则再封顶观察)
        for code in ("HIGH_VOLATILITY", "DEEP_DRAWDOWN"):
            r = v22.evaluate(70, 80, 80, confidence_score=95, completeness=100,
                             vetoes=[{"severity": "ORANGE", "event_code": code,
                                      "source": "market", "claim": "测试"}],
                             confidence_gates=self.GATES)
            assert v22.STATUS_ORDER[r["horizons"]["long"]["final_status"]] <= \
                   v22.STATUS_ORDER["观察"], r["horizons"]["long"]
            assert any("稳定否决" in n for n in r["horizons"]["long"]["notes"])
            assert not any("质量在售豁免" in n for n in r["horizons"]["long"]["notes"])


class TestDrawdownExemption:
    """V2.4:稳定否决"质量在售"豁免——F≥78 且 V≥62 且覆盖≥85 时不封顶,降级观察并标注。"""
    GATES = {"core_coverage_floor": 70, "facts_only": 50, "observe_cap": 70}

    def _run(self, fundamental, valuation=80, completeness=100):
        return v22.evaluate(fundamental, valuation, 80, confidence_score=95,
                            completeness=completeness, vetoes=[{
                                "severity": "ORANGE", "event_code": "DEEP_DRAWDOWN",
                                "source": "market", "claim": "回撤-58%"}],
                            confidence_gates=self.GATES)

    def test_exempt_not_capped_to_wait(self):
        # F=95/V=80/cov=100 全达标 → 豁免橙色封顶,仅降级观察并标注
        r = self._run(95)
        long = r["horizons"]["long"]
        assert long["final_status"] == "观察"
        assert any("质量在售豁免" in n for n in long["notes"])
        assert any("稳定否决" in n for n in long["notes"])

    def test_non_exempt_still_capped(self):
        # F=70 < 78 → 不豁免:橙色封顶等待,稳定规则再封顶观察
        r = self._run(70)
        long = r["horizons"]["long"]
        assert v22.STATUS_ORDER[long["final_status"]] <= v22.STATUS_ORDER["观察"]
        assert any("稳定否决" in n for n in long["notes"])
        assert not any("质量在售豁免" in n for n in long["notes"])

    def test_boundaries(self):
        # 边界恰好达标:78/62/85 → 豁免;77.9 → 不豁免
        r_ok = v22.evaluate(78, 62, 80, confidence_score=95, completeness=85,
                            vetoes=[{"severity": "ORANGE",
                                     "event_code": "HIGH_VOLATILITY",
                                     "source": "market"}],
                            confidence_gates=self.GATES)
        assert any("质量在售豁免" in n for n in r_ok["horizons"]["long"]["notes"])
        r_no = v22.evaluate(77.9, 62, 80, confidence_score=95, completeness=85,
                            vetoes=[{"severity": "ORANGE",
                                     "event_code": "HIGH_VOLATILITY",
                                     "source": "market"}],
                            confidence_gates=self.GATES)
        assert not any("质量在售豁免" in n for n in r_no["horizons"]["long"]["notes"])


class TestRevision:
    def test_upward_revision_scores_high(self):
        reports = [
            {"pub_date": "2026-06-01", "rating": "增持", "eps_next": 1.0, "org": "A"},
            {"pub_date": "2026-08-01", "rating": "增持", "eps_next": 1.1, "org": "B"},
            {"pub_date": "2026-09-10", "rating": "买入", "eps_next": 1.2, "org": "A"},
        ]
        r = v22.revision_score(reports, "2026-09-20")
        assert r["score"] is not None and r["score"] > 60
        assert r["analysts"] == 2

    def test_downward_revision_scores_low(self):
        reports = [
            {"pub_date": "2026-06-01", "rating": "买入", "eps_next": 2.0, "org": "A"},
            {"pub_date": "2026-08-01", "rating": "买入", "eps_next": 1.8, "org": "B"},
            {"pub_date": "2026-09-10", "rating": "增持", "eps_next": 1.5, "org": "A"},
        ]
        r = v22.revision_score(reports, "2026-09-20")
        assert r["score"] is not None and r["score"] < 40

    def test_insufficient_reports_none(self):
        assert v22.revision_score([], "2026-09-20")["score"] is None
        assert v22.revision_score(
            [{"pub_date": "2026-09-10", "rating": "买入", "eps_next": None, "org": "A"}],
            "2026-09-20")["score"] is None


class TestEvidenceViews:
    def test_positive_and_risk_lists(self):
        m = {"revenue_yoy": 45.0, "profit_yoy": 50.0, "gross_margin": 60.0,
             "roe": 30.0, "ocf_to_profit": 1.5, "debt_ratio": 20.0,
             "rd_intensity": 18.0, "revision": 70.0}
        out = v22.evidence_and_views("X", "us", m,
                                     {"score": 70.0, "eps_90d": 5.0, "analysts": 5},
                                     [], "2026Q2", "yfinance")
        assert len(out["evidence"]) == 8  # 7 指标 + 1 revision
        assert len(out["positives"]) == 3
        assert all(e["evidence_id"].startswith("EV_") for e in out["evidence"])
        assert len(out["watch_items"]) == 3

    def test_veto_goes_into_risks(self):
        out = v22.evidence_and_views(
            "X", "a_share", {"revenue_yoy": 45.0},
            {"score": None}, [{"severity": "RED", "event_code": "F", "source": "s",
                               "claim": "造假"}], None, "sina")
        assert any("造假" in r for r in out["risks"])
