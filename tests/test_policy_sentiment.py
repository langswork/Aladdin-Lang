"""政策面/舆情面打分函数确定性测试。"""

import datetime as dt

from mini_aladdin.scoring.policy import score_policy
from mini_aladdin.scoring.sentiment import score_sentiment

TODAY = dt.date(2026, 7, 4)


def ev(days_ago: int, text: str):
    return {"pub_date": (TODAY - dt.timedelta(days=days_ago)).isoformat(),
            "title": "", "raw_text": text}


class TestPolicyScore:
    def test_no_events_unavailable(self):
        out = score_policy([], ["人工智能"], [], TODAY)
        assert out["available"] is False

    def test_keyword_hits_raise_score(self):
        out = score_policy([ev(1, "大力发展人工智能与算力基础设施")], ["人工智能", "算力"], [], TODAY)
        assert out["available"] and out["score"] > 50

    def test_negative_keyword_lowers(self):
        base = score_policy([ev(1, "普通新闻")], ["人工智能"], [], TODAY)
        neg = score_policy([ev(1, "对半导体实施出口管制")], ["人工智能"], ["出口管制"], TODAY)
        assert neg["score"] < base["score"]

    def test_time_decay(self):
        recent = score_policy([ev(1, "人工智能")], ["人工智能"], [], TODAY)
        old = score_policy([ev(60, "人工智能")], ["人工智能"], [], TODAY)
        assert recent["score"] > old["score"]

    def test_per_event_hit_cap(self):
        spam = score_policy([ev(1, "人工智能" * 100)], ["人工智能"], [], TODAY)
        five = score_policy([ev(1, "人工智能" * 5)], ["人工智能"], [], TODAY)
        assert spam["score"] == five["score"]  # 单篇上限5次命中,刷词无效

    def test_saturation_below_ceiling(self):
        many = [ev(i % 7, "人工智能与大模型算力建设" * 3) for i in range(200)]
        out = score_policy(many, ["人工智能", "大模型", "算力"], [], TODAY)
        assert out["score"] <= 95.0  # 边际递减,不顶满100


def news(days_ago: int, label: str):
    return {"pub_date": (TODAY - dt.timedelta(days=days_ago)).isoformat(), "label": label}


class TestSentimentScore:
    def test_no_news_unavailable(self):
        assert score_sentiment([], TODAY)["available"] is False

    def test_positive_beats_negative(self):
        pos = score_sentiment([news(i % 10, "positive") for i in range(10)], TODAY)
        neg = score_sentiment([news(i % 10, "negative") for i in range(10)], TODAY)
        assert pos["score"] > neg["score"]

    def test_all_neutral_near_50(self):
        out = score_sentiment([news(i % 14, "neutral") for i in range(20)], TODAY)
        assert 35 <= out["score"] <= 65

    def test_negative_surge_penalized(self):
        # 30天里前23天没新闻,近7天大量负面 -> 热度异常放量+负面主导
        items = [news(i % 7, "negative") for i in range(30)]
        out = score_sentiment(items, TODAY)
        assert out["detail"]["heat_score"] == 20.0
        assert out["score"] < 40
