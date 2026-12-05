"""失败归因的测试：变异算子、错误类型判定、结构差异事实"""

import pytest

from evals.compare import results_equal
from evals.dataset import DEFAULT_DATASET, MULTITURN_DATASET, load_dataset
from evals.mutations import Mutant, classify_error, generate_mutants
from evals.scoring import (
    CAUSE_FILTER,
    CAUSE_GENERATION,
    CAUSE_RECALL,
    CAUSE_UNSTABLE,
    STAGE_ERROR,
    UNMATCHED,
    CaseResult,
    failure_kind,
    infer_stage,
    render_markdown,
    summarize,
)
from evals.sql_diff import diff_facts

PAID_SALES = """
select sum(o.order_amount) as 销售额
from fact_order o
join dim_region r on o.receiver_region_id = r.region_id
where o.pay_time is not null
  and o.pay_date_id between 20250101 and 20251231
  and r.area = '华北'
"""


def _by_label(sql: str) -> dict[str, str]:
    return {m.label: m.sql for m in generate_mutants(sql)}


def test_paid_filter_and_date_role():
    mutants = _by_label(PAID_SALES)
    assert "pay_time IS NULL" not in mutants["漏了已支付过滤"]
    # 日期角色变异保留已支付过滤，只换筛选日期
    date_role = mutants["日期角色：按下单日期筛选"]
    assert "order_date_id" in date_role and "NOT o.pay_time IS NULL" in date_role
    # 两者组合有专门的名字
    combo = mutants["下单口径（不限已支付、按下单日期）"]
    assert "pay_time" not in combo and "order_date_id" in combo


def test_region_residence_adds_user_join():
    sql = _by_label(PAID_SALES)["地区角色：用了常住地"]
    assert "JOIN dim_user AS _mut_u ON o.user_id = _mut_u.user_id" in sql
    assert "_mut_u.region_id = r.region_id" in sql


def test_region_receiver():
    sql = """
    select count(distinct o.user_id) from fact_order o
    join dim_user u on o.user_id = u.user_id
    join dim_region r on u.region_id = r.region_id
    where o.pay_time is not null and r.area = '华东'
    """
    mutants = _by_label(sql)
    assert "o.receiver_region_id = r.region_id" in mutants["地区角色：用了收货地"]
    assert "COUNT(o.user_id)" in mutants["去重计数写成普通计数"]


def test_header_fanout_and_refund_status():
    sql = """
    select k.brand_name, sum(i.quantity), sum(i.pay_amount)
    from fact_order_item i join fact_order o on i.order_id = o.order_id
    join dim_sku k on i.sku_id = k.sku_id
    join fact_refund f on f.item_id = i.item_id
    where f.refund_status = '退款成功' and o.pay_time is not null
    group by k.brand_name
    """
    mutants = _by_label(sql)
    fanout = mutants["订单头金额 / 件数扇出"]
    assert "SUM(o.item_quantity)" in fanout and "SUM(o.order_amount)" in fanout
    assert "refund_status" not in mutants["退款不限状态"]


def test_unparseable_and_unaffected_sql():
    assert generate_mutants("select from where") == []
    # 没有任何算子适用的 SQL 不产生变异
    assert generate_mutants("select count(*) from dim_user") == []


@pytest.mark.parametrize("path", [DEFAULT_DATASET, MULTITURN_DATASET])
def test_every_gold_sql_mutates_cleanly(path):
    # 变异 SQL 必须能重新解析，且不等于原 SQL
    import sqlglot

    for item in load_dataset(path):
        for turn in item["turns"]:
            for m in generate_mutants(turn["gold_sql"]):
                sqlglot.parse_one(m.sql, read="mysql")
                assert m.sql.strip().lower() != turn["gold_sql"].strip().lower()


def _rows(v):
    return [{"x": v}]


def test_classify_error_picks_fewest_ops_and_skips_indistinguishable():
    single = Mutant(("paid_filter",), "漏了已支付过滤", "s1")
    combo = Mutant(("paid_filter", "order_date"), "下单口径", "s2")
    same_as_gold = Mutant(("count_distinct",), "去重计数写成普通计数", "s3")
    gold = _rows(1)
    mutant_rows = [(single, _rows(2)), (combo, _rows(2)), (same_as_gold, _rows(1))]
    assert (
        classify_error(_rows(2), gold, mutant_rows, None, False, results_equal)
        == "漏了已支付过滤"
    )
    # 预测等于标准答案的那个变异（数据测不出）时不归到它
    assert (
        classify_error(_rows(1), gold, mutant_rows, None, False, results_equal) is None
    )
    # 通用变异都不匹配时看本题错误写法
    assert (
        classify_error(_rows(9), gold, mutant_rows, _rows(9), False, results_equal)
        == "本题陷阱"
    )
    # 执行失败的变异跳过
    assert (
        classify_error(_rows(2), gold, [(single, None)], None, False, results_equal)
        is None
    )


def test_diff_facts_on_real_failure():
    # evalfix 里 fanout_04 换问法的真实失败：按下单时间统计、没有限定已支付
    pred = """
    SELECT s.brand_name AS 品牌, SUM(foi.quantity) AS 销量 FROM fact_order_item foi
    JOIN fact_order fo ON foi.order_id = fo.order_id JOIN dim_sku s ON foi.sku_id = s.sku_id
    WHERE fo.order_time >= '2025-01-01' AND fo.order_time < '2026-01-01'
    GROUP BY s.brand_name ORDER BY 销量 DESC
    """
    gold = """
    select k.brand_name as 品牌, sum(i.quantity) as 销量
    from fact_order_item i join fact_order o on i.order_id = o.order_id
    join dim_sku k on i.sku_id = k.sku_id
    where o.pay_time is not null and o.pay_date_id between 20250101 and 20251231
    group by k.brand_name
    """
    facts = diff_facts(pred, gold)
    assert facts == [
        "缺少已支付过滤（pay_time IS NOT NULL）",
        "时间筛选的日期角色不同：模型 下单（order_time），标准 支付（pay_date_id）",
    ]


def test_diff_facts_ignores_style_differences():
    a = "select count(distinct o.user_id) from fact_order o where o.pay_time >= '2025-01-01' and o.pay_time < '2025-02-01'"
    b = "select count(distinct user_id) from fact_order where pay_time is not null and pay_date_id between 20250101 and 20250131"
    # 别名、日期字面量写法、pay_time 范围与 pay_date_id 范围都不算差异
    assert diff_facts(a, b) == []
    assert diff_facts("select from", b) == ["模型 SQL 无法解析"]
    facts = diff_facts(b.replace("distinct user_id", "user_id"), b)
    assert facts == ["标准答案对 user_id 去重计数，模型没有去重"]


@pytest.mark.parametrize("path", [DEFAULT_DATASET, MULTITURN_DATASET])
def test_diff_facts_no_false_positive_on_gold(path):
    for item in load_dataset(path):
        for turn in item["turns"]:
            assert diff_facts(turn["gold_sql"], turn["gold_sql"]) == [], item["id"]


def test_infer_stage():
    # 原上下文重新采样就答对：失败是偶然的，不归因到具体环节
    assert infer_stage(True, True, control_passed=True) == CAUSE_UNSTABLE
    assert infer_stage(False, True) == CAUSE_GENERATION
    assert infer_stage(False, False) == CAUSE_GENERATION
    assert infer_stage(True, True) == CAUSE_FILTER
    assert infer_stage(True, False) == CAUSE_RECALL


def _failed(case_id, **kw):
    return CaseResult(
        case_id=case_id,
        category="c",
        difficulty="easy",
        must_pass=False,
        question="q",
        variant="question",
        passed=False,
        **kw,
    )


def test_failure_kind_and_report():
    results = [
        _failed("a", error_type="漏了已支付过滤", diff_facts=["缺少已支付过滤"]),
        _failed("b", error_type="漏了已支付过滤", diagnosed_stage=CAUSE_GENERATION),
        _failed("c", stage=STAGE_ERROR, error="OutputParserException"),
        _failed("d", diff_facts=["多了分组：sku_name"]),
    ]
    assert [failure_kind(r) for r in results] == [
        "漏了已支付过滤",
        "漏了已支付过滤",
        STAGE_ERROR,
        UNMATCHED,
    ]
    s = summarize(results)
    assert s["error_types"] == {"漏了已支付过滤": 2, STAGE_ERROR: 1, UNMATCHED: 1}
    assert s["diagnosed_stages"] == {CAUSE_GENERATION: 1}
    md = render_markdown(
        s, results, {"run_id": "x", "predictor": "agent", "dataset": "d"}
    )
    assert "## 按错误类型统计" in md and "## 干预实验推断的出错环节" in md
    assert "多了分组：sku_name" in md
