"""应用配置。

所有可变参数集中在这里，通过 .env 覆盖；代码里不散落硬编码的连接串。
"""

from functools import lru_cache
from secrets import token_urlsafe
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "CRM-Sales-Agent"
    api_prefix: str = "/api/v1"
    # 独立 HTTPS 问卷站，留空只提供内部预览。
    satisfaction_public_origin: str = ""
    # 生产默认关闭调试；本地需要文档时显式设置 DEBUG=1。
    debug: bool = False
    freight_history_file: str = ""
    freight_projection_file: str = ""

    # 数据库。默认 PostgreSQL；改 MySQL 只需换这一行连接串。
    database_url: str = "postgresql+asyncpg://zhaorongkai@127.0.0.1:5432/crm_sales_agent"
    # 未提供环境变量时也使用不可预测的进程级密钥，避免公开默认值可伪造令牌。
    # 正式部署仍应显式设置 JWT_SECRET，以便重启后保持已有会话有效。
    jwt_secret: str = token_urlsafe(32)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 720
    #: `/auth/refresh` 允许"已过期多久之内"仍然续期。过期太久就要求重新登录，
    #: 否则一个泄漏的旧 token 等于永久有效。
    refresh_grace_minutes: int = 720
    login_session_max_days: int = Field(default=7, ge=1)

    #: 登录防爆破：滑动窗口内同一（用户名+IP）连续失败达到上限即锁定。
    login_max_attempts: int = 5
    login_lockout_window_minutes: int = 10
    #: 只有来自这些反向代理网段的请求才允许使用 X-Forwarded-For。
    #: 留空时一律使用 TCP 对端地址，避免客户端伪造来源头绕过登录限流。
    trusted_proxy_ips: str = ""
    #: 登录回调域名白名单（B11-11，逗号分隔）。
    #: 钉钉扫码登录的 redirect_uri 与回调后跳回的地址是用请求 Host 拼的，
    #: 应用层不认白名单之外的 Host。生产填实际对外域名（如 crm.mandla.cn）；
    #: 留空 = 不启用，仅供本地开发与测试（反代仍应固定 Host）。
    auth_callback_hosts: str = ""

    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # 文件存储：先用本地磁盘，接口按对象存储的形状写，将来换 OSS/MinIO 只改这里
    storage_provider: str = "local"
    file_root: str = "data/files"
    # 两个目录须位于已挂载的 NAS。未配置或掉线时禁止降级到系统盘。
    video_file_root: str = ""
    shared_file_root: str = "/mnt/nas/CRM-共享资料"
    max_upload_mb: int = 500

    # Sales Agent 用的模型（与公司现有知识库项目保持同一套配置）
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    # ---- 定时任务调度（公海回收 / 自动任务规则的每日自动执行）----
    # scheduler_enabled=False 可整体关掉（例如多实例部署时只让一台跑）
    costing_enabled: bool = False
    scheduler_enabled: bool = False
    # 可只开启审批回收，不同时启动公海回收、任务扫描等其它周期任务。
    scheduler_oa_sync_enabled: bool = False
    dingtalk_oa_stream_enabled: bool = False
    scheduler_recycle_hour: int = 2   # 公海回收：每天几点跑（24 小时制）
    scheduler_task_rules_hour: int = 2  # 自动任务规则：每天几点跑
    # 通知失败重投：每多少分钟扫一次"到期该重试"的失败通知（文档 §六）。
    # 用分钟级而不是每天——退避最大 2 小时，按天扫等于退避毫无意义。
    scheduler_retry_minutes: int = 10
    #: 客户删好友后，连续多少天仍是删除状态才把该员工移出线索跟进人（防企微误报抖动）
    scheduler_deleted_friend_days: int = 7
    # 通知日报：每天几点把 digest 级通知合成一条发出（验收 24）。
    # 放在上班后不久，让人一早就能看到昨天攒下的事；紧急项不走这里、即时推。
    scheduler_digest_hour: int = 9
    scheduler_digest_minute: int = 30
    agent_max_tool_rounds: int = 3
    #: 专用分析（客户总结 / 跟进建议 / 商机分析 / 回款风险…）的 AI 叙述总闸。
    #: 置 0 则所有专用分析接口只返回本地统计结果，一次模型都不调。
    #: 叙述会把客户名、金额等发给模型服务商，不接受外发就关掉它。
    agent_commentary_enabled: bool = True
    #: 生成一段叙述的超时（秒）。超时只让 commentary 变 None 并说明原因，
    #: **不影响**统计结果返回——等模型不该把页面卡死。
    agent_commentary_timeout: int = 30

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 32 or any(
            marker in normalized.lower()
            for marker in ("please-change", "dev-only", "local-dev", "replace-me")
        ):
            raise ValueError(
                "JWT_SECRET 必须是至少 32 个字符的随机密钥，不能使用示例值"
            )
        return normalized

    # ---- 企业微信（PRD §8 / ER §6 / API §10）------------------------------
    # ---- 钉钉 OA 审批（文档 §11.3 :152 / 场景11）--------------------------
    # 应用已在钉钉开放平台建好（CRM询价审批对接 / AgentId 5035992137）。
    # **权限勾选后必须"发布版本"才生效**——控制台顶部那条橙色提示就是它，
    # 这是联调最常见的卡点：不发布，接口一律报无权限。
    dingtalk_app_key: str = ""
    dingtalk_app_secret: str = ""
    dingtalk_agent_id: str = ""
    dingtalk_base_url: str = "https://api.dingtalk.com"
    # 自研 OA 服务端对接（CRM → OA）。密钥只放环境变量，不进数据库。
    oa_base_url: str = "http://127.0.0.1:8781"
    oa_oidc_enabled: bool = False
    oa_oidc_required: bool = False
    identity_platform_bindings_enabled: bool = False
    oa_oidc_issuer: str = ""
    oa_oidc_client_id: str = ""
    oa_oidc_client_secret: SecretStr = SecretStr("")
    oa_oidc_callback: str = ""
    oa_tenant_id: str = ""
    oa_sso_service_token: SecretStr = SecretStr("")
    oa_oidc_bindings: dict[str, int] = {}
    oa_delegated_read_enabled: bool = False
    oa_delegated_read_key_file: str = ""
    oa_delegated_read_methods: list[str] = ["oa_oidc", "dingtalk", "password"]
    oa_delegated_read_timeout: float = Field(default=5, gt=0, le=30)
    oa_approval_read_enabled: bool = False
    oa_approval_read_client_id: str = ""
    oa_approval_read_client_secret: SecretStr = SecretStr("")
    oa_approval_read_callback: str = ""
    oa_approval_read_encryption_key: SecretStr = SecretStr("")
    oa_design_bindings: dict[str, dict] = {}
    oa_approval_evidence_templates: dict[str, dict] = {}
    oa_approval_evidence_token: SecretStr = SecretStr("")
    oa_task_source: str = Field(default="", pattern=r"^(?:urn:tongxu:[a-z0-9][a-z0-9._-]*:crm)?$")
    oa_task_scope: str = ""
    oa_task_token: SecretStr = SecretStr("")
    oa_task_lookup_token: SecretStr = SecretStr("")
    oa_employee_view_enabled: bool = False
    oa_archive_enabled: bool = False
    oa_archive_token: SecretStr = SecretStr("")
    oa_archive_scope: dict = {}
    oa_task_assignees: dict[int, str] = {}
    oa_integration_secret: str = ""
    # Existing approvals keep their original server after a local OA cutover.
    oa_legacy_base_url: str = ""
    oa_legacy_integration_secret: str = ""
    oa_legacy_instance_ids: str = ""
    # Separate local database copies must not reuse approvals from another data set.
    oa_external_ref_namespace: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,48}$")
    #: 合同审批模板（OA 里发布后的模板 UUID 或 code；两者填一个）
    oa_contract_template_id: str = ""
    oa_contract_template_code: str = ""
    oa_sample_template_id: str = ""
    oa_sample_template_code: str = ""
    oa_inquiry_submission_enabled: bool = True
    oa_inquiry_template_id: str = ""
    oa_inquiry_template_code: str = ""
    # OA 审批的审批人一律由 OA 模板决定，CRM 不配置、不推送审批人。
    # OA 审批状态轮询：每多少分钟拉一次（文档 §11.3 :152 的"回收状态与结果"）。
    scheduler_oa_sync_minutes: int = 3
    # OA 模板变更检查：每多少分钟比对一次字段结构（变化时通知管理员）。
    scheduler_oa_template_watch_minutes: int = 60
    # 钉钉仅用于登录。兼容旧环境变量，但旧值不能重新开启审批或同步。
    dingtalk_push_off: bool = True

    @field_validator("dingtalk_push_off", mode="before")
    @classmethod
    def keep_dingtalk_business_disabled(cls, _value: object) -> bool:
        return True

    # 扫码登录与登录身份绑定单独配置。
    dingtalk_login_off: bool = True

    # 全部留空即为"未配置"状态：同步接口会明确返回"还没配置凭据"，
    # 而不是静默假装成功。拿到 corp id / secret 后填这里即可，代码不用改。
    wecom_corp_id: str = ""
    wecom_agent_id: str = ""
    # 内部成员与部门：通讯录同步密钥
    wecom_contact_secret: str = ""
    # 外部联系人：客户联系密钥（企微里是独立的一把 secret）
    wecom_external_contact_secret: str = ""
    # 事件回调（企微要求公网 HTTPS）：URL 上的 token 与 EncodingAESKey
    wecom_callback_token: str = ""
    wecom_callback_aes_key: str = ""
    # 企微 API 基址，一般不用改
    wecom_api_base: str = "https://qyapi.weixin.qq.com"
    # 单次同步最多拉多少页，防止配错时把对方接口打爆
    wecom_sync_max_pages: int = 50
    # 跟进关系同步的并发数。企微单接口上限约 1 万次/分；30 路按单次 0.35 秒
    # 约 5,000 次/分，生产全量 5,094 个联系人实测 79 秒、无 45009。
    # 调到 0/负数按 1 处理，上限 32，避免误配把对方接口打爆。
    wecom_follow_lookup_concurrency: int = 30
    # 企微推送总闸：默认关闭。开发/回归数据不得触达真实用户；只有显式设置
    # WECOM_PUSH_OFF=0 才允许 dispatch_pending 投递外部消息。
    wecom_push_off: bool = True
    # 离职继承硬锁：该操作会变更**真实客户**在微信里看到的服务人员，
    # 默认禁止执行；需业务确认后由管理员置 1 才解锁（403 拒绝并说明）
    wecom_transfer_enabled: bool = False

    # ---- ERP / MES（API §28 / 05-TECH §15）--------------------------------
    # 与企微同样的原则：留空即"未配置"，推送接口明确报 50203，
    # 绝不把订单标成已推送（否则 ERP 里没有单、CRM 却显示已同步，最难排查）。
    # provider 可选 jushuitan / jst；填错或空都会走占位 Adapter（调用即报错）。
    erp_provider: str = ""
    # Only catalog fields code/name/image are automated; manual and financial fields stay local.
    jst_product_sync_enabled: bool = False
    # 分仓库存同步周期。库存是独立任务，保持原来的 5 分钟，不跟商品资料抢额度。
    jst_product_sync_minutes: int = Field(default=5, ge=1, le=1440)
    # 商品资料没有变更 webhook，只能增量轮询；1 分钟一轮在当前 100 余个商品
    # 的规模下约 3~5 次调用，远低于官方 100 次/分钟的限额。
    jst_product_catalog_sync_minutes: int = Field(default=1, ge=1, le=1440)
    jst_product_initial_since: str = "2000-01-01 00:00:00"
    jst_product_bridge_root: str = "/opt/jst-erp-bridge"
    jst_product_reader_python: str = "/usr/bin/python3.10"
    # 默认关：本地/未批准环境绝不向聚水潭写资料；批准部署时才开。
    # 出货台账（2026-12-09 主人口径）：每天拉昨天出库 + 回看 7 天修正；
    # 范围=线下批发店 ∪ 供销Plus ∪ 月结（业务用）标签；默认关，批准后才开。
    jst_freight_browser: str = ""
    jst_freight_start: str = ""
    jst_shipment_sync_enabled: bool = False
    jst_supply_paid_api_sync_enabled: bool = False
    jst_supply_paid_export_dir: str = ""
    jst_shipment_sync_hour: int = Field(default=6, ge=0, le=23)
    jst_shipment_lookback_days: int = Field(default=7, ge=1, le=7)
    jst_shipment_offline_prefixes: str = "线下批发,{线下}"
    jst_shipment_drp_keyword: str = "供销"
    jst_order_offline_shop_ids: str = "16367943,16609339,17921617,18291345,18441363,20746590"
    # 订单状态增量同步（订单中心尽量实时）：按修改时间窗拉最近改过的单回写状态。
    # 默认关，本地验证后由主人决定生产是否开。
    jst_quote_write_shop_ids: str = ""
    jst_quote_manual_pay_enabled: bool = False
    jst_quote_quick_pay_enabled: bool = False
    jst_quote_writer_python: str = ""
    jst_quote_cancel_enabled: bool = False
    jst_quote_formal_staff_names: list[str] = Field(default_factory=list)
    jst_quote_write_shop_names: dict[str, str] = Field(default_factory=dict)
    jst_order_sync_enabled: bool = False
    jst_order_sync_minutes: int = Field(default=5, ge=1, le=1440)
    jst_order_sync_lookback_minutes: int = Field(default=60, ge=1, le=10080)
    # Opt-in for one synthetic quote in an isolated test database only.
    jst_sandbox_quote_no: str = ""
    # Explicitly scoped to one synthetic order under the legacy sandbox host.
    jst_legacy_sandbox_order_id: int = 0
    jst_legacy_sandbox_shop_id: int = 0
    jst_legacy_sandbox_partner_id: str = ""
    jst_legacy_sandbox_partner_key: SecretStr = SecretStr("")
    jst_legacy_sandbox_token: SecretStr = SecretStr("")
    jst_shipment_business_label: str = "月结"
    jst_shipment_max_pages: int = Field(default=200, ge=1, le=2000)
    erp_base_url: str = ""
    erp_app_key: str = ""
    erp_app_secret: str = ""
    #: ERP/MES 回调的共享密钥（P0 修复）。
    #: **空值 = 回调入口关闭**——没配密钥就拒绝，绝不"没配就放行"。
    #: 这两个回调会直接改订单状态（取消/签收/完成），不能匿名开放：
    #: 任何能访问到该端口的人都能伪造"已签收"。
    erp_webhook_secret: str = ""
    # ---- 独立 MES 对接（CRM 推单/查单/物料只读）----------------------------
    # 与聚水潭共用 ERP_PROVIDER 的旧适配器分开，不切换 ERP_PROVIDER。
    # 留空即未配置，适配器在发请求前拒绝，不假装已接通。
    mes_base_url: str = ""
    mes_integration_key: str = ""
    mes_integration_secret: SecretStr = SecretStr("")
    mes_timeout_seconds: float = Field(default=10, gt=0, le=60)
    #: 一期单一接收厂。当前 MES 连接身份绑定哪一个厂，就在这里写厂名；
    #: 本地联调先用默认名称，不自动猜真实厂名。请求里不新增字段。
    mes_receiving_factory: str = "默认接收厂"

    @property
    def mes_configured(self) -> bool:
        return bool(
            (self.mes_base_url or "").strip()
            and (self.mes_integration_key or "").strip()
            and self.mes_integration_secret.get_secret_value().strip()
        )

    @property
    def requires_oa_login(self) -> bool:
        return self.oa_oidc_required

    @model_validator(mode="after")
    def validate_required_oa_login(self):
        if not self.oa_oidc_required:
            return self
        required = {
            "OA_OIDC_ENABLED": self.oa_oidc_enabled,
            "OA_OIDC_CLIENT_ID": self.oa_oidc_client_id.strip(),
            "OA_OIDC_CLIENT_SECRET": self.oa_oidc_client_secret.get_secret_value().strip(),
            "OA_TENANT_ID": self.oa_tenant_id.strip(),
            "OA_SSO_SERVICE_TOKEN": self.oa_sso_service_token.get_secret_value().strip(),
        }
        for key, value in (("OA_OIDC_ISSUER", self.oa_oidc_issuer), ("OA_OIDC_CALLBACK", self.oa_oidc_callback)):
            try:
                url = urlsplit(value)
                required[key] = (url.scheme == "https" and url.hostname
                                 and not any((url.username, url.password, url.query, url.fragment)))
            except ValueError:
                required[key] = False
        missing = [key for key, valid in required.items() if not valid]
        if missing:
            raise ValueError("强制 OA 登录配置未就绪：" + "、".join(missing))
        return self

    @property
    def dingtalk_login_ready(self) -> bool:
        """「钉钉扫码登录」能不能用：凭据齐 **且** 登录自己那把闸开着。

        还未启用 OA 统一登录时，钉钉登录闸（`dingtalk_login_off`）独立于审批总闸。
        两件事性质不同 —— 登录是用户自己要把自己放进来，总闸管的是
        "系统主动去打扰钉钉 / 同事"。拆开之后可以「只开登录、不开放审批」。
        """
        return bool(
            self.dingtalk_app_key
            and self.dingtalk_app_secret
            and not self.dingtalk_login_off
            and not self.requires_oa_login
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [x.strip() for x in self.cors_origins.split(",") if x.strip()]

    @property
    def auth_callback_host_list(self) -> list[str]:
        return [x.strip() for x in self.auth_callback_hosts.split(",") if x.strip()]

    @property
    def trusted_proxy_ip_list(self) -> list[str]:
        """返回配置的代理 IP/CIDR，空白和非法项交给调用方忽略。"""
        return [x.strip() for x in self.trusted_proxy_ips.split(",") if x.strip()]

    @property
    def wecom_contact_ready(self) -> bool:
        """通讯录（部门 / 成员）同步是否具备条件。"""
        return bool(self.wecom_corp_id and self.wecom_contact_secret)

    @property
    def wecom_external_ready(self) -> bool:
        """外部联系人与跟进关系同步是否具备条件。"""
        return bool(self.wecom_corp_id and self.wecom_external_contact_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
