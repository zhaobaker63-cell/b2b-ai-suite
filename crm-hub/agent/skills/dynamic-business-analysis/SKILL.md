---
name: dynamic-business-analysis
description: 在CRM 当前活动只读历史快照上回答跨时间、客户、业务员、供应商、产品、品类、币种或单位的动态经营问题；用于年度、季度、月份、Top-N及固定报表未覆盖的分析。
---

# 动态业务分析工作台

## 必须使用的场景

- 用户询问“全年、某季度、某月、截至当前、历年趋势、Top-N、集中度、客户/产品/供应商分布”；
- 固定季度工具返回 `PERIOD_NOT_APPROVED`；
- 问题跨多个主体或指标，逐条标准查询会形成 ID 枚举或无法证明覆盖完整。

## 调用顺序

1. 调用 `get_database_status` 固定当前快照并查看能力状态。
2. 首次或字段不确定时调用 `describe_dynamic_analysis`。
3. 将问题拆成：数据集、维度、指标、过滤器、排序、上限。
4. 时间必须显式编译为 `purchase_date` 范围：开始日期用 `gte`，结束日期用 `lt`。不得依赖固定季度工具的默认 2026Q3。
5. 调用 `run_dynamic_analysis`，并复用同一 `task_id` 固定快照。
6. 检查 `errors`、`validation_status`、`snapshot_id`、`plan_hash`、`auto_added_dimensions`、`has_more_groups`、`zero_hit` 和 `warnings`。

## Top-N 与产品分析

- 全年 Top-N 优先按产品货号/名称/品类分组，根据用户明确指标排序。
- 数量指标必须保留 `quantity_unit`；金额指标必须保留 `currency`。
- `zero_hit=true` 仅表示当前筛选无匹配；不得改写成数据库为空。
- `has_more_groups=true` 时不得声称已覆盖完整 Top-N，应提高受控上限或收窄范围。
- 未解析产品关系必须保留在覆盖限制中，不把它们归为“其他产品”或“从未采购”。

## 错误与降级

- `PERIOD_NOT_APPROVED`：改用本工具的日期范围过滤。
- `INVALID_ARGUMENTS`：重新读取 schema/describe 结果后修正，不逐 ID 试探。
- 工具不可见或 403：报告当前部门身份限制，不输出零数据结论。
- 系统连接失败或 `QUERY_UNAVAILABLE`：停止分析，报告系统故障。

## 安全边界

不传 SQL、Python、表名、列名、文件路径或网络地址。只使用审核数据集、维度、指标和参数化过滤器。不得放宽只读、币种/单位隔离、角色权限及产品关系核验边界。
