# 行业运营面 API 契约（restaurant.ops · agriculture.entry）

> 本文件声明两套**对外发布**行业页集（`restaurant.ops` / `agriculture.entry`）的服务端面。
> 它们与 ue/se/sp/cp 同形：页集授权 + grant + 经办人身份头（`X-ERP-Staff`）三件齐备才通，
> 排在 `templates/supply-chain/pagesets/*/api-contract.md` 之外是因为归属不同的模板包
> （`restaurant-chain` / `agriculture-traceability`），不进 supply-chain 的封闭度量。
>
> **同源纪律**：全部端点与 MCP 工具面同源（同一内核与编排层），无平行取数路径。

## 1. 餐饮与中央厨房（`restaurant.ops`）

| 方法 | 路径 | 请求要点 | 响应要点 | 权限 |
|---|---|---|---|---|
| POST | `/erp/restaurant/v1/recipes` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/recipes/{product}` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/work-orders` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/work-orders/{ref}` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/members` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/members` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| GET | `/erp/restaurant/v1/members/{ref}` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| PATCH | `/erp/restaurant/v1/members/{ref}` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| POST | `/erp/restaurant/v1/members/{ref}/void` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| POST | `/erp/restaurant/v1/members/{ref}/stored-value` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/members/{ref}/stored-value` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/members/{ref}/points` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/members/{ref}/points` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/points-rules` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/points-rules` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/labor/shifts` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/labor/shifts` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/labor/roster` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/labor/roster` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| PATCH | `/erp/restaurant/v1/labor/roster/{ref}` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| POST | `/erp/restaurant/v1/labor/roster/{ref}/void` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.write` |
| GET | `/erp/restaurant/v1/labor/roster/{ref}/history` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| GET | `/erp/restaurant/v1/labor/hours` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |
| POST | `/erp/restaurant/v1/procurement/{po_ref}/three-way-match` | — | 见 `restaurant_face.py` 同源编排 | `restaurant.read` |

## 2. 农业溯源（`agriculture.entry`）

| 方法 | 路径 | 请求要点 | 响应要点 | 权限 |
|---|---|---|---|---|
| POST | `/erp/agriculture/v1/master/{kind}` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| GET | `/erp/agriculture/v1/master/{kind}` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| PATCH | `/erp/agriculture/v1/master/{ref}` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| POST | `/erp/agriculture/v1/master/{ref}/void` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| GET | `/erp/agriculture/v1/master/{ref}/history` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| POST | `/erp/agriculture/v1/operations` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| GET | `/erp/agriculture/v1/operations` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| GET | `/erp/agriculture/v1/operations.xlsx` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| GET | `/erp/agriculture/v1/operations/{ref}/history` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| PATCH | `/erp/agriculture/v1/operations/{ref}` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| POST | `/erp/agriculture/v1/operations/{ref}/void` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| GET | `/erp/agriculture/v1/reminders` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| POST | `/erp/agriculture/v1/batches` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |
| GET | `/erp/agriculture/v1/batches` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| GET | `/erp/agriculture/v1/batches/{ref}.xlsx` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| GET | `/erp/agriculture/v1/batches/{ref}/qr.svg` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| GET | `/erp/agriculture/v1/batches/{ref}` | — | 见 `agriculture_face.py` 同源编排 | `agri.read` |
| POST | `/erp/agriculture/v1/batches/{ref}/void` | — | 见 `agriculture_face.py` 同源编排 | `agri.write` |

## 3. 对外溯源页（匿名，无页集）

| 方法 | 路径 | 请求要点 | 响应要点 | 权限 |
|---|---|---|---|---|
| GET | `/shop/{tenant}/trace/{token}` | 24 字节不可枚举令牌 | 白名单字段的匿名溯源 HTML 页 | 匿名（令牌即凭证） |
| GET | `/shop/{tenant}/trace/{token}.json` | 同上 | 同一白名单的 JSON | 匿名（令牌即凭证） |
