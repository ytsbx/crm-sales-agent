# 聚水潭与 CRM 产品资料维护分工

2026 年 12 月 14 日确认。商品资料由聚水潭单向同步到 CRM。聚水潭负责商品主资料，CRM 负责包装、销售和报价用的补充资料。

## 去聚水潭改

适用于已关联聚水潭的商品。「商品 → 普通商品资料」可按款式或 SKU 查找。下方验证表记录了各字段的读取结果和维护能力。分仓库存由聚水潭库存业务更新，编码用于识别商品和款式。

| 要改的内容 | 在 CRM 哪里看 |
| --- | --- |
| 款式名称、款式主图 | 产品详情和图片预览中的款式资料 |
| 商品编码、名称、商品图片、启用／备用／禁用 | 产品信息卡和两张 SKU 表使用「商品编码」。规格 SKU 和 SKU 总表显示聚水潭原始状态，总表按状态筛选 |
| 颜色及规格、计量单位 | 「规格 SKU」的「颜色及规格」「单位」两列 |
| 商品重量 | 「规格 SKU」的「单件净重」，仅适用于聚水潭普通 SKU |
| SKU 备注 | 「规格 SKU」的「聚水潭备注」 |
| 成本价、销售价 | 产品信息卡对应「出厂价」「基本售价」，SKU 总表对应「成本价」「基本售价」。出厂价按现有权限查看 |
| 分仓库存 | CRM 同步山东汇馨仓和金华天初仓的实际库存。「规格 SKU」分列，总表将这两仓已同步的数相加 |

SKU 颜色和计量单位由聚水潭维护。样本中源颜色为空时，CRM 保留原值。规格、颜色、计量单位和单件净重收到有效新值时更新，源值为空时保留 CRM 现有资料。

## 在 CRM 改

| 入口 | 维护内容 |
| --- | --- |
| 产品信息卡 | 归属部门、材质和材料属性、标配清单、起订量、交期、产品备注、审核人、卖点、适用场景、竞品差异 |
| 产品资料管理 | 款式简称、产品大类、款式分类、产品描述和产品知识 |
| 包装资料 | 单件毛重、整箱毛重、箱规、装箱数、大货和快递包装尺寸及重量 |
| 价格中心 | 控价、客户约定价、装箱额外人工成本 |

产品大类和款式分类的选项在「系统设置 → 数据字典」维护，每款商品的分类在「产品中心 → 产品 → 分类 → 编辑分类」选择。分类属于款式，同款 SKU 共用。分类选择入口已在本地补齐，尚未更新线上。

单件净重是裸品重量，单件毛重含单件包装，整箱毛重含外箱。CRM 自建货品的单件净重在 CRM 手填。

聚水潭 SKU 简称不接入。CRM 已有的款式简称按原方式展示。聚水潭 SKU 备注和 CRM 产品备注分别维护。

## 目前进度

规格更新、颜色和计量单位同步、商品重量对应单件净重，已随 `c4570ca9` 于 2026 年 12 月 14 日上线。包装资料继续按 CRM 现有流程维护。

上线后回查 1,476 个有空字段的已关联普通 SKU，覆盖近期没有修改记录的商品。实际补齐 1,373 个 SKU，其中颜色及规格 228 项、单件净重 1,317 项、聚水潭备注 390 项，计量单位没有可补的空值。1 个 SKU 的本次聚水潭查询无记录。已在正式库独立回读 `0010106` 的规格「功率50W/电压50-60HZ」、单件净重 `0.35 kg` 和聚水潭备注「实重0.35」。回填限上述源字段的空值，未更改 CRM 包装及销售资料。

产品卡保留商品图片、名称、编码和价格概况，右侧资料区和编辑弹窗只展示 CRM 可维护的业务字段。已关联商品的颜色及规格、单位、单件净重和聚水潭备注在「规格 SKU」查看。已关联聚水潭的商品在价格中心只查看出厂价和基本售价，新增、修改和停用由保存接口拦截。控价、客户价、装箱额外人工成本和其余 CRM 自有字段按原权限维护。

## 聚水潭源字段验证

| 字段 | 真实读取 | 修改能力的验证范围 |
| --- | --- | --- |
| 款式名称和主图、SKU 名称、图片、启停 | 已取回 127 个普通 SKU 和 4 个款式。106 个有 SKU 图，4 个款式有款式图 | 商品上传文档列有名称、图片、启停。正式账号的具体编辑入口和权限待核对 |
| 规格、商品重量、SKU 备注、价格 | 样本中规格 23 个、重量 107 个、备注 45 个、成本价 117 个、基本售价 98 个有值 | 规格、重量、备注、价格在接口字段表有更新说明。正式账号的录入入口和权限待核对 |
| 独立颜色、计量单位 | 业务样本中颜色为空，单位 12 个有值。官方专业版沙箱已实测回读颜色和单位的新值 | 沙箱测试 SKU `CRM-SBX-20261214-C31DB26E` 从「蓝色／个」改为「绿色／套」，规格文本始终为「蓝色;CRM测试」。本地 CRM 用真实回包同步并查询同一 SKU，返回「绿色／套」。正式账套的修改权限未测试 |
| SKU 编码、款式编码 | 普通 SKU 和款式的对应查询返回编码 | 编码用于关联；正式账号的改码、换款流程待核对 |
| 分仓库存 | 分仓库存查询按仓返回数量 | 库存由入出库、盘点等业务更新 |

聚水潭接口返回了品牌、分类、虚拟分类和商品长宽高等字段。品牌样本中有商品池和业务分组，商品长宽高也未确认是外箱尺寸，这些数据暂未映射到 CRM 的品牌分类或包装字段。127 个普通 SKU 的只读样本均未返回标准装箱数或装箱体积。

### 正式账套表单核对（0010106）

- 正式账号可以打开「商品及库存管理（普通商品资料）→ 编辑」。表单有商品名称、商品编码、款式编码、「颜色及规格」、单位、重量、备注、基本售价、成本价、图片和商品状态控件。本轮只看控件，未保存，未验证该角色提交改码或换款的权限。
- 「颜色及规格」是一个文本框，已填「功率50W/电压50-60HZ」，CRM 将该回包字段显示在同名列。该编辑页未见独立颜色输入框。CRM 的独立颜色取接口 `color`，正式账套里该字段的填写路径仍待确认。
- 「仓位库容」确有标准装箱、装箱体积和装箱重量三个控件，0010106 均为空。基础信息中的长宽高 `71 × 10 × 71 cm` 是另一组字段。当前 CRM 同步未接入装箱控件对应数据，CRM 的包装资料仍由 CRM 维护。
- 本地 5275 的 0010106 与正式聚水潭页面一致的值包括商品名称、商品及款式编码、单位「个」、成本价 ¥40 和基本售价 ¥55。正式 SKU 查询返回规格、重量 `0.35`、备注「实重0.35」及商品长宽高 `71 × 10 × 71`，本地规格、单件净重与聚水潭备注为空。将同一组源字段在隔离库回放，现有代码能补齐这三项，并保留 CRM 已手填的装箱数、外箱尺寸和单件毛重。
- 正式 SKU 查询以 `loadSkuBin=true` 查了 0010101 至 0010108：八个独立颜色都为空，单位六个有值，均未返回标准装箱数量、体积、装箱重量或外箱长宽高。官方 SKU 查询文档注明 `loadSkuBin=true` 时可返回 `pack_qty`、`pack_volume`。仍缺少正式账套中已填装箱值的样品来确认回读，现有 CRM 同步没有映射这两项。

[聚水潭 SKU 查询](https://openweb.jushuitan.com/dev-doc?docId=14&docType=2) · [按款查询](https://open.jushuitan.com/document/2139.html) · [商品上传说明](https://open.jushuitan.com/document/2242.html) · [上传字段表](https://www.qeasy.cloud/api/6976fc69-0df4-3b6c-af25-f0e8e8283983) · [分仓库存查询](https://isv-openweb.jushuitan.com/dev-doc?docId=15&docType=3)

## 字段对照

| CRM 字段 | 聚水潭来源 |
| --- | --- |
| 款式与 SKU 归属 | 款式编码 `i_id`，普通 SKU 用聚水潭内部 ID `autoid` 匹配 |
| 款式名称与主图 | 按款查询的 `name`、`pic_big` / `pic` |
| SKU 编码、名称、图与启停 | 按 SKU 查询的 `sku_id`、`name`、`pic_big` / `pic`、`enabled` |
| 规格、颜色、计量单位 | `properties_value`、`color`、`unit`。单位「一个」在 CRM 显示为「个」 |
| 单件净重 | `weight` |
| 聚水潭 SKU 备注 | `remark` |
| 出厂价、基本售价 | `cost_price`、`sale_price` |

[聚水潭 SKU 查询文档](https://openweb.jushuitan.com/dev-doc?docId=14&docType=2) · [聚水潭按款查询文档](https://open.jushuitan.com/document/2139.html) · [CRM 商品同步实现](../backend/app/modules/product/jst_sync.py)

## 产品字段明细

适用于 CRM 当前代码中的产品款式、SKU、组合套装、分仓库存及商品价格。表里的后端字段也包括产品卡未展示的资料。

| 层级 | 字段 | 来源或维护入口 |
| --- | --- | --- |
| 款式 | 款号、款式名称、款式主图（`jst_style_code`、`name`、`source_image_url`、`jst_style_image_url`） | 已关联款式在聚水潭维护。CRM 自建款式按现有权限维护名称和图片 |
| 款式 | 款式简称、产品备注、描述、产品知识（`short_name`、`remark`、`description`、`knowledge`） | CRM 产品资料；有值的款式简称沿用原产品卡展示 |
| 款式 | 产品大类、款式分类、归属部门、产品状态（`product_category_code`、`style_category_code`、`department_id`、`status`） | CRM 产品资料与字典；产品档案状态和 SKU 在售状态分别管理 |
| SKU | 编码、名称、商品图、颜色、规格、计量单位、启停（`sku_code`、`name`、`source_image_url`、`color`、`specification`、`unit`、`status`、`jst_enabled`） | 已绑定普通 SKU 在聚水潭维护。CRM 自建 SKU 走现有产品资料入口 |
| SKU | 聚水潭 SKU 备注、商品重量、普通 SKU 单件净重（`jst_remark`、`weight`、`unit_net_weight`） | 聚水潭同步。规格 SKU 和产品中心总表都展示单件净重。CRM 自建 SKU 的净重手工维护 |
| SKU | 商品长宽高（`length`、`width`、`height`） | CRM SKU 资料。与大货、快递及外箱尺寸分别记录 |
| SKU | 材质、材料属性、标配清单、起订量、交期（`material`、`material_attributes`、`standard_package`、`moq`、`lead_time_days`） | CRM 产品信息卡。材料属性含 PVC 厚度、面料克重、中空板厚度及克重 |
| SKU | 三条卖点、适用场景、竞品差异、审核人（`selling_point_1`、`selling_point_2`、`selling_point_3`、`usage_scenario`、`competitor_diff`、`reviewer`） | CRM 产品信息卡 |
| SKU | 包装方式、装箱数、箱体积、单件包装体积和外箱编码（`package_type`、`carton_qty`、`carton_volume`、`unit_package_volume`、`outer_carton_code`） | CRM 包装资料；套装卡片也可读取包装体积 |
| SKU | 大货包装长宽高和毛重（`bulk_length`、`bulk_width`、`bulk_height`、`bulk_gross_weight`） | CRM 大货包装资料；规格 SKU 的内箱箱规取这组尺寸 |
| SKU | 快递包装长宽高和毛重（`express_length`、`express_width`、`express_height`、`express_gross_weight`） | CRM 快递包装资料 |
| SKU | 外箱长宽高、整箱毛重、单件毛重（`carton_length`、`carton_width`、`carton_height`、`carton_weight`、`unit_gross_weight`） | CRM 包装资料 |
| SKU | 单件内部成本、装箱额外人工成本（`unit_cost`、`carton_extra_labor_cost`） | CRM 有价格管理权限的入口。装箱人工成本按箱维护，与聚水潭出厂价分开 |
| 套装 | 套装编码、名称、图片、状态、重量和价格（`jst_bundle_code`、`sku_code`、`name`、`source_image_url`、`status`、`weight`、`factory_cost`、`sale_price`） | 套装资料从聚水潭同步。套装重量沿用单独展示 |
| 套装 | 组成子件编码及数量（`component_code`、`quantity`、`bundle_sku_id`），子件名称和单位、组成数量（`component_count`） | 聚水潭提供组成编码和数量；CRM 匹配现有 SKU 并展示其名称和单位 |
| 库存 | 仓库编码、库存数、订单锁定量、拣货锁定量、源修改时间、同步时间、同步状态（`warehouse_code`、`qty`、`order_lock`、`pick_lock`、`source_modified_at`、`synced_at`、`sync_status`） | 聚水潭分仓库存，当前含山东及金华仓；同步时间与状态由 CRM 记录 |
| 价格 | 出厂价、基本售价、建议零售价（`factory_cost`、`sale_price`、`market_price`） | 聚水潭同步。建议零售价仍在底层保存，产品信息卡与价格中心参考价区域已去掉其展示 |
| 价格 | 最低保护价、目标毛利率、客户约定价和客户范围（`minimum_price`、`target_margin`、`agreed_price`、`customer_level`、`customer_id`） | CRM 价格中心及现有客户价规则；卡片毛利率由基本售价与出厂价计算 |
| 价格 | 币种、生效和失效日期、记录状态、停用时间、备注、成本完整性、历史数量区间（`currency`、`effective_from`、`effective_to`、`status`、`stopped_at`、`remark`、`cost_complete`、`min_qty`、`max_qty`） | CRM 价格规则和历史版本资料。业务币种为人民币，已取消报价数量分档 |
| 附件 | 产品资料附件、SKU 实拍图、包装图片（`real_photo`、`packaging_photo`） | CRM 附件与图片分类。聚水潭同步图片另有来源记录 |
| 系统记录 | ID、关联产品／SKU、聚水潭 SKU 标识、聚水潭款名记录、人工维护标记、创建人、创建／更新／删除时间（`id`、`product_id`、`sku_id`、`jst_id`、`jst_style_name`、`manual_fields`、`created_by`、`created_at`、`updated_at`、`deleted_at`） | CRM 系统保存。展示名称、规格摘要、SKU 数（`display_name`、`sku_summary`、`sku_count`）由 CRM 生成 |

字段盘点按款式、SKU、套装组成、库存、基础价格及价格规则模型逐列核对。商品同步日志、身份映射、历史快照及接口控制参数属于技术记录，日常维护以表中的业务入口为准。
