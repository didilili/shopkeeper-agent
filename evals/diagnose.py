"""
失败归因的编排：变异匹配、结构差异、干预实验

纯函数在 evals/mutations.py（变异）、evals/sql_diff.py（结构差异）和 evals/scoring.py（infer_stage）里，
本模块负责需要数据库或 LLM 的部分：

1. 错误类型（错成什么样）：执行标准 SQL 的各个变异，看模型结果等于哪一个（不调用 LLM）
2. 结构差异：变异都不匹配时给人工判断的线索（不连库）
3. 出错环节（错在哪一环）：干预实验，只对答错的作答做，需要额外调用 LLM（runner 的 --diagnose）
   - 对照：用原来的上下文、绕过 LLM 缓存重新生成一次。答对说明这次失败不稳定（换个采样就对），
     改上下文后答对也不能归功于上下文，不归因到具体环节
   - 理想上下文：标准 SQL 用到的表（全部字段）+ 题目标注的指标，加上原来命中的术语和示例，重新生成
   - 不过滤：直接用合并节点的输出（召回到的全部候选），跳过过滤节点，重新生成
   三次的对错组合推断出错环节，见 evals/scoring.py 的 infer_stage。
   对照组要临时关掉全局 LLM 缓存，所以干预实验必须在全部答题结束后串行执行

执行 SQL 的函数由调用方传入（evals/runner.py 的 execute），避免与 runner 循环导入。
也可以单独运行，给已有的评测结果补上错误类型和结构差异（不调用 LLM）：
    uv run python -m evals.diagnose evals/results/glm-5.3-flash/evalfix
"""

import argparse
import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from langchain_core.globals import get_llm_cache, set_llm_cache

from evals.compare import results_equal
from evals.dataset import (
    DEFAULT_DATASET,
    MULTITURN_DATASET,
    load_dataset,
    tables_in_sql,
)
from evals.mutations import Mutant, classify_error, generate_mutants
from evals.sql_diff import diff_facts

# execute(sql, today) -> 结果行
Execute = Callable[[str, str | None], Awaitable[list[dict]]]
# (变异, 执行结果) 列表，以及本题错误写法的执行结果；执行失败的记为 None
MutantRows = tuple[list[tuple[Mutant, list[dict] | None]], list[dict] | None]


async def _try(execute: Execute, sql: str, today: str | None) -> list[dict] | None:
    """执行一条 SQL，失败时返回 None（变异偶尔会生成数据库不接受的写法）"""
    try:
        return await execute(sql, today)
    except Exception:
        return None


async def mutant_rows(turn: dict, today: str | None, execute: Execute) -> MutantRows:
    """执行标准 SQL 的全部变异和本题的错误写法"""
    rows = [
        (m, await _try(execute, m.sql, today))
        for m in generate_mutants(turn["gold_sql"])
    ]
    trap = (
        await _try(execute, turn["trap_sql"], today) if turn.get("trap_sql") else None
    )
    return rows, trap


async def error_type(
    turn: dict,
    category: str,
    today: str | None,
    pred_rows: list[dict],
    gold_rows: list[dict],
    execute: Execute,
    cache: dict,
    key,
) -> str | None:
    """答错时按变异匹配归类；同一轮的变异结果按 key 缓存（原问法和换问法共用）"""
    if key not in cache:
        cache[key] = await mutant_rows(turn, today, execute)
    rows, trap = cache[key]
    return classify_error(
        pred_rows,
        gold_rows,
        rows,
        trap,
        bool(turn.get("order_matters")),
        results_equal,
        trap_label=f"本题陷阱（{category}）",
    )


def explain(pred_sql: str | None, gold_sql: str) -> list[str]:
    """结构差异事实；没有 SQL 时为空"""
    return diff_facts(pred_sql, gold_sql) if pred_sql else []


# ---------------------------------------------------------------------------
# 干预实验：需要问数图的节点和元数据仓储，相关导入放在函数里，纯离线诊断时不加载
# ---------------------------------------------------------------------------

_generation_graph = None


def generation_graph():
    """只含“生成 → 校验 ↔ 修正”的小图，与单轮图用同一组节点函数"""
    global _generation_graph
    if _generation_graph is None:
        from langgraph.constants import END, START
        from langgraph.graph import StateGraph

        from app.agent.context import DataAgentContext
        from app.agent.nodes.correct_sql import correct_sql
        from app.agent.nodes.generate_sql import generate_sql
        from app.agent.nodes.validate_sql import validate_sql
        from app.agent.state import DataAgentState

        builder = StateGraph(
            state_schema=DataAgentState, context_schema=DataAgentContext
        )
        builder.add_node("generate_sql", generate_sql)
        builder.add_node("validate_sql", validate_sql)
        builder.add_node("correct_sql", correct_sql)
        builder.add_edge(START, "generate_sql")
        builder.add_edge("generate_sql", "validate_sql")
        builder.add_conditional_edges(
            "validate_sql",
            lambda state: END if state["error"] is None else "correct_sql",
            {END: END, "correct_sql": "correct_sql"},
        )
        builder.add_edge("correct_sql", "validate_sql")
        _generation_graph = builder.compile(checkpointer=False)
    return _generation_graph


async def oracle_context(gold_sql: str, expect: dict, meta_repo) -> dict:
    """理想上下文：标准 SQL 用到的表（事实表在前、全部字段）和题目标注的指标"""
    from app.agent.nodes.merge_retrieved_info import to_metric_state, to_table_state

    roles = await meta_repo.get_table_roles()
    tables = sorted(tables_in_sql(gold_sql), key=lambda t: (roles.get(t) != "fact", t))
    table_infos = []
    for table in tables:
        info = await meta_repo.get_table_info_by_id(table)
        if info:
            columns = await meta_repo.get_column_infos_by_table_id(table)
            table_infos.append(to_table_state(info, columns))
    metric_infos = []
    for name in expect.get("metrics") or []:
        metric = await meta_repo.get_metric_info_by_id(name)
        if metric:
            metric_infos.append(to_metric_state(metric))
    return {"table_infos": table_infos, "metric_infos": metric_infos}


@contextmanager
def without_llm_cache() -> Iterator[None]:
    """临时关掉全局 LLM 缓存，拿到同一提示词的新采样；只能在没有其他并发调用时使用"""
    cache = get_llm_cache()
    set_llm_cache(None)
    try:
        yield
    finally:
        set_llm_cache(cache)


async def regenerate(base_state: dict, context: dict) -> str | None:
    """从生成节点开始重新跑一遍，返回最后一版 SQL（修正次数用完抛异常时也取最后一版）"""
    sql = None
    try:
        async for update in generation_graph().astream(
            base_state, context=context, stream_mode="updates"
        ):
            for node_update in update.values():
                if isinstance(node_update, dict) and node_update.get("sql"):
                    sql = node_update["sql"]
    except Exception:
        pass
    return sql


async def intervene(
    question: str,
    today: str,
    outputs: dict[str, dict],
    turn: dict,
    gold_rows: list[dict],
    context: dict,
    execute: Execute,
) -> dict | None:
    """
    对一次答错的作答做干预实验：对照（原上下文、不用缓存）、理想上下文、不过滤各重新生成一次

    问数图没有跑到生成节点之前（缺少合并、过滤或日期上下文）时无法干预，返回 None
    """
    merged = outputs.get("merge_retrieved_info") or {}
    extra = outputs.get("add_extra_context") or {}
    tables = outputs.get("filter_table") or {}
    metrics = outputs.get("filter_metric") or {}
    if not merged or not extra or not tables or not metrics:
        return None
    knowledge = outputs.get("recall_knowledge") or {}
    base = {
        "query": question,
        "today": today,
        "term_infos": knowledge.get("term_infos", []),
        "example_infos": knowledge.get("example_infos", []),
        "date_info": extra["date_info"],
        "db_info": extra["db_info"],
        "correct_attempts": 0,
    }
    order = bool(turn.get("order_matters"))

    async def attempt(ctx: dict) -> dict:
        sql = await regenerate({**base, **ctx}, context)
        rows = await _try(execute, sql, today) if sql else None
        return {
            "sql": sql,
            "passed": rows is not None and results_equal(rows, gold_rows, order),
        }

    with without_llm_cache():
        control = await attempt(
            {
                "table_infos": tables["table_infos"],
                "metric_infos": metrics["metric_infos"],
            }
        )
    oracle = await attempt(
        await oracle_context(
            turn["gold_sql"], turn.get("expect") or {}, context["meta_mysql_repository"]
        )
    )
    unfiltered = await attempt(
        {"table_infos": merged["table_infos"], "metric_infos": merged["metric_infos"]}
    )
    return {"control": control, "oracle": oracle, "unfiltered": unfiltered}


# ---------------------------------------------------------------------------
# 命令行：给已有的评测结果补上错误类型和结构差异
# ---------------------------------------------------------------------------


async def rediagnose(run_dir: Path, dataset: Path | None) -> list[dict]:
    """读取 results.jsonl，对答错且有 SQL 的作答重新做变异匹配和结构差异"""
    from app.clients.mysql_client_manager import dw_mysql_client_manager
    from evals.runner import execute

    rows = [
        json.loads(line)
        for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    multiturn = any("turn" in r for r in rows)
    items = {
        i["id"]: i
        for i in load_dataset(
            dataset or (MULTITURN_DATASET if multiturn else DEFAULT_DATASET)
        )
    }
    cache: dict = {}
    report = []
    dw_mysql_client_manager.init()
    try:
        for r in rows:
            if r["passed"] or not r.get("sql"):
                continue
            item = items[r["case_id"]]
            t = (r.get("turn") or 1) - 1
            turn = item["turns"][t]
            today = item.get("today")
            gold = await execute(turn["gold_sql"], today)
            pred = await _try(execute, r["sql"], today)
            kind = (
                await error_type(
                    turn,
                    item["category"],
                    today,
                    pred,
                    gold,
                    execute,
                    cache,
                    (item["id"], t),
                )
                if pred is not None
                else None
            )
            report.append(
                {
                    "case": f"{r['case_id']}#{r.get('turn') or r['variant']}",
                    "stage": r.get("stage"),
                    "error_type": kind,
                    "diff_facts": explain(r["sql"], turn["gold_sql"]),
                }
            )
    finally:
        await dw_mysql_client_manager.close()
    return report


def main():
    parser = argparse.ArgumentParser(
        description="给已有评测结果补上错误类型和结构差异（不调用 LLM）"
    )
    parser.add_argument("run_dir", type=Path, help="含 results.jsonl 的目录")
    parser.add_argument("-d", "--dataset", type=Path)
    args = parser.parse_args()
    report = asyncio.run(rediagnose(args.run_dir, args.dataset))
    for r in report:
        print(
            f"{r['case']:<32} 原归因 {r['stage']:<6} 错误类型：{r['error_type'] or '未匹配'}"
        )
        for fact in r["diff_facts"]:
            print(f"{'':<34}- {fact}")
    counts = Counter(r["error_type"] or "未匹配（见结构差异）" for r in report)
    print(f"\n共 {len(report)} 次可诊断的失败：{dict(counts.most_common())}")


if __name__ == "__main__":
    main()
