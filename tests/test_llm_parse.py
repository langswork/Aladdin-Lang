"""LLM 返回 JSON 容错解析(_safe_json_parse)确定性测试。

核心契约:解析失败必须抛 ValueError,绝不返回"中性50分"兜底——
兜底值会被 CachedScorer 写入 llm_scores 缓存永久固化,污染后续所有重跑。
"""

import pytest

from mini_aladdin.llm.deepseek_scorer import _safe_json_parse


def test_plain_json():
    d = _safe_json_parse('{"score": 80, "label": "positive", "confidence": 0.9, "reason": "利好"}')
    assert d["score"] == 80 and d["label"] == "positive"


def test_json_in_markdown_code_fence():
    raw = '```json\n{"score": 60, "label": "neutral", "confidence": 0.8, "reason": "中性"}\n```'
    d = _safe_json_parse(raw)
    assert d["score"] == 60


def test_json_with_surrounding_text():
    raw = '好的,以下是评分结果:\n{"score": 40, "label": "negative", "confidence": 0.7, "reason": "利空"}'
    d = _safe_json_parse(raw)
    assert d["score"] == 40 and d["label"] == "negative"


def test_garbage_raises_instead_of_neutral_fallback():
    with pytest.raises(ValueError):
        _safe_json_parse("抱歉,我无法完成这个任务。")


def test_empty_string_raises():
    with pytest.raises(ValueError):
        _safe_json_parse("")
