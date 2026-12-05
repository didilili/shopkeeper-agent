"""
失败归因：模型 SQL 与标准 SQL 的结构差异

变异匹配（evals/mutations.py）解释不了的失败，用 sqlglot 比较两条 SQL 的结构，列出可读的差异事实，
例如“多了按 sku_name 分组”“时间筛选字段不同”“缺少已支付过滤”。这一层不下结论，只给人工判断提供线索：
同一个结果可以有很多种写法，结构不同不代表答错，所以只在答错时才计算。

本模块是纯函数，不依赖数据库和项目配置，方便单元测试
"""

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from app.core.sql_lint import current_time_functions

DIALECT = "mysql"
# 判断是否是时间字段：日期键、时间戳、注册日期等
_TIME_COLUMN = re.compile(r"(date|time)(_id)?$|^(year|month|quarter|day)$", re.I)
# 时间字段 -> 日期角色。同一角色的不同写法（pay_time 与 pay_date_id）不算差异
_TIME_ROLES = {
    "pay_time": "支付",
    "pay_date_id": "支付",
    "order_time": "下单",
    "order_date_id": "下单",
    "apply_date_id": "退款申请",
    "apply_time": "退款申请",
    "finish_time": "退款完成",
    "register_date": "注册",
}
# 日期时间字面量（'2025-01-01'、'2025-12-01 00:00:00'）：时间范围的写法因人而异，不算取值差异
_DATE_LITERAL = re.compile(r"^\d{4}-\d{2}(-\d{2})?( \d{2}:\d{2}(:\d{2})?)?$")


@dataclass
class SqlShape:
    """一条 SQL 的结构特征，只记录对口径有影响、且与写法风格无关的部分"""

    tables: set[str] = field(default_factory=set)
    time_columns: set[str] = field(default_factory=set)  # 出现在过滤条件里的时间字段
    paid_filter: bool = False  # 是否有 pay_time IS NOT NULL
    sum_columns: set[str] = field(default_factory=set)  # SUM / AVG 里的字段名
    distinct_counts: set[str] = field(default_factory=set)  # COUNT(DISTINCT x) 的 x
    plain_counts: set[str] = field(default_factory=set)  # COUNT(x) 的 x（不含 *）
    group_by: set[str] = field(default_factory=set)  # 分组字段名
    literals: set[str] = field(default_factory=set)  # 过滤条件里的字符串取值
    windows: set[str] = field(default_factory=set)  # 窗口函数名
    current_time: list[str] = field(default_factory=list)
    has_limit: bool = False


def _unqualified(node: exp.Expression) -> str:
    """去掉表别名后的 SQL 片段，让 o.user_id 与 fact_order.user_id 可以比较"""
    node = node.copy()
    for col in node.find_all(exp.Column):
        col.set("table", None)
    return node.sql(dialect=DIALECT)


def _is_paid_condition(node: exp.Expression) -> bool:
    """pay_time IS NOT NULL，或对 pay_time 做范围比较（范围条件本身隐含已支付）"""
    if isinstance(node, exp.Not) and isinstance(node.this, exp.Is):
        col = node.this.this
        return isinstance(col, exp.Column) and col.name.lower() == "pay_time"
    if isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)):
        return any(
            isinstance(c, exp.Column) and c.name.lower() == "pay_time"
            for c in (node.this, node.args.get("expression"))
        )
    return False


def _filters(tree: exp.Expression) -> list[exp.Expression]:
    """所有过滤条件所在的子树：WHERE、HAVING 和 JOIN ON"""
    nodes: list[exp.Expression] = [
        *tree.find_all(exp.Where),
        *tree.find_all(exp.Having),
    ]
    nodes += [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on")]
    return nodes


def sql_shape(sql: str) -> SqlShape | None:
    """提取一条 SQL 的结构特征；解析失败时返回 None"""
    try:
        tree = sqlglot.parse_one(sql, read=DIALECT)
    except sqlglot.errors.ParseError:
        return None
    shape = SqlShape()
    # CTE 和派生表的名字不是物理表
    derived = {c.alias for c in tree.find_all(exp.CTE)} | {
        s.alias for s in tree.find_all(exp.Subquery) if s.alias
    }
    shape.tables = {
        t.name for t in tree.find_all(exp.Table) if t.name and t.name not in derived
    }
    for node in _filters(tree):
        for col in node.find_all(exp.Column):
            name = col.name.lower()
            if _TIME_COLUMN.search(name) and not isinstance(col.parent, exp.Is):
                shape.time_columns.add(name)
        for lit in node.find_all(exp.Literal):
            # 只算直接与字段比较的取值（= / IN / LIKE），函数参数（日期格式串、INTERVAL）不算
            if (
                lit.is_string
                and isinstance(lit.parent, (exp.EQ, exp.NEQ, exp.In, exp.Like))
                and not _DATE_LITERAL.match(lit.this)
            ):
                shape.literals.add(lit.this)
        if any(_is_paid_condition(n) for n in node.walk()):
            shape.paid_filter = True
    for agg in tree.find_all(exp.Sum, exp.Avg):
        if isinstance(agg.this, exp.Column):
            shape.sum_columns.add(agg.this.name.lower())
    for count in tree.find_all(exp.Count):
        arg = count.this
        if isinstance(arg, exp.Distinct) and len(arg.expressions) == 1:
            if isinstance(arg.expressions[0], exp.Column):
                shape.distinct_counts.add(arg.expressions[0].name.lower())
        elif isinstance(arg, exp.Column):
            shape.plain_counts.add(arg.name.lower())
    for group in tree.find_all(exp.Group):
        for e in group.expressions:
            shape.group_by.add(
                e.name.lower() if isinstance(e, exp.Column) else _unqualified(e)
            )
    for window in tree.find_all(exp.Window):
        shape.windows.add(window.this.key.upper())
    shape.current_time = current_time_functions(sql)
    shape.has_limit = tree.find(exp.Limit) is not None
    return shape


def _fmt(items: set[str]) -> str:
    """集合按字母序拼接，保证输出稳定"""
    return "、".join(sorted(items))


def _roles(columns: set[str]) -> set[str]:
    """时间字段对应的日期角色；不认识的字段（如行为表的 date_id）按字段名本身算一个角色"""
    return {_TIME_ROLES.get(c, c) for c in columns}


def _fmt_roles(roles: set[str], columns: set[str]) -> str:
    """日期角色加上实际用到的字段，例如“下单（order_time）”"""
    if not roles:
        return "无"
    parts = []
    for role in sorted(roles):
        cols = sorted(c for c in columns if _TIME_ROLES.get(c, c) == role)
        parts.append(role if cols == [role] else f"{role}（{'、'.join(cols)}）")
    return "、".join(parts)


def diff_facts(pred_sql: str, gold_sql: str) -> list[str]:
    """列出模型 SQL 相对标准 SQL 的结构差异，每条是一句可读的事实"""
    pred, gold = sql_shape(pred_sql), sql_shape(gold_sql)
    if pred is None:
        return ["模型 SQL 无法解析"]
    if gold is None:
        return []
    facts: list[str] = []
    if gold.paid_filter and not pred.paid_filter:
        facts.append("缺少已支付过滤（pay_time IS NOT NULL）")
    if pred.paid_filter and not gold.paid_filter:
        facts.append("多了已支付过滤（pay_time IS NOT NULL）")
    pred_roles, gold_roles = _roles(pred.time_columns), _roles(gold.time_columns)
    if pred_roles != gold_roles:
        facts.append(
            f"时间筛选的日期角色不同：模型 {_fmt_roles(pred_roles, pred.time_columns)}，"
            f"标准 {_fmt_roles(gold_roles, gold.time_columns)}"
        )
    if missing := gold.tables - pred.tables:
        facts.append(f"少了表：{_fmt(missing)}")
    if extra := pred.tables - gold.tables:
        facts.append(f"多了表：{_fmt(extra)}")
    if pred.sum_columns != gold.sum_columns:
        facts.append(
            f"求和字段不同：模型 {_fmt(pred.sum_columns) or '无'}，"
            f"标准 {_fmt(gold.sum_columns) or '无'}"
        )
    if lost := gold.distinct_counts - pred.distinct_counts:
        facts.append(f"标准答案对 {_fmt(lost)} 去重计数，模型没有去重")
    if added := (pred.distinct_counts - gold.distinct_counts) & gold.plain_counts:
        facts.append(f"模型对 {_fmt(added)} 去重计数，标准答案没有去重")
    if extra := pred.group_by - gold.group_by:
        facts.append(f"多了分组：{_fmt(extra)}")
    if missing := gold.group_by - pred.group_by:
        facts.append(f"少了分组：{_fmt(missing)}")
    if missing := gold.literals - pred.literals:
        facts.append(f"少了取值条件：{_fmt(missing)}")
    if extra := pred.literals - gold.literals:
        facts.append(f"多了取值条件：{_fmt(extra)}")
    if pred.windows != gold.windows:
        facts.append(
            f"窗口函数不同：模型 {_fmt(pred.windows) or '无'}，"
            f"标准 {_fmt(gold.windows) or '无'}"
        )
    if pred.current_time:
        facts.append(f"使用了当前时间函数：{'、'.join(pred.current_time)}")
    if pred.has_limit and not gold.has_limit:
        facts.append("多了 LIMIT")
    return facts
