"""
SQL 语义检查测试

外键关系直接取自 conf/meta_config.yaml；用评测集验证：50 条标准 SQL 都不应被报，
扇出类陷阱的错误写法应被报出
"""

import pytest
import yaml

from app.core.sql_lint import current_time_functions, foreign_keys_from_refs, lint_sql
from evals.dataset import (
    ANALYTICS_DATASET,
    DEFAULT_DATASET,
    MULTITURN_DATASET,
    ROOT,
    load_dataset,
)


@pytest.fixture(scope="module")
def fks():
    config = yaml.safe_load(
        (ROOT / "conf" / "meta_config.yaml").read_text(encoding="utf-8")
    )
    refs = {
        f"{t['name']}.{c['name']}": c["ref"]
        for t in config["tables"]
        for c in t["columns"]
        if c.get("ref")
    }
    return foreign_keys_from_refs(refs)


@pytest.mark.parametrize(
    "dataset", [DEFAULT_DATASET, MULTITURN_DATASET, ANALYTICS_DATASET]
)
def test_no_false_positive_on_gold_sql(fks, dataset):
    # 全部评测集的标准 SQL 都不能被语义检查误报（误报会让模型去“修正”正确的 SQL）
    for item in load_dataset(dataset):
        for turn in item["turns"]:
            assert lint_sql(turn["gold_sql"], fks) == [], item["id"]


@pytest.mark.parametrize("qid", ["fanout_01", "fanout_02", "fanout_03", "fanout_04"])
def test_fanout_traps_detected(fks, qid):
    item = next(i for i in load_dataset(DEFAULT_DATASET) if i["id"] == qid)
    issues = lint_sql(item["turns"][0]["trap_sql"], fks)
    assert any("重复计算" in i and "fact_order_item" in i for i in issues)


def test_row_level_expression_is_not_fanout(fks):
    sql = """select sum(i.pay_amount - k.cost_price * i.quantity)
             from fact_order_item i join dim_sku k on i.sku_id = k.sku_id"""
    assert lint_sql(sql, fks) == []


def test_exists_subquery_is_not_fanout(fks):
    sql = """select sum(o.order_amount) from fact_order o
             where exists (select 1 from fact_order_item i where i.order_id = o.order_id)"""
    assert lint_sql(sql, fks) == []


def test_wrong_join_column_detected(fks):
    sql = """select count(*) from fact_order o
             join dim_region r on o.user_id = r.region_id"""
    assert any("不符合外键 ref" in i for i in lint_sql(sql, fks))


def test_role_playing_join_follows_ref(fks):
    sql = """select count(*) from fact_order o
             join dim_region r on o.receiver_region_id = r.region_id
             join dim_date d on o.pay_date_id = d.date_id"""
    assert lint_sql(sql, fks) == []


def test_sibling_foreign_keys_allowed(fks):
    # 退款和订单明细都通过 order_id 指向订单
    sql = """select count(*) from fact_refund r
             join fact_order_item i on r.order_id = i.order_id"""
    assert not any("不符合外键 ref" in i for i in lint_sql(sql, fks))


def test_unparseable_sql_is_ignored(fks):
    assert lint_sql("这不是 SQL", fks) == []


@pytest.mark.parametrize(
    "expr, expected",
    [
        ("CURDATE()", ["CURRENT_DATE"]),
        ("CURRENT_DATE", ["CURRENT_DATE"]),
        ("NOW()", ["NOW()"]),
        ("SYSDATE()", ["SYSDATE()"]),
        ("CURRENT_TIMESTAMP", ["CURRENT_TIMESTAMP()"]),
        ("DATE_SUB(CURDATE(), INTERVAL 1 MONTH)", ["CURRENT_DATE"]),
        ("YEAR(NOW())", ["NOW()"]),
        ("UNIX_TIMESTAMP()", ["UNIX_TIMESTAMP()"]),
        # 带参数的 UNIX_TIMESTAMP 只是日期转换，不取当前时间
        ("UNIX_TIMESTAMP('2025-12-31')", []),
        ("DATE('2025-12-31')", []),
    ],
)
def test_current_time_functions(expr, expected):
    found = current_time_functions(f"select {expr} from fact_order")
    assert [f.upper() for f in found] == [e.upper() for e in expected]


def test_current_time_is_reported(fks):
    # relative_time 换问法里真实出现过的写法：用数据库当前日期算“上个月”
    sql = """
    select count(order_id) from fact_order
    where pay_time is not null
      and pay_time >= date_format(current_date - interval 1 month, '%Y-%m-01')
      and pay_time < date_format(current_date, '%Y-%m-01')
    """
    issues = lint_sql(sql, fks)
    assert len(issues) == 1 and "当前时间" in issues[0]


def test_cte_is_not_a_physical_table(fks):
    # 同期群写法：CTE 与事实表按 user_id 关联，CTE 不是物理表，不应按外键 ref 检查
    sql = """
    with first_pay as (
      select user_id from fact_order where pay_time is not null
      group by user_id having min(pay_date_id) between 20250101 and 20250131
    )
    select count(distinct o.user_id) from fact_order o
    join first_pay f on o.user_id = f.user_id
    """
    assert lint_sql(sql, fks) == []
