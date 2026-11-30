"""进程配置：一个 cell 绑定一个租户（照内核 Settings 语义）。

- ERP_TENANT_ID            本进程绑定的唯一租户（缺省 default）
- ERP_LEDGER_DATABASE_URL  内核库 DSN（只透传给内核客户端，本包不直连）
- ERP_BASE_CURRENCY        记账本位币（缺省 CNY）
- ERP_API_DATA_DIR         模板层 JSONL 事件档目录（缺省 ./data）
- ERP_KERNEL_TRANSPORT     inprocess（缺省）| mcp
- ERP_KERNEL_URL           transport=mcp 时的内核 MCP 工具面地址
- ERP_KERNEL_TOKEN         内核 bearer 门的钥匙（与内核 MCP_BEARER_TOKEN 同值）；
                           内核开了门而这里为空 ⇒ 每个碰账本的端点 401→500
- ERP_PAGESET_AUTH         页面集授权配置（内联 JSON），优先于文件
- ERP_PAGESET_AUTH_FILE    页面集授权配置 JSON 文件路径（fail-closed）
- ERP_FINANCE_STAFF        财务后台任职名单（内联 JSON），优先于文件；
                           缺失/不可解析/名单为空 ⇒ 没有人能进财务后台
- ERP_FINANCE_STAFF_FILE   财务任职名单 JSON 文件路径
- ERP_WMS_SNAPSHOT_FILE    WMS 库存快照 JSON 文件路径（缺省无快照源，如实降级）
- ERP_RETAIL_CHANNEL       店面零售渠道标识（缺省关闭店面；店面只出该渠道可见的商品）
- ERP_CN_CHART             中国国别包所依据的准则文件名（accounts-small.json 缺省 /
                           accounts-large.json）；非法值装配即拒，不静默退回

BYOK 纪律：外部系统凭证只经环境变量注入，本模块不读取、不缓存、不落库任何
凭证明文；DSN 等敏感值绝不进日志（本模块无日志输出）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, default)
    return value if value not in ("", None) else default


def _int_env(name: str, default: int) -> int:
    """整数环境变量：非法值退回默认（配置错误不得让服务起不来）。"""
    raw = _env(name)
    try:
        return max(1, int(raw)) if raw is not None else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """一个服务进程 = 恰好一个租户（内核 tenancy 语义对齐）。

    database_url 带 repr=False：DSN 含口令，repr/日志零外泄（BYOK/零落库纪律）。
    """

    tenant_id: str = "default"
    database_url: str | None = field(default=None, repr=False)
    base_currency: str = "CNY"
    data_dir: str = "data"
    kernel_transport: str = "inprocess"  # inprocess | mcp
    kernel_url: str | None = field(default=None, repr=False)
    #: 内核 bearer 门的钥匙。repr=False 与 kernel_url 同档：它是凭据。
    kernel_token: str | None = field(default=None, repr=False)
    pageset_auth_json: str | None = field(default=None, repr=False)
    pageset_auth_file: str | None = field(default=None, repr=False)
    finance_staff_json: str | None = field(default=None, repr=False)
    finance_staff_file: str | None = field(default=None, repr=False)
    wms_snapshot_file: str | None = None
    #: 店面零售渠道标识（change: establish-ai-native-ecommerce-stack 0.3）。
    #: 店面只出「该渠道可见 + 已上架 + 有零售价」的商品；为空 ⇒ 店面关闭（读面一律
    #: 返回空集合，而不是回落成全量商品可见——那会把 B2B 货架直接公开出去）。
    retail_channel: str | None = None
    #: 商家动作令牌（change: close-the-storefront-loop D1）。店面商家路由（到账登记/
    #: 订单列表/履约确认）要求 `X-ERP-Merchant-Token` 与此值相等。未配置 ⇒ 商家路由
    #: fail-closed（503），**不回落到公开路径里的租户标识**——那正是被堵的洞。
    merchant_token: str | None = field(default=None, repr=False)
    #: 店面收款指引（投影自租户清单 settlement/payee，change: close-the-storefront-loop
    #: D4）。两者都缺 ⇒ 付款指引如实 NOT_WIRED，不造默认收款账户。
    storefront_settlement: str | None = None
    storefront_payee: str | None = None
    #: 收款方式（change shop-v2 B）：aggregate|static_qr|manual；缺省按 manual。
    #: static_qr 另需 `storefront_payment_qr` 指向收款码图 URL。聚合支付的真实发起
    #: 不在本进程（需商户号签约），这里只声明与呈现，不伪造在线支付。
    storefront_payment: str | None = None
    storefront_payment_qr: str | None = None
    #: 商品图片对象存储（change storefront-media-rich-content）：RustFS（S3 兼容，内网）。
    #: 未配置 ⇒ 上传 NOT_WIRED、代理读 404；凭据 repr=False。
    rustfs_endpoint: str | None = None
    rustfs_bucket: str = "fd-file"
    rustfs_region: str = "us-east-1"
    rustfs_ak: str | None = field(default=None, repr=False)
    rustfs_sk: str | None = field(default=None, repr=False)
    #: 买家通知邮件（change storefront-infra-wiring）：SMTP（阿里云 DirectMail）。
    smtp_host: str | None = None
    smtp_port: int = 465
    smtp_user: str | None = None
    smtp_password: str | None = field(default=None, repr=False)
    notify_from: str | None = None
    #: 库存跨副本锁（Redis）；未配则回落到本机 flock。
    redis_host: str | None = None
    redis_port: int = 6379
    #: 物流轨迹（change storefront-infra-wiring）：可插拔 provider；未配如实降级。
    track_provider: str | None = None
    track_api_url: str | None = field(default=None, repr=False)
    track_api_key: str | None = field(default=None, repr=False)
    #: 店面装修声明（JSON 字符串，change merchant-storefront-theming）。解析在 API：
    #: 预设默认 ⊕ 校验后的令牌，坏值回落到默认并记 rejected——店面不因配置手抖崩。
    storefront_theme: str | None = field(default=None, repr=False)
    storefront_title: str | None = None
    #: 对外基址（ACP 发现文档里的 api_base_url 用它拼；反向代理后 request.base_url
    #: 拿不到公网 scheme/host）。缺省按测试环境域名。
    public_base_url: str = "https://erp.finddatatech.cloud"
    #: 信用占用失效时点上限（天），与内核同口径（change: close-orphan-credit-reservations）。
    #: 内核缺该字段时自己回退到同一默认值；这里显式声明是为了让部署侧可配。
    credit_reservation_max_days: int = 90
    #: 中国国别包所依据的准则（change: add-cn-chart-selection-wiring）。
    #: 取 localization/cn 下的**准则文件名**而不是自造 small|large 别名：CnPack 的词汇表
    #: 就是文件名，多一层别名映射就多一处「映射写错」的可能。非法值由装配层拒。
    cn_chart: str = "accounts-small.json"
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            tenant_id=_env("ERP_TENANT_ID", "default") or "default",
            database_url=_env("ERP_LEDGER_DATABASE_URL"),
            base_currency=_env("ERP_BASE_CURRENCY", "CNY") or "CNY",
            data_dir=_env("ERP_API_DATA_DIR", "data") or "data",
            kernel_transport=(_env("ERP_KERNEL_TRANSPORT", "inprocess")
                              or "inprocess"),
            kernel_url=_env("ERP_KERNEL_URL"),
            kernel_token=_env("ERP_KERNEL_TOKEN"),
            pageset_auth_json=_env("ERP_PAGESET_AUTH"),
            pageset_auth_file=_env("ERP_PAGESET_AUTH_FILE"),
            finance_staff_json=_env("ERP_FINANCE_STAFF"),
            finance_staff_file=_env("ERP_FINANCE_STAFF_FILE"),
            wms_snapshot_file=_env("ERP_WMS_SNAPSHOT_FILE"),
            retail_channel=_env("ERP_RETAIL_CHANNEL"),
            merchant_token=_env("ERP_MERCHANT_TOKEN"),
            storefront_settlement=_env("ERP_STOREFRONT_SETTLEMENT"),
            storefront_payee=_env("ERP_STOREFRONT_PAYEE"),
            storefront_payment=_env("ERP_STOREFRONT_PAYMENT"),
            storefront_payment_qr=_env("ERP_STOREFRONT_PAYMENT_QR"),
            rustfs_endpoint=_env("RUSTFS_ENDPOINT"),
            rustfs_bucket=_env("RUSTFS_BUCKET", "fd-file") or "fd-file",
            rustfs_region=_env("RUSTFS_REGION", "us-east-1") or "us-east-1",
            rustfs_ak=_env("RUSTFS_AK"),
            rustfs_sk=_env("RUSTFS_SK"),
            smtp_host=_env("SMTP_HOST"),
            smtp_port=_int_env("SMTP_PORT", 465),
            smtp_user=_env("SMTP_USER"),
            smtp_password=_env("SMTP_PASSWORD"),
            notify_from=_env("NOTIFY_FROM", _env("SMTP_USER")),
            redis_host=_env("REDIS_HOST"),
            redis_port=_int_env("REDIS_PORT", 6379),
            track_provider=_env("TRACK_PROVIDER"),
            track_api_url=_env("TRACK_API_URL"),
            track_api_key=_env("TRACK_API_KEY"),
            storefront_theme=_env("ERP_STOREFRONT_THEME"),
            storefront_title=_env("ERP_STOREFRONT_TITLE"),
            public_base_url=(_env("ERP_PUBLIC_BASE_URL", "https://erp.finddatatech.cloud")
                             or "https://erp.finddatatech.cloud"),
            credit_reservation_max_days=_int_env("ERP_CREDIT_RESERVATION_MAX_DAYS", 90),
            cn_chart=_env("ERP_CN_CHART", "accounts-small.json")
            or "accounts-small.json",
        )

    def data_path(self) -> Path:
        return Path(self.data_dir)
