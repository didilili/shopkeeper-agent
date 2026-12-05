"""
表信息过滤节点

负责在合并后的候选表结构中筛选出当前问题真正需要的表和字段
这里让大模型只返回“保留哪些表和字段”的选择结果，真正的结构裁剪仍由程序完成
"""

import yaml
from langchain_core.exceptions import OutputParserException
from langchain_core.prompts import PromptTemplate
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.llm import llm
from app.agent.nodes.recall_knowledge import format_terms
from app.agent.state import DataAgentState, TableInfoState
from app.core.json_repair import LenientJsonOutputParser
from app.core.log import logger
from app.prompt.prompt_loader import load_prompt


async def filter_table(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """根据用户问题裁剪候选表结构上下文"""

    writer = runtime.stream_writer
    step = "过滤表信息"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        query = state["query"]
        table_infos: list[TableInfoState] = state["table_infos"]

        # table_infos 是嵌套结构，转成 YAML 后更适合放进提示词，也保留中文字段说明
        prompt = PromptTemplate(
            template=load_prompt("filter_table_info"),
            input_variables=["query", "table_infos", "terms"],
        )
        # filter_table_info prompt 要求模型只输出 JSON 对象：表名 -> 字段名列表
        output_parser = LenientJsonOutputParser()
        # LCEL 管道：填充提示词 -> 调用模型 -> 解析 JSON（容忍全角标点）
        chain = prompt | llm | output_parser

        try:
            result = await chain.ainvoke(
                {
                    "query": query,
                    "terms": format_terms(state.get("term_infos", [])),
                    "table_infos": yaml.dump(
                        table_infos, allow_unicode=True, sort_keys=False
                    ),
                }
            )
            if not isinstance(result, dict):
                raise OutputParserException(f"期望 JSON 对象，实际是 {result!r}")
        except OutputParserException as e:
            # 过滤只是为了缩短上下文：输出格式不对时保留全部候选，让生成 SQL 照常进行
            logger.warning(f"{step}：输出格式不对，保留全部候选表：{e}")
            writer(
                {
                    "type": "progress",
                    "step": step,
                    "status": "success",
                    "detail": "过滤结果格式不对，保留全部候选表",
                }
            )
            return {"table_infos": table_infos}
        # 模型只负责选择，程序根据选择结果从原始 TableInfoState 中裁剪，避免模型重写复杂结构出错
        filtered_table_infos: list[TableInfoState] = []
        # 构造新的表结构而不是原地修改 state 里的对象，避免影响其他节点读到的数据
        for table_info in table_infos:
            if table_info["name"] in result:
                selected_columns = result[table_info["name"]] or []
                filtered_table_infos.append(
                    TableInfoState(
                        name=table_info["name"],
                        role=table_info["role"],
                        description=table_info["description"],
                        columns=[
                            column_info
                            for column_info in table_info["columns"]
                            if column_info["name"] in selected_columns
                        ],
                    )
                )

        logger.info(
            f"过滤后的表信息：{[filtered_table_info['name'] for filtered_table_info in filtered_table_infos]}"
        )
        writer({"type": "progress", "step": step, "status": "success"})
        return {"table_infos": filtered_table_infos}

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
