---
name: crm-customer-evidence
description: 从CRM CRM 当前活动只读快照中检索客户、产品、报价、合同、采购、全历史与动态经营事实；负责先拆分问题、再选择正确工具，并区分零命中、未验证口径、权限限制、参数错误和连接故障。
---

# CRM CRM 全域事实查询与路由

## 先拆分问题，再调用数据

每个问题先拆成：
1. **对象**：客户、产品、规格、报价、合同、采购、供应商、业务员账号或品类；
2. **时间**：明确起止日期、年度、季度、月份或全部历史；
3. **指标**：记录数、订单数、数量、金额、单价、首次/最近日期或 Top-N；
4. **过滤条件**：客户、供应商、产品货号、名称、品类、币种、单位；
5. **覆盖要求**：是否必须翻页到完整、是否要求排名、是否允许未解析产品关系。

禁止用连续尝试内部数字 ID 的方式代替问题拆分和检索。禁止因为某个工具不可见、报错或返回空内容，就宣称 CRM 没有数据。

## 工具路由

- **系统与能力自检**：先调用 `get_database_status`，确认当前快照与能力状态；实际可用能力以当前工具列表为准。
- **名称或货号查档**：客户用 `find_customer(name=...)`；产品用 `find_product(name=...)`；规格用 `find_product_specifications(specification=...)`。
- **明确单据查询**：使用报价、合同、采购对应的标准工具；年度参数必须显式传入，不依赖隐式默认。
- **全部期间或逐行追溯**：使用 `query_business_history`。客户实购用 `kind=purchase`、`released_only=true`；日期为采购单日期；按 `next_after_line_id` 翻页直到 `has_more=false`。
- **跨时间、客户、产品、供应商或 Top-N 分析**：首次先调用 `describe_dynamic_analysis`，再把问题编译为数据集、维度、指标、过滤器、排序和上限，调用 `run_dynamic_analysis`。全年问题使用明确日期过滤，例如 `purchase_date >= 2026-01-01` 且 `< 2027-01-01`。
- **固定季度分析工具**：只能用于回执声明的 `approved_periods`。其他年度或季度不得硬套固定季度工具，改走全历史或动态分析。
- **产品语义与图文知识**：在 CRM 产品身份已核实时，再交给 Product RAG；宽泛语义查询使用 `search_products(request={semantic_query: ...})`。

## 回执判定

- `zero_hit=true`：当前筛选在当前快照中真实零命中；只说明该筛选范围，不扩大为“从未发生”。
- `PERIOD_NOT_APPROVED`：固定报表口径未验收；改走 `query_business_history` 或 `run_dynamic_analysis`，不是零数据。
- `INVALID_ARGUMENTS`：参数或 schema 错误；按当前工具 schema 修正后重试一次，不改用逐 ID 枚举。
- `ID_UNRESOLVED`：使用正整数 ID，或同一 MCP 会话返回的别名；不是零数据。
- `RELATIONSHIP_UNVERIFIED`：关系尚未核验；保留缺口，不用名称或相似货号强行拼接。
- `403 / ROLE_POLICY / 工具不可见`：当前电脑绑定身份受限；明确说明权限限制，不宣称无数据。
- `QUERY_UNAVAILABLE / 连接失败`：属于系统故障；停止业务结论并报告故障。

## 业务口径守则

1. 实际下单使用已下发采购，日期基准为采购单日期。
2. 金额按币种隔离，数量按单位隔离，不跨组相加或排名。
3. 分页必须完整；Top-N 必须确认 `has_more_groups=false` 或当前上限足以覆盖目标。
4. 空值是未知，不是零；未解析关系不得当作未采购。
5. 历史采购价只标注为历史参考，不作为当前有效报价。
6. 输出携带快照、请求期间、覆盖限制、warnings 与错误码；事实、推断和建议分开。
