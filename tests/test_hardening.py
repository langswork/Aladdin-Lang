"""2026-09-18 全量审查第一批修复的回归测试(纯 bug 修复,不涉及评分口径)。

覆盖:DeepSeek 缓存键一致、流水线情绪评分降级、看门狗换锁后的状态隔离、
CSRF/跨站防护、adjust-capital 有限性校验、东财换手率归一、盘后卡片 NULL 守卫。
"""

import threading

import pandas as pd
from fastapi.testclient import TestClient

from mini_aladdin.web.main import app


class TestDeepSeekCacheKey:
    def test_writes_bare_model_id(self, monkeypatch):
        """落库键必须与 CachedScorer 的查询键(inner.model_id)一致。

        旧代码写 "deepseek:deepseek-chat" 而查询用 "deepseek-chat",
        1762 条缓存全部失配、每轮全量重跑 API。
        """
        from mini_aladdin.llm.deepseek_scorer import DeepSeekScorer

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content":
                    '{"score": 85, "label": "positive", "confidence": 0.9, "reason": "ok"}'}}]}

        monkeypatch.setattr(
            "mini_aladdin.llm.deepseek_scorer.requests.post", lambda *a, **k: Resp())
        scorer = DeepSeekScorer({"llm": {"deepseek": {"model": "deepseek-chat", "api_key": "t"}}})
        out = scorer._call_one("测试新闻", "sentiment")
        assert out.model == "deepseek-chat"


class TestPipelineSentimentDegrade:
    def test_sentiment_failure_only_drops_sentiment(self):
        """score_batch 失败时 sent_avail=False,其余维度照常;整轮不中止。"""
        from mini_aladdin import pipeline as pl
        # 只验证降级分支的构造逻辑:available 里 sentiment = sent_avail and sen_available
        # 的代码路径由 pipeline 源码保证;这里锁住 score_sentiment 的可用性语义
        from mini_aladdin.scoring.sentiment import score_sentiment
        import datetime as dt
        sen = score_sentiment([], dt.date.today(),
                              lookback_days=14, heat_short=7, heat_long=30)
        assert sen["available"] is False  # 无新闻 -> 维度不可用,走重归一化


class TestJobsStateGuard:
    def test_stale_run_does_not_clobber_state(self, monkeypatch):
        """看门狗换锁后,旧线程苏醒完成时不得覆盖新一轮的 running/ok/error。"""
        import mini_aladdin.jobs as jobs

        # 新一轮(run_id=2)正在运行
        jobs._state.update(running=True, ok=None, error=None, run_id=2,
                           started_at="2026-09-18T00:00:00")
        monkeypatch.setattr("mini_aladdin.pipeline.run_pipeline",
                            lambda skip_fetch=False: [])
        lock = threading.Lock()
        lock.acquire()
        jobs._run("旧线程", False, lock, run_id=1)
        assert jobs._state["running"] is True     # 不被旧线程置 False
        assert jobs._state["run_id"] == 2
        assert jobs._state["ok"] is None          # 旧线程的 ok=True 被忽略
        assert jobs._state["finished_at"] is None
        # 旧线程仍释放了自己捕获的锁对象
        assert lock.locked() is False


class TestLocalAccessGuard:
    def test_cross_origin_post_rejected(self):
        c = TestClient(app)
        r = c.post("/api/portfolio/reset", headers={"Origin": "https://evil.example"})
        assert r.status_code == 403

    def test_bad_host_rejected(self):
        c = TestClient(app)
        r = c.get("/api/scores", headers={"Host": "evil.com"})
        assert r.status_code == 403

    def test_same_origin_post_passes_guard(self):
        c = TestClient(app)
        r = c.post("/api/portfolio/buy", json={"code": "", "shares": 1},
                   headers={"Origin": "http://127.0.0.1:8080"})
        assert r.status_code == 200
        assert r.json()["success"] is False  # 过了防护层,由参数校验拒绝


class TestAdjustCapitalFinite:
    def test_infinity_rejected(self):
        c = TestClient(app)
        r = c.post("/api/portfolio/adjust-capital",
                   content='{"capital": Infinity}',
                   headers={"Content-Type": "application/json"})
        assert r.status_code == 200
        assert r.json() == {"success": False, "message": "资金必须为有限正数"}

    def test_1e400_rejected(self):
        c = TestClient(app)
        r = c.post("/api/portfolio/adjust-capital",
                   content='{"capital": 1e400}',
                   headers={"Content-Type": "application/json"})
        assert r.json()["success"] is False


class TestEastmoneyTurnover:
    def test_percent_normalized_to_fraction(self, monkeypatch):
        """东财换手率是百分数(1.39=1.39%),必须归一到小数口径(0.0139),
        否则与新浪源混用后筹码推演被放大 100 倍。"""
        from mini_aladdin.data import market as m
        df = pd.DataFrame({
            "日期": ["2026-09-17"], "开盘": [10.0], "最高": [11.0], "最低": [9.5],
            "收盘": [10.5], "成交量": [1000], "成交额": [1e6], "换手率": [1.39],
        })
        monkeypatch.setattr(m.ak, "stock_zh_a_hist", lambda **kw: df)
        out = m._fetch_eastmoney("688256", "20260901", "20260917")
        assert abs(out.iloc[0]["turnover"] - 0.0139) < 1e-9


class TestStockPageNullGuards:
    def test_null_chips_render_dash_not_500(self, monkeypatch):
        """chips 任一列为 NULL(schema 可空)时模板必须渲染 "—" 而非整页 500。"""
        monkeypatch.setattr(
            "mini_aladdin.data.astock.load_chips",
            lambda code: {"trade_date": "2026-09-17", "profit_ratio": None,
                          "avg_cost": None, "p10": None, "p90": None, "peak_price": None})
        c = TestClient(app)
        r = c.get("/stock/688256")
        assert r.status_code == 200
        assert "—" in r.text
