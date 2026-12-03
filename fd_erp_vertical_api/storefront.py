"""店面公开读面（change establish-ai-native-ecommerce-stack 0.3）。

为什么是**独立路由族**而不是给 `ue/*` 开匿名口：UE 路由的身份闸是安全边界
（未知客户一律 404 且不泄露存在性）。给它加匿名白名单等于把「谁是公开的」
这条线搞模糊；独立族让公开边界一眼可数，也正好落 `erp-rest-surface-contract`
的「店面公开路由另立契约表，逐条标身份要求与理由」。

三条硬纪律：
1. **只出零售渠道已上架且有零售价的商品**：`visible_product_codes(channel_id=零售渠道)`
   给出池授权的可见集，再逐商品问 `resolve_retail_price`——没有零售价即不可售，
   必须从读面排除，MUST NOT 回落 B2B 价或商品主档 base_price。
2. **零售渠道未配置 = 店面关闭**：返回空集合，不回落成「全量商品可见」
   （那会把 B2B 货架直接公开出去）。
3. **不泄露内部口径**：响应不含 entity_id / supplier_id / 成本价 / 客户专属价。
   商品编码（catalog code）是对外商品把手，也是零售价规则的作用域键，故保留。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import uuid
from pathlib import Path
from datetime import date
from typing import Any

from fastapi import FastAPI, Request, Response

from fd_erp_vertical_templates.connectors.checkout import PayPalCheckout
from fd_erp_vertical_templates.conversion_events import ConversionLog, ORDER_KIND
from fd_erp_vertical_templates.coupons import CouponBook
from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.richtext import render as render_rich
from fd_erp_vertical_templates.promotions import PromoBook
from fd_erp_vertical_templates.qa import QaBook
from fd_erp_vertical_templates.reviews import ReviewBook
from fd_erp_vertical_templates.shop_profile import ShopProfile
from fd_erp_vertical_templates.stock import StockStore
from fd_erp_vertical_templates.storefront_theme import (delete_theme_file,
                                                        parse_theme,
                                                        read_theme_file,
                                                        theme_env,
                                                        validate_theme,
                                                        write_theme_file)

from .config import Settings
from .drivers import Drivers
from .envelope import list_shell, ok_shell, parse_page_params
from .errors import ApiError, adapt_exception
from .media import TYPE_BY_EXT, MediaStore, _sniff
from . import notify, tracking

#: 下单幂等：data_dir 下的持久档，存整份成功响应，同键重放直接回放——真实去重
#: 在编排层用订单号，这里只挡「客户端超时重试」这一类重复提交。
#: 键 (tenant, idempotency_key)；原子写 .tmp + os.replace，与 stock 的 released 台账同构。
#: 落盘是为了重启后仍认得同一个键（进程内 dict 重启即忘 ⇒ 同键会再下一单）。
#: shortcut: 多副本时各节点各一份文件，跨副本去重仍需共享存储或网关幂等；本档只修「重启丢键」。
_ORDER_IDEMPOTENCY: dict[str, dict[str, Any]] = {}
_IDEMPOTENCY_LOCK = __import__("threading").Lock()


#: 当前服务的租户/数据目录，由 register_storefront_face 绑定（模块级存折需要它）。
_IDEMPOTENCY_BOUND: tuple[str, str] | None = None


def _idempotency_path() -> Path | None:
    if _IDEMPOTENCY_BOUND is None:
        return None
    tenant_id, data_dir = _IDEMPOTENCY_BOUND
    return Path(data_dir) / f"order-idempotency-{tenant_id}.json"


def _bind_idempotency(tenant_id: str, data_dir: str) -> None:
    """绑定本进程的租户与 data_dir，并从盘上载回已记的键（重启后续用）。"""
    global _IDEMPOTENCY_BOUND
    _IDEMPOTENCY_BOUND = (tenant_id, data_dir)
    path = _idempotency_path()
    if path is None:
        return
    with _IDEMPOTENCY_LOCK:
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        for key, resp in (body.get("entries") or {}).items():
            if isinstance(resp, dict):
                _ORDER_IDEMPOTENCY[str(key)] = resp


def _remember_idempotency(key: str, resp: dict[str, Any]) -> None:
    import os as _os
    with _IDEMPOTENCY_LOCK:
        _ORDER_IDEMPOTENCY[key] = resp
        path = _idempotency_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps({"tenant_id": _IDEMPOTENCY_BOUND[0],
                                   "entries": _ORDER_IDEMPOTENCY},
                                  ensure_ascii=False) + "\n", encoding="utf-8")
        _os.replace(tmp, path)

#: ACP 购物车（change acp-carts）：进程内、每租户一份，无状态机（规范：cart 只有存在/404）。
#: shortcut: 重启即失；ACP cart 明确不是订单，转换到 checkout 在规范里也是推迟项。
_ACP_CARTS: dict[tuple[str, str], dict[str, Any]] = {}

#: PayPal 绑定（change storefront-payment-integrity）：order_ref → 为它创建的
#: paypal_order_id 与应付金额。捕获时校验回执与订单绑定、金额一致，防止拿他单回执
#: 把本单标记为已到账。键为 (tenant_id, order_ref)，持久化到 data_dir。
_PAYPAL_BINDINGS: dict[tuple[str, str], dict[str, Any]] = {}
_ACP_CART_MAX = 1000


def _today() -> str:
    return date.today().isoformat()


#: 公开读面的缓存头：短窗 public 缓存。商品与零售价按天变，故用日期作 ETag 的
#: 弱因子——同一天同样的商品集拿到同一 ETag，客户端可 304 省掉重传。
#: 只给列表/详情两条只读路径加，不碰任何写面（店面本版没有写面）。
_CACHE_CONTROL = "public, max-age=300, stale-while-revalidate=60"


def _etag(day: str, *parts: Any) -> str:
    """ETag 只含**摘要**，不含原文。

    两个理由：① HTTP 头是 latin-1，把 `keyword=可售` 这类非 ASCII 参数直接拼进头会
    抛 UnicodeEncodeError（500，实测）；② ETag 会被写入客户端缓存与日志，摘要不带
    用户输入原文。hash 只用于去重，不做安全用途。
    """
    raw = "\x1f".join(str(p) for p in (day, *parts))
    return 'W/"shop-' + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] + '"'


def _set_cache_headers(response, etag: str) -> None:
    response.headers["Cache-Control"] = _CACHE_CONTROL
    response.headers["ETag"] = etag


#: 公开读面限流：按来源地址的滑动窗（进程内，单副本）。店面是匿名面，没有调用者
#: 身份可归因，只能按地址计；单副本部署下进程内计数即可（多副本时各自计数会放宽
#: 上限，接管方是边缘层——见 STOREFRONT-API.md §3）。
_RATE_WINDOW_SECONDS = 60
_RATE_MAX_PER_WINDOW = 120
_RATE_BUCKETS: dict[str, list[float]] = {}


def _rate_check(client_host: str) -> None:
    import time
    now = time.monotonic()
    bucket = _RATE_BUCKETS.setdefault(client_host, [])
    cutoff = now - _RATE_WINDOW_SECONDS
    while bucket and bucket[0] < cutoff:
        bucket.pop(0)
    if len(bucket) >= _RATE_MAX_PER_WINDOW:
        raise ApiError("RATE_LIMITED_PUBLIC", "公开读面请求过密，请退避后重试")
    bucket.append(now)
    # 桶数上限：清理长期不再出现的来源，避免匿名面把内存撑成无界字典
    if len(_RATE_BUCKETS) > 10_000:
        for key in [k for k, v in _RATE_BUCKETS.items()
                    if not v or v[-1] < cutoff]:
            _RATE_BUCKETS.pop(key, None)


def _mask_phone(phone: Any) -> str:
    """脱敏收货人电话：保留首尾、掩中间（change storefront-privacy）。"""
    s = str(phone or "").strip()
    if len(s) <= 4:
        return "*" * len(s)
    if len(s) <= 7:
        return s[0] + "*" * (len(s) - 2) + s[-1]
    return s[:3] + "*" * (len(s) - 7) + s[-4:]


def register_storefront_face(app: FastAPI, settings: Settings,
                             drivers: Drivers) -> None:
    """注册 `/shop/{tenant}/...` 公开读面。"""

    #: 转化事件档（change shop-v2）：匿名、无 cookie，只记短期会话号 + 事件类型。
    conversion = ConversionLog(settings.tenant_id, settings.data_dir)
    #: 匿名优惠券库（change storefront-coupons）。
    coupons = CouponBook(settings.tenant_id, settings.data_dir)
    #: 商品图片对象存储（change storefront-media-rich-content）。
    media = MediaStore(settings)
    #: 商家自管库存（change merchant-managed-stock）。
    stock = StockStore(settings.tenant_id, settings.data_dir)
    #: 自动满减（change storefront-ops-batch）。
    promos = PromoBook(settings.tenant_id, settings.data_dir)
    #: 商品评价（change storefront-social-proof）。
    reviews = ReviewBook(settings.tenant_id, settings.data_dir)
    #: 营业开关/公告（change storefront-store-controls）。
    profile_book = ShopProfile(settings.tenant_id, settings.data_dir)
    #: 商品问答（change storefront-qa-and-picklist）。
    qa = QaBook(settings.tenant_id, settings.data_dir)

    def shop_context(tenant: str) -> Drivers:
        """公开面的「租户闸」：路径里的租户必须等于本进程绑定租户。

        与 `X-ERP-Tenant` 头同语义，但走路径参数——匿名访客不持有任何头。
        跨租户一律 404（不泄露存在性），与 UE 侧口径一致。
        """
        if tenant != settings.tenant_id:
            # 不回显请求里的租户名：越域探测者不该从错误体里读到「我发的确实是这个值」，
            # 更不该能据此区分「该租户存在/不存在」。全局 tenant 闸的 `requested_tenant`
            # 是给运维诊断用的（那边是认证态请求），公开面不适用。
            raise ApiError("NOT_FOUND", "店面不存在")
        return drivers

    def _require_merchant(request: Request) -> None:
        """商家动作授权（change: close-the-storefront-loop D1）。

        判据是**进程级令牌**，不是路径里的租户标识——后者是公开的，任何访客都知道。
        未配置令牌 ⇒ fail-closed 503（不回落到 `X-ERP-Tenant`，那正是被堵的洞）。
        """
        token = settings.merchant_token
        if not token:
            raise ApiError("MERCHANT_NOT_CONFIGURED",
                           "本进程未配置商家令牌，商家动作不可用")
        supplied = (request.headers.get("X-ERP-Merchant-Token") or "").strip()
        if not supplied or not hmac.compare_digest(supplied, token):
            raise ApiError("AUTH_REQUIRED",
                           "商家动作需有效的商家令牌（X-ERP-Merchant-Token）",
                           detail={"missing": "X-ERP-Merchant-Token"})

    def _refunded_total(events: list[dict[str, Any]], order_ref: str) -> str:
        total = 0.0
        for e in events:
            if e.get("record") == "refund_recorded" \
                    and e.get("order_ref") == order_ref \
                    and e.get("status") == "accepted":
                total += float((e.get("payload") or {}).get("amount") or 0)
        return f"{total:.2f}".rstrip("0").rstrip(".") if total else "0"

    def _payment_state(paid_sum: float, amount_total: Any) -> str:
        """到账覆盖度：0 待付 / 介于 0 与应付之间 partial / 达应付 received。"""
        try:
            amt = float(amount_total or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if paid_sum <= 0:
            return "awaiting_payment"
        if amt > 0 and paid_sum + 1e-9 < amt:
            return "partial"
        return "received"

    def _paid_sum_for(events: list[dict[str, Any]], order_ref: str) -> float:
        total = 0.0
        for e in events:
            if e.get("record") == "payment_received" \
                    and e.get("order_ref") == order_ref \
                    and e.get("status") == "accepted":
                try:
                    total += float((e.get("payload") or {}).get("amount") or 0)
                except (TypeError, ValueError):
                    continue
        return total

    def _order_email(d: Drivers, order_ref: str) -> str:
        try:
            for e in reversed(d.orders._events()):
                p2 = e.get("payload") or {}
                if e.get("record") == "order" and e.get("ref") == order_ref \
                        and "amount_total" in p2:
                    return str((p2.get("ship_to") or {}).get("email") or "")
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def _reserve_stock(d: Drivers, items: list[tuple[str, Any, str]]) -> dict:
        """统一预占（人工店面与 ACP 同口径）：展开套装组件后原子预占。"""
        reserve_lines = []
        for code, qty, variant in items:
            try:
                n = int(float(qty)) if qty not in (None, "") else 0
            except (TypeError, ValueError):
                n = 0
            if n <= 0:
                continue
            reserve_lines.append({"product_code": code, "qty": n,
                                  **({"variant_id": variant} if variant else {})})
            snap = d.master.find_by_code("product", code)
            for c in ((snap or {}).get("payload") or {}).get("components") or []:
                try:
                    cq = int(c.get("qty") or 0)
                except (TypeError, ValueError):
                    cq = 0
                if c.get("product_code") and cq > 0:
                    reserve_lines.append({"product_code": c["product_code"],
                                          "qty": n * cq})
        return stock.reserve(reserve_lines)

    def _stock_released_path():
        return Path(settings.data_dir) / f"stock-released-{settings.tenant_id}.json"

    def _load_released() -> set[str]:
        try:
            body = json.loads(_stock_released_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return set()
        return {str(x) for x in (body.get("released") or [])}

    def _save_released(refs: set[str]) -> None:
        import os as _os
        path = _stock_released_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps({"released": sorted(refs)}, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        _os.replace(tmp, path)

    def _release_order_stock(d: Drivers, order_ref: str) -> None:
        """取消订单回补预占：幂等；只释放真正预占过的键，绝不按订单行盲目重建。"""
        released = _load_released()
        if order_ref in released:
            return
        try:
            ev = d.orders._latest(order_ref)
        except TemplateError:
            return
        payload = ev.get("payload") or {}
        stored = payload.get("stock_reservation")
        if not isinstance(stored, dict) or not stored:
            for e in reversed(d.orders._events()):
                p2 = e.get("payload") or {}
                if e.get("ref") == order_ref and e.get("record") == "order" \
                        and isinstance(p2.get("stock_reservation"), dict) \
                        and p2.get("stock_reservation"):
                    stored = p2["stock_reservation"]
                    break
        if isinstance(stored, dict) and stored:
            stock.release({str(k): int(v) for k, v in stored.items()})
        released.add(order_ref)     # 未预占（未跟踪）也标记，重试不再处理
        _save_released(released)

    def _order_stock_reservation(d: Drivers, order_ref: str) -> dict[str, int]:
        """读订单当前记着的库存预占（cancel/改行回滚都按它还）。"""
        try:
            ev = d.orders._latest(order_ref)
        except TemplateError:
            return {}
        payload = ev.get("payload") or {}
        stored = payload.get("stock_reservation")
        if not isinstance(stored, dict) or not stored:
            for e in reversed(d.orders._events()):
                p2 = e.get("payload") or {}
                if e.get("ref") == order_ref and e.get("record") == "order" \
                        and isinstance(p2.get("stock_reservation"), dict) \
                        and p2.get("stock_reservation"):
                    stored = p2["stock_reservation"]
                    break
        return {str(k): int(v) for k, v in (stored or {}).items()}

    def _unmark_released(order_ref: str) -> None:
        """撤掉 released 标记（改行回滚后订单重新持有预占，取消时仍应回补）。"""
        released = _load_released()
        if order_ref in released:
            released.discard(order_ref)
            _save_released(released)

    def _sales_by_product(d: Drivers, days: int = 30) -> dict[str, dict[str, Any]]:
        """近 days 天销量/金额（从订单事件聚合；取消单不计）。"""
        from datetime import date as _d, timedelta as _td
        cutoff = (_d.today() - _td(days=days)).isoformat()
        events = d.orders._events()
        cancelled = {e.get("ref") for e in events
                     if e.get("record") == "order" and e.get("status") == "cancelled"}
        agg: dict[str, dict[str, Any]] = {}
        latest: dict[str, dict[str, Any]] = {}
        for e in events:
            if e.get("record") == "order":
                latest[e.get("ref")] = e     # 后写覆盖：确认/修改取代提案，按单去重
        for ref, e in latest.items():
            if ref in cancelled:
                continue
            p = e.get("payload") or {}
            day = str(p.get("day") or "")
            if day and day < cutoff:
                continue
            for ln in p.get("lines") or []:
                code = ln.get("product") or ln.get("product_code")
                if not code:
                    continue
                try:
                    q = int(float(ln.get("qty") or 0))
                except (TypeError, ValueError):
                    continue
                if q <= 0:
                    continue
                a = agg.setdefault(code, {"product": code, "qty": 0, "revenue": 0.0})
                a["qty"] += q
                try:
                    a["revenue"] += float(ln.get("line_total")
                                          or (float(ln.get("unit_price") or 0) * q))
                except (TypeError, ValueError):
                    pass
        return agg

    def _products_of(d: Drivers) -> list[dict[str, Any]]:
        day = _today()
        out: list[dict[str, Any]] = []
        channel = settings.retail_channel
        if not channel:
            return out
        for code in d.master.visible_product_codes(channel_id=channel):
            snap = d.master.find_by_code("product", code)
            if snap is None or snap.get("state") != "active":
                continue
            price = _retail_price(d, code, day)
            if price is None:
                continue
            payload = snap["payload"]
            out.append({"productId": code, "title": payload.get("name"),
                        "category": payload.get("category"),
                        "unit_price": price["unit_price"],
                        "currency": price["currency"]})
        return out

    def _retail_price(d: Drivers, code: str, day: str) -> dict[str, Any] | None:
        """零售取价：无可售零售价返回 None（调用方据此排除该商品）。"""
        channel = settings.retail_channel
        if not channel:
            return None
        out = d.pricing.resolve_retail_price(settings.tenant_id, channel, code, day)
        return out if out.get("sellable") else None

    def _card(d: Drivers, code: str, day: str) -> dict[str, Any] | None:
        snap = d.master.find_by_code("product", code)
        if snap is None or snap.get("state") != "active":
            return None
        price = _retail_price(d, code, day)
        if price is None:
            return None
        payload = snap["payload"]
        # 变体可售性（change retail-loop-hardening）：变体价自身成立即可售；
        # 缺变体价时靠基础零售价（本 card 存在即基础可售）。
        variants = []
        for v in payload.get("variants") or []:
            if not isinstance(v, dict):
                continue
            has_own = v.get("price") not in (None, "")
            vstock = stock.get(code, v.get("id"))
            variants.append({**v, "sellable": bool(has_own) or price is not None,
                             "stock": vstock})
        return {
            "productId": code,
            "title": payload.get("name"),
            "category": payload.get("category"),
            "images": payload.get("images") or [],
            "description": payload.get("description") or "",
            "description_html": render_rich(payload.get("description") or ""),
            "specs": payload.get("specs") or {},
            "variants": variants,
            "components": payload.get("components") or [],
            # 库存信号（change merchant-managed-stock）：商家跟踪则给真实可售数，否则 null。
            "stock": stock.get(code),
            "rating": reviews.summary(code),
            "unit_price": price["unit_price"],
            "currency": price["currency"],
            "price_source": price["rule_chain"][0]["rate_source"],
        }

    @app.get("/shop/{tenant}/products")
    async def shop_products(tenant: str, request: Request, response: Response):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        q = request.query_params
        offset, limit = parse_page_params(q.get("offset"), q.get("limit"))
        keyword = (q.get("keyword") or "").strip().lower()
        category = (q.get("categoryId") or "").strip()
        sort = (q.get("sort") or "").strip()
        day = _today()
        channel = settings.retail_channel
        codes = (d.master.visible_product_codes(channel_id=channel)
                 if channel else [])
        cards: list[dict[str, Any]] = []
        for code in codes:
            card = _card(d, code, day)
            if card is None:
                continue
            if keyword and keyword not in str(card["title"] or "").lower() \
                    and keyword not in code.lower():
                continue
            if category and str(card["category"] or "") != category:
                continue
            cards.append(card)
        if sort == "price_asc":
            cards.sort(key=lambda c: float(c["unit_price"]))
        elif sort == "price_desc":
            cards.sort(key=lambda c: float(c["unit_price"]), reverse=True)
        elif sort == "title":
            cards.sort(key=lambda c: str(c["title"] or ""))
        elif sort == "rating":
            def _rat(c):
                r = reviews.summary(c["productId"])
                return (r.get("avg") is not None, r.get("avg") or 0)
            cards.sort(key=_rat, reverse=True)
        elif sort == "sales":
            smap = _sales_by_product(d)
            cards.sort(key=lambda c: smap.get(c["productId"], {}).get("qty", 0),
                       reverse=True)
        body = list_shell(cards, offset=offset, limit=limit,
                          extra={"day": day,
                                 "channel": channel,
                                 "caliber_note": "只含零售渠道可见、已上架且有零售价的商品"})
        # ETag 只含「影响结果集的东西」（日期 + 渠道 + 过滤参数 + 窗口），不含任何
        # 内部标识；条件请求命中直接 304，省的是重传，不是重新计算。
        etag = _etag(day, channel, keyword, category, sort, offset, limit)
        _set_cache_headers(response, etag)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=dict(response.headers))
        return body

    @app.get("/shop/{tenant}/products/{product_id}")
    async def shop_product_detail(tenant: str, product_id: str,
                                  request: Request, response: Response):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        day = _today()
        channel = settings.retail_channel
        if not channel:
            raise ApiError("NOT_FOUND", "商品不存在或不可售",
                           detail={"productId": product_id})
        # 可见性先过渠道，再过零售价——与列表同一判据，避免「列表看不见、详情能打开」
        if product_id not in d.master.visible_product_codes(channel_id=channel):
            raise ApiError("NOT_FOUND", "商品不存在或不可售",
                           detail={"productId": product_id})
        card = _card(d, product_id, day)
        if card is None:
            raise ApiError("NOT_FOUND", "商品不存在或不可售",
                           detail={"productId": product_id})
        snap = d.master.find_by_code("product", product_id)
        card["units"] = snap["payload"].get("units") or []
        etag = _etag(day, channel, product_id)
        _set_cache_headers(response, etag)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=dict(response.headers))
        return ok_shell(card)

    # ---- 商品图片（change shop-v2 A）----
    # 图片落在租户数据目录 shop-assets/<tenant>/，经同一 API 公开读；发布产物只引用
    # 这个稳定 URL，不做二次拷贝（相对路径与对象存储 URL 都成立）。
    @app.get("/shop/{tenant}/assets/{name}")
    async def shop_asset(tenant: str, name: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        safe = Path(name).name                       # 掐掉任何路径分隔/上跳
        if safe != name or safe in ("", ".", ".."):
            raise ApiError("NOT_FOUND", "资源不存在", detail={})
        path = settings.data_path() / "shop-assets" / tenant / safe
        if not path.is_file():
            raise ApiError("NOT_FOUND", "资源不存在", detail={})
        ctype = mimetypes.guess_type(safe)[0] or "application/octet-stream"
        return Response(content=path.read_bytes(), media_type=ctype,
                        headers={"Cache-Control": "public, max-age=3600"})

    # ---- 转化事件（change shop-v2 C）----
    # 匿名、无 cookie：只收短期会话号 + 事件类型 + 可选商品/订单，写入即事实。
    @app.post("/shop/{tenant}/events", status_code=202)
    async def shop_record_event(tenant: str, body: dict[str, Any], request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        if not isinstance(body, dict):
            raise ApiError("INVALID_ARGUMENT", "事件须为 JSON 对象")
        try:
            ev = conversion.record(str(body.get("kind") or ""),
                                   session=str(body.get("session") or ""),
                                   product_code=body.get("productId"),
                                   order_ref=body.get("orderRef"),
                                   src=body.get("src"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell({"recorded": True, "kind": ev["kind"]})

    # ---- 零售下单（change establish-ai-native-ecommerce-stack 0.7/0.9）----
    # 匿名可下单：零售买家没有客户档案、没有登录态。归属用下单时给出的
    # 收货联系信息（ship_to），格式不对就拒；**绝不**回落成「某个默认客户」。
    # 幂等靠调用方的 Idempotency-Key 头：同键重放返回首次订单，不重复下单。

    @app.post("/shop/{tenant}/orders")
    async def shop_create_order(tenant: str, body: dict[str, Any],
                                request: Request, response: Response):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        channel = settings.retail_channel
        if not channel:
            raise ApiError("NOT_FOUND", "店面不存在")

        lines = body.get("lines")
        if not isinstance(lines, list) or not lines:
            raise ApiError("INVALID_ARGUMENT", "lines 须为非空数组",
                           detail={"missing": "lines"})
        rows = [(str(r.get("productId") or r.get("product_code") or "").strip(),
                 r.get("qty"), str(r.get("unit") or ""),
                 str(r.get("variantId") or r.get("variant_id") or "").strip())
                for r in lines if isinstance(r, dict)]
        if any(not code for code, _q, _u, _v in rows):
            raise ApiError("INVALID_ARGUMENT", "订单行缺 productId")
        for _code, _qty, _u, _v in rows:
            try:
                _fq = float(_qty)
            except (TypeError, ValueError):
                raise ApiError("INVALID_ARGUMENT", f"数量非法：{_qty!r}",
                               detail={"productId": _code})
            if _fq <= 0 or _fq != int(_fq):
                raise ApiError("INVALID_ARGUMENT", "数量须为正整数",
                               detail={"productId": _code})
        ship_to = body.get("shipTo")
        if not isinstance(ship_to, dict):
            raise ApiError("INVALID_ARGUMENT", "须提供收货信息 shipTo",
                           detail={"missing": "shipTo"})
        import re as _re
        email = str(ship_to.get("email") or "").strip()
        if email and not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ApiError("INVALID_ARGUMENT", "邮箱格式不正确", detail={"missing": "shipTo.email"})
        if email:
            ship_to = {**ship_to, "email": email}

        idem = (request.headers.get("idempotency-key") or "").strip()
        if idem:
            seen = _ORDER_IDEMPOTENCY.get(idem)
            if seen is not None:
                return ok_shell({**seen, "duplicate": True,
                                 "note": "同一 Idempotency-Key 已受理：返回首次订单"})

        # 委托身份（agent 代委托人下单）：两个头都由网关注入，客户端伪造不了
        # —— 网关会剥离并重注入（见 paas/server/routes/erp-proxy.js 的身份头纪律）。
        # 这里只做透传：有 grant_jti 才启用预算闸；无则按「人」下单（与改造前同）。
        grant_jti = (request.headers.get("X-ERP-Grant-Jti") or "").strip() or None
        grant_budget = (request.headers.get("X-ERP-Grant-Budget") or "").strip() or None
        if grant_jti and grant_budget:
            try:
                float(grant_budget)
            except ValueError as exc:
                raise ApiError("INVALID_ARGUMENT",
                               f"X-ERP-Grant-Budget 须为数字：{grant_budget!r}") from exc

        if not profile_book.is_open():
            raise ApiError("WORKFLOW_STATE", "本店暂停接单", detail={"open": False})
        coupon_rule = None
        coupon_code = str(body.get("couponCode") or body.get("coupon_code") or "").strip()
        if coupon_code:
            try:
                coupon_rule = coupons.validate(coupon_code, today=_today())
            except TemplateError as exc:
                raise adapt_exception(exc) from exc

        try:
            reservation = _reserve_stock(
                d, [(code, qty, variant) for code, qty, _unit, variant in rows])
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        try:
            out = d.orders.accept_prepaid_order(
                [{"product_code": code, "qty": qty,
                  **({"unit": unit} if unit else {}),
                  **({"variant_id": variant} if variant else {})}
                 for code, qty, unit, variant in rows],
                _today(), channel=channel, ship_to=ship_to,
                requested_by=("agent" if grant_jti else "storefront"),
                grant_jti=grant_jti, grant_budget=grant_budget,
                coupon_rule=coupon_rule,
                promo_rules=promos.active(_today()),
                stock_reservation=reservation["reserved"],
                buyer_note=str(body.get("note") or "").strip() or None,
                shipping_rule={"fee": profile_book.get().get("shipping_fee") or "0",
                               "free_over": profile_book.get().get("free_shipping_over")},
                stock_status=("verified" if reservation["tracked"] else "unverified"))
        except TemplateError as exc:
            stock.release(reservation["reserved"])   # 下单失败回滚预占
            raise adapt_exception(exc) from exc
        if coupon_rule:
            coupons.consume(coupon_code)      # 成功后计次（同键重放在上方已回放，不重复计）

        result = {"order_ref": out["order_ref"], "status": out["status"],
                  "amount_total": out["amount_total"],
                  "subtotal": out.get("subtotal"),
                  "discount": out.get("discount", "0"),
                  "shipping_fee": out.get("shipping_fee", "0"),
                  **({"coupon": out["coupon"]} if out.get("coupon") else {}),
                  **({"promo": out["promo"]} if out.get("promo") else {}),
                  "currency": out["currency"],
                  "settlement_mode": out["settlement_mode"],
                  "payment_state": out["payment_state"],
                  "stock_status": out.get("stock_status", "unverified"),
                  "lines": out["priced_lines"]}
        if idem:
            _remember_idempotency(idem, result)
        session = str(body.get("session") or "").strip()
        if session:
            try:
                conversion.record(ORDER_KIND, session=session,
                                  order_ref=out["order_ref"])
            except TemplateError:
                pass                              # 转化留痕失败不影响下单
        if email:
            notify.send_async(
                settings, email, f"订单已受理 {out['order_ref']}",
                f"您的订单 {out['order_ref']} 已受理，应付 {out['amount_total']} "
                f"{out['currency']}。付款方式见店面「付款」区；凭单号可查进度。")
        response.headers["Location"] = f"/shop/{tenant}/orders/{out['order_ref']}"
        response.headers["Cache-Control"] = "no-store"
        return ok_shell(result)

    @app.get("/shop/{tenant}/orders/{order_ref}")
    async def shop_get_order(tenant: str, order_ref: str, request: Request):
        """按订单号查零售单：只回零售单，B2B 订单号一律 404（不泄露存在性）。

        匿名可查是因为订单号本身是不透明随机串（`SO-` + 10 位 hex），买家下单后
        拿着它就能查状态；这也是「不要求登录」与「不泄露他人订单」之间的唯一解。
        """
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        try:
            ev = d.orders._latest(order_ref)
        except TemplateError as exc:
            raise ApiError("NOT_FOUND", "订单不存在", detail={}) from exc
        payload = ev.get("payload") or {}
        if ev.get("record") != "order":
            # B2B 订单走 UE 面（要客户身份）：这里不承认它的存在
            raise ApiError("NOT_FOUND", "订单不存在", detail={})
        if payload.get("settlement_mode") != "prepaid" or "amount_total" not in payload:
            # 取消事件只带 reason：订单事实取自最近一条带金额的订单事件
            for e in reversed(d.orders._events()):
                p2 = e.get("payload") or {}
                if e.get("ref") == order_ref and e.get("record") == "order" \
                        and p2.get("settlement_mode") == "prepaid" \
                        and "amount_total" in p2:
                    payload = p2
                    break
        if payload.get("settlement_mode") != "prepaid":
            raise ApiError("NOT_FOUND", "订单不存在", detail={})
        payments = [e for e in d.orders._events()
                    if e.get("record") == "payment_received"
                    and e.get("order_ref") == order_ref
                    and e.get("status") == "accepted"]
        shipments = [e.get("payload") or {} for e in d.orders._events()
                     if e.get("record") == "shipment"
                     and e.get("order_ref") == order_ref
                     and e.get("status") == "shipped"]
        ship = shipments[-1] if shipments else None
        tracking_state = "none"
        tracking_events: list[dict[str, Any]] = []
        if ship is not None and ship.get("tracking_no"):
            prov = tracking.provider(settings)
            if prov is None:
                tracking_state = "not_configured"
            else:
                try:
                    tracking_events = prov.query(str(ship.get("carrier") or ""),
                                                 str(ship.get("tracking_no")))
                    tracking_state = "ok"
                except Exception:  # noqa: BLE001 轨迹不可得不影响订单读取
                    tracking_state = "unavailable"
        receipts = [e for e in d.orders._events()
                    if e.get("record") == "receipt" and e.get("order_ref") == order_ref
                    and e.get("status") == "received"]
        returns = [e for e in d.orders._events()
                   if e.get("record") == "return_requested"
                   and e.get("order_ref") == order_ref
                   and e.get("status") == "pending"]
        decisions = [e for e in d.orders._events()
                     if e.get("record") == "return_decision"
                     and e.get("order_ref") == order_ref]
        decided = decisions[-1] if decisions else None
        _refunded = _refunded_total(d.orders._events(), order_ref)
        _amt = payload.get("amount_total")
        try:
            _rf = float(_refunded or 0); _am = float(_amt or 0)
        except (TypeError, ValueError):
            _rf = _am = 0.0
        _refund_state = ("none" if _rf <= 0 else
                         ("refunded" if _am and _rf >= _am else "refunded_partial"))
        timeline = []
        for e in d.orders._events():
            rec = e.get("record")
            relevant = ((rec == "order" and e.get("ref") == order_ref)
                        or (e.get("order_ref") == order_ref and rec in
                            ("payment_received", "shipment", "receipt",
                             "return_requested", "return_decision", "refund_recorded")))
            if not relevant:
                continue
            p3 = e.get("payload") or {}
            item = {"kind": rec,
                    "status": e.get("status") or e.get("event"),
                    "by": e.get("requested_by") or e.get("decided_by") or ""}
            if rec == "order":
                item["kind"] = f"order:{e.get('event')}"
            if rec in ("payment_received", "refund_recorded"):
                item["amount"] = p3.get("amount")
            if rec == "shipment":
                item["carrier"] = p3.get("carrier")
                item["tracking_no"] = p3.get("tracking_no")
                item["shipped_at"] = p3.get("shipped_at")
            if rec in ("return_requested", "return_decision"):
                item["reason"] = p3.get("reason")
            timeline.append(item)
        timeline = timeline[-30:]
        _rr = None
        if decided:
            _rr = (decided.get("payload") or {}).get("reason")
        elif returns:
            _rr = (returns[-1].get("payload") or {}).get("reason")
        return ok_shell({
            "order_ref": order_ref,
            "status": ev.get("status"),
            "amount_total": payload.get("amount_total"),
            "subtotal": payload.get("subtotal", payload.get("amount_total")),
            "discount": payload.get("discount", "0"),
            "shipping_fee": payload.get("shipping_fee", "0"),
            **({"coupon": payload["coupon"]} if payload.get("coupon") else {}),
            **({"promo": payload["promo"]} if payload.get("promo") else {}),
            "currency": payload.get("currency"),
            "lines": payload.get("lines") or [],
            "payment_state": _payment_state(_paid_sum_for(d.orders._events(), order_ref),
                                            payload.get("amount_total")),
            "stock_status": payload.get("stock_status") or "unverified",
            "refunded_total": _refunded,
            "refund_state": _refund_state,
            "timeline": timeline,
            "shipped_to": {"name": (payload.get("ship_to") or {}).get("name"),
                           "phone": _mask_phone((payload.get("ship_to") or {}).get("phone"))},
            **({"buyer_note": payload["buyer_note"]} if payload.get("buyer_note") else {}),
            "shipment": ({"carrier": ship.get("carrier"),
                          "tracking_no": ship.get("tracking_no"),
                          "shipped_at": ship.get("shipped_at")}
                         if ship else None),
            "tracking_state": tracking_state,
            "tracking_events": tracking_events,
            "fulfillment_state": ("received" if receipts else
                                  ("shipped" if ship else "pending")),
            "receipt_state": "received" if receipts else ("shipped" if ship else "pending"),
            "return_state": (decided.get("status") if decided
                             else ("requested" if returns else "none")),
            **({"return_reason": _rr} if _rr else {}),
        })

    @app.post("/shop/{tenant}/orders/{order_ref}/payment")
    async def shop_record_payment(tenant: str, order_ref: str,
                                  body: dict[str, Any], request: Request):
        """商家侧登记到账（首版：人工确认 + 凭据引用）。

        **要商家身份**（change: close-the-storefront-loop D1）：判据是进程级商家令牌
        （`X-ERP-Merchant-Token` ↔ `ERP_MERCHANT_TOKEN`），不再是「头与路径参数相等」——
        租户名就在公开路径里，那种判法等于没有鉴权。
        """
        _require_merchant(request)
        d = shop_context(tenant)
        try:
            out = d.orders.record_payment_received(
                order_ref,
                amount=str(body.get("amount") or ""),
                currency=str(body.get("currency") or settings.base_currency),
                proof_ref=str(body.get("proofRef") or ""),
                idempotency_key=body.get("idempotencyKey") or None,
                recorded_by=str(body.get("recordedBy") or "merchant"),
            )
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        _to = _order_email(d, order_ref)
        if _to:
            notify.send_async(settings, _to, f"已到账 {order_ref}",
                              f"您的订单 {order_ref} 已确认到账（{out.get('amount')} "
                              f"{out.get('currency')}）。商家将尽快发货。")
        return ok_shell(out)

    # ---- 商家操作面（change: close-the-storefront-loop D2）----
    # 命名空间 `/merchant/*` 刻意**不进 `SHOP_PATHS`**（匿名豁免清单）：这族路由
    # 过全局租户头闸 + 商家令牌，两道都在。

    @app.get("/shop/{tenant}/merchant/orders")
    async def shop_merchant_orders(tenant: str, request: Request,
                                   offset: int = 0, limit: int = 100,
                                   q: str | None = None):
        """商家订单列表：只含本租户的零售预付单（跨店不可能——一进程一租户）。"""
        _require_merchant(request)
        d = shop_context(tenant)
        events = d.orders._events()
        paid_sum: dict[str, float] = {}
        for e in events:
            if e.get("record") == "payment_received" and e.get("status") == "accepted":
                try:
                    paid_sum[e.get("order_ref")] = paid_sum.get(e.get("order_ref"), 0.0) + float(
                        (e.get("payload") or {}).get("amount") or 0)
                except (TypeError, ValueError):
                    continue
        latest: dict[str, dict[str, Any]] = {}
        for ev in events:
            payload = ev.get("payload") or {}
            if ev.get("record") == "order" \
                    and payload.get("settlement_mode") == "prepaid":
                latest[ev["ref"]] = ev   # 后写覆盖：确认事件代替提案事件
        handoffs = {(e.get("payload") or {}).get("order_ref")
                    for e in events if e.get("record") == "fulfillment_handoff"}
        full: dict[str, dict[str, Any]] = {}
        for e in events:
            p2 = e.get("payload") or {}
            if e.get("record") == "order" and "amount_total" in p2:
                full[e.get("ref")] = p2
        rows = [{
            "order_ref": ref,
            "status": ev.get("status"),
            # 优先真实下单时刻（含时分秒）；存量单无此字段时回落 day（关单侧据此降级）。
            "ordered_at": ((full.get(ref) or ev.get("payload") or {}).get("ordered_at")
                           or (full.get(ref) or ev.get("payload") or {}).get("day")),
            "amount_total": (full.get(ref) or ev.get("payload") or {}).get("amount_total"),
            "currency": (full.get(ref) or ev.get("payload") or {}).get("currency"),
            "payment_state": _payment_state(paid_sum.get(ref, 0.0),
                                            (full.get(ref) or ev.get("payload") or {}).get("amount_total")),
            "fulfillment_state": "handed_off" if ref in handoffs else "unfulfilled",
            "refunded_total": _refunded_total(events, ref),
            "buyer": ((full.get(ref) or ev.get("payload") or {}).get("ship_to") or {}).get("name") or "",
            "phone": ((full.get(ref) or ev.get("payload") or {}).get("ship_to") or {}).get("phone") or "",
        } for ref, ev in latest.items()]
        needle = str(q or "").strip().lower()
        if needle:
            rows = [r for r in rows if needle in r["order_ref"].lower()
                    or needle in str(r.get("buyer") or "").lower()
                    or needle in str(r.get("phone") or "")]
        rows.sort(key=lambda r: str(r.get("ordered_at") or ""), reverse=True)
        return list_shell(rows, offset=offset, limit=limit)

    @app.post("/shop/{tenant}/merchant/orders/{order_ref}/payment")
    async def shop_merchant_record_payment(tenant: str, order_ref: str,
                                           body: dict[str, Any],
                                           request: Request):
        """商家操作面里的到账登记（与 §2 的 payment 同语义，统一命名空间入口）。"""
        return await shop_record_payment(tenant, order_ref, body, request)

    @app.post("/shop/{tenant}/merchant/orders/{order_ref}/confirm")
    async def shop_merchant_confirm(tenant: str, order_ref: str, request: Request,
                                    body: dict[str, Any] | None = None):
        """履约确认（确认即放货）：未到账 409；已确认重复调用返回首次结论。"""
        _require_merchant(request)
        d = shop_context(tenant)
        try:
            latest = d.orders._latest(order_ref)
        except TemplateError as exc:
            raise ApiError("NOT_FOUND", "订单不存在") from exc
        payload = latest.get("payload") or {}
        if latest.get("record") != "order" \
                or payload.get("settlement_mode") != "prepaid":
            raise ApiError("NOT_FOUND", "订单不存在")
        if latest.get("status") == "confirmed":
            handoff = next((e.get("ref") for e in d.orders._events()
                            if e.get("record") == "fulfillment_handoff"
                            and (e.get("payload") or {}).get("order_ref") == order_ref),
                           None)
            return ok_shell({"order_ref": order_ref, "status": "confirmed",
                             "handoff_ref": handoff, "duplicate": True})
        _paid = _paid_sum_for(d.orders._events(), order_ref)
        if _payment_state(_paid, payload.get("amount_total")) != "received":
            raise ApiError("WORKFLOW_STATE", "订单未全额到账，不能确认发货",
                           detail={"paid": _paid,
                                   "amount_total": payload.get("amount_total")})
        decided_by = str((body or {}).get("decidedBy") or "merchant")
        try:
            out = d.orders.confirm_order(latest["request_id"],
                                         decided_by=decided_by)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    # ---- 发货（change shop-v2 D）----
    @app.post("/shop/{tenant}/merchant/orders/{order_ref}/shipment")
    async def shop_merchant_ship(tenant: str, order_ref: str, body: dict[str, Any],
                                 request: Request):
        """商家登记发货：仅已确认预付单；幂等；只记事实，不调物流。"""
        _require_merchant(request)
        d = shop_context(tenant)
        body = body if isinstance(body, dict) else {}
        try:
            out = d.orders.record_shipment(
                order_ref,
                carrier=str(body.get("carrier") or ""),
                tracking_no=str(body.get("trackingNo") or body.get("tracking_no") or ""),
                shipped_at=body.get("shippedAt"),
                recorded_by=str(body.get("recordedBy") or "merchant"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        _to = _order_email(d, order_ref)
        if _to:
            notify.send_async(settings, _to, f"已发货 {order_ref}",
                              f"您的订单 {order_ref} 已发货：{out.get('carrier')}，"
                              f"运单号 {out.get('tracking_no')}。")
        return ok_shell(out)

    # ---- 转化漏斗（change shop-v2 C）----
    @app.get("/shop/{tenant}/merchant/analytics")
    async def shop_merchant_analytics(tenant: str, request: Request,
                                      day: str | None = None):
        """商家读转化漏斗：由真实事件派生；无数据如实 0，不虚构。"""
        _require_merchant(request)
        shop_context(tenant)
        target = (day or _today())[:10]
        return ok_shell({"funnel": conversion.funnel(target),
                         "daily": conversion.daily(14)})

    # ---- 优惠券管理（change storefront-coupons）----
    @app.get("/shop/{tenant}/merchant/coupons")
    async def shop_merchant_coupons_list(tenant: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"coupons": coupons.list()})

    @app.post("/shop/{tenant}/merchant/coupons", status_code=201)
    async def shop_merchant_coupons_create(tenant: str, body: dict[str, Any],
                                           request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            rec = coupons.upsert(body if isinstance(body, dict) else {})
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(rec)

    @app.post("/shop/{tenant}/merchant/coupons/{code}/active")
    async def shop_merchant_coupons_active(tenant: str, code: str,
                                           request: Request,
                                           body: dict[str, Any] | None = None):
        _require_merchant(request)
        shop_context(tenant)
        try:
            rec = coupons.set_active(code, bool((body or {}).get("active")))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(rec)

    # ---- 商品图片（change storefront-media-rich-content）----
    @app.post("/shop/{tenant}/merchant/media", status_code=201)
    async def shop_merchant_media_upload(tenant: str, body: dict[str, Any],
                                         request: Request):
        """上传图片（base64）：仅栅格图，≤2MiB，魔数校验；返回站内 URL。"""
        _require_merchant(request)
        shop_context(tenant)
        if not media.configured():
            raise ApiError("NOT_WIRED", "未配置对象存储，图片上传不可用")
        if not isinstance(body, dict):
            raise ApiError("INVALID_ARGUMENT", "须为 JSON 对象")
        filename = str(body.get("filename") or "").strip()
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in TYPE_BY_EXT:
            raise ApiError("INVALID_ARGUMENT", "只接受栅格图 png/jpg/jpeg/webp/gif")
        raw = str(body.get("dataBase64") or body.get("data_base64") or "").strip()
        if not raw:
            raise ApiError("INVALID_ARGUMENT", "缺 dataBase64", detail={"missing": "dataBase64"})
        try:
            data = base64.b64decode(raw, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ApiError("INVALID_ARGUMENT", "dataBase64 不是合法 base64") from exc
        if len(data) > 2 * 1024 * 1024:
            raise ApiError("INVALID_ARGUMENT", "图片超过 2MiB")
        sniffed = _sniff(data)
        if sniffed is None:
            raise ApiError("INVALID_ARGUMENT", "图片内容不是可识别的栅格图")
        try:
            name = media.put(tenant, data, sniffed)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell({"name": name, "contentType": TYPE_BY_EXT[sniffed],
                         "url": f"/shop-api/shop/{tenant}/media/{name}"})

    @app.get("/shop/{tenant}/media/{name}")
    async def shop_media(tenant: str, name: str, request: Request):
        """站内代理读取图片（不暴露 RustFS）；带 nosniff 与缓存。"""
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        safe = Path(name).name
        if safe != name or safe in ("", ".", ".."):
            raise ApiError("NOT_FOUND", "图片不存在", detail={})
        try:
            data, ctype = media.get(tenant, safe)
        except TemplateError as exc:
            raise ApiError("NOT_FOUND", "图片不存在") from exc
        return Response(content=data, media_type=ctype,
                        headers={"X-Content-Type-Options": "nosniff",
                                 "Cache-Control": "public, max-age=86400"})

    # ---- 买家自助取消未付款单（change storefront-live-content-and-buyer-cancel）----
    @app.post("/shop/{tenant}/orders/{order_ref}/cancel")
    async def shop_buyer_cancel(tenant: str, order_ref: str, request: Request,
                                body: dict[str, Any] | None = None):
        """匿名凭单号取消未付款预付单；已到账/已确认拒绝；幂等。"""
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        reason = str((body or {}).get("reason") or "买家自助取消")[:200]
        try:
            out = d.orders.cancel_prepaid_order(order_ref, reason,
                                                requested_by="storefront")
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        if out.get("status") == "cancelled" and not out.get("duplicate"):
            _release_order_stock(d, order_ref)
        return ok_shell(out)

    @app.post("/shop/{tenant}/orders/{order_ref}/receipt")
    async def shop_buyer_receipt(tenant: str, order_ref: str, request: Request):
        """买家确认收货（已发货才可；幂等）。"""
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        try:
            out = d.orders.record_receipt(order_ref, recorded_by="buyer")
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    @app.post("/shop/{tenant}/orders/{order_ref}/return")
    async def shop_buyer_return(tenant: str, order_ref: str, request: Request,
                                body: dict[str, Any] | None = None):
        """买家退货申请（已到账才可；幂等）。"""
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        try:
            out = d.orders.request_return(
                order_ref, str((body or {}).get("reason") or ""), requested_by="buyer")
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    @app.post("/shop/{tenant}/merchant/orders/{order_ref}/return/decide")
    async def shop_merchant_return_decide(tenant: str, order_ref: str,
                                          body: dict[str, Any], request: Request):
        _require_merchant(request)
        d = shop_context(tenant)
        b = body if isinstance(body, dict) else {}
        try:
            out = d.orders.decide_return(
                order_ref, str(b.get("decision") or ""),
                str(b.get("reason") or ""), decided_by=str(b.get("decidedBy") or "merchant"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    # ---- 库存（change merchant-managed-stock）----
    @app.get("/shop/{tenant}/merchant/stock")
    async def shop_merchant_stock_get(tenant: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"stock": stock.all()})

    @app.get("/shop/{tenant}/merchant/stock/history")
    async def shop_merchant_stock_history(tenant: str, request: Request,
                                           code: str | None = None,
                                           limit: int = 50):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"history": stock.history(code=code, limit=limit)})

    @app.put("/shop/{tenant}/merchant/stock")
    async def shop_merchant_stock_put(tenant: str, body: dict[str, Any],
                                      request: Request):
        _require_merchant(request)
        shop_context(tenant)
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            raise ApiError("INVALID_ARGUMENT", "须提供 items 数组")
        try:
            updated = stock.set(items)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell({"stock": updated})

    # ---- 自动满减（change storefront-ops-batch）----
    @app.get("/shop/{tenant}/merchant/promos")
    async def shop_merchant_promos_list(tenant: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"promos": promos.list()})

    @app.post("/shop/{tenant}/merchant/promos", status_code=201)
    async def shop_merchant_promos_create(tenant: str, body: dict[str, Any],
                                          request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            rec = promos.upsert(body if isinstance(body, dict) else {})
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(rec)

    @app.post("/shop/{tenant}/merchant/promos/{promo_id}/active")
    async def shop_merchant_promos_active(tenant: str, promo_id: str,
                                          request: Request,
                                          body: dict[str, Any] | None = None):
        _require_merchant(request)
        shop_context(tenant)
        try:
            rec = promos.set_active(promo_id, bool((body or {}).get("active")))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(rec)

    # ---- 评价与公开满减（change storefront-social-proof）----
    @app.get("/shop/{tenant}/promotions")
    async def shop_public_promotions(tenant: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        active = promos.active(_today())
        return ok_shell({"promos": [{"id": p.get("id"),
                                     "threshold": p.get("threshold"),
                                     "reduce": p.get("reduce")} for p in active]})

    @app.get("/shop/{tenant}/products/{product_id}/reviews")
    async def shop_product_reviews(tenant: str, product_id: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        return ok_shell({"summary": reviews.summary(product_id),
                         "items": reviews.list(product_id)})

    @app.post("/shop/{tenant}/products/{product_id}/reviews", status_code=201)
    async def shop_product_review_add(tenant: str, product_id: str,
                                      body: dict[str, Any], request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        if not isinstance(body, dict):
            raise ApiError("INVALID_ARGUMENT", "须为 JSON 对象")
        try:
            rec = reviews.add(product_id, body.get("rating"), body.get("text") or "",
                             image=body.get("image") or "",
                             images=body.get("images") if isinstance(body.get("images"), list) else None)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(rec)

    @app.get("/shop/{tenant}/merchant/reviews")
    async def shop_merchant_reviews(tenant: str, request: Request,
                                    product: str | None = None,
                                    status: str | None = None):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"reviews": reviews.list(product, status=status)})

    @app.delete("/shop/{tenant}/merchant/reviews/{review_id}")
    async def shop_merchant_review_delete(tenant: str, review_id: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"deleted": reviews.delete(review_id)})

    @app.post("/shop/{tenant}/merchant/reviews/{review_id}/approve")
    async def shop_merchant_review_approve(tenant: str, review_id: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            return ok_shell(reviews.set_status(review_id, "approved"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    @app.post("/shop/{tenant}/merchant/reviews/{review_id}/reject")
    async def shop_merchant_review_reject(tenant: str, review_id: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            return ok_shell(reviews.set_status(review_id, "rejected"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    @app.post("/shop/{tenant}/merchant/reviews/{review_id}/reply")
    async def shop_merchant_review_reply(tenant: str, review_id: str,
                                         body: dict[str, Any], request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            return ok_shell(reviews.reply(review_id, str((body or {}).get("text") or "")))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    @app.get("/shop/{tenant}/merchant/orders.csv")
    async def shop_merchant_orders_csv(tenant: str, request: Request,
                                       start: str | None = None, end: str | None = None,
                                       status: str | None = None):
        """导出订单 CSV（全部或按日期/状态筛选），供对账。"""
        _require_merchant(request)
        d = shop_context(tenant)
        events = d.orders._events()
        paid_sum: dict[str, float] = {}
        for e in events:
            if e.get("record") == "payment_received" and e.get("status") == "accepted":
                try:
                    paid_sum[e.get("order_ref")] = paid_sum.get(e.get("order_ref"), 0.0) + float(
                        (e.get("payload") or {}).get("amount") or 0)
                except (TypeError, ValueError):
                    continue
        latest: dict[str, dict[str, Any]] = {}
        for e in events:
            if e.get("record") != "order":
                continue
            ref = e.get("ref")
            p2 = e.get("payload") or {}
            if "amount_total" in p2:
                latest[ref] = {**e, "payload": p2}
            elif ref in latest:
                latest[ref]["status"] = e.get("status")
        def esc(v: Any) -> str:
            s2 = str(v if v is not None else "")
            return '"' + s2.replace('"', '""') + '"' if any(c in s2 for c in ',"\n') else s2
        out = ["order_ref,day,status,payment,amount,currency,coupon,promo,buyer_note,name,lines"]
        for ref, e in latest.items():
            p2 = e.get("payload") or {}
            day = str(p2.get("day") or "")
            st = e.get("status") or ""
            if start and day and day < start:
                continue
            if end and day and day > end:
                continue
            if status and st != status:
                continue
            coupon = (p2.get("coupon") or {}).get("code") or ""
            promo = (p2.get("promo") or {}).get("reduce") or ""
            lines = "; ".join(f"{ln.get('product')}x{ln.get('qty')}"
                              for ln in p2.get("lines") or [])
            out.append(",".join(esc(x) for x in [
                ref, day, st, _payment_state(paid_sum.get(ref, 0.0), p2.get("amount_total")),
                p2.get("amount_total"), p2.get("currency"), coupon, promo,
                p2.get("buyer_note") or "", (p2.get("ship_to") or {}).get("name") or "",
                lines]))
        return Response(content=chr(10).join(out) + chr(10), media_type="text/csv",
                        headers={"Content-Disposition":
                                 f'attachment; filename="orders-{tenant}.csv"'})

    # ---- 营业开关/公告（change storefront-store-controls）----
    @app.get("/shop/{tenant}/merchant/profile")
    async def shop_merchant_profile_get(tenant: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell(profile_book.get())

    @app.put("/shop/{tenant}/merchant/profile")
    async def shop_merchant_profile_put(tenant: str, body: dict[str, Any],
                                        request: Request):
        _require_merchant(request)
        shop_context(tenant)
        body = body if isinstance(body, dict) else {}
        try:
            out = profile_book.set(
                open=body.get("open"), announcement=body.get("announcement"),
                hours=body.get("hours"),
                **{k: body[k] for k in ("about", "shipping_policy", "returns_policy",
                                        "shipping_fee", "free_shipping_over")
                   if k in body})
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    # ---- 商家报表（change storefront-insights-and-favorites）----
    @app.get("/shop/{tenant}/merchant/reports")
    async def shop_merchant_reports(tenant: str, request: Request):
        _require_merchant(request)
        d = shop_context(tenant)
        sales = _sales_by_product(d)
        top = sorted(sales.values(), key=lambda x: x["qty"], reverse=True)[:10]
        low = [{"code": k, "qty": v} for k, v in stock.all().items() if v <= 5]
        # 券/满减使用统计（近30天，取消单不计）
        from datetime import date as _d, timedelta as _td
        cutoff = (_d.today() - _td(days=30)).isoformat()
        evs = d.orders._events()
        cancelled = {e.get("ref") for e in evs
                     if e.get("record") == "order" and e.get("status") == "cancelled"}
        latest: dict[str, dict[str, Any]] = {}
        order_day: dict[str, str] = {}
        for e in evs:
            if e.get("record") != "order":
                continue
            ref = e.get("ref")
            latest[ref] = e            # 后写覆盖：确认/修改取代提案，按单去重
            d0 = str((e.get("payload") or {}).get("day") or "")
            if d0:
                order_day[ref] = d0
        cancel_reasons: dict[str, int] = {}
        for e in evs:
            if e.get("record") != "order" or e.get("status") != "cancelled":
                continue
            day = order_day.get(e.get("ref")) or str((e.get("payload") or {}).get("day") or "")
            if day and day < cutoff:
                continue      # 取消原因限定近 30 天（按原订单日）
            rsn = str((e.get("payload") or {}).get("reason") or "未注明")
            cancel_reasons[rsn] = cancel_reasons.get(rsn, 0) + 1
        coupons: dict[str, int] = {}
        promos_use: dict[str, int] = {}
        for ref, e in latest.items():
            if ref in cancelled:
                continue
            p2 = e.get("payload") or {}
            day = str(p2.get("day") or "")
            if day and day < cutoff:
                continue
            cp = p2.get("coupon") or {}
            if cp.get("code"):
                coupons[cp["code"]] = coupons.get(cp["code"], 0) + 1
            pr = p2.get("promo") or {}
            if pr.get("id"):
                promos_use[pr["id"]] = promos_use.get(pr["id"], 0) + 1
        return ok_shell({"days": 30, "top_products": top, "low_stock": low,
                         "sources": conversion.sources(30),
                         "coupons": [{"code": k, "count": v} for k, v in
                                     sorted(coupons.items(), key=lambda x: -x[1])],
                         "promos": [{"id": k, "count": v} for k, v in
                                    sorted(promos_use.items(), key=lambda x: -x[1])],
                         "cancellations": [{"reason": k, "count": v} for k, v in
                                           sorted(cancel_reasons.items(),
                                                  key=lambda x: -x[1])[:10]]})

    # ---- 订单找回与店铺评分（change storefront-recovery-and-rating）----
    @app.post("/shop/{tenant}/orders/lookup")
    async def shop_order_lookup(tenant: str, body: dict[str, Any], request: Request):
        """买家凭手机号+收货人找回近 90 天订单（最小字段，限流）。"""
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        b = body if isinstance(body, dict) else {}
        phone = str(b.get("phone") or "").strip()
        name = str(b.get("name") or "").strip()
        if not phone or not name:
            raise ApiError("INVALID_ARGUMENT", "须提供手机号与收货人",
                           detail={"missing": "phone/name"})
        from datetime import date as _d, timedelta as _td
        cutoff = (_d.today() - _td(days=90)).isoformat()
        events = d.orders._events()
        paid_sum: dict[str, float] = {}
        for e in events:
            if e.get("record") == "payment_received" and e.get("status") == "accepted":
                try:
                    paid_sum[e.get("order_ref")] = paid_sum.get(e.get("order_ref"), 0.0) + float(
                        (e.get("payload") or {}).get("amount") or 0)
                except (TypeError, ValueError):
                    continue
        cancelled = {e.get("ref") for e in events
                     if e.get("record") == "order" and e.get("status") == "cancelled"}
        full: dict[str, dict[str, Any]] = {}
        latest_status: dict[str, str] = {}
        for e in events:
            if e.get("record") != "order":
                continue
            ref = e.get("ref")
            latest_status[ref] = e.get("status")
            p2 = e.get("payload") or {}
            if "amount_total" in p2:
                full[ref] = p2
        out = []
        for ref, p2 in full.items():
            ship = p2.get("ship_to") or {}
            if str(ship.get("phone") or "").strip() != phone:
                continue
            if str(ship.get("name") or "").strip() != name:
                continue
            day = str(p2.get("day") or "")
            if day and day < cutoff:
                continue
            out.append({"order_ref": ref,
                        "ordered_at": (p2.get("ordered_at") or day),
                        "status": "cancelled" if ref in cancelled else latest_status.get(ref),
                        "payment_state": _payment_state(paid_sum.get(ref, 0.0),
                                                        p2.get("amount_total")),
                        "amount_total": p2.get("amount_total"),
                        "currency": p2.get("currency")})
        out.sort(key=lambda x: str(x.get("ordered_at") or ""), reverse=True)
        return ok_shell({"orders": out[:20], "truncated": len(out) > 20})

    @app.get("/shop/{tenant}/rating")
    async def shop_rating(tenant: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        rows = reviews.list(None, status="approved")
        if not rows:
            return ok_shell({"avg": None, "count": 0})
        avg = round(sum(int(r.get("rating") or 0) for r in rows) / len(rows), 2)
        return ok_shell({"avg": avg, "count": len(rows)})

    # ---- 商品问答（change storefront-qa-and-picklist）----
    @app.get("/shop/{tenant}/products/{product_id}/questions")
    async def shop_product_questions(tenant: str, product_id: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        return ok_shell({"questions": qa.list(product_id)})

    @app.post("/shop/{tenant}/products/{product_id}/questions", status_code=201)
    async def shop_product_question_add(tenant: str, product_id: str,
                                        body: dict[str, Any], request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        try:
            rec = qa.add(product_id, str((body or {}).get("question") or ""))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(rec)

    @app.get("/shop/{tenant}/merchant/questions")
    async def shop_merchant_questions(tenant: str, request: Request,
                                      product: str | None = None,
                                      status: str | None = None):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({"questions": qa.list(product, status=status)})

    @app.post("/shop/{tenant}/merchant/questions/{qa_id}/approve")
    async def shop_merchant_qa_approve(tenant: str, qa_id: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            return ok_shell(qa.set_status(qa_id, "approved"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    @app.post("/shop/{tenant}/merchant/questions/{qa_id}/reject")
    async def shop_merchant_qa_reject(tenant: str, qa_id: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            return ok_shell(qa.set_status(qa_id, "rejected"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    @app.post("/shop/{tenant}/merchant/questions/{qa_id}/answer")
    async def shop_merchant_qa_answer(tenant: str, qa_id: str,
                                      body: dict[str, Any], request: Request):
        _require_merchant(request)
        shop_context(tenant)
        try:
            return ok_shell(qa.answer(qa_id, str((body or {}).get("answer") or "")))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    # ---- 付款指引（change: close-the-storefront-loop D4）----
    # 投影租户清单的 `settlement`/`payee` 面向买家：收款去向本就该给买家看。
    # 未声明 ⇒ 如实 NOT_WIRED（不造默认收款账户，也不假装可在线支付）。

    def _payment_payload() -> dict[str, Any] | None:
        """付款指引投影（租户声明）；未声明返回 None（两个读面共用这一份口径）。"""
        settlement = (settings.storefront_settlement or "").strip()
        payee = (settings.storefront_payee or "").strip()
        if not settlement or not payee:
            return None
        channel = (settings.storefront_payment or "manual").strip() or "manual"
        if channel not in ("aggregate", "static_qr", "manual"):
            channel = "manual"
        qr = (settings.storefront_payment_qr or "").strip() or None
        if channel == "static_qr" and not qr:
            channel = "manual"          # 声明了静态码却没码 → 如实降级人工
        out: dict[str, Any] = {"settlement": settlement, "payee": payee,
                               "channel": channel, "qr_url": qr,
                               "note": "钱进商家自有账户；平台不经手资金"}
        if channel in ("static_qr", "aggregate"):
            out["instructions"] = ("请扫描收款码并向上述收款账户付款，转账备注填写订单号；"
                                   "付款后凭订单号在店面查询到账状态。"
                                   if qr else "请按商家给定方式付款，备注填写订单号。")
        else:
            out["instructions"] = ("请向上述收款账户转账，转账备注填写订单号；"
                                   "付款后凭订单号在店面查询到账状态。")
        return out

    @app.get("/shop/{tenant}/payment-instructions")
    async def shop_payment_instructions(tenant: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        payment = _payment_payload()
        if payment is None:
            raise ApiError("NOT_WIRED", "本店未声明收款方式，暂无法付款",
                           detail={"missing": "settlement/payee"})
        return ok_shell(payment)

    # ---- 店面资料（change merchant-storefront-theming）----
    # 装修的唯一真源：生成器只消费这里返回的已解析主题，绝不自己合并第二遍。

    def _resolved_theme() -> dict[str, Any]:
        """主题解析：租户主题文件 > 部署 env > 默认预设（change merchant-storefront-console）。

        文件坏不致命：回落到 env 并在结果里带 `file_error`，店面永远可读。
        """
        declared, file_error = read_theme_file(settings.data_dir)
        if declared is not None:
            parsed = parse_theme(declared)
            parsed["source"] = "file"
            parsed["declared_theme"] = declared
            if file_error:
                parsed["file_error"] = file_error
            return parsed
        env_raw = (settings.storefront_theme or "").strip()
        parsed = theme_env(env_raw or None)
        parsed["source"] = "env" if env_raw else "default"
        parsed["declared_theme"] = None
        if file_error:
            parsed["file_error"] = file_error
        return parsed

    @app.get("/shop/{tenant}/storefront-profile")
    async def shop_storefront_profile(tenant: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        return ok_shell({
            "shop_title": (settings.storefront_title or "").strip() or None,
            "payment": _payment_payload(),
            "theme": _resolved_theme(),
            "open": profile_book.is_open(),
            "hours": profile_book.get().get("hours"),
            "announcement": profile_book.get().get("announcement") or "",
            "about": profile_book.get().get("about") or "",
            "shipping_policy": profile_book.get().get("shipping_policy") or "",
            "returns_policy": profile_book.get().get("returns_policy") or "",
            "shipping_fee": profile_book.get().get("shipping_fee") or "0",
            "free_shipping_over": profile_book.get().get("free_shipping_over"),
        })

    # ---- 商家装修读写（change merchant-storefront-console D3）----

    @app.delete("/shop/{tenant}/merchant/theme")
    async def shop_merchant_theme_delete(tenant: str, request: Request):
        """删除租户主题文件：回到部署 env / 默认预设（控制台的「恢复部署主题」）。"""
        _require_merchant(request)
        shop_context(tenant)
        removed = delete_theme_file(settings.data_dir)
        return ok_shell({"deleted": removed, "theme": _resolved_theme()})

    @app.get("/shop/{tenant}/merchant/theme")
    async def shop_merchant_theme_get(tenant: str, request: Request):
        _require_merchant(request)
        shop_context(tenant)
        return ok_shell({
            "shop_title": (settings.storefront_title or "").strip() or None,
            "theme": _resolved_theme(),
        })

    @app.put("/shop/{tenant}/merchant/theme")
    async def shop_merchant_theme_put(tenant: str, body: dict[str, Any],
                                      request: Request):
        _require_merchant(request)
        shop_context(tenant)
        if not isinstance(body, dict):
            raise ApiError("INVALID_ARGUMENT", "主题须为 JSON 对象")
        problems = validate_theme(body)
        if problems:
            raise ApiError("INVALID_ARGUMENT", "主题不合法，未保存",
                           detail={"problems": problems})
        write_theme_file(settings.data_dir, body)
        return ok_shell({"saved": True, "theme": _resolved_theme()})

    # ---- 商家变更暂存（change merchant-write-lane）----

    @app.get("/shop/{tenant}/merchant/changes")
    async def merchant_changes_list(tenant: str, request: Request,
                                    status: str | None = None):
        _require_merchant(request)
        d = shop_context(tenant)
        return ok_shell(d.merchant_changes.list(status=status))

    @app.post("/shop/{tenant}/merchant/changes", status_code=201)
    async def merchant_changes_stage(tenant: str, body: dict[str, Any],
                                     request: Request):
        _require_merchant(request)
        d = shop_context(tenant)
        items = body.get("items") or []
        for it in items:
            if isinstance(it, dict) and not it.get("channel"):
                it["channel"] = settings.retail_channel
        try:
            change = d.merchant_changes.stage(
                str(body.get("kind") or ""), items,
                note=body.get("note"), requested_by=str(body.get("requestedBy") or "merchant"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(change)

    @app.post("/shop/{tenant}/merchant/changes/{change_id}/apply")
    async def merchant_changes_apply(tenant: str, change_id: str, request: Request,
                                     body: dict[str, Any] | None = None):
        _require_merchant(request)
        d = shop_context(tenant)
        try:
            out = d.merchant_changes.apply(
                change_id, master=d.master, pricing=d.pricing,
                decided_by=str((body or {}).get("decidedBy") or "merchant"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    @app.post("/shop/{tenant}/merchant/changes/{change_id}/discard")
    async def merchant_changes_discard(tenant: str, change_id: str, request: Request,
                                       body: dict[str, Any] | None = None):
        _require_merchant(request)
        d = shop_context(tenant)
        try:
            out = d.merchant_changes.discard(
                change_id, decided_by=str((body or {}).get("decidedBy") or "merchant"),
                reason=(body or {}).get("reason"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell(out)

    # ---- ACP checkout（change acp-checkout-surface）----
    # 外部 AI 买家经 ACP 建会话（= 预付单）、查状态、complete 拿付款指引。
    # 三条硬纪律：金额只由服务端取价；到账仍只能由商家写入；未实现的动作不声明。

    ACP_API_VERSION = "2026-04-17"
    #: MCP 协议版本与 ACP 版本相互独立；声明支持的标准 MCP 版本（客户端挑一个）。
    MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

    def _acp_payment_handler() -> dict[str, Any]:
        payment = _payment_payload() or {}
        return {"handler": "seller_backed",
                "note": "钱进商家自有账户；平台不经手资金，不代收、不分账",
                "instructions": payment.get("instructions"),
                "payee": payment.get("payee"),
                "settlement": payment.get("settlement")}

    def _acp_session(d: Drivers, order_ref: str) -> dict[str, Any]:
        try:
            ev = d.orders._latest(order_ref)
        except TemplateError as exc:
            raise ApiError("NOT_FOUND", "会话不存在", detail={}) from exc
        payload = ev.get("payload") or {}
        if ev.get("record") != "order":
            raise ApiError("NOT_FOUND", "会话不存在", detail={})
        if payload.get("settlement_mode") != "prepaid" or "amount_total" not in payload:
            for e in reversed(d.orders._events()):
                p2 = e.get("payload") or {}
                if e.get("ref") == order_ref and e.get("record") == "order" \
                        and p2.get("settlement_mode") == "prepaid" \
                        and "amount_total" in p2:
                    payload = p2
                    break
        if payload.get("settlement_mode") != "prepaid":
            raise ApiError("NOT_FOUND", "会话不存在", detail={})
        paid = any(e.get("record") == "payment_received"
                   and e.get("order_ref") == order_ref
                   and e.get("status") == "accepted"
                   for e in d.orders._events())
        amount = str(payload.get("amount_total") or "")
        currency = str(payload.get("currency") or settings.base_currency)
        lines = []
        for ln in payload.get("lines") or []:
            lines.append({"id": f"{order_ref}:{ln.get('product')}",
                          "item_id": ln.get("product"),
                          "name": ln.get("product"),
                          "quantity": int(float(ln.get("qty") or 0)),
                          "unit_amount": int(round(float(ln.get("unit_price") or 0) * 100)),
                          "currency": ln.get("currency") or currency})
        messages = [] if paid else [{"type": "info",
                                     "text": (_payment_payload() or {}).get(
                                         "instructions") or "请按商家指引付款"}]
        canceled = ev.get("status") == "cancelled"
        return {
            "id": order_ref,
            "status": ("canceled" if canceled
                       else "completed" if paid else "ready_for_payment"),
            "currency": currency,
            "line_items": lines,
            "totals": [{"type": "subtotal", "amount": int(round(float(amount or 0) * 100))},
                       {"type": "total", "amount": int(round(float(amount or 0) * 100))}],
            "messages": messages,
            "payment": _acp_payment_handler(),
            "refunded_total": _refunded_total(d.orders._events(), order_ref),
        }

    def _acp_create(d: Drivers, body: dict[str, Any],
                    request: Request, tenant: str) -> dict[str, Any]:
        idem = (request.headers.get("idempotency-key") or "").strip()
        if idem:
            seen = _ORDER_IDEMPOTENCY.get("acp:" + idem)
            if seen is not None:
                return seen
        cart_id = str(body.get("cart_id") or "").strip()
        if cart_id:
            # 本店扩展：由 ACP cart 转结账会话（规范里 cart→checkout 是推迟项；
            # 这里只做"读行 + 建单 + 取消篮"，不引入新的订单语义）。
            cart = _ACP_CARTS.get((tenant, cart_id))
            if cart is None:
                raise ApiError("NOT_FOUND", "购物车不存在", detail={})
            lines = [{"product_code": ln["item_id"], "qty": ln["quantity"]}
                     for ln in cart["lines"]]
        else:
            items = body.get("line_items") or body.get("items") or []
            if not isinstance(items, list) or not items:
                raise ApiError("INVALID_ARGUMENT",
                               "须提供 line_items 或 cart_id",
                               detail={"missing": "line_items/cart_id"})
            lines = []
            for it in items:
                if not isinstance(it, dict):
                    raise ApiError("INVALID_ARGUMENT", "line_item 须为对象")
                code = str(it.get("item_id") or it.get("id") or "").strip()
                qty = it.get("quantity")
                if not code or not isinstance(qty, int) or qty < 1:
                    raise ApiError("INVALID_ARGUMENT",
                                   "line_item 须含 item_id 与正整数 quantity",
                                   detail={"item": it})
                lines.append({"product_code": code, "qty": qty})
        buyer = body.get("buyer") or {}
        ship_to = {"name": str(buyer.get("name") or "").strip(),
                   "phone": str(buyer.get("phone") or "").strip(),
                   "address": str(buyer.get("address") or "").strip()}
        missing = [k for k in ("name", "phone") if not ship_to[k]]
        if missing:
            raise ApiError("INVALID_ARGUMENT",
                           "会话缺少收货联系信息",
                           detail={"missing": ["buyer." + k for k in missing]})
        channel = settings.retail_channel
        if not channel:
            raise ApiError("NOT_FOUND", "店面不存在")
        if not profile_book.is_open():
            raise ApiError("WORKFLOW_STATE", "本店暂停接单", detail={"open": False})
        try:
            reservation = _reserve_stock(
                d, [(ln["product_code"], ln["qty"], "") for ln in lines])
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        try:
            out = d.orders.accept_prepaid_order(
                lines, _today(), channel=channel, ship_to=ship_to,
                requested_by="acp",
                stock_reservation=reservation["reserved"],
                shipping_rule={"fee": profile_book.get().get("shipping_fee") or "0",
                               "free_over": profile_book.get().get("free_shipping_over")},
                stock_status=("verified" if reservation["tracked"] else "unverified"))
        except TemplateError as exc:
            stock.release(reservation["reserved"])   # 下单失败回滚预占
            raise adapt_exception(exc) from exc
        view = _acp_session(d, out["order_ref"])
        if cart_id:
            _ACP_CARTS.pop((tenant, cart_id), None)   # 篮已转单，按规范无状态机
            _save_carts()
        if idem:
            _remember_idempotency("acp:" + idem, view)
        return view

    @app.post("/shop/{tenant}/acp/checkout_sessions", status_code=201)
    async def acp_create_checkout(tenant: str, body: dict[str, Any],
                                  request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        return ok_shell(_acp_create(shop_context(tenant), body, request, tenant))

    @app.get("/shop/{tenant}/acp/checkout_sessions/{session_id}")
    async def acp_get_checkout(tenant: str, session_id: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        return ok_shell(_acp_session(shop_context(tenant), session_id))

    @app.post("/shop/{tenant}/acp/checkout_sessions/{session_id}")
    async def acp_update_checkout(tenant: str, session_id: str,
                                  body: dict[str, Any], request: Request):
        """ACP update：只改未付款预付单的商品行（重取价、旧提案 superseded）。"""
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        items = body.get("line_items") or body.get("items") or []
        lines = [{"product_code": str(it.get("item_id") or it.get("id") or "").strip(),
                  "qty": it.get("quantity")}
                 for it in items if isinstance(it, dict)]
        buyer = body.get("buyer") or {}
        ship = {k: buyer.get(k) for k in ("name", "phone", "address") if buyer.get(k)}
        # 改行必须动库存：先记住旧预占，释放后按新行重预占，新预占随 amend 落到
        # 订单上。新预占失败时把旧预占还回去、恢复 released 标记，保证原单原状——
        # 绝不半落（旧行没预占、新行也没预占）。
        old_reservation = _order_stock_reservation(d, session_id)
        _release_order_stock(d, session_id)
        try:
            reservation = _reserve_stock(
                d, [(ln["product_code"], ln["qty"], "") for ln in lines])
        except TemplateError as exc:
            # 回滚：把旧预占还回去，并撤掉 released 标记（否则后续取消不再回补）。
            if old_reservation:
                stock.reserve([{"product_code": k, "qty": n}
                               for k, n in old_reservation.items()])
            _unmark_released(session_id)
            raise adapt_exception(exc) from exc
        try:
            d.orders.amend_prepaid_order(
                session_id, lines, _today(), channel=settings.retail_channel,
                ship_to=ship or None, requested_by="acp",
                stock_reservation=reservation["reserved"])
        except TemplateError as exc:
            stock.release(reservation["reserved"])   # amend 失败回滚新预占
            _unmark_released(session_id)
            raise adapt_exception(exc) from exc
        # amend 成功：订单现在持有新预占，撤掉 released 标记，否则之后取消
        # 会因「已释放」跳过回补，把新预占永久漏掉。
        _unmark_released(session_id)
        return ok_shell(_acp_session(d, session_id))

    @app.post("/shop/{tenant}/acp/checkout_sessions/{session_id}/complete")
    async def acp_complete_checkout(tenant: str, session_id: str,
                                    request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        # seller-backed：不写到账，只回付款指引（到账仍由商家凭据登记）
        return ok_shell(_acp_session(shop_context(tenant), session_id))

    @app.post("/shop/{tenant}/acp/checkout_sessions/{session_id}/cancel")
    async def acp_cancel_checkout(tenant: str, session_id: str,
                                  request: Request,
                                  body: dict[str, Any] | None = None):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        reason = str((body or {}).get("reason") or "acp_cancel")
        try:
            d.orders.cancel_prepaid_order(session_id, reason, requested_by="acp")
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        _release_order_stock(d, session_id)      # ACP 取消也回补预占（幂等）
        return ok_shell(_acp_session(d, session_id))

    @app.post("/shop/{tenant}/merchant/orders/{order_ref}/cancel")
    async def shop_merchant_cancel(tenant: str, order_ref: str, request: Request,
                                   body: dict[str, Any] | None = None):
        _require_merchant(request)
        d = shop_context(tenant)
        reason = str((body or {}).get("reason") or "merchant_cancel")
        try:
            out = d.orders.cancel_prepaid_order(order_ref, reason,
                                                requested_by="merchant")
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        if out.get("status") == "cancelled" and not out.get("duplicate"):
            _release_order_stock(d, order_ref)
        return ok_shell(out)

    # ---- ACP MCP 绑定（JSON-RPC 子集：initialize / tools/list / tools/call）----

    ACP_TOOLS = [
        {"name": "search_products",
         "description": "Search this store's sellable products by text (store-local "
                        "extension; returns ids, titles, prices).",
         "inputSchema": {"type": "object", "required": ["query"],
                         "properties": {"query": {"type": "string"},
                                        "limit": {"type": "integer",
                                                  "minimum": 1, "maximum": 50}}}},
        {"name": "get_product",
         "description": "Read one product's price and category by product id.",
         "inputSchema": {"type": "object", "required": ["product_id"],
                         "properties": {"product_id": {"type": "string"}}}},
        {"name": "get_payment_instructions",
         "description": "Read how buyers pay this store (seller-backed, offline).",
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "create_checkout_session",
         "description": "Create a prepaid checkout session for this store.",
         "inputSchema": {"type": "object",
                         "properties": {
                             "cart_id": {"type": "string"},
                             "line_items": {"type": "array", "items": {
                                 "type": "object",
                                 "required": ["item_id", "quantity"],
                                 "properties": {"item_id": {"type": "string"},
                                                "quantity": {"type": "integer",
                                                             "minimum": 1}}}},
                             "buyer": {"type": "object", "properties": {
                                 "name": {"type": "string"},
                                 "phone": {"type": "string"},
                                 "address": {"type": "string"}}}}}},
        {"name": "get_checkout_session",
         "description": "Read a checkout session's status and totals.",
         "inputSchema": {"type": "object", "required": ["session_id"],
                         "properties": {"session_id": {"type": "string"}}}},
        {"name": "complete_checkout_session",
         "description": "Complete checkout with seller-backed payment: returns "
                        "payment instructions; payment is confirmed by the merchant.",
         "inputSchema": {"type": "object", "required": ["session_id"],
                         "properties": {"session_id": {"type": "string"}}}},
        {"name": "update_checkout_session",
         "description": "Replace the line items of an unpaid checkout session "
                        "(repriced server-side).",
         "inputSchema": {"type": "object", "required": ["session_id", "line_items"],
                         "properties": {
                             "session_id": {"type": "string"},
                             "line_items": {"type": "array", "items": {
                                 "type": "object",
                                 "required": ["item_id", "quantity"],
                                 "properties": {"item_id": {"type": "string"},
                                                "quantity": {"type": "integer",
                                                             "minimum": 1}}}}}}},
        {"name": "cancel_checkout_session",
         "description": "Cancel an unpaid checkout session (trace only; no refund).",
         "inputSchema": {"type": "object", "required": ["session_id"],
                         "properties": {"session_id": {"type": "string"},
                                        "reason": {"type": "string"}}}},
    ]

    def _rpc_result(rid, result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _rpc_error(rid, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": rid, "error": err}

    # ---- ACP carts（change acp-carts）：只存商品与数量，金额由服务端取价 ----
    # 持久化到 data_dir/acp-carts-<tenant>.json（原子写）；7 天过期。规范允许 cart 非订单。

    _CART_TTL_SECONDS = 7 * 24 * 3600

    def _carts_path():
        return Path(settings.data_dir) / f"acp-carts-{settings.tenant_id}.json"

    def _load_carts() -> None:
        import time
        try:
            body = json.loads(_carts_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        now = time.time()
        for cart in body.get("carts") or []:
            if now - float(cart.get("created_at") or 0) <= _CART_TTL_SECONDS:
                _ACP_CARTS[(settings.tenant_id, cart["id"])] = cart

    def _save_carts() -> None:
        import os as _os
        rows = [c for (t, _id), c in _ACP_CARTS.items() if t == settings.tenant_id]
        path = _carts_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps({"tenant_id": settings.tenant_id, "carts": rows},
                                  ensure_ascii=False) + "\n", encoding="utf-8")
        _os.replace(tmp, path)

    _load_carts()

    def _acp_cart_view(d: Drivers, cart: dict[str, Any]) -> dict[str, Any]:
        day = _today()
        rows, total = [], 0.0
        for ln in cart["lines"]:
            price = _retail_price(d, ln["item_id"], day)
            if price is None:
                raise ApiError("INVALID_ARGUMENT",
                               f"商品不可售：{ln['item_id']}",
                               detail={"item_id": ln["item_id"]})
            unit = float(price["unit_price"])
            total += unit * ln["quantity"]
            rows.append({"id": f"{cart['id']}:{ln['item_id']}",
                         "item_id": ln["item_id"], "quantity": ln["quantity"],
                         "unit_amount": int(round(unit * 100)),
                         "currency": price["currency"]})
        amount = int(round(total * 100))
        return {"id": cart["id"], "line_items": rows,
                "currency": settings.base_currency,
                "totals": [{"type": "subtotal", "amount": amount},
                           {"type": "total", "amount": amount}]}

    def _acp_cart_lines(body: dict[str, Any]) -> list[dict[str, Any]]:
        items = body.get("line_items") or body.get("items") or []
        if not isinstance(items, list) or not items:
            raise ApiError("INVALID_ARGUMENT", "line_items 须为非空数组",
                           detail={"missing": "line_items"})
        lines = []
        for it in items:
            if not isinstance(it, dict):
                raise ApiError("INVALID_ARGUMENT", "line_item 须为对象")
            code = str(it.get("item_id") or it.get("id") or "").strip()
            qty = it.get("quantity")
            if not code or not isinstance(qty, int) or qty < 1:
                raise ApiError("INVALID_ARGUMENT",
                               "line_item 须含 item_id 与正整数 quantity",
                               detail={"item": it})
            lines.append({"item_id": code, "quantity": qty})
        return lines

    def _cart_of(tenant: str, cart_id: str) -> dict[str, Any]:
        cart = _ACP_CARTS.get((tenant, cart_id))
        if cart is None:
            raise ApiError("NOT_FOUND", "购物车不存在", detail={})
        return cart

    @app.post("/shop/{tenant}/acp/carts", status_code=201)
    async def acp_cart_create(tenant: str, body: dict[str, Any], request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        lines = _acp_cart_lines(body)
        import time
        cart = {"id": "cart-" + uuid.uuid4().hex[:16], "lines": lines,
                "created_at": time.time()}
        _acp_cart_view(d, cart)  # 先校验可售，再入库
        if len(_ACP_CARTS) >= _ACP_CART_MAX:
            _ACP_CARTS.pop(next(iter(_ACP_CARTS)))
        _ACP_CARTS[(tenant, cart["id"])] = cart
        _save_carts()
        return ok_shell(_acp_cart_view(d, cart))

    @app.get("/shop/{tenant}/acp/carts/{cart_id}")
    async def acp_cart_get(tenant: str, cart_id: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        return ok_shell(_acp_cart_view(d, _cart_of(tenant, cart_id)))

    @app.put("/shop/{tenant}/acp/carts/{cart_id}")
    async def acp_cart_update(tenant: str, cart_id: str, body: dict[str, Any],
                              request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        cart = _cart_of(tenant, cart_id)
        cart["lines"] = _acp_cart_lines(body)
        _acp_cart_view(d, cart)
        _save_carts()
        return ok_shell(_acp_cart_view(d, cart))

    @app.post("/shop/{tenant}/acp/carts/{cart_id}/cancel")
    async def acp_cart_cancel(tenant: str, cart_id: str, request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        cart = _cart_of(tenant, cart_id)
        view = _acp_cart_view(d, cart)
        _ACP_CARTS.pop((tenant, cart_id), None)
        _save_carts()
        return ok_shell({**view, "canceled": True})

    @app.get("/shop/{tenant}/acp")
    async def acp_store_discovery(tenant: str, request: Request):
        """单店发现（域级发现只代表默认店；多店同主机时用这个）。"""
        _rate_check(request.client.host if request.client else "unknown")
        shop_context(tenant)
        base = settings.public_base_url.rstrip("/")
        return ok_shell({
            "protocol": {"name": "acp", "version": ACP_API_VERSION,
                         "supported_versions": [ACP_API_VERSION]},
            "seller": {"id": tenant,
                       "name": (settings.storefront_title or tenant)},
            "api_base_url": f"{base}/shop-api/shop/{tenant}/acp",
            "transports": ["rest", "mcp"],
            "capabilities": {"services": ["checkout", "carts"],
                             "supported_currencies": [settings.base_currency]},
        })

    @app.post("/shop/{tenant}/acp/mcp")
    async def acp_mcp(tenant: str, body: dict[str, Any], request: Request):
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        rid = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}
        if method == "initialize":
            wanted = str(params.get("protocolVersion") or "")
            mcp_version = wanted if wanted in MCP_VERSIONS else "2025-06-18"
            return _rpc_result(rid, {
                "protocolVersion": mcp_version,
                "serverInfo": {"name": "finddata-acp-storefront",
                               "version": "0.1.0"},
                "capabilities": {"tools": {}}})
        if method == "tools/list":
            return _rpc_result(rid, {"tools": ACP_TOOLS})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                if name == "search_products":
                    needle = str(args.get("query") or "").lower()
                    limit = min(int(args.get("limit") or 8), 50)
                    rows = [p for p in _products_of(d)
                            if needle in (str(p.get("title", "")) + " " +
                                          str(p.get("category", ""))).lower()][:limit]
                    return _rpc_result(rid, {"content": [
                        {"type": "text", "text": json.dumps(rows, ensure_ascii=False)}],
                        "structuredContent": {"products": rows}})
                if name == "get_product":
                    code = str(args.get("product_id") or "")
                    rows = [p for p in _products_of(d) if p.get("productId") == code]
                    view = rows[0] if rows else None
                    return _rpc_result(rid, {"content": [
                        {"type": "text", "text": json.dumps(view, ensure_ascii=False)}],
                        "structuredContent": {"product": view}})
                if name == "get_payment_instructions":
                    pay = _payment_payload() or {}
                    return _rpc_result(rid, {"content": [
                        {"type": "text", "text": json.dumps(pay, ensure_ascii=False)}],
                        "structuredContent": pay})
                if name == "create_checkout_session":
                    view = _acp_create(d, args, request, tenant)
                elif name == "get_checkout_session":
                    view = _acp_session(d, str(args.get("session_id") or ""))
                elif name == "complete_checkout_session":
                    view = _acp_session(d, str(args.get("session_id") or ""))
                elif name == "update_checkout_session":
                    items = args.get("line_items") or []
                    lines = [{"product_code": str(it.get("item_id") or "").strip(),
                              "qty": it.get("quantity")}
                             for it in items if isinstance(it, dict)]
                    d.orders.amend_prepaid_order(
                        str(args.get("session_id") or ""), lines, _today(),
                        channel=settings.retail_channel, requested_by="acp")
                    view = _acp_session(d, str(args.get("session_id") or ""))
                elif name == "cancel_checkout_session":
                    sid = str(args.get("session_id") or "")
                    d.orders.cancel_prepaid_order(
                        sid, str(args.get("reason") or "acp_cancel"),
                        requested_by="acp")
                    _release_order_stock(d, sid)
                    view = _acp_session(d, sid)
                else:
                    return _rpc_error(rid, -32602, f"unknown tool: {name}")
            except ApiError as exc:
                return _rpc_result(rid, {"content": [
                    {"type": "text", "text": str(exc)}], "isError": True})
            except TemplateError as exc:
                # 编排层错误（如 WORKFLOW_STATE）应回 JSON-RPC 错误，不是 HTTP 500
                return _rpc_result(rid, {"content": [
                    {"type": "text", "text": str(getattr(exc, "message", exc))}],
                    "isError": True})
            return _rpc_result(rid, {"content": [
                {"type": "text", "text": json.dumps(view, ensure_ascii=False)}],
                "structuredContent": view})
        return _rpc_error(rid, -32601, f"method not found: {method}")

    @app.post("/shop/{tenant}/merchant/orders/{order_ref}/refund")
    async def shop_merchant_refund(tenant: str, order_ref: str, request: Request,
                                   body: dict[str, Any] | None = None):
        """登记「退款已发生」事实（线下退回；平台不经手资金、不落分录）。"""
        _require_merchant(request)
        d = shop_context(tenant)
        body = body or {}
        try:
            out = d.orders.record_refund(
                order_ref,
                amount=str(body.get("amount") or ""),
                currency=str(body.get("currency") or settings.base_currency),
                proof_ref=str(body.get("proofRef") or ""),
                idempotency_key=body.get("idempotencyKey") or None,
                recorded_by=str(body.get("recordedBy") or "merchant"))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        # 四事件通知的第四件（退款）：与受理/到账/发货同构，SMTP 未配或无邮箱则
        # 静默跳过（notify.send_async 内部处理），退款本身已成功，不因发信失败回滚。
        _to = _order_email(d, order_ref)
        if _to:
            notify.send_async(
                settings, _to, f"退款已登记 {order_ref}",
                f"您的订单 {order_ref} 的退款 {out.get('amount')} "
                f"{out.get('currency') or settings.base_currency} 已由商家登记，"
                "到账时间以银行/支付渠道为准。")
        return ok_shell(out)

    # 商家自有 PayPal（paypal.create_order / capture_order，经连接器运行时）：
    # 钱进商家授权的 PayPal 账户，平台不经手资金。买家侧凭不透明单号发起——
    # 与 GET /orders/{order_ref} 同一能力模型。未接商户号 = NOT_WIRED 如实 501，
    # **不回落任何自建直连**（模板层 payment_direct_call_gate 守主机名）。
    #: seam: 测试注入假运行时（真链路在无商户号时本就 NOT_WIRED，无法在线实测）
    def _paypal_bindings_path():
        return Path(settings.data_dir) / f"paypal-bindings-{settings.tenant_id}.json"

    def _load_paypal_bindings() -> None:
        try:
            body = json.loads(_paypal_bindings_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        for ref, b in (body.get("bindings") or {}).items():
            if isinstance(b, dict):
                _PAYPAL_BINDINGS[(settings.tenant_id, str(ref))] = b

    def _save_paypal_bindings() -> None:
        import os as _os
        rows = {ref: b for (t, ref), b in _PAYPAL_BINDINGS.items()
                if t == settings.tenant_id}
        path = _paypal_bindings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps({"tenant_id": settings.tenant_id, "bindings": rows},
                                  ensure_ascii=False) + "\n", encoding="utf-8")
        _os.replace(tmp, path)

    _bind_idempotency(settings.tenant_id, settings.data_dir)
    _load_paypal_bindings()

    def _paypal_checkout():
        return PayPalCheckout(connection=f"paypal-{settings.tenant_id}")

    def _prepaid_order_payload(d: Drivers, order_ref: str) -> dict[str, Any]:
        """预付单事实（跨店/B2B 一律 404，不泄露存在性——与订单查询同判据）。"""
        try:
            ev = d.orders._latest(order_ref)
        except TemplateError as exc:
            raise ApiError("NOT_FOUND", "订单不存在", detail={}) from exc
        payload = ev.get("payload") or {}
        if ev.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise ApiError("NOT_FOUND", "订单不存在", detail={})
        return payload

    @app.post("/shop/{tenant}/orders/{order_ref}/payment/paypal")
    async def shop_paypal_create(tenant: str, order_ref: str,
                                 request: Request):
        """为预付单创建 PayPal 订单（intent=CAPTURE），返回买家批准链接。

        金额/币种取自订单事实——买家不能自报价。已到账的单拒绝重复发起。
        """
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        payload = _prepaid_order_payload(d, order_ref)
        _st = d.orders._latest(order_ref).get("status")
        if _st in ("cancelled", "confirmed"):
            raise ApiError("WORKFLOW_STATE", f"订单状态为 {_st}，不可发起收款")
        if any(e.get("record") == "payment_received"
               and e.get("order_ref") == order_ref and e.get("status") == "accepted"
               for e in d.orders._events()):
            raise ApiError("WORKFLOW_STATE", "订单已到账，无需再次发起收款")
        try:
            out = _paypal_checkout().create_order(
                order_ref=order_ref,
                amount=str(payload.get("amount_total") or ""),
                currency=str(payload.get("currency") or settings.base_currency))
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        _PAYPAL_BINDINGS[(settings.tenant_id, order_ref)] = {
            "paypal_order_id": str(out["paypal_order_id"]),
            "amount": str(payload.get("amount_total") or ""),
            "currency": str(payload.get("currency") or settings.base_currency),
            "created_at": _today(),
        }
        _save_paypal_bindings()
        return ok_shell({"order_ref": order_ref,
                         "paypal_order_id": out["paypal_order_id"],
                         "status": out["status"],
                         "approve_url": out["approve_url"],
                         "note": "钱进商家自有 PayPal 账户；买家批准后调 capture 完成收款"})

    @app.post("/shop/{tenant}/orders/{order_ref}/payment/paypal/capture")
    async def shop_paypal_capture(tenant: str, order_ref: str,
                                  body: dict[str, Any], request: Request):
        """捕获已批准的 PayPal 订单；捕获完成即登记到账事实（与人工登记同车道）。

        幂等键 = PayPal capture id：同一笔捕获重复确认只落一条事实。
        金额以 PayPal 实收为准回填到账（record_payment_received 自校验金额合法性）。
        """
        _rate_check(request.client.host if request.client else "unknown")
        d = shop_context(tenant)
        payload = _prepaid_order_payload(d, order_ref)  # 越店/B2B 一律 404
        _st = d.orders._latest(order_ref).get("status")
        if _st in ("cancelled", "confirmed"):
            raise ApiError("WORKFLOW_STATE", f"订单状态为 {_st}，不可捕获收款")
        paypal_order_id = str(body.get("paypalOrderId") or "").strip()
        if not paypal_order_id:
            raise ApiError("INVALID_ARGUMENT", "须提供批准后的 paypalOrderId",
                           detail={"missing": "paypalOrderId"})
        binding = _PAYPAL_BINDINGS.get((settings.tenant_id, order_ref))
        if not binding or str(binding.get("paypal_order_id")) != paypal_order_id:
            raise ApiError("WORKFLOW_STATE",
                           "该 paypalOrderId 不是为本订单创建的，拒绝登记到账",
                           detail={"order_ref": order_ref})
        try:
            cap = _paypal_checkout().capture_order(paypal_order_id=paypal_order_id)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        if not cap["completed"] or not cap.get("capture_id"):
            raise ApiError("PAYMENT_NOT_CONFIRMED",
                           f"PayPal 捕获未完成（status={cap['status']}）："
                           "不登记到账、订单停留待付款",
                           detail={"paypal_order_id": cap["paypal_order_id"],
                                   "status": cap["status"]})
        try:
            _cap_amt = float(cap.get("amount") or 0)
            _exp_amt = float(payload.get("amount_total") or 0)
        except (TypeError, ValueError):
            _cap_amt = _exp_amt = 0.0
        if not _exp_amt or abs(_cap_amt - _exp_amt) > 1e-6:
            raise ApiError("WORKFLOW_STATE",
                           "捕获金额与订单应付不一致，拒绝登记到账",
                           detail={"captured": cap.get("amount"),
                                   "amount_total": payload.get("amount_total")})
        try:
            rec = d.orders.record_payment_received(
                order_ref,
                amount=str(cap.get("amount") or ""),
                currency=str(cap.get("currency") or settings.base_currency),
                proof_ref=f"paypal:{cap['capture_id']}",
                idempotency_key=f"paypal:{cap['capture_id']}",
                recorded_by="paypal",
            )
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        return ok_shell({"order_ref": order_ref,
                         "paypal_order_id": cap["paypal_order_id"],
                         "capture_id": cap["capture_id"],
                         "payment_ref": rec["payment_ref"],
                         "duplicate": rec.get("duplicate", False),
                         "payment_state": "received"})
