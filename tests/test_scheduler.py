"""调度器配置测试(不真正启动任务)。"""

import datetime as dt

from mini_aladdin.scheduler import _is_first_sunday, build_scheduler


def cfg(enabled=True):
    return {"schedule": {"enabled": enabled, "timezone": "Asia/Shanghai",
                         "pipeline_time": "15:45", "backtest_day": "sat",
                         "backtest_time": "10:00"}}


def test_disabled_returns_none():
    assert build_scheduler(cfg(enabled=False)) is None


def test_registers_three_jobs():
    sched = build_scheduler(cfg())
    try:
        ids = {j.id for j in sched.get_jobs()}
        assert ids == {"daily_pipeline", "weekly_backtest", "monthly_reports"}
    finally:
        sched.shutdown(wait=False) if sched.running else None


def test_monthly_reports_is_sunday_only_no_day_field():
    """monthly_reports 不能再有 day="1-7":与 day_of_week 同给是 OR 语义,会触发 ~11 次/月。"""
    sched = build_scheduler(cfg())
    try:
        job = next(j for j in sched.get_jobs() if j.id == "monthly_reports")
        # CronTrigger 的 repr 只列出显式设置的字段("day_of_week" 含子串 "day",要匹配 "day=")
        assert "day=" not in str(job.trigger)
        assert "day_of_week='sun'" in str(job.trigger)
    finally:
        sched.shutdown(wait=False) if sched.running else None


def test_is_first_sunday():
    assert _is_first_sunday(dt.date(2026, 9, 6))    # 2026-09-06 是 9 月第一个周日
    assert not _is_first_sunday(dt.date(2026, 9, 13))  # 第二个周日
    assert not _is_first_sunday(dt.date(2026, 9, 7))   # 周一
    assert not _is_first_sunday(dt.date(2026, 9, 1))   # 1 号但不是周日
