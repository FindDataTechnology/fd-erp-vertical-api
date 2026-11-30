# 店面公开面契约（storefront public surface）

> change `establish-ai-native-ecommerce-stack` tasks 0.4（spec `erp-rest-surface-contract`
> 「店面公开路由另立契约表且不进页面集表」）。
> 实现：`fd-erp-vertical-api/fd_erp_vertical_api/storefront.py`；闸：
> `fd-erp/tools/check_rest_surface.py`（与实现双向对拍，悬空/未声明都判红）。

## 0. 身份口径

本表**逐条标注身份要求**，三种取值：

| 取值 | 含义 |
|---|---|
| `匿名` | 不带任何身份头、不带登录态即可读；理由与声明出处必须写在本行 |
| `商家` | 需商家侧身份（后台登录态 + 到账确认权）；本版尚未实现 |
| `买家凭据` | 需下单时签发的订单凭据；本版尚未实现 |

**匿名不许靠路径前缀自动放行**：`/shop/` 前缀豁免出身份闸的是**一份精确路径清单**
（`app.SHOP_PATHS`），新增店面路由必须同时改清单与本表，否则 `check_rest_surface` 判红。
租户校验不因此消失——店面路由以路径参数 `{tenant}` 与本进程绑定租户比对，不符一律 404
（与 UE 侧「不泄露存在性」同口径）。

## 1. 公开读面（匿名）

| 方法 | 路径 | 权限 | 身份 |
|---|---|---|---|
| GET | `/shop/{tenant}/products` | 无（公开读面） | 匿名 |
| GET | `/shop/{tenant}/products/{product_id}` | 无（公开读面） | 匿名 |
| GET | `/shop/{tenant}/payment-instructions` | 无（公开读面：买家付款前要读） | 匿名 |
| GET | `/shop/{tenant}/storefront-profile` | 无（公开读面：店面装修的唯一来源） | 匿名 |
| GET | `/shop/{tenant}/assets/{name}` | 无（商品图片，路径段内文件名） | 匿名 |
| GET | `/shop/{tenant}/media/{name}` | 无（上传图片代理读取，不暴露 RustFS） | 匿名 |
| POST | `/shop/{tenant}/events` | 无（转化事件：短期会话号，无 cookie） | 匿名 |
| GET | `/shop/{tenant}/promotions` | 无（公开只读：当前满减提示） | 匿名 |
| GET | `/shop/{tenant}/rating` | 无（店铺评分：已通过评价聚合） | 匿名 |
| GET | `/shop/{tenant}/products/{product_id}/reviews` | 无（公开只读：评价与评分） | 匿名 |
| GET | `/shop/{tenant}/products/{product_id}/questions` | 无（公开只读：已通过问答） | 匿名 |
| GET | `/.well-known/acp.json` | 无（ACP 发现文档，域级） | 匿名 |

### 匿名理由与声明出处

- **为什么匿名**：店面的读者是尚未建立任何关系的零售访客，要求客户档案等于把 B2B 身份
  强加给零售入口（`ecommerce-storefront` 的能力前提）。
- **出参口径**：只出「零售渠道可见 + 已上架 + 有零售价」的商品；不含 `entity_id`、
  成本价、供应商、B2B 客户专属价。商品编码（catalog code）是对外商品把手，保留。
- **零售渠道未配置 = 店面关闭**：读面返回空集合，不回落成全量商品可见。
- **声明出处**：`openspec/changes/establish-ai-native-ecommerce-stack/specs/ecommerce-storefront/spec.md`
  （「公开读面匿名可读且只出零售渠道商品」与「零售价是独立口径且带出处」两条 requirement）。

### 1.1 商品读面的内容/变体/库存/排序（change `retail-loop-hardening`）

- `GET /shop/{tenant}/products` 查询参数：`keyword`、`categoryId`、`offset/limit`、
  `sort=price_asc|price_desc|title`（默认原序；未知值回落默认）。
- 商品项含富内容 `images/description/specs`，变体 `variants[]` 每项
  `{id,label,price,sellable}`；`sellable` = 有变体价或基础零售价可售。
- `stock`：能取到可用量给数值，取不到给 `null`（**不装 0**）；缺 `stock` 不影响可售。
- `description_html`：服务端安全渲染的富文本（前端直接替换，不在 JS 重建 Markdown）。
- 来源归因（change `storefront-traffic-attribution`）：`/events` 可带 `src`（仅 host，空=direct）；
  `/merchant/reports` 增 `sources`（30 天浏览来源 Top）。
- 商品套装（change `storefront-bundles`）：商品内容可带 `components:[{product_code,qty}]`；
  下单按套装价计价并同时预占组成件库存，订单行带 `components`，取消一并回补。
- 退款状态（change `storefront-refund-closure`）：订单读面给 `refund_state`（none/refunded_partial/refunded）。
- 运费（change `storefront-shipping-fee`）：`PUT /merchant/profile` 可带 `shipping_fee/free_shipping_over`；
  下单应付 = 小计 − 满减 − 券 + 运费（满额免），订单记 `shipping_fee`。
- 店铺政策（change `storefront-shop-policies`）：`PUT /merchant/profile` 可带 `about/shipping_policy/returns_policy`（≤2000）；
  `storefront-profile` 返回三者；发布时生成 pages/about|shipping|returns 页并进 sitemap。
- 营业时段（change `storefront-business-hours`）：`PUT /merchant/profile` 可带 `hours:{days,start,end}`；
  `storefront-profile` 的 `open` 为计算值（人工开启且在时段内）。
- 买家完成（change `storefront-buyer-completion`）：已发货可确认收货、已到账可申请退货；
  `/products?sort=rating` 按均分降序（无评价在后）。
- 多图评价（change `storefront-ops-polish`）：评价可带最多 3 张图；
  商家订单 `GET /merchant/orders?q=` 可按单号/收货人/电话过滤。
- 评价审核（change `storefront-order-ops`）：新评价待审，公开只计已通过；商家批准/驳回/删除。
  订单导出 `GET /merchant/orders.csv?start&end&status`（text/csv）。
- 物流轨迹（change `storefront-infra-wiring`）：订单读面 `tracking_state`（not_configured/ok/unavailable）
  与 `tracking_events`；配置 TRACK_PROVIDER=http + TRACK_API_URL 启用。
- 基础设施接线（change `storefront-infra-wiring`）：买家邮件通知（SMTP，缺配置静默跳过）、
  库存跨副本锁（Redis，REDIS_HOST 配置时）、图片落专用桶 `shop-media`。
- 取消原因（change `storefront-final-polish`）：reports 增 `cancellations`（近30天取消原因 Top）；
  控制台批量库存导入；页面 canonical、sitemap lastmod。
- 库存历史（change `storefront-audit-and-export`）：`GET /merchant/stock/history?code=&limit=` 返回 set/reserve/release 记录；
  控制台展示最近变更并可导出商品 CSV。
- 订单时间线（change `storefront-order-timeline`）：订单读面 `timeline`（白名单字段、最近30条），
  店面显示买家可见进度，控制台显示含操作人的审计时间线。
- 券/满减使用（change `storefront-ops-insights`）：reports 增 `coupons`/`promos` 近30天次数；
  变体 `stock=0` 店面禁用并标售罄。
- 报表（change `storefront-insights-and-favorites`）：`/merchant/reports` 返回近 30 天热销与低库存；
  `/products?sort=sales` 按销量降序；店面支持本机收藏。
- 营业开关/公告（change `storefront-store-controls`）：`storefront-profile` 增 `open/announcement`；
  关闭时下单被拒「暂停接单」；下单可带 `note`（≤200）记入订单 `buyer_note`。
- 自动满减（change `storefront-ops-batch`）：启用且期内的满减中，下单自动选小计满足门槛且
  立减最大的一档（先于券；券按满减后金额计）；订单记 `promo`。
- `stock`（change `merchant-managed-stock`）：商家跟踪库存时给真实可售数（下单原子扣减），
  未跟踪为 `null`；为 0 时店面售罄禁售；`stock_status=verified` 仅当已跟踪并预占成功。
- 下单行可带 `variantId`：变体价覆盖零售层（缺价回落基础价）；订单回执与查单含
  `stock_status=verified|unverified`（默认 `unverified`，零售单无仓库映射不硬拦）。

### 1.2 图片与富文本（change `storefront-media-rich-content`）

- 商家 `POST /merchant/media`（base64）上传栅格图（png/jpg/jpeg/webp/gif，≤2MiB，魔数校验），
  落 RustFS 桶 `fd-file` 前缀 `shop/<tenant>/`，回站内 URL `/shop-api/shop/{t}/media/<name>`。
  买家经 `GET /shop/{t}/media/{name}` 代理读取（nosniff + 缓存），**不暴露 RustFS**。
- 商品详情按安全 Markdown 子集渲染（粗体/斜体/行内码/链接/列表），先转义再白名单；
  内容变更经自动策略（长度/数量上限、拒脚本字样）与人工应用/驳回（带理由）。

### 1.2b 优惠券（change `storefront-coupons`）

- 下单可带 `couponCode`（一张券）：服务端校验存在/启用/期内/未超次数，并按小计校验
  `min_total`、计算折扣；`amount_total = subtotal − discount`。非法/过期/未达门槛/未知码 →
  明确拒绝。成功用券计次并留痕在订单 `coupon`。到账/退款/发货沿用最终额。
- 商家 `/merchant/coupons`（GET 列 / POST 建 / POST `{code}/active` 启停），同源校验结账。

## 2. 零售下单（匿名 / 商家）

| 方法 | 路径 | 权限 | 身份 |
|---|---|---|---|
| POST | `/shop/{tenant}/orders` | 无（预付单不占信用） | 匿名 |
| POST | `/shop/{tenant}/products/{product_id}/reviews` | 无（匿名提交，待审，限流） | 匿名 |
| POST | `/shop/{tenant}/products/{product_id}/questions` | 无（匿名提问，待审，限流） | 匿名 |
| GET | `/shop/{tenant}/orders/{order_ref}` | 无（凭不透明单号） | 匿名 |
| POST | `/shop/{tenant}/orders/lookup` | 无（手机号+收货人找回，限流，最小字段） | 匿名 |
| POST | `/shop/{tenant}/orders/{order_ref}/cancel` | 无（凭不透明单号，仅未付款，幂等） | 匿名 |
| POST | `/shop/{tenant}/orders/{order_ref}/receipt` | 无（已发货才可，幂等） | 匿名 |
| POST | `/shop/{tenant}/orders/{order_ref}/return` | 无（已到账才可，幂等，需原因） | 匿名 |
| POST | `/shop/{tenant}/orders/{order_ref}/payment` | 无 grant（商家侧动作） | 商家 |
| POST | `/shop/{tenant}/orders/{order_ref}/payment/paypal` | 无（凭不透明单号发起在线收款） | 匿名 |
| POST | `/shop/{tenant}/orders/{order_ref}/payment/paypal/capture` | 无（凭不透明单号 + PayPal 批准回执） | 匿名 |
| GET | `/shop/{tenant}/merchant/orders` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/orders/{order_ref}/payment` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/orders/{order_ref}/confirm` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/orders/{order_ref}/shipment` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/analytics` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/coupons` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/coupons` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/coupons/{code}/active` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/media` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/theme` | 商家令牌 | 商家 |
| PUT | `/shop/{tenant}/merchant/theme` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/stock` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/profile` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/reports` | 商家令牌 | 商家 |
| PUT | `/shop/{tenant}/merchant/profile` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/promos` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/promos` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/promos/{promo_id}/active` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/reviews` | 商家令牌 | 商家 |
| DELETE | `/shop/{tenant}/merchant/reviews/{review_id}` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/reviews/{review_id}/approve` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/reviews/{review_id}/reject` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/reviews/{review_id}/reply` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/questions` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/questions/{qa_id}/approve` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/questions/{qa_id}/reject` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/questions/{qa_id}/answer` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/orders/{order_ref}/return/decide` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/orders.csv` | 商家令牌 | 商家 |
| PUT | `/shop/{tenant}/merchant/stock` | 商家令牌 | 商家 |
| DELETE | `/shop/{tenant}/merchant/theme` | 商家令牌 | 商家 |

## 2.B 商家操作面（change `close-the-storefront-loop` D1/D2）

- **鉴权口径**：`X-ERP-Merchant-Token` ↔ 进程 env `ERP_MERCHANT_TOKEN`，常量时间比较。
  未配置令牌 ⇒ 503 `MERCHANT_NOT_CONFIGURED`（fail-closed），**不回落**到
  `X-ERP-Tenant`——租户名在公开路径里，那种「头与路径相等即放行」的判法等于没有鉴权
  （2026-11-29 核对到的现网洞）。
- **命名空间**：`/shop/{tenant}/merchant/*` **不在** `app.SHOP_PATHS` 匿名豁免清单里，
  因此除商家令牌外还过全局租户头闸（两道都在）。
- **列表字段**：订单号、业务日期、金额/币种、到账状态、履约状态；不含电话与地址全文。
- **履约确认**：复用内核 `confirm_order`（确认即移交履约）。未到账 409
  `WORKFLOW_STATE`；重复确认返回 `duplicate=true` 与首次 `handoff_ref`。
- **为何独立命名空间**：买家动作与商家动作的身份模型不同（不透明单号 vs 令牌），
  混在一个前缀里会让「这条路由到底要不要登录」只能靠逐条读代码才知道。

## 2.B.1 装修读写（change `merchant-storefront-console`）

- `GET /merchant/theme`：返回当前已解析主题与来源（`file`/`env`/`default`）、店名；
  文件坏时带 `file_error` 并已回落。
- `DELETE /merchant/theme`：删除租户主题文件，回到部署 env / 默认预设（控制台「恢复部署主题」）。
- `PUT /merchant/theme`：体为主题声明（与租户清单 `theme` 同形）；用与清单闸同一函数严格校验，
  任何问题 400 并逐条点名（`detail.problems`）；合法则原子写入租户数据目录
  `storefront-theme.json`。文件优先于部署 env —— 保存后店面刷新即生效，无需重启。

## 2.C 付款指引（change `close-the-storefront-loop` D4）

- 投影租户清单的 `settlement`/`payee`（env `ERP_STOREFRONT_SETTLEMENT` /
  `ERP_STOREFRONT_PAYEE`），供店面页渲染可执行的付款下一步。
- 未声明 ⇒ 501 `NOT_WIRED`，页面不渲染付款信息（不造默认收款账户）。
- `offline_transfer` 时附 `instructions`：转账备注填订单号，付款后凭单号查状态。

## 2.A 在线收款（商家自有 PayPal，change establish-ai-native-ecommerce-stack 0.13）

- **通道与资金流**：`paypal.create_order`（intent=CAPTURE，出买家批准链接）→ 买家在
  PayPal 批准 → `capture_order`（捕获）。钱进**商家**在连接器里授权的自有 PayPal
  账户（BYOK），平台不经手资金、不代收——与到账事实「只记事实、不落分录」同口径。
- **为什么匿名**：买家凭下单时拿到的不透明单号（`SO-` + 10 位 hex）操作自己那一单，
  与 `GET /orders/{order_ref}` 同一能力模型；金额/币种一律取自订单事实，买家不能自报价。
- **未接商户号 = 如实 501**：无真实商户号（连接器运行时未配置 / 商家未授权 PayPal
  连接）时以 `NOT_WIRED` 失败，**不回落任何自建直连**——模板层
  `payment_direct_call_gate.py` 把 PayPal API 主机列入支付渠道主机名清单，
  直连出现即判红。
- **到账自动登记**：捕获完成（`COMPLETED` + capture id）即调与人工登记同一条
  `record_payment_received` 车道，`proof_ref`/幂等键 = `paypal:{capture_id}`——
  同一笔捕获重复确认只落一条事实；捕获未完成（402 `PAYMENT_NOT_CONFIRMED`）
  不登记到账、订单停留待付款（0.12「未到账不倒流」纪律）。
- **声明出处**：`establish-ai-native-ecommerce-stack` 任务 0.13（本 change）。

## 2.E ACP 交易面（change `acp-checkout-surface`）

外部 AI 买家经 Agentic Commerce Protocol 交易：发现 → 建会话（= 预付单）→ 查会话 →
complete（seller-backed：只回付款指引，不到账）。

| 方法 | 路径 | 权限 | 身份 |
|---|---|---|---|
| POST | `/shop/{tenant}/acp/checkout_sessions` | 无（匿名，同店面下单） | 匿名 |
| GET | `/shop/{tenant}/acp/checkout_sessions/{session_id}` | 无（凭不透明会话号） | 匿名 |
| POST | `/shop/{tenant}/acp/checkout_sessions/{session_id}` | 无（改行：仅未付款，重取价） | 匿名 |
| POST | `/shop/{tenant}/acp/checkout_sessions/{session_id}/complete` | 无（seller-backed） | 匿名 |
| GET | `/shop/{tenant}/acp` | 无（单店发现文档） | 匿名 |
| POST | `/shop/{tenant}/acp/carts` | 无（匿名；只存商品与数量） | 匿名 |
| GET | `/shop/{tenant}/acp/carts/{cart_id}` | 无（凭不透明 id） | 匿名 |
| PUT | `/shop/{tenant}/acp/carts/{cart_id}` | 无（整份替换行） | 匿名 |
| POST | `/shop/{tenant}/acp/carts/{cart_id}/cancel` | 无（取消并返回最终态） | 匿名 |
| POST | `/shop/{tenant}/acp/checkout_sessions/{session_id}/cancel` | 无（仅取消未付款单） | 匿名 |
| POST | `/shop/{tenant}/merchant/orders/{order_ref}/cancel` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/orders/{order_ref}/refund` | 商家令牌 | 商家 |
| GET | `/shop/{tenant}/merchant/changes` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/changes` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/changes/{change_id}/apply` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/merchant/changes/{change_id}/discard` | 商家令牌 | 商家 |
| POST | `/shop/{tenant}/acp/mcp` | 无（JSON-RPC：initialize/tools/list/tools/call） | 匿名 |

- 发现文档 `/.well-known/acp.json`：`protocol` + `api_base_url` + `transports=[rest,mcp]` +
  `capabilities.services=["checkout","carts"]`；feed/update/cancel checkout 仍未实现、不声明。
- **退款事实**：`POST /merchant/orders/{ref}/refund` 只登记「钱已线下退回」的事实
  （须已到账、须凭据引用、累计不得超过到账金额、幂等）；**不发起退款、不落分录**。
- **取消**：`POST .../cancel` 只取消**未到账且未确认**的预付单（仅留痕，不调信用、不退款）；
  已到账/已确认 → 409。
- **本店扩展**：`POST /acp/checkout_sessions` 接受 `cart_id`（替代 line_items）——读该篮的行、
  建预付单、成功后取消篮。规范把 cart→checkout 列为推迟项，这里只做最小转换，不引入新订单语义。
- carts：进程内、每租户一份、无状态机（存在或 404）；只存 item_id/quantity，金额服务端取价；
  规范里 cart→checkout 转换是推迟项，本实现也不做转换。
- 会话 id = 订单号；金额服务端取价；`complete` **不写任何到账事实**，到账仍由商家令牌登记。
- 只声明并实现三个 MCP 工具；未知工具返回 -32602，未知方法 -32601。

## 2.B.2 商家变更暂存（change `merchant-write-lane`）

- 三类写动作：`price`（零售价）、`listing`（商品上下架）、`content`（商品标题/详情/规格/
  变体/图片）；**先 stage、人工 apply**。
- stage 只写 `data_dir/merchant-changes-<tenant>.json`，不碰线上；
  apply 调既有确认车道（`add_rule→confirm_rule` / `set_lifecycle→confirm_request` /
  `update_entity→confirm_request`）。
- `content` 白名单字段：`name/description/specs/variants/images`；`images` 仅 `http(s)://`
  或站内 `/` 开头（change `merchant-product-content-lane`）。
- 库存/促销/campaign 没有暂存车道：调用方如实返回 `ChangeNotApplicable` 语义。

## 2.D 店面资料与装修（change `merchant-storefront-theming`）

- **`GET /storefront-profile`** 是店面装修的唯一真源：返回店名、付款指引投影与**已解析主题**
  `{preset, declared, tokens, rejected[], errors[]}`。生成器只消费它，不自行合并。
- **解析在 API**：预设默认 ⊕ 商家令牌；坏令牌丢弃并记 `rejected`，未知预设记 `errors`
  且回落默认预设（已开的店不因一次坏配置整页失败）。开张前的清单闸对同一份声明
  采取更严口径：任何 `errors`/`rejected` 都拒绝开张（`open_shop.py`）。
- **防注入**：颜色只认 `#rrggbb`，字体/密度是枚举查表；商家字符串永远不进样式表。
- 声明来源：部署 env `ERP_STOREFRONT_THEME`（JSON，投影自租户清单 `theme`）；
  店名来源 `ERP_STOREFRONT_TITLE`。

## 3. 交易协商（匿名 + 委托）
> change `establish-ai-native-trade-discovery` 2.x。这三条在 `app.SHOP_PATHS` 匿名豁免
> 清单里（店面路径参数租户闸），**契约正文见 [`TRADE-API.md`](TRADE-API.md)** ——
> 这里只登记身份口径，避免同一行为在两张表各写一遍。

| 方法 | 路径 | 权限 | 身份 |
|---|---|---|---|
| POST | `/shop/{tenant}/trade/demands` | 无（匿名族） | 匿名 |
| POST | `/shop/{tenant}/trade/quotes` | 无（匿名族） | 匿名 |
| POST | `/shop/{tenant}/trade/quotes/{quote_ref}/accept` | 无（匿名族） | 匿名 |

### 为什么协商也在匿名族

agent 没有浏览器会话；网关的 `/erp` 是 fail-closed。店面族的身份模型（匿名路径 +
Bearer 里的 Grant 由网关**验签**后注入 `x-erp-grant-*`）恰好就是协商需要的——而
「匿名」在这里不等于「无额度」：带 Grant 的单受预算闸约束，不带的按人处理。

### 为什么下单也匿名

零售买家没有客户档案、没有登录态（`ecommerce-storefront-checkout`「匿名下单只要求履约必需信息」）。
**归属不靠身份头**：下单必须给 `shipTo`（收货人 + 电话），缺则 400 并指名缺项；
系统 MUST NOT 回落成「某个默认客户」。

订单号是不透明随机串（`SO-` + 10 位 hex），因此「凭单号查自己那一单」不需要登录态，
同时不泄露他人订单——B2B 订单号经此路径一律 404。

### 为什么到账登记要商家身份

`payment` 是**商家**确认钱到自己账户的动作，不是买家能做的。买家侧不可达（401）。
判据是进程级商家令牌（`X-ERP-Merchant-Token` ↔ `ERP_MERCHANT_TOKEN`，常量时间比较）；
未配置令牌的进程一律 503（fail-closed），不回落到公开路径里的租户标识
（change `close-the-storefront-loop` D1）。

### 预付与信用

预付单 MUST NOT 查信用、MUST NOT 占额度、MUST NOT 产生占用行
（`erp-credit-reservation`「预付单不进入信用占用生命周期」）。
未登记到账的预付单 MUST NOT 被确认（确认即放货），违者 409 `WORKFLOW_STATE`。
