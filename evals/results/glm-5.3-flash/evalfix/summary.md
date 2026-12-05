# 评测报告 20261205-162834

- 答题方式：`agent`；评测集：`evals/datasets/traps.yaml`；题目数：100
- 配置：few-shot 示例 开；SQL 语义检查 开
- **准确率：92.0%**（92/100）
- 必过题失败：activity_01
- 平均 LLM 调用 6.05 次、19636.9 tokens、耗时 16.75 秒；最终 SQL 仍有语义检查提示的题 1 道

## 与基线比较

- 结论：**需人工确认**
- 比较范围：全部 100 次作答；准确率 91.0% → 92.0%
- 由对变错：funnel_04#question
- 由错变对：relative_time_02#paraphrase_1, relative_time_04#paraphrase_1
- 基线里就失败的必过题（仍未修复，不算退化）：activity_01
- 准确率没有超过阈值，但有作答由对变错：确认是改动的副作用还是噪声后，再决定是否用 --save-baseline 更新基线

## 分类别

| 类别 | 题数 | 通过 | 准确率 |
| --- | --- | --- | --- |
| activity | 10 | 8 | 80% |
| date_role | 10 | 10 | 100% |
| distinct | 10 | 10 | 100% |
| fanout | 10 | 8 | 80% |
| funnel | 10 | 8 | 80% |
| order_vs_pay | 10 | 10 | 100% |
| refund | 10 | 10 | 100% |
| region_role | 10 | 10 | 100% |
| relative_time | 10 | 9 | 90% |
| snowflake | 10 | 9 | 90% |

## 失败环节分布

| 环节 | 题数 |
| --- | --- |
| 结果不符 | 5 |
| 过滤误删 | 2 |
| 流程异常 | 1 |

## 失败明细

| 题目 | 问法 | 环节 | 说明 |
| --- | --- | --- | --- |
| fanout_04 | question | 结果不符 |  |
| fanout_04 | paraphrase_1 | 结果不符 |  |
| snowflake_03 | paraphrase_1 | 结果不符 |  |
| activity_01 | question | 过滤误删 | tables:fact_order |
| activity_01 | paraphrase_1 | 过滤误删 | tables:fact_order |
| relative_time_05 | paraphrase_1 | 流程异常 | OutputParserException: Invalid json output: [   “销售额”，   “销售额同比增长率”，   “同比增长率”，   “同比增速”，   “同比增幅”，   “销售收入”，   “销售金额”，  |
| funnel_03 | paraphrase_1 | 结果不符 |  |
| funnel_04 | question | 结果不符 |  |
