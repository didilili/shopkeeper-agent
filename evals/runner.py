"""
评测 runner：答题、打分、归因、与基线比较

用法：
    uv run python -m evals.runner                          # 问数 Agent 答全部题目
    uv run python -m evals.runner --paraphrases            # 同时用每题的其他问法再答一遍
    uv run python -m evals.runner --category fanout --ids fanout_01
    uv run python -m evals.runner --no-examples            # 关掉 few-shot 示例做消融对比
    uv run python -m evals.runner --llm-cache evals/.cache/llm.sqlite   # 录制 / 回放 LLM 调用
    uv run python -m evals.runner --baseline evals/baseline.json        # 与基线比较，退化时退出码为 1
    uv run python -m evals.runner --baseline evals/baseline.json --save-baseline
    uv run python -m evals.runner --predictor gold         # 直接用标准 SQL 作答，应为 100%
    uv run python -m evals.runner --predictor trap         # 直接用错误写法作答，应为 0%
    uv run python -m evals.runner --multiturn teacher      # 多轮题，历史用标准答案填充（默认用 multiturn.yaml）
    uv run python -m evals.runner --multiturn free         # 多轮题，整段对话用模型自己的历史
    uv run python -m evals.runner --diagnose               # 答错的题再做干预实验，推断错在召回、过滤还是生成

打分方式参照 Databricks Genie 的 benchmark：执行模型 SQL 与标准 SQL，用 evals/compare.py 比较结果集
归因参照 Uber QueryGPT：捕获问数图每个节点的输出，判断答错时是召回漏了、过滤删了，还是 SQL 写错了；
答错时还会做变异匹配（错成了哪种常见口径错误）和结构差异，--diagnose 时再做干预实验（evals/diagnose.py）
多轮评测（evals/multiturn.py）额外统计意图准确率、追问轮准确率和整段对话成功率
报告写到 evals/reports/<时间戳>/：results.jsonl 明细、summary.json 汇总、summary.md 可读报告
"""

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.globals import set_llm_cache
from sqlalchemy import text

from app.agent.graph import graph
from app.clients.embedding_client_manager import embedding_client_manager
from app.clients.es_client_manager import es_client_manager
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.conf.app_config import app_config
from app.core.sql_safety import ensure_readonly
from app.services.query_service import QueryService
from evals.compare import results_equal
from evals.dataset import DEFAULT_DATASET, MULTITURN_DATASET, ROOT, load_dataset
from evals.diagnose import error_type, explain, intervene
from evals.llm_cache import SQLiteLLMCache
from evals.scoring import (
    STAGE_PASS,
    CaseResult,
    attribute_failure,
    compare_with_baseline,
    infer_stage,
    missing_items,
    render_dialog_markdown,
    render_markdown,
    summarize,
    summarize_dialogs,
)

REPORT_DIR = ROOT / "evals" / "reports"


class UsageCallback(AsyncCallbackHandler):
    """统计一次问数中的 LLM 调用次数和 token 数"""

    def __init__(self):
        self.calls = 0
        self.tokens = 0

    async def on_chat_model_start(self, *args, **kwargs):
        self.calls += 1

    async def on_llm_start(self, *args, **kwargs):
        self.calls += 1

    async def on_llm_end(self, response, **kwargs):
        usage = (response.llm_output or {}).get("token_usage") or {}
        total = usage.get("total_tokens")
        if total is None:
            for generations in response.generations:
                for g in generations:
                    meta = (
                        getattr(getattr(g, "message", None), "usage_metadata", None)
                        or {}
                    )
                    total = (total or 0) + meta.get("total_tokens", 0)
        self.tokens += total or 0


async def run_agent(question: str, today: str) -> dict:
    """用问数图回答一个问题，返回最终 SQL 以及各节点的输出，供打分和归因使用"""
    outputs: dict[str, dict] = {}
    usage = UsageCallback()
    error = None
    started = time.perf_counter()
    async with (
        meta_mysql_client_manager.session_factory() as meta_session,
        dw_mysql_client_manager.session_factory() as dw_session,
    ):
        context = QueryService.from_sessions(meta_session, dw_session).build_context()
        try:
            async for mode, chunk in graph.astream(
                input={"query": question, "today": today},
                context=context,
                stream_mode=["updates", "custom"],
                config={"callbacks": [usage]},
            ):
                if mode == "updates":
                    for node, update in chunk.items():
                        if isinstance(update, dict):
                            outputs[node] = update
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
    # 校正后的 SQL 是最后一版；校正节点没有执行过时，用生成节点的 SQL
    sql = (outputs.get("correct_sql") or outputs.get("generate_sql") or {}).get("sql")
    return {
        "sql": sql,
        "error": error,
        "outputs": outputs,
        "llm_calls": usage.calls,
        "tokens": usage.tokens,
        "seconds": time.perf_counter() - started,
    }


def available_items(outputs: dict[str, dict]) -> tuple[dict, dict]:
    """从节点输出中整理召回阶段和过滤阶段拿到的表 / 指标 / 取值"""
    merge = outputs.get("merge_retrieved_info") or {}
    recalled = {
        "tables": {t["name"] for t in merge.get("table_infos", [])},
        "metrics": {m["name"] for m in merge.get("metric_infos", [])},
        "values": {
            str(v.value)
            for v in (outputs.get("recall_value") or {}).get(
                "retrieved_value_infos", []
            )
        },
    }
    filtered = {
        "tables": {
            t["name"]
            for t in (outputs.get("filter_table") or {}).get("table_infos", [])
        },
        "metrics": {
            m["name"]
            for m in (outputs.get("filter_metric") or {}).get("metric_infos", [])
        },
    }
    return recalled, filtered


def pinned_now(today: str) -> str:
    """评测时数据库的“当前时间”：题目“今天”的最后一秒，与标准 SQL 按整天筛选的口径一致"""
    return f"{today} 23:59:59"


async def execute(sql: str, today: str | None = None) -> list[dict]:
    """
    在数仓上执行一条只读 SQL

    传入 today 时，先把本会话的时间戳固定为那一天（SET TIMESTAMP），
    让模型 SQL 里的 CURDATE() / NOW() 等函数按题目的“今天”计算，
    否则分数会随跑评测的日期变化，同一份缓存在不同日期回放也会得到不同结果。
    SYSDATE() 不受 SET TIMESTAMP 影响，仍是真实时间
    """
    ensure_readonly(sql)
    async with dw_mysql_client_manager.session_factory() as session:
        if today:
            await session.execute(
                text("SET TIMESTAMP = UNIX_TIMESTAMP(:ts)"), {"ts": pinned_now(today)}
            )
        try:
            result = await session.execute(text(sql))
            return [dict(row) for row in result.mappings().fetchall()]
        finally:
            if today:
                # 连接会回到连接池，必须恢复，否则固定的时间会带到下一次查询
                await session.rollback()
                await session.execute(text("SET TIMESTAMP = DEFAULT"))


async def diagnose_answer(
    question: str, today: str, outputs: dict, turn: dict, gold_rows: list[dict]
) -> dict | None:
    """干预实验：新开一组会话，用理想上下文和不过滤的上下文分别重新生成一次"""
    async with (
        meta_mysql_client_manager.session_factory() as meta_session,
        dw_mysql_client_manager.session_factory() as dw_session,
    ):
        context = QueryService.from_sessions(meta_session, dw_session).build_context()
        return await intervene(
            question, today, outputs, turn, gold_rows, context, execute
        )


async def run_interventions(pending: list) -> None:
    """答题结束后逐个做干预实验，把结果和推断的环节写回 CaseResult"""
    for i, (result, question, today, outputs, turn, gold_rows) in enumerate(pending, 1):
        result.diagnosis = await diagnose_answer(
            question, today, outputs, turn, gold_rows
        )
        if result.diagnosis:
            d = result.diagnosis
            result.diagnosed_stage = infer_stage(
                d["oracle"]["passed"], d["unfiltered"]["passed"], d["control"]["passed"]
            )
        print(
            f"[干预 {i}/{len(pending)}] {result.case_id}#{result.variant} "
            f"{result.diagnosed_stage or '无法干预'}"
        )


async def attribute(
    result: CaseResult,
    item: dict,
    turn: dict,
    turn_index: int,
    today: str,
    pred_rows: list[dict] | None,
    gold_rows: list[dict],
    diag_cache: dict,
) -> None:
    """答错时补上错误类型（变异匹配）和结构差异事实，都不调用 LLM"""
    if result.passed or not result.sql:
        return
    if pred_rows is not None:
        result.error_type = await error_type(
            turn,
            item["category"],
            today,
            pred_rows,
            gold_rows,
            execute,
            diag_cache,
            (item["id"], turn_index),
        )
    result.diff_facts = explain(result.sql, turn["gold_sql"])


async def evaluate_case(
    item: dict,
    variant: str,
    question: str,
    predictor: str,
    gold_cache: dict,
    diag_cache: dict | None = None,
    pending: list | None = None,
) -> CaseResult:
    """
    答一道题并打分；答错时做变异匹配和结构差异

    传入 pending 时，答错的作答连同问数图各节点的输出一起记下来，答题全部结束后再串行做干预实验
    （干预的对照组要临时关掉全局 LLM 缓存，不能与其他题并发）
    """
    turn = item["turns"][0]
    result = CaseResult(
        case_id=item["id"],
        category=item["category"],
        difficulty=item["difficulty"],
        must_pass=bool(item.get("must_pass")),
        question=question,
        variant=variant,
    )
    today = item.get("today") or app_config.agent.today
    if item["id"] not in gold_cache:
        gold_cache[item["id"]] = await execute(turn["gold_sql"], today)
    gold_rows = gold_cache[item["id"]]

    if predictor == "agent":
        answer = await run_agent(question, today)
        result.sql, result.error = answer["sql"], answer["error"]
        result.llm_calls, result.tokens = answer["llm_calls"], answer["tokens"]
        result.seconds = round(answer["seconds"], 2)
        validate = answer["outputs"].get("validate_sql") or {}
        result.lint_issues = validate.get("lint_issues") or []
        result.correct_attempts = (answer["outputs"].get("correct_sql") or {}).get(
            "correct_attempts", 0
        )
        recalled, filtered = available_items(answer["outputs"])
        expect = turn.get("expect") or {}
        result.recall_missing = missing_items(expect, recalled)
        result.filter_missing = missing_items(
            {k: v for k, v in expect.items() if k != "values"}, filtered
        )
    else:
        result.sql = turn["gold_sql"] if predictor == "gold" else turn["trap_sql"]

    executable = False
    pred_rows = None
    if result.sql:
        try:
            pred_rows = await execute(result.sql, today)
            executable = True
            result.passed = results_equal(
                pred_rows, gold_rows, bool(turn.get("order_matters"))
            )
        except Exception as e:
            result.error = result.error or f"执行失败：{getattr(e, 'orig', None) or e}"

    await attribute(
        result, item, turn, 0, today, pred_rows, gold_rows, diag_cache or {}
    )
    if (
        pending is not None
        and predictor == "agent"
        and not result.passed
        and result.sql
    ):
        pending.append((result, question, today, answer["outputs"], turn, gold_rows))

    result.stage = (
        STAGE_PASS
        if result.passed
        else attribute_failure(
            error=result.error,
            sql=result.sql,
            recall_missing=result.recall_missing,
            filter_missing=result.filter_missing,
            sql_executable=executable,
        )
    )
    return result


def select_items(
    items: list[dict],
    ids: set[str] | None,
    category: str | None,
    multiturn: bool = False,
) -> list[dict]:
    """按 id 或类别筛选题目；单轮模式跳过多轮题（多轮题用 --multiturn 评测）"""
    selected = []
    for item in items:
        if ids and item["id"] not in ids:
            continue
        if category and item["category"] != category:
            continue
        if len(item["turns"]) > 1 and not multiturn:
            print(f"跳过多轮题 {item['id']}：请用 --multiturn teacher / free 评测")
            continue
        selected.append(item)
    return selected


async def run(args) -> int:
    multiturn = bool(args.multiturn)
    dataset = args.dataset or (MULTITURN_DATASET if multiturn else DEFAULT_DATASET)
    items = select_items(
        load_dataset(dataset),
        set(args.ids.split(",")) if args.ids else None,
        args.category,
        multiturn,
    )
    tasks = []
    if multiturn:
        # 多轮按整段对话调度；对话内部的各轮必须按顺序回答
        tasks = [(item, None, None) for item in items]
    else:
        for item in items:
            turn = item["turns"][0]
            tasks.append((item, "question", turn["question"]))
            if args.paraphrases:
                for i, p in enumerate(turn.get("paraphrases", []), start=1):
                    tasks.append((item, f"paraphrase_{i}", p))

    # 消融开关直接改运行时配置，节点每次执行都会读取
    app_config.knowledge.enable_examples = not args.no_examples
    app_config.agent.semantic_check = not args.no_semantic_check
    cache = None
    if args.llm_cache:
        cache = SQLiteLLMCache(Path(args.llm_cache))
        set_llm_cache(cache)

    dw_mysql_client_manager.init()
    if args.predictor == "agent":
        meta_mysql_client_manager.init()
        qdrant_client_manager.init()
        es_client_manager.init()
        embedding_client_manager.init()

    gold_cache: dict = {}
    # 变异 SQL 的执行结果按（题目, 轮次）缓存，原问法和换问法共用
    diag_cache: dict = {}
    # --diagnose 时记下答错的作答，答题全部结束后再做干预实验
    pending: list | None = [] if args.diagnose and not multiturn else None
    semaphore = asyncio.Semaphore(args.concurrency)
    done = 0

    async def worker(item, variant, question):
        nonlocal done
        async with semaphore:
            if multiturn:
                from evals.multiturn import evaluate_dialog

                turns = await evaluate_dialog(
                    item, args.predictor, args.multiturn, gold_cache, diag_cache
                )
                done += 1
                marks = " ".join("✓" if t.passed else f"✗{t.stage}" for t in turns)
                print(f"[{done}/{len(tasks)}] {item['id']} {marks}")
                return turns
            r = await evaluate_case(
                item,
                variant,
                question,
                args.predictor,
                gold_cache,
                diag_cache,
                pending,
            )
            done += 1
            print(
                f"[{done}/{len(tasks)}] {r.case_id}#{r.variant} {'✓' if r.passed else '✗ ' + r.stage}"
            )
            return [r]

    try:
        # 先串行算出所有标准答案，避免并发时重复执行；多轮题按（题目, 轮次）缓存
        for item in items:
            if multiturn:
                for t, turn in enumerate(item["turns"]):
                    gold_cache[(item["id"], t)] = await execute(
                        turn["gold_sql"], item.get("today") or app_config.agent.today
                    )
            else:
                gold_cache[item["id"]] = await execute(
                    item["turns"][0]["gold_sql"],
                    item.get("today") or app_config.agent.today,
                )
        results = [
            r for rs in await asyncio.gather(*(worker(*t) for t in tasks)) for r in rs
        ]
        if pending:
            await run_interventions(pending)
    finally:
        await dw_mysql_client_manager.close()
        if args.predictor == "agent":
            await meta_mysql_client_manager.close()
            await qdrant_client_manager.close()
            await es_client_manager.close()

    summary = summarize_dialogs(results) if multiturn else summarize(results)
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    meta = {
        "run_id": run_id,
        "predictor": args.predictor,
        "dataset": str(dataset.resolve().relative_to(ROOT)),
        "examples": app_config.knowledge.enable_examples,
        "semantic_check": app_config.agent.semantic_check,
        "llm_model": app_config.llm.model_name,
        "llm_thinking": app_config.llm.thinking,
        "diagnose": bool(args.diagnose),
    }
    if multiturn:
        meta["mode"] = args.multiturn
    if cache:
        meta["llm_cache"] = {"hits": cache.hits, "misses": cache.misses}

    regression = None
    baseline_path = Path(args.baseline) if args.baseline else None
    if baseline_path and baseline_path.exists() and not args.save_baseline:
        regression = compare_with_baseline(
            summary,
            json.loads(baseline_path.read_text(encoding="utf-8")),
            args.max_accuracy_drop,
        )

    out_dir = Path(args.out) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "results.jsonl").open("w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r.to_dict(), ensure_ascii=False, default=str) + "\n")
    (out_dir / "summary.json").write_text(
        json.dumps({"meta": meta, **summary}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    render = render_dialog_markdown if multiturn else render_markdown
    report = render(summary, results, meta, regression)
    (out_dir / "summary.md").write_text(report, encoding="utf-8")
    if args.save_baseline and baseline_path:
        baseline_path.write_text(
            json.dumps({"meta": meta, **summary}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"已保存基线：{baseline_path}")

    print("\n" + report)
    print(f"报告目录：{out_dir}")
    if regression:
        print(f"与基线比较：{regression.verdict}")
    # 只有“退化”以非 0 退出；“需人工确认”不阻断，但会在报告里列出由对变错的作答
    return 1 if regression and regression.regressed else 0


def main():
    parser = argparse.ArgumentParser(description="问数 Agent 评测 runner")
    parser.add_argument(
        "-d",
        "--dataset",
        type=Path,
        help="评测集，默认单轮用 traps.yaml、多轮用 multiturn.yaml",
    )
    parser.add_argument(
        "--predictor", choices=["agent", "gold", "trap"], default="agent"
    )
    parser.add_argument(
        "--multiturn",
        choices=["teacher", "free"],
        help="多轮评测：teacher 用标准答案作历史，free 用模型自己的历史",
    )
    parser.add_argument("--ids", help="只评测这些题，逗号分隔")
    parser.add_argument("--category", help="只评测某个类别")
    parser.add_argument(
        "--paraphrases", action="store_true", help="同时用每题的其他问法作答"
    )
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument(
        "--no-examples", action="store_true", help="关闭 few-shot 示例召回"
    )
    parser.add_argument(
        "--no-semantic-check", action="store_true", help="关闭 SQL 语义检查"
    )
    parser.add_argument("--llm-cache", help="LLM 调用缓存文件，用于录制 / 回放")
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="对答错的单轮作答做干预实验（理想上下文 / 不过滤各重新生成一次，额外调用 LLM）",
    )
    parser.add_argument("--baseline", help="基线 summary.json 路径")
    parser.add_argument(
        "--save-baseline", action="store_true", help="把本次结果保存为基线"
    )
    parser.add_argument("--max-accuracy-drop", type=float, default=0.02)
    parser.add_argument("--out", default=str(REPORT_DIR))
    sys.exit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
