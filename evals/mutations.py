"""
失败归因：常见口径错误的“变异”

在标准 SQL 的语法树上注入一种典型错误（去掉已支付过滤、按下单日期筛选、用常住地代替收货地……），
得到一组“变异 SQL”。模型答错时，如果它的结果恰好等于某个变异的结果，就说明它犯的是这种错误。
思路借鉴软件测试里的变异测试（mutation testing），这里反过来用于诊断。

为什么不只看每道题自带的 trap_sql：评测里观察到，模型往往避开了题目专门设计的陷阱，
却在跨题目的通用维度（支付口径、日期角色）上出错，按题目类别统计会误导优化方向。

- generate_mutants：生成单个算子和两两组合的变异 SQL（去重，算子少的在前）
- classify_error：给定预测结果和各变异的执行结果，返回错误类型

本模块是纯函数，不依赖数据库和项目配置，方便单元测试；执行变异 SQL 由 evals/diagnose.py 负责
"""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations

import sqlglot
from sqlglot import exp

DIALECT = "mysql"


@dataclass(frozen=True)
class Mutant:
    """一条变异 SQL：ops 是用到的算子名，label 是对应的错误类型"""

    ops: tuple[str, ...]
    label: str
    sql: str


def _remove_predicate(node: exp.Expression) -> bool:
    """从 AND 链或 WHERE 里删掉一个条件；条件单独构成 JOIN ON 时不删（会变成笛卡尔积）"""
    while isinstance(node.parent, exp.Paren):
        node = node.parent
    parent = node.parent
    if isinstance(parent, exp.And):
        other = parent.right if parent.left is node else parent.left
        parent.replace(other)
        return True
    if isinstance(parent, exp.Where):
        parent.pop()
        return True
    return False


def _is_paid_filter(node: exp.Expression) -> bool:
    """是否是 xxx.pay_time IS NOT NULL"""
    return (
        isinstance(node, exp.Not)
        and isinstance(node.this, exp.Is)
        and isinstance(node.this.this, exp.Column)
        and node.this.this.name.lower() == "pay_time"
        and isinstance(node.this.expression, exp.Null)
    )


def _aliases(select: exp.Select) -> dict[str, str]:
    """同一层 SELECT 里直接出现的物理表：别名（没有别名时是表名）-> 表名"""
    return {
        t.alias_or_name: t.name
        for t in select.find_all(exp.Table)
        if t.find_ancestor(exp.Select) is select
    }


def _alias_of(aliases: dict[str, str], table: str) -> str | None:
    """在别名表里找某张物理表的别名"""
    return next((a for a, t in aliases.items() if t == table), None)


def _drop_paid_filter(tree: exp.Expression) -> bool:
    """漏了已支付过滤：删掉 pay_time IS NOT NULL"""
    targets = [n for n in tree.find_all(exp.Not) if _is_paid_filter(n)]
    return any([_remove_predicate(n) for n in targets])


def _order_date_role(tree: exp.Expression) -> bool:
    """日期角色：时间筛选和分组改用下单日期 / 下单时间（已支付过滤保留）"""
    changed = False
    for col in list(tree.find_all(exp.Column)):
        name = col.name.lower()
        if name == "pay_date_id":
            col.set("this", exp.to_identifier("order_date_id"))
            changed = True
        elif name == "pay_time" and not isinstance(col.parent, exp.Is):
            col.set("this", exp.to_identifier("order_time"))
            changed = True
    return changed


def _any_refund_status(tree: exp.Expression) -> bool:
    """退款不限状态：删掉 refund_status = '退款成功' 这类条件"""
    targets = [
        n
        for n in tree.find_all(exp.EQ)
        if any(
            isinstance(side, exp.Column) and side.name.lower() == "refund_status"
            for side in (n.left, n.right)
        )
    ]
    return any([_remove_predicate(n) for n in targets])


def _count_without_distinct(tree: exp.Expression) -> bool:
    """去重计数写成普通计数：COUNT(DISTINCT x) -> COUNT(x)"""
    changed = False
    for count in list(tree.find_all(exp.Count)):
        distinct = count.this
        if isinstance(distinct, exp.Distinct) and len(distinct.expressions) == 1:
            count.set("this", distinct.expressions[0].copy())
            changed = True
    return changed


# 明细字段 -> 订单头上对应的整单字段：对订单头字段求和会按明细行数重复计算
_HEADER_FIELDS = {"pay_amount": "order_amount", "quantity": "item_quantity"}


def _header_fanout(tree: exp.Expression) -> bool:
    """订单头扇出：订单头关联明细后，对订单头的整单金额 / 件数求和"""
    changed = False
    for select in list(tree.find_all(exp.Select)):
        aliases = _aliases(select)
        item, order = (
            _alias_of(aliases, "fact_order_item"),
            _alias_of(aliases, "fact_order"),
        )
        if not item or not order:
            continue
        for agg in list(select.find_all(exp.Sum)):
            col = agg.this
            if (
                isinstance(col, exp.Column)
                and col.table in (item, "")
                and col.name.lower() in _HEADER_FIELDS
                and agg.find_ancestor(exp.Select) is select
            ):
                agg.set(
                    "this", exp.column(_HEADER_FIELDS[col.name.lower()], table=order)
                )
                changed = True
    return changed


def _region_by_residence(tree: exp.Expression) -> bool:
    """地区角色：本该按收货地，用了用户常住地（经 dim_user.region_id 关联 dim_region）"""
    changed = False
    for select in list(tree.find_all(exp.Select)):
        aliases = _aliases(select)
        for join in list(select.args.get("joins") or []):
            on = join.args.get("on")
            if on is None:
                continue
            for eq in list(on.find_all(exp.EQ)):
                receiver = next(
                    (
                        s
                        for s in (eq.left, eq.right)
                        if isinstance(s, exp.Column)
                        and s.name.lower() == "receiver_region_id"
                    ),
                    None,
                )
                if receiver is None:
                    continue
                user = _alias_of(aliases, "dim_user")
                if user is None:
                    # 没有关联用户表时补一个，经订单的 user_id 找到用户
                    user = "_mut_u"
                    order = receiver.table or _alias_of(aliases, "fact_order") or ""
                    joins = list(select.args["joins"])
                    joins.insert(
                        joins.index(join),
                        exp.Join(
                            this=exp.table_("dim_user", alias=user),
                            on=exp.EQ(
                                this=exp.column("user_id", table=order),
                                expression=exp.column("user_id", table=user),
                            ),
                        ),
                    )
                    # 重新 set 一次，让新插入的 JOIN 挂上父节点
                    select.set("joins", joins)
                    aliases[user] = "dim_user"
                receiver.replace(exp.column("region_id", table=user))
                changed = True
    return changed


def _region_by_receiver(tree: exp.Expression) -> bool:
    """地区角色：本该按用户常住地，用了订单收货地"""
    changed = False
    for select in list(tree.find_all(exp.Select)):
        aliases = _aliases(select)
        order = _alias_of(aliases, "fact_order")
        user = _alias_of(aliases, "dim_user")
        region = _alias_of(aliases, "dim_region")
        if not (order and user and region):
            continue
        for eq in list(select.find_all(exp.EQ)):
            sides = (eq.left, eq.right)
            if all(isinstance(s, exp.Column) for s in sides) and {
                (s.table, s.name.lower()) for s in sides
            } == {(user, "region_id"), (region, "region_id")}:
                user_side = next(s for s in sides if s.table == user)
                user_side.replace(exp.column("receiver_region_id", table=order))
                changed = True
    return changed


# 算子名 -> (改写函数, 错误类型)。改写函数在传入的语法树上原地修改，返回是否改动
OPERATORS: dict[str, tuple[Callable[[exp.Expression], bool], str]] = {
    "paid_filter": (_drop_paid_filter, "漏了已支付过滤"),
    "order_date": (_order_date_role, "日期角色：按下单日期筛选"),
    "refund_status": (_any_refund_status, "退款不限状态"),
    "count_distinct": (_count_without_distinct, "去重计数写成普通计数"),
    "header_fanout": (_header_fanout, "订单头金额 / 件数扇出"),
    "region_residence": (_region_by_residence, "地区角色：用了常住地"),
    "region_receiver": (_region_by_receiver, "地区角色：用了收货地"),
}
# 常见的组合有专门的名字
COMBO_LABELS = {
    frozenset({"paid_filter", "order_date"}): "下单口径（不限已支付、按下单日期）",
}


def _label(ops: tuple[str, ...]) -> str:
    """一组算子对应的错误类型"""
    return COMBO_LABELS.get(frozenset(ops)) or " + ".join(OPERATORS[o][1] for o in ops)


def generate_mutants(gold_sql: str, max_ops: int = 2) -> list[Mutant]:
    """生成单个算子和最多 max_ops 个算子组合的变异 SQL；解析失败时返回空列表"""
    try:
        base = sqlglot.parse_one(gold_sql, read=DIALECT)
    except sqlglot.errors.ParseError:
        return []
    original = base.sql(dialect=DIALECT)
    applicable = [n for n, (op, _) in OPERATORS.items() if op(base.copy())]
    mutants: dict[str, Mutant] = {}
    for size in range(1, max_ops + 1):
        for ops in combinations(applicable, size):
            tree = base.copy()
            # 组合里每个算子都必须真的改动了 SQL，否则就是更小组合的重复
            if not all(OPERATORS[o][0](tree) for o in ops):
                continue
            sql = tree.sql(dialect=DIALECT)
            if sql != original and sql not in mutants:
                mutants[sql] = Mutant(ops, _label(ops), sql)
    return list(mutants.values())


def classify_error(
    pred_rows: list[dict],
    gold_rows: list[dict],
    mutant_rows: list[tuple[Mutant, list[dict] | None]],
    trap_rows: list[dict] | None,
    order_matters: bool,
    equal: Callable[[list[dict], list[dict], bool], bool],
    trap_label: str = "本题陷阱",
) -> str | None:
    """
    预测结果等于哪个变异的结果，就归为哪种错误；都不等时返回 None

    - 变异结果与标准答案相同（这份数据测不出这种错误）或执行失败（rows 为 None）时跳过
    - 同时匹配多个变异时取算子最少的；算子数相同的并列，用“／”连接
    - 通用变异都不匹配时再看本题自带的 trap_sql
    """
    matched = [
        m
        for m, rows in mutant_rows
        if rows is not None
        and not equal(rows, gold_rows, order_matters)
        and equal(pred_rows, rows, order_matters)
    ]
    if matched:
        fewest = min(len(m.ops) for m in matched)
        labels = dict.fromkeys(m.label for m in matched if len(m.ops) == fewest)
        return "／".join(labels)
    if (
        trap_rows is not None
        and not equal(trap_rows, gold_rows, order_matters)
        and equal(pred_rows, trap_rows, order_matters)
    ):
        return trap_label
    return None
