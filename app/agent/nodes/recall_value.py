"""
字段取值召回节点

负责从字段值全文索引中召回候选取值
当用户问题里出现店铺名 类目名 地区名等业务值时，这一步可以帮助定位真实字段和值
实现路径和字段/指标召回不同：关键词扩展 -> Elasticsearch 全文检索 -> ValueInfo 去重
各检索词的 ES 查询并发执行
"""

import asyncio

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.keyword_expansion import EXPANSION_FAILED, expand_keywords
from app.agent.state import DataAgentState
from app.core.log import logger
from app.entities.value_info import ValueInfo


async def recall_value(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """召回和用户问题相关的字段取值"""

    writer = runtime.stream_writer
    step = "召回字段取值"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # query 用于让 LLM 生成字段值层面的检索词，keywords 来自上游通用关键词抽取
        query = state["query"]
        keywords = state["keywords"]
        # 字段取值更关注真实文本命中，因此这里走 Elasticsearch，而不是向量检索
        value_es_repository = runtime.context["value_es_repository"]

        # 用 LLM 把用户问法扩展成“可能出现在字段值里的词”
        # 例如“华北地区”可以补充出“华北”，避免 SQL 条件值和真实存储值不一致
        # 扩展失败（输出不是 JSON 数组）时降级为不扩展，只用原始关键词召回
        result = await expand_keywords("extend_keywords_for_value_recall", query, step)
        detail = EXPANSION_FAILED if result is None else None
        result = result or []

        # 通用关键词和字段值扩展词一起检索 ES，尽量提高真实取值召回率；
        # 保序去重，保证每次运行的检索顺序一致（set 的顺序不固定，会让提示词变化、评测不可复现）
        keywords = list(dict.fromkeys(keywords + result))

        # 各检索词互不依赖，并发查询 ES
        search_results: list[list[ValueInfo]] = await asyncio.gather(
            *(value_es_repository.search(keyword) for keyword in keywords)
        )

        # 用 ValueInfo.id 去重，避免多个关键词命中同一条字段值记录
        value_infos_map: dict[str, ValueInfo] = {}
        for current_value_infos in search_results:
            for current_value_info in current_value_infos:
                if current_value_info.id not in value_infos_map:
                    value_infos_map[current_value_info.id] = current_value_info

        # 写回 state 的是去重后的字段值实体，后续合并节点再决定如何组织上下文
        retrieved_value_infos: list[ValueInfo] = list(value_infos_map.values())
        logger.info(f"检索到字段取值：{list(value_infos_map.keys())}")
        writer(
            {"type": "progress", "step": step, "status": "success"}
            | ({"detail": detail} if detail else {})
        )
        return {"retrieved_value_infos": retrieved_value_infos}
    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
