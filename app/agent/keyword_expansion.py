"""
检索词扩展（三个 recall_* 节点共用）

让 LLM 把用户问题扩展成字段 / 指标 / 取值层面的检索词。扩展只是提高召回率的手段：
模型输出格式不对（修复全角标点后仍不是 JSON 数组）或调用失败时降级为“不扩展”，
只用上游抽取的关键词继续召回，而不是让整条问数流程中断
"""

from langchain_core.prompts import PromptTemplate

from app.agent.llm import llm
from app.core.json_repair import LenientJsonOutputParser, as_str_list
from app.core.log import logger
from app.prompt.prompt_loader import load_prompt

# 降级时附在节点 success 事件上的说明，前端在步骤节点的提示里展示
EXPANSION_FAILED = "检索词扩展失败，只用原始关键词召回"


async def expand_keywords(prompt_name: str, query: str, step: str) -> list[str] | None:
    """调用 LLM 扩展检索词；失败时返回 None，由节点只用原始关键词召回"""
    prompt = PromptTemplate(
        template=load_prompt(prompt_name), input_variables=["query"]
    )
    # LCEL 管道：填充提示词 -> 调用模型 -> 解析 JSON（容忍全角标点）
    chain = prompt | llm | LenientJsonOutputParser()
    try:
        return as_str_list(await chain.ainvoke({"query": query}))
    except Exception as e:
        logger.warning(f"{step}：{EXPANSION_FAILED}：{e}")
        return None
