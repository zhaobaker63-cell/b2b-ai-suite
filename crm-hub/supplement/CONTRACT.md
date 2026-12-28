# M3 条目契约（与录入形式无关）

本文件定义"产品信息补充"模块接收的数据形状。任何录入通道（表格、表单、接口、对话）只要产出符合本契约的条目，
就能进入检索；通道本身不进模块。

契约实现以 `data_sources/workbook_intake.py`（当前通道的转换）与
`data_sources/knowledge.py`（校验）、`data_sources/storage.py`（落盘）为准，本文件与代码不一致时以代码为准并回改本文件。

## 一、条目（Entry）

一条补充信息 = **产品定位** + **内容** + **来源**。

```json
{
  "sku": "XX-KLH3",
  "source_id": "crm-local-products",
  "external_id": "456",
  "text": "白色无纺布不冲孔面，乳胶厚度偏软，久站有缓冲但支撑一般。",
  "evidence": "2026-11 客户 SPEND LESS 复购批次实样观察",
  "attributes": {
    "Function_Tags": ["缓震", "透气排湿"],
    "Scenario_Tags": ["长时间站立 / 工作"],
    "Performance_Attributes": { "Cushioning": 3, "Softness": 2 }
  },
  "offer": {
    "Factory_Name": "示例工厂",
    "Price": 6.9,
    "Currency": "CNY",
    "Unit": "双",
    "Price_Term": "散装含税含运费",
    "Verified_At": "2026-11-15",
    "MOQ": 3000
  }
}
```

### 定位字段（必填）

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `sku` | 是 | 产品编号（货号），非空文本 |
| `source_id` | 是 | 来源标识，CRM 产品固定 `crm-local-products` |
| `external_id` | 否 | CRM 产品ID，**仅在已知该货号是同码异常且必须区分时**才填；一般留空 |

业务上**货号即产品**：一条货号对应一款产品，`external_id` 是异常兜底，不是常规字段。
货号解析到多条时，系统返回候选并标注「同码异常，需业务确认」，不自动择一，也不创建新产品。

### 内容字段

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `text` | 是 | 人工补充说明，需具体可核对，不写"很好用"这类无依据形容 |
| `evidence` | 条件必填 | 填了 `attributes` 或 `offer` 时必须给依据（观察记录、样品批次、核实来源） |
| `attributes.Function_Tags` | 否 | 只能取 `profiles/demo/products/sample_category/profile.yaml` 的 `tags.function` 枚举 |
| `attributes.Scenario_Tags` | 否 | 只能取 `tags.scenario` 枚举 |
| `attributes.Performance_Attributes` | 否 | 见下表，数值须在区间内 |
| `attributes.Special_Features` | 否 | 取 `tags.special` 枚举（防穿刺 / 防静电 / ESD / 绝缘） |

性能维度区间（`profile.yaml` 的 `performance_attributes`）：

| 字段 | 类型 | 取值 |
| --- | --- | --- |
| `Cushioning` 缓震 | 数字 | 1–5 |
| `Elasticity` 回弹 | 数字 | 1–5 |
| `Softness` 软硬 | 数字 | 1–5 |
| `Arch_Height` 足弓高度 | 枚举 | 低 / 中 / 高 |
| `Arch_Support` 足弓支撑 | 枚举 | 无支撑 / 轻度支撑 / 强支撑 |
| `Heel_Cup_Depth` 后跟杯深度 | 枚举 | 平 / 浅 / 中 / 深 |

标签不在枚举内即整条拒收，不做模糊纠正。

### 报价字段（可选）

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `Factory_Name` | 是 | 工厂名称 |
| `Price` | 是 | 大于 0 |
| `Currency` | 是 | 三位字母代码，如 USD / CNY |
| `Unit` | 是 | 计价单位 |
| `Price_Term` | 是 | 报价口径 / 贸易条款 |
| `Verified_At` | 是 | `YYYY-MM-DD`，核实日期 |
| `MOQ` | 否 | 正整数 |

缺任一必填项即拒收该条。**没有核实价格就不要填报价**——留空表示"未知"，不是"便宜"。

## 二、审核状态

条目带 `review_status`。AI 或规则生成的内容初始为待审，必须经人工确认才能作为推荐依据；
人工直接填写的条目按通道配置的审核人落账。当前 Excel 通道默认由填写人负责。

## 三、通道接入要求（新增通道时照此实现）

1. **产出 `Entry` 列表**，字段同上，不夹带通道私有格式。
2. **调用同一套校验**：`data_sources/knowledge.py` 的 `validate_attributes` / `validate_offer`。
3. **走同一套落盘**：`data_sources/storage.py`，写入 `Manual_Knowledge/entries.json`（键为CRM 产品ID）。
4. **产出回执**：成功条数、更新条数、跳过条数与原因，格式与 Excel 通道一致，便于统一核对。
5. **不写CRM 数据**，不直接改检索索引；索引由 M2 发布流程重建。

满足以上五条，通道就可以独立增删，不需要动 M2 的检索代码，也不需要改本模块边界。

## 四、存储位置（现状与目标）

- 现状：写入活动 generation 的 `Manual_Knowledge/entries.json`。
- 已知缺陷：真源在 generation 内，发新版本必须搬移，路径深、易丢。
- 目标：真源独立到 `产品补充/entries.json`，generation 内只留投影副本。
  需改 `storage.py` 与发布流程，重跑人工知识回归后重发一次 generation；未经确认不动。
