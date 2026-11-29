# AG-UI 交易面人审试点（fd-erp-agui）

把 ERP 交易链的敏感动作 **accept_quote（=下单）** 包成一次需人审的 [AG-UI](https://docs.ag-ui.com) run。
独立服务，**不改线上 fd-erp-vertical-api**：复用其镜像，command 覆盖起本 app。

## 协议形态（AG-UI 1.0 子集，NDJSON 或 SSE）

一次 run 两种阶段：

1. **propose**（无 `resume`）：`RUN_STARTED → STATE_SNAPSHOT → TEXT_MESSAGE* →
   RUN_FINISHED{outcome:{type:"interrupt", interrupts:[…]}}`，**零副作用**。
2. **resume**（带 `resume:[{interruptId, status}], state`）：
   - approved：`TOOL_CALL_START/ARGS → accept_quote → RESULT → STATE_DELTA → RUN_FINISHED{success}`
   - rejected：`RUN_FINISHED{success, accepted:false}`，不调用后端。
   - 同一 interruptId 重复 resume → `replayed:true`，**不二次下单**（进程内 TTL 1h）。

## 端点

- `POST /agui/agent`：body = `{threadId, runId, state:{quoteRef, qty, shipTo, channel, buyerRef?}, resume?:[…]}`。
  `Accept: text/event-stream` 得 SSE，否则 NDJSON。
- `GET /health`：`{ok, name, protocolVersion}`（不受 token 闸）。

请求体示例（propose）：
```json
{"threadId":"t1","runId":"r1","state":{"quoteRef":"TQ-...","qty":10,
 "shipTo":{"name":"张三","phone":"13800000000"},"channel":"retail-online","buyerRef":"agent"}}
```

## 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `ERP_BASE_URL` | 是 | 上游 ERP 地址，如 `http://fd-erp-vertical-api.fd-prod.svc.cluster.local` |
| `ERP_TENANT` | 是 | 租户（如 `acme`） |
| `ERP_AGUI_GRANT_JTI` / `ERP_AGUI_GRANT_BUDGET` | 否 | 代 agent 携带的 Grant 头（预算闸） |
| `ERP_AGUI_TOKEN` | 否 | 设了即强制 `Authorization: Bearer <token>`；不设=开放（ships-dark，与现部署一致） |

## 起服务
```bash
ERP_BASE_URL=http://erp ERP_TENANT=acme \
  python -m uvicorn fd_erp_vertical_api.agui_server:app --host 0.0.0.0 --port 8100
```

## 探针与客户端
- `scripts/agui_probe.py --url http://host/agui/agent`：四态退出码（0 健康/1 配置/2 不可达/3 契约违规）。
- `scripts/agui_client.py --url … --quote-ref … --qty … --channel … [--approve]`：propose→人决策→resume。

## 部署
`fd-infra-deploy/all-services/prod/fd-erp-agui.yaml`（ArgoCD `all-services-prod`）。镜像复用 `fd-erp-vertical-api:sha-<tag>`。
链探针登记：`fd-infra-deploy/tools/chain-probes.json`（reader `fd-prod/fd-erp-agui-probe`）。

## 测试
`PYTHONPATH=. pytest --noconftest tests/test_agui.py -q`（免 DB；CI 见 `.github/workflows/agui-test.yml`）。
