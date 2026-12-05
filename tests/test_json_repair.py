"""LLM 输出 JSON 容错解析的单元测试"""

import json

import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.outputs import Generation

from app.core.json_repair import (
    LenientJsonOutputParser,
    normalize_json_punctuation,
    parse_llm_json,
)


def test_valid_json_unchanged():
    """合法 JSON 按原样解析，字符串里的全角符号保留"""
    text = '{"answerable": true, "answer": "华东最高，占比 31.4%（“含税”）"}'
    assert parse_llm_json(text) == json.loads(text)


def test_markdown_block():
    """允许 markdown 代码块包裹"""
    assert parse_llm_json('```json\n["支付金额"]\n```') == ["支付金额"]


@pytest.mark.parametrize(
    "text, expected",
    [
        # 评测缓存里真实出现过的三种输出
        ("[\n  “支付金额”\n]", ["支付金额"]),
        ("[\n  “支付订单数”\n]", ["支付订单数"]),
        (
            "[\n  “销售额”，\n  “同比增长率”，\n  “YoY增长率”\n]",
            ["销售额", "同比增长率", "YoY增长率"],
        ),
        # 对象：全角冒号、逗号
        (
            "{“fact_order”：[“order_id”，“pay_time”]，“dim_date”：[“date_id”]}",
            {"fact_order": ["order_id", "pay_time"], "dim_date": ["date_id"]},
        ),
        # 全角与半角混用
        ('["支付金额"，“支付订单数”]', ["支付金额", "支付订单数"]),
        # 全角引号包起来的字符串里有半角引号：转义而不是截断
        ('{“answer”: “他说"好"”}', {"answer": '他说"好"'}),
        # 全角引号包起来的字符串里有全角引号：只有紧跟结构符号的才是结束符
        ("{“answer”: “叫“双11”的活动”}", {"answer": "叫“双11”的活动"}),
    ],
)
def test_repair_fullwidth(text, expected):
    """全角引号、逗号、冒号在结构位置上被修复"""
    assert parse_llm_json(text) == expected


def test_normalize_keeps_string_content():
    """半角字符串里的全角标点不改"""
    text = '["销售额，含运费：是"]'
    assert normalize_json_punctuation(text) == text


def test_unrepairable_raises():
    """修复后仍不是 JSON 时照常抛错"""
    with pytest.raises(json.JSONDecodeError):
        parse_llm_json("SELECT 1")


def test_parser_wraps_exception():
    """输出解析器在修复失败时抛 OutputParserException，与 JsonOutputParser 一致"""
    parser = LenientJsonOutputParser()
    assert parser.parse("[“支付金额”]") == ["支付金额"]
    with pytest.raises(OutputParserException):
        parser.parse_result([Generation(text="不是 JSON")])
