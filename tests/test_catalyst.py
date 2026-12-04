"""催化剂日历模块测试:重点覆盖"日期解析 + 前瞻窗口"这段曾经静默失效的逻辑。

背景:旧实现按紧凑格式 `rd[:4]-rd[4:6]-rd[6:8]` 切 AKShare 的「报告期」,而实际返回的是
'2026-06-30',切出来是 '2026-06--3',fromisoformat 抛 ValueError 被 continue —— 53 只股票
永远扫出 0 条事件,而异常被 `log.debug` 吞掉,表空了几个月没人发现。
"""

from __future__ import annotations

import datetime as dt

from mini_aladdin.research import catalyst


class TestParseReportPeriod:
    def test_accepts_dashed_format(self):
        """AKShare 当前实际返回的格式。"""
        assert catalyst._parse_report_period("2026-06-30") == dt.date(2026, 6, 30)

    def test_accepts_compact_format(self):
        """旧代码假设的格式,继续兼容。"""
        assert catalyst._parse_report_period("20260630") == dt.date(2026, 6, 30)

    def test_rejects_garbage(self):
        for bad in ("", "abc", None, "2026-13-45", "2026-06"):
            assert catalyst._parse_report_period(bad) is None


class TestDeadlineOf:
    def test_statutory_deadlines(self):
        assert catalyst._deadline_of(dt.date(2026, 3, 31)) == dt.date(2026, 4, 30)
        assert catalyst._deadline_of(dt.date(2026, 6, 30)) == dt.date(2026, 8, 31)
        assert catalyst._deadline_of(dt.date(2026, 9, 30)) == dt.date(2026, 10, 31)
        # 年报的报告期在年末,截止日在次年 4-30
        assert catalyst._deadline_of(dt.date(2026, 12, 31)) == dt.date(2027, 4, 30)

    def test_non_period_end_has_no_deadline(self):
        assert catalyst._deadline_of(dt.date(2026, 5, 15)) is None


class TestDiscoverEarningsEvents:
    def test_returns_only_future_events(self, monkeypatch):
        monkeypatch.setattr(catalyst, "_disclosed_periods", lambda code: set())
        today = dt.date(2026, 9, 17)
        events = catalyst._discover_earnings_events("600900", today)
        assert events, "应扫出未来事件(这正是旧代码恒返回空的地方)"
        for e in events:
            assert dt.date.fromisoformat(e["event_date"]) >= today
        # 三季报截止 2026-10-31 在窗口内
        assert "2026-10-31" in [e["event_date"] for e in events]

    def test_skips_already_disclosed_periods(self, monkeypatch):
        """已披露的报告期不应再作为"待披露"事件出现。"""
        monkeypatch.setattr(
            catalyst, "_disclosed_periods",
            lambda code: {dt.date(2026, 9, 30), dt.date(2026, 6, 30)})
        events = catalyst._discover_earnings_events("600900", dt.date(2026, 9, 17))
        # 三季报(报告期 2026-09-30)已披露 -> 它的 10-31 截止日不该出现
        assert "2026-10-31" not in [e["event_date"] for e in events]
        # 年报(报告期 2026-12-31)尚未披露 -> 应在
        assert "2027-04-30" in [e["event_date"] for e in events]

    def test_title_says_statutory_deadline_not_appointment(self, monkeypatch):
        """标题必须标明这是法定截止日,不能让人误当成公司预约披露日。"""
        monkeypatch.setattr(catalyst, "_disclosed_periods", lambda code: set())
        events = catalyst._discover_earnings_events("600900", dt.date(2026, 9, 17))
        assert all("法定披露截止日" in e["title"] for e in events)

    def test_api_down_returns_no_events(self, monkeypatch):
        """接口挂掉(_disclosed_periods 返回 None)时不得种入任何事件。

        旧行为把 None 当空集,给每股种满未来 4 个季度的法定截止日假事件,污染日历。
        """
        monkeypatch.setattr(catalyst, "_disclosed_periods", lambda code: None)
        events = catalyst._discover_earnings_events("600900", dt.date(2026, 9, 17))
        assert events == []
