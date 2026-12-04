"""年报解析模块(需求 7.6)确定性用例:章节提取/正则/LLM 用 mock,不触网不触库。"""

from mini_aladdin.data.annual_report import (
    analyze_report,
    extract_rd_intensity,
    extract_sections_from_text,
    period_from_title,
    report_risk_adjustment,
)
from mini_aladdin.llm.mock_scorer import MockScorer


def test_period_from_title():
    assert period_from_title("2025年年度报告", "2026-04-29") == "2025-12-31"
    assert period_from_title("2025年半年度报告", "2025-08-22") == "2025-06-30"
    assert period_from_title("科大讯飞:2024 年年度报告(更正后)", "2025-06-01") == "2024-12-31"
    assert period_from_title("关于召开股东大会的通知", "2025-05-01") is None


def _fake_report() -> str:
    toc = "目录\n第一节 重要提示\n第二节 公司简介\n第三节 管理层讨论与分析\n第四节 公司治理\n"
    body = (
        "第一节 重要提示\n略。\n"
        "第二节 公司简介\n略。\n"
        "第三节 管理层讨论与分析\n"
        "一、报告期内公司所处行业情况\n" + "公司深耕人工智能行业。" * 50 +
        "\n报告期内研发投入合计 38.9 亿元,研发投入占营业收入的比例为 16.5%,保持高强度投入。\n"
        "公司在建产能包括合肥智算中心二期,前五名客户收入占比 45%。\n"
        "十一、公司面临的风险和应对措施\n"
        "(一)宏观风险:存货减值与应收账款回收风险上升;存在未决诉讼 2 起,对外担保余额 3 亿元。\n"
        + "风险应对措施说明。" * 30 +
        "\n第四节 公司治理\n略。\n"
    )
    return toc + body


def test_extract_sections_picks_body_not_toc():
    sections = extract_sections_from_text(_fake_report())
    assert "研发投入" in sections["mda"]
    assert sections["mda"].startswith("\n一、报告期内")  # 正文而非目录行
    assert "面临的风险" in sections["risk"]
    assert "未决诉讼" in sections["risk"]


def test_extract_sections_missing_returns_empty():
    assert extract_sections_from_text("无关文本") == {"mda": "", "risk": ""}


def test_section_boundary_ignores_inline_cross_reference():
    """正文里的"第X节"交叉引用不是章节边界(回归:科大讯飞 2025 年报)。

    该年报第三节正文含"详见本报告"第五节 重要事项之"七"、…"。旧实现按任意位置匹配
    章节标题,把这句话当成章节边界,MDA 窗口在此提前截断,风险小节随之落到窗口外,
    最终以"年报无风险"的形式免掉风险扣分。
    """
    text = (
        "第三节 管理层讨论与分析\n"
        "一、主要业务\n" + "公司深耕人工智能行业。" * 30 + "\n"
        "详见本报告“第五节 重要事项之“七”、与上年度财务报告相比，合并报表范围发生变化的情况说明”。\n"
        + "报告期内主要客户与供应商情况。" * 30 + "\n"
        "十一、公司面临的风险和应对措施\n"
        "(一)经营业绩季节性波动风险:存在存货减值风险。\n" + "风险应对措施说明。" * 30 +
        "\n第四节 公司治理\n略。\n"
    )
    sections = extract_sections_from_text(text)
    assert "面临的风险" in sections["risk"]
    assert "季节性波动" in sections["risk"]
    assert "供应商情况" in sections["mda"]  # 交叉引用后的正文仍在窗口内


def test_extract_rd_intensity():
    assert extract_rd_intensity("研发投入占营业收入的比例为 16.5%,同比提升") == 16.5
    assert extract_rd_intensity("没有相关表述") is None


def test_analyze_report_with_mock_scorer():
    sections = extract_sections_from_text(_fake_report())
    extract = analyze_report("002230", "科大讯飞", "2025-12-31", sections, MockScorer())
    assert set(extract["aspects"]) == {"capacity", "customer", "inventory", "lawsuit"}
    assert extract["overall"]["score"] == 50.0
    assert extract["rd_intensity_reported"] == 16.5
    assert extract["model"] == "mock-v0"
    assert extract["risk_section_found"] is True


class _SpyScorer(MockScorer):
    """记录喂给模型的文本,用于断言 prompt 里对材料来源的表述。"""

    def __init__(self):
        self.seen: list[str] = []

    def score_batch(self, texts, task):
        self.seen = list(texts)
        return super().score_batch(texts, task)


def test_missing_risk_section_is_flagged_and_labeled():
    """风险小节定位失败时,既要留痕,也要在 prompt 里说明来源。

    否则模型会把"没看到风险章节"当作"年报没有风险",给出中性结论并免掉风险扣分。
    """
    spy = _SpyScorer()
    sections = {"mda": "一、主要业务\n" + "公司经营情况良好。" * 50, "risk": ""}
    extract = analyze_report("002230", "科大讯飞", "2025-12-31", sections, spy)

    assert extract["risk_section_found"] is False
    assert extract["risk_chars"] == 0
    assert "未定位到风险章节" in spy.seen[-1]
    assert "不代表无风险" in spy.seen[-1]


def test_found_risk_section_labeled_as_risk_chapter():
    spy = _SpyScorer()
    sections = extract_sections_from_text(_fake_report())
    extract = analyze_report("002230", "科大讯飞", "2025-12-31", sections, spy)

    assert extract["risk_section_found"] is True
    assert "风险章节:" in spy.seen[-1]
    assert "未定位到风险章节" not in spy.seen[-1]


def test_report_risk_adjustment():
    assert report_risk_adjustment(None) == (0.0, None)
    neutral = {"overall": {"score": 50, "label": "neutral"}, "aspects": {}}
    assert report_risk_adjustment(neutral) == (0.0, None)
    bad = {"overall": {"score": 80.0, "label": "negative"},
           "aspects": {"lawsuit": {"label_cn": "诉讼与对外担保", "score": 85.0, "label": "negative"}}}
    delta, note = report_risk_adjustment(bad)
    assert delta == -8.0  # 两个触发:-(5+3)
    assert "诉讼" in note and "整体" in note


def test_select_todo_normal_skips_existing():
    from mini_aladdin.data.annual_report import _select_todo
    reports = [{"period": "2025-12-31"}, {"period": "2025-06-30"}, {"period": "2024-12-31"}]
    assert _select_todo(reports, {"2025-12-31"}, 1, force=False) == [{"period": "2025-06-30"}]
    assert _select_todo(reports, set(), 2, force=False) == reports[:2]


def test_select_todo_force_reparses_latest():
    from mini_aladdin.data.annual_report import _select_todo
    reports = [{"period": "2025-12-31"}, {"period": "2025-06-30"}]
    # force 忽略已入库期间,取最新 N 期(坏提取的自纠逃生口)
    assert _select_todo(reports, {"2025-12-31", "2025-06-30"}, 1, force=True) == [{"period": "2025-12-31"}]
