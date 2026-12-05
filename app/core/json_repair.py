"""
LLM 输出 JSON 的容错解析

模型偶尔会在 JSON 里输出全角标点，例如 `[“支付金额”，“支付订单数”]`：
标准解析器把它当作非法 JSON，原来会让整条问数流程中断（评测里剩余失败约一半是这个原因）。
这里先按标准方式解析，失败后再把“结构位置上”的全角引号、逗号、冒号换成半角重试：

- 只在标准解析失败时才修复，合法 JSON 的结果与原来完全相同
- 字符串内容里本来就有的全角符号（如 `"他说“好”"`）原样保留，不做全局替换
- 由全角引号包起来的字符串里出现的半角双引号会被转义，避免截断

不依赖项目配置，方便单元测试；`LenientJsonOutputParser` 是可以直接替换 `JsonOutputParser` 的版本
"""

import json
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.outputs import Generation
from langchain_core.utils.json import parse_json_markdown

# 模型可能用来代替半角双引号的符号
_FANCY_QUOTES = "“”„‟＂"
# 结构位置上要换成半角的标点
_STRUCTURAL = {"，": ",", "：": ":", "［": "[", "］": "]", "｛": "{", "｝": "}"}
# 判断全角引号是否在结束一个字符串：它后面（跳过空白）紧跟的是这些符号之一，或者文本结束
_AFTER_STRING = set(",:]}，：］｝")


def _next_non_space(text: str, start: int) -> str:
    """返回 start 之后第一个非空白字符，没有时返回空串"""
    for ch in text[start:]:
        if not ch.isspace():
            return ch
    return ""


def normalize_json_punctuation(text: str) -> str:
    """把 JSON 结构位置上的全角引号和标点换成半角，字符串内容保持不变"""
    out: list[str] = []
    closer: str | None = (
        None  # 当前字符串的结束符：'"' 或 'fancy'；None 表示不在字符串里
    )
    i = 0
    while i < len(text):
        ch = text[i]
        if closer is None:
            if ch == '"':
                closer = '"'
                out.append('"')
            elif ch in _FANCY_QUOTES:
                closer = "fancy"
                out.append('"')
            else:
                out.append(_STRUCTURAL.get(ch, ch))
        elif closer == '"':
            out.append(ch)
            if ch == "\\" and i + 1 < len(text):
                # 转义序列整体原样复制，避免把 \" 误当成结束符
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                closer = None
        else:
            # 由全角引号开始的字符串：后面紧跟结构符号的引号才是结束符
            if (ch in _FANCY_QUOTES or ch == '"') and (
                _next_non_space(text, i + 1) in _AFTER_STRING
                or not _next_non_space(text, i + 1)
            ):
                closer = None
                out.append('"')
            elif ch == '"':
                out.append('\\"')
            elif ch == "\\" and i + 1 < len(text):
                out.append(ch + text[i + 1])
                i += 1
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def parse_llm_json(text: str) -> Any:
    """解析 LLM 输出的 JSON（允许 markdown 代码块），失败时修复全角标点后再试一次"""
    try:
        return parse_json_markdown(text)
    except json.JSONDecodeError:
        repaired = normalize_json_punctuation(text)
        if repaired == text:
            raise
        return parse_json_markdown(repaired)


def as_str_list(output: Any) -> list[str]:
    """校验“只输出 JSON 数组”的结果：必须是列表，只保留非空字符串（原样，不改内容）"""
    if not isinstance(output, list):
        raise ValueError(f"期望 JSON 数组，实际是 {type(output).__name__}")
    return [item for item in output if isinstance(item, str) and item.strip()]


class LenientJsonOutputParser(JsonOutputParser):
    """先按 JsonOutputParser 的方式解析，失败时修复全角标点后重试"""

    def parse_result(self, result: list[Generation], *, partial: bool = False) -> Any:
        """非流式解析加一层全角标点修复；流式的部分结果仍走原逻辑"""
        if partial:
            return super().parse_result(result, partial=partial)
        text = result[0].text.strip()
        try:
            return parse_llm_json(text)
        except json.JSONDecodeError as e:
            msg = f"Invalid json output: {text}"
            raise OutputParserException(msg, llm_output=text) from e
