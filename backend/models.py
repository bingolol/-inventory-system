from sqlalchemy import Column, Integer, String, Float, Numeric, DateTime, ForeignKey, Boolean, Text, UniqueConstraint, CheckConstraint, Date, event, JSON, Index, text
from sqlalchemy.orm import relationship
from decimal import Decimal
from utils.price import ROUND_HALF_UP
from datetime import datetime
from database import Base
from ledger_identity import new_ledger_uid
from enums import OrderStatus
from policy.defaults import DEFAULT_SALVAGE_RATE, DEFAULT_SURCHARGE_HALVED_L3
from models_reporting import ReportVersion, ReportEvidence, ReportEvidenceReview, ReportReceiptClaim  # noqa: F401  注册独立报表记录
from models_todos import TodoDecision  # noqa: F401  注册待办决定，不写会计余额
from models_facts import BusinessFactRecord  # noqa: F401  注册业务事实人工记录，与推导状态分开
from models_tax_evidence import HistoricalTaxEvidence  # noqa: F401  注册历史税务证据模型
from operation_result import EntityType


# 用户表：支持登录认证
class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, nullable=False, comment="用户名")
    password_hash = Column(String(128), nullable=False, comment="密码哈希(PBKDF2)")
    password_salt = Column(String(32), nullable=True, comment="密码盐(NULL表示旧SHA256格式)")
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, comment="默认账本")
    # 无声明默认值：创建用户必须显式给 role；旧库补列由 LEGACY_BACKFILL 登记为 admin
    role = Column(String(20), nullable=False, comment="系统角色(admin/user)")
    is_active = Column(Boolean, default=True)
    # 登录防爆破：连续失败次数与锁定截止时间；成功后归零
    failed_login_count = Column(Integer, nullable=False, comment="连续登录失败次数")
    locked_until = Column(DateTime, nullable=True, comment="锁定截止时间(NULL表示未锁定)")
    # 管理员建号/重置后的临时口令：下次登录必须先改密
    must_change_password = Column(Boolean, nullable=False, comment="下次登录必须改密")
    password_changed_at = Column(DateTime, nullable=True, comment="最近一次改密时间")
    last_login_at = Column(DateTime, nullable=True, comment="最近一次登录时间")
    created_at = Column(DateTime, default=datetime.now)


class UserToken(Base):
    __tablename__ = "user_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    session_uid = Column(String(32), nullable=True, unique=True)
    restore_epoch = Column(String(32), nullable=True)
    access_token_hash = Column(String(64), nullable=False, index=True, comment="访问令牌哈希")
    refresh_token_hash = Column(String(64), nullable=False, index=True, comment="刷新令牌哈希")
    access_expires_at = Column(DateTime, nullable=False, comment="访问令牌过期时间")
    refresh_expires_at = Column(DateTime, nullable=False, comment="刷新令牌过期时间")
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")


class UserViewContext(Base):
    """非账务页面提示：仅保存实际登录会话，不迁移旧的工作区共用行。"""

    __tablename__ = "user_view_contexts"
    session_uid = Column(String(32), primary_key=True)
    authenticated_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    workspace_id = Column(String(64), nullable=False)
    restore_epoch = Column(String(32), nullable=False)
    # 页面提示不是业务数据，不占账套删除的关联；删除后当前真实账套权限立即查不到。
    viewed_account_id = Column(Integer, nullable=False)
    ledger_uid = Column(String(32), nullable=False)
    lifecycle_revision = Column(Integer, nullable=False)
    membership_generation = Column(String(32), nullable=False)
    route = Column(String(300), nullable=False)
    page_title = Column(String(200), nullable=False)
    period = Column(String(20), nullable=False)
    updated_at = Column(Float, nullable=False)


class McpDeviceGrant(Base):
    """外部MCP设备的本地授权：不保存设备秘密或短期令牌明文。"""

    __tablename__ = "mcp_device_grants"
    id = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    parent_session_uid = Column(String(32), nullable=False)
    workspace_id = Column(String(64), nullable=False)
    restore_epoch = Column(String(32), nullable=False)
    # 授权不是业务原记录，不阻止空账删除；每次访问用永久主体复查。
    scoped_account_id = Column(Integer, nullable=False)
    ledger_uid = Column(String(32), nullable=False)
    lifecycle_revision = Column(Integer, nullable=False)
    membership_generation = Column(String(32), nullable=False)
    client_name = Column(String(80), nullable=False)
    mode = Column(String(12), nullable=False)
    device_hash = Column(String(64), nullable=False)
    code_hash = Column(String(64), nullable=True)
    attempts = Column(Integer, nullable=False)
    code_expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False)
    approved_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    access_hash = Column(String(64), nullable=True, unique=True)
    access_expires_at = Column(DateTime, nullable=True)


# 账本成员：非管理员只能访问自己被授予的账本；管理员不受此表限制。
# 每个用户建号时必须有一条默认成员行（等于 users.account_id），历史库由迁移回填。
class UserAccount(Base):
    __tablename__ = "user_accounts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    grant_uid = Column(String(32), nullable=True, default=new_ledger_uid)
    must_prove_grant = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    granted_by = Column(String(50), nullable=True,
                        comment="授予人用户名；system:* 表示系统回填或建号自动授予")
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        Index("uq_user_accounts_grant_uid", "grant_uid", unique=True),
        UniqueConstraint("user_id", "account_id",
                         name="uq_user_accounts_user_id_account_id"),
    )


# 认证审计：登录、改密、建号、授权拒绝等安全事件；不建外键，用户/账本删除后仍可追溯。
class AuthAuditLog(Base):
    __tablename__ = "auth_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(40), nullable=False, index=True)
    success = Column(Boolean, nullable=False, index=True)
    actor_user_id = Column(Integer, nullable=True, index=True)
    actor_username = Column(String(50), nullable=True, index=True)
    account_id = Column(Integer, nullable=True, index=True)
    source_ip = Column(String(64), nullable=True)
    user_agent = Column(String(200), nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now, index=True)


# 账本表：支持多公司/个人记账切换
class Account(Base):
    __tablename__ = "accounts"

    id = Column(Integer, primary_key=True, index=True)
    ledger_uid = Column(String(32), nullable=False, default=new_ledger_uid)
    gl_ownership_verified = Column(Boolean, nullable=False, default=True)
    lifecycle_state = Column(String(12), nullable=False, default="active")
    lifecycle_revision = Column(Integer, nullable=False, default=1)
    name = Column(String(100), nullable=False, comment="账本名")
    type = Column(String(20), nullable=False, comment="类型: company/personal/individual_business")
    code = Column(String(50), unique=True, nullable=False, comment="代码标识: riyun=日运办公, qiaoyou=巧游电子, personal=个人")
    taxpayer_type_l3 = Column(String(20), nullable=False, comment="[L3-政策] 纳税人类型: small_scale / general", info={"source":"policy"})
    taxpayer_id_l1 = Column(String(50), nullable=True, comment="[L1-外部] 纳税人识别号（统一社会信用代码）", info={"source":"external"})
    taxpayer_name_l1 = Column(String(200), nullable=True, comment="[L1-外部] 纳税人名称", info={"source":"external"})
    surcharge_halved_l3 = Column(Boolean, default=DEFAULT_SURCHARGE_HALVED_L3, comment="[L3-政策] 附加税减半标志（创建账本时配置，年末评估更新）", info={"source":"policy"})
    urban_tax_rate_tier_l3 = Column(String(20), nullable=False, comment="[L3-政策] 城建税档次: city(市区7%) / county(县城镇5%) / other(其他1%)", info={"source":"policy"})
    # GT-D10：小型微利判定除利润外还有两项法定条件；缺值为 NULL，不代填 0，
    # 读取端据此明确拒绝优惠（见 policy/entity_profile.small_micro_disqualifier）。
    employee_count_l3 = Column(Integer, nullable=True, comment="[L3-政策] 小型微利判定：从业人数（人，含劳务派遣）", info={"source":"policy"})
    total_assets_l3 = Column(Numeric(18, 2), nullable=True, comment="[L3-政策] 小型微利判定：资产总额（元）", info={"source":"policy"})
    # 个体工商户的两项建账配置：只在该类型账本上有值，其他账本保持 NULL。
    # 可空是为了让旧库升级能直接加列（不猜回填）；个体户建账入口强制显式选择申报周期。
    income_tax_method_l3 = Column(String(20), nullable=True, comment="[L3-政策] 经营所得征收方式: deemed(核定) / audit(查账) / unset(未定)；仅个体工商户账本有值", info={"source":"policy"})
    vat_filing_cycle_l3 = Column(String(20), nullable=True, comment="[L3-政策] 增值税申报周期: monthly(按月) / quarterly(按季)；仅个体工商户账本有值", info={"source":"policy"})
    created_at = Column(DateTime, default=datetime.now)


class DeletedLedgerIdentity(Base):
    """已删除账套保留身份和数字关系编号，不保留业务载荷或登录信息。"""

    __tablename__ = "deleted_ledger_identities"

    ledger_uid = Column(String(32), primary_key=True)
    account_id = Column(Integer, nullable=False, unique=True)
    deleted_at = Column(DateTime, nullable=False)


class AccountIdHighWater(Base):
    """永久保留已提交的最高账本编号。删除账本不回收编号。"""

    __tablename__ = "account_id_high_water"

    id = Column(Integer, primary_key=True)
    max_account_id = Column(Integer, nullable=False)


@event.listens_for(Account, "before_insert")
def _allocate_account_id(mapper, connection, target):
    # 单条 UPSERT 是 SQLite 写操作；同一事务拿号并建账，跨进程不会分到同一编号。
    # 业务入口不接收显式编号；内部建库/迁库保留既有显式编号及外键。
    from sqlalchemy import func, select
    from sqlalchemy.dialects.sqlite import insert
    from domain.pre_commit_scope import begin_core_account_id, complete_core_account_id
    explicit = target.id
    table = AccountIdHighWater.__table__
    previous = connection.execute(select(table.c.max_account_id).where(table.c.id == 1)).scalar_one_or_none()
    current_max = int(connection.execute(select(func.coalesce(func.max(Account.__table__.c.id), 0))).scalar_one())
    observed = begin_core_account_id(connection, previous=previous, current_max=current_max, explicit=explicit)
    initial = max(explicit or 0, current_max + 1)
    statement = insert(table).values(id=1, max_account_id=initial)
    statement = statement.on_conflict_do_update(index_elements=[table.c.id], set_={
        "max_account_id": func.max(table.c.max_account_id + (1 if explicit is None else 0), statement.excluded.max_account_id)
    }).returning(table.c.max_account_id)
    allocated = connection.execute(statement).scalar_one()
    if observed is not None:
        complete_core_account_id(observed, allocated)
    if explicit is None:
        target.id = allocated


class DocumentSequence(Base):
    """单据号持久序列：按账本+单据类型+周期原子取号，禁止 COUNT(*)+1。

    订单周期键为营业日 YYYY-MM-DD；垫付/发票等年度单号为 YYYY。
    last_number 只增不减；删除/作废单据不回退序号，避免号码复用。
    """
    __tablename__ = "document_sequences"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    doc_type = Column(String(20), nullable=False, comment="单据类型: CG/XS/PA/INV")
    period_key = Column(String(20), nullable=False, comment="周期键: 订单 YYYY-MM-DD；年度单号 YYYY")
    # 无声明默认：取号入口（utils/sequencer）显式写入 1，旧库缺失列由
    # auto_migrate.LEGACY_BACKFILL 登记回填，不从模型猜值。
    last_number = Column(Integer, nullable=False, comment="该周期已发放的最大序号")
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint('account_id', 'doc_type', 'period_key', name='uix_document_sequence'),
    )


class TaxpayerTypeHistory(Base):
    __tablename__ = "taxpayer_type_history"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    taxpayer_type_l3 = Column(String(20), nullable=False, comment="[L3-政策] 纳税人类型: small_scale / general")
    effective_period = Column(String(7), nullable=False, default="", comment="生效期间 YYYY-MM（由生效日推导，兼容旧数据）")
    effective_date = Column(Date, nullable=True, comment="身份生效日；为空表示未核实")
    basis = Column(Text, nullable=False, default="", comment="身份依据（登记表/文书/确认人）")
    confirmation_status = Column(String(20), nullable=False, comment="确认状态: unconfirmed / confirmed")
    confirmed_at = Column(DateTime, nullable=True, comment="确认时间")
    superseded_by_id = Column(Integer, nullable=True, comment="被哪条更正记录取代")
    is_initial = Column(Boolean, nullable=False, comment="是否初始身份；初始身份只覆盖生效日及之后")
    changed_at = Column(DateTime, default=datetime.now, comment="变更时间")


# 期初余额表
class OpeningBalance(Base):
    __tablename__ = "opening_balances"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    date_l1 = Column(Date, nullable=False, comment="[L1-外部] 期初日期", info={"source":"external"})

    # 流动资产类
    cash_balance_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 现金余额", info={"source":"external"})
    bank_balance_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 银行存款", info={"source":"external"})
    accounts_receivable_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 应收账款", info={"source":"external"})
    inventory_value_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 库存价值", info={"source":"external"})

    # 非流动资产类
    fixed_assets_original_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 固定资产原值", info={"source":"external"})
    accumulated_depreciation_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 累计折旧", info={"source":"external"})
    intangible_assets_original_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 无形资产原值", info={"source":"external"})
    accumulated_amortization_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 累计摊销", info={"source":"external"})

    # 流动负债类
    accounts_payable_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 应付账款", info={"source":"external"})
    tax_payable_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 应交税费", info={"source":"external"})

    # 非流动负债类
    long_term_borrowings_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 长期借款", info={"source":"external"})

    # 权益类
    paid_in_capital_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 实收资本", info={"source":"external"})
    retained_earnings_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 未分配利润", info={"source":"external"})
    
    # 新期初明确标明银行分配状态；旧库新增可空列，NULL 表示未核实历史归属。
    bank_allocation_status = Column(String(20), nullable=True,
                                    comment="pending/allocated/not_applicable；旧NULL待核，不猜分户")

    is_reversed = Column(Boolean, default=False, comment="是否已冲红/作废")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        # 同一账本同一日期只允许一条未冲红期初；冲红后同日期可重录
        Index("uq_opening_balances_account_date_active", "account_id", "date_l1",
              unique=True, sqlite_where=text("is_reversed = 0")),
    )

    account = relationship("Account", backref="opening_balances")


class OpeningBalanceBankAllocation(Base):
    """同一已登记银行期初总额的逐户实际分配事实，不产生第二笔凭证。"""
    __tablename__ = "opening_balance_bank_allocations"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    opening_balance_id = Column(Integer, ForeignKey("opening_balances.id"), nullable=False, index=True)
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=False, index=True)
    amount_l1 = Column(Numeric(12, 2), nullable=False, info={"source": "external"},
                       comment="[L1-外部] 期初银行实际分配额，所有分配的合计必须等于原期初银行总额")
    created_at = Column(DateTime, default=datetime.now)
    __table_args__ = (
        UniqueConstraint("opening_balance_id", "bank_account_id", name="uq_opening_bank_allocation"),
        CheckConstraint("amount_l1 > 0", name="ck_opening_bank_allocation_positive"),
    )


# 固定资产表
class FixedAsset(Base):
    __tablename__ = "fixed_assets"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    asset_code = Column(String(50), comment="资产编码（账本内唯一）")
    name = Column(String(100), nullable=False, comment="资产名称")
    category = Column(String(50), comment="资产类别")
    original_value_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 原值", info={"source":"external"})
    salvage_rate_l3 = Column(Numeric(5, 2), default=DEFAULT_SALVAGE_RATE, comment="[L3-政策] 残值率", info={"source":"policy"})
    useful_life_l3 = Column(Integer, nullable=False, comment="[L3-政策] 使用寿命(月)", info={"source":"policy"})
    # 折旧方法决定账面，是政策级真相源字段：撤列默认，缺值由调用方显式给；
    # 必填性仍由写入端决定（#249 矩阵未拍定前不在这里改 nullable）
    depreciation_method_l3 = Column(String(20), comment="[L3-政策] 折旧方法", info={"source":"policy"})
    start_date_l1 = Column(Date, nullable=False, comment="[L1-外部] 开始折旧日期", info={"source":"external"})
    accumulated_depreciation_l4 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L4-派生] 累计折旧", info={"source":"derived"})
    status = Column(String(20), default="在用", comment="在用/停用/报废/已冲红")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    account = relationship("Account", backref="fixed_assets")

    __table_args__ = (
        UniqueConstraint('account_id', 'asset_code', name='uix_account_asset_code'),
    )


# 固定资产折旧流水（真相源）
class FixedAssetDepreciation(Base):
    __tablename__ = "fixed_asset_depreciations"

    id = Column(Integer, primary_key=True, index=True)
    asset_id = Column(Integer, ForeignKey("fixed_assets.id"), nullable=False, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    period = Column(String(7), nullable=False, comment="折旧期间 YYYY-MM")
    amount_l2 = Column(Numeric(12, 2), nullable=False, comment="[L2-计算] 本期折旧额", info={"source":"engine"})
    accumulated_before_l2 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L2-计算] 折旧前累计折旧", info={"source":"engine"})
    accumulated_after_l2 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L2-计算] 折旧后累计折旧", info={"source":"engine"})
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint('asset_id', 'period', name='uix_depreciation_period'),
    )


# 无形资产表
class IntangibleAsset(Base):
    __tablename__ = "intangible_assets"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    asset_code = Column(String(50), comment="资产编码（账本内唯一）")
    name = Column(String(100), nullable=False, comment="资产名称")
    category = Column(String(50), comment="类别(专利/软件/商标等)")
    original_value_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 原值", info={"source":"external"})
    useful_life_l3 = Column(Integer, nullable=False, comment="[L3-政策] 使用寿命(月)", info={"source":"policy"})
    start_date_l1 = Column(Date, nullable=False, comment="[L1-外部] 开始摊销日期", info={"source":"external"})
    accumulated_amortization_l4 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L4-派生] 累计摊销", info={"source":"derived"})
    status = Column(String(20), default="使用中", comment="使用中/已报废")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    account = relationship("Account", backref="intangible_assets")

    __table_args__ = (
        UniqueConstraint('account_id', 'asset_code', name='uix_intangible_account_asset_code'),
    )


# 无形资产摊销流水（真相源）
class IntangibleAssetAmortization(Base):
    __tablename__ = "intangible_asset_amortizations"

    id = Column(Integer, primary_key=True, index=True)
    asset_id = Column(Integer, ForeignKey('intangible_assets.id'), nullable=False, index=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    period = Column(String(7), nullable=False, comment="摊销期间 YYYY-MM")
    amount_l2 = Column(Numeric(12, 2), nullable=False, comment="[L2-计算] 本期摊销额", info={"source":"engine"})
    accumulated_before_l2 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L2-计算] 摊销前累计摊销", info={"source":"engine"})
    accumulated_after_l2 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L2-计算] 摊销后累计摊销", info={"source":"engine"})
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint('asset_id', 'period', name='uix_intangible_amortization_period'),
    )


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    name = Column(String(100), nullable=False, comment="商品名称")
    # SKU 在账本内必填且唯一（#唯一性约束）：NULL 不参与 SQLite 唯一索引，
    # 所以必须 nullable=False；应用层写入前归一化（NFKC/去空白/大写）。
    sku = Column(String(50), nullable=False, index=True, comment="商品编码")
    category = Column(String(50), default="", comment="分类")
    # 计量单位是主数据真相源：与 MCP 建品路径同一个值，不许库里再留一份默认（#242/#250）
    unit = Column(String(20), comment="单位")
    purchase_price_l3 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L3-政策] 进价(主数据静态,非成本真相源)", info={"source":"policy"})
    sale_price_l3 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L3-政策] 售价", info={"source":"policy"})
    min_stock_l3 = Column(Integer, default=0, comment="[L3-政策] 最低库存预警", info={"source":"policy"})
    track_inventory_l3 = Column(Boolean, nullable=False, comment="[L3-政策] 是否追踪库存（人力商品=False）", info={"source":"policy"})
    description = Column(Text, default="", comment="描述")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    inventory = relationship("Inventory", back_populates="product", uselist=False,
                             primaryjoin="and_(Product.id==Inventory.product_id, Product.account_id==Inventory.account_id)")
    purchase_items = relationship("PurchaseItem", back_populates="product")
    sale_items = relationship("SaleItem", back_populates="product")

    __table_args__ = (
        UniqueConstraint('account_id', 'sku', name='uix_account_product_sku'),
        # DB 层兜底：应用层归一化已拒绝空白 SKU，但裸 SQL/迁移脚本仍可写空串；
        # NOT NULL 只挡 NULL，空串必须由 CHECK 挡。
        CheckConstraint("trim(sku) <> ''", name='ck_products_sku_not_blank'),
    )


class Supplier(Base):
    __tablename__ = "suppliers"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    name = Column(String(100), nullable=False, comment="供应商名称")
    # 税号选填；填了就必须同账本唯一。空串/NULL 不参与唯一索引（SQLite 期望行为）。
    tax_id = Column(String(50), default="", comment="税号（选填；填了同账本唯一）")
    contact = Column(String(50), default="", comment="联系人")
    phone = Column(String(20), default="", comment="电话")
    address = Column(String(200), default="", comment="地址")
    notes = Column(Text, default="", comment="备注")
    created_at = Column(DateTime, default=datetime.now)

    purchase_orders = relationship("PurchaseOrder", back_populates="supplier")

    __table_args__ = (
        Index('uix_account_supplier_tax_id', 'account_id', 'tax_id', unique=True,
              sqlite_where=text("tax_id IS NOT NULL AND tax_id <> ''")),
    )


class Customer(Base):
    __tablename__ = "customers"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    name = Column(String(100), nullable=False, comment="客户名称")
    # 税号选填；填了就必须同账本唯一。空串/NULL 不参与唯一索引（SQLite 期望行为）。
    tax_id = Column(String(50), default="", comment="税号（选填；填了同账本唯一）")
    contact = Column(String(50), default="", comment="联系人")
    phone = Column(String(20), default="", comment="电话")
    address = Column(String(200), default="", comment="地址")
    notes = Column(Text, default="", comment="备注")
    created_at = Column(DateTime, default=datetime.now)

    sale_orders = relationship("SaleOrder", back_populates="customer")

    __table_args__ = (
        Index('uix_account_customer_tax_id', 'account_id', 'tax_id', unique=True,
              sqlite_where=text("tax_id IS NOT NULL AND tax_id <> ''")),
    )


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    order_no = Column(String(30), index=True, comment="采购单号")
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), comment="供应商ID")
    inventory_account_code_l3 = Column(String(10), nullable=True, info={"source": "policy"}, comment="[L3-政策] 确认用途后的存货科目；旧单为空时凭证重过账会拒绝，需显式补齐")
    input_tax_deducted_l1 = Column(Boolean, nullable=True, info={"source": "external"}, comment="[L1-外部] 用户确认的实际进项抵扣状态；旧单为空")
    order_type = Column(String(20), nullable=False, comment="单据类型: retail/purchase_labor")
    total_price_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 订单总额（价税合计）", info={"source":"external"})
    tax_amount_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 增值税额", info={"source":"external"})
    payment_method = Column(String(20), nullable=False, comment="支付方式: company / private_advance")
    payment_status = Column(String(20), nullable=False, comment="付款状态: unpaid/partial/paid")
    status = Column(String(20), default=OrderStatus.COMPLETED, comment="状态: pending/completed/cancelled")
    auto_generated_from = Column(String(50), nullable=True, default=None, comment="关联发票号 (发票驱动创建订单时填入)")
    source_invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=True, comment="真实初次驱动发票ID，历史NULL仅待核，不按票号补猜")
    # 单据来源形态（invoice=发票驱动 / no_invoice=无票采购）：说「这张单有没有票」，
    # 不是「来自哪张单」，所以不配 source_id，也不属于来源引用词汇表（§2.11）；旧行 NULL=未知，不猜。
    source_type = Column(String(30), nullable=True, comment="单据来源形态：invoice 发票驱动 / no_invoice 无票采购；旧行 NULL=未知")
    evidence = Column(Text, nullable=True, comment="无票采购的用户凭据说明（文本或 JSON 原文）；空=未登记，不伪造")
    idempotency_key = Column(String(128), nullable=True, comment="无票采购幂等键；同账本唯一（部分唯一索引），旧行为 NULL")
    notes = Column(Text, default="", comment="备注")
    image_url = Column(String(500), default="", comment="附件图片URL")
    purchase_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 采购日期（BR-21必填，禁止ORM层默认值）", info={"source":"external"})
    created_at = Column(DateTime, default=datetime.now)

    supplier = relationship("Supplier", back_populates="purchase_orders")
    items = relationship("PurchaseItem", back_populates="order", cascade="all, delete-orphan")
    __table_args__ = (Index("uq_purchase_orders_source_invoice","account_id","source_invoice_id",
        unique=True,sqlite_where=text("source_invoice_id IS NOT NULL")),)


class PurchaseItem(Base):
    __tablename__ = "purchase_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=False, comment="采购订单ID")
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, comment="商品ID")
    quantity_l1 = Column(Integer, nullable=False, comment="[L1-外部] 数量", info={"source":"external"})
    unit_price_l1 = Column(Numeric(12, 6), nullable=False, comment="[L1-外部] 单价", info={"source":"external"})
    tax_rate_l1 = Column(Numeric(12, 3), nullable=False, comment="[L1-外部] 税率: 0.01/0.03/0.06/0.09/0.13", info={"source":"external"})
    total_price_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 不含税小计", info={"source":"external"})
    tax_amount_l1 = Column(Numeric(12, 2), nullable=True, comment="[L1-外部] 票面行税额；旧票为空", info={"source":"external"})
    amount_with_tax_l1 = Column(Numeric(12, 2), nullable=True, comment="[L1-外部] 票面行含税金额；旧票为空", info={"source":"external"})
    notes = Column(Text, default="", comment="备注（合并行追踪 cost_id 用）")

    order = relationship("PurchaseOrder", back_populates="items")
    product = relationship("Product", back_populates="purchase_items")

    __table_args__ = (
        # 同一采购单内同一商品只能出现一次
        UniqueConstraint('order_id', 'product_id', name='uix_purchase_item_order_product'),
    )


class SaleOrder(Base):
    __tablename__ = "sale_orders"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    order_no = Column(String(30), index=True, comment="销售单号")
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=True, comment="客户ID(可为空=散客)")
    order_type = Column(String(20), nullable=False, comment="单据类型: retail")
    total_price_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 订单总额（价税合计）", info={"source":"external"})
    tax_amount_l1 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L1-外部] 增值税额", info={"source":"external"})
    has_invoice_l1 = Column(Boolean, nullable=False, default=True, comment="[L1-外部] 是否已开发票(架构改造后恒为True,所有订单必须由发票驱动)", info={"source":"external"})
    payment_status = Column(String(20), nullable=False, comment="支付状态: paid / unpaid")
    status = Column(String(20), default=OrderStatus.COMPLETED, comment="状态: pending/completed/cancelled")
    auto_generated_from = Column(String(50), nullable=True, default=None, comment="关联发票号 (发票驱动创建订单时填入)")
    source_invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=True, comment="真实初次驱动发票ID，历史NULL仅待核，不按票号补猜")
    # 单据来源形态（invoice=发票驱动 / no_invoice=无票销售）：说「这张单有没有票」，
    # 不是「来自哪张单」，所以不配 source_id，也不属于来源引用词汇表（§2.11）；旧行 NULL=未知，不猜。
    source_type = Column(String(30), nullable=True, comment="单据来源形态：invoice 发票驱动 / no_invoice 无票销售；旧行 NULL=未知")
    evidence = Column(Text, nullable=True, comment="无票销售的用户凭据说明（收款记录/送货单原文）；空=未登记，不伪造")
    idempotency_key = Column(String(128), nullable=True, comment="无票销售幂等键；同账本唯一（部分唯一索引），旧行为 NULL")
    notes = Column(Text, default="", comment="备注")
    image_url = Column(String(500), default="", comment="附件图片URL")
    sale_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 销售日期（BR-21必填，禁止ORM层默认值）", info={"source":"external"})
    created_at = Column(DateTime, default=datetime.now)

    customer = relationship("Customer", back_populates="sale_orders")
    items = relationship("SaleItem", back_populates="order", cascade="all, delete-orphan")
    __table_args__ = (Index("uq_sale_orders_source_invoice","account_id","source_invoice_id",
        unique=True,sqlite_where=text("source_invoice_id IS NOT NULL")),)


class SaleItem(Base):
    __tablename__ = "sale_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("sale_orders.id"), nullable=False, comment="销售订单ID")
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, comment="商品ID")
    quantity_l1 = Column(Integer, nullable=False, comment="[L1-外部] 数量", info={"source":"external"})
    unit_price_l1 = Column(Numeric(12, 6), nullable=False, comment="[L1-外部] 单价", info={"source":"external"})
    tax_rate_l1 = Column(Numeric(12, 3), nullable=False, comment="[L1-外部] 税率: 0.01/0.03/0.06/0.09/0.13", info={"source":"external"})
    total_price_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 小计", info={"source":"external"})
    unit_cost_l2 = Column(Numeric(14, 6), default=Decimal('0'), comment="[L2-计算] 出库时锁定的移动加权平均成本快照", info={"source":"engine"})
    notes = Column(Text, default="", comment="备注（合并行追踪 cost_id 用）")

    def set_calculated_cost(self, cost: Decimal):
        self.unit_cost_l2 = cost

    gross_unit_price_l1 = Column(Numeric(12, 6), nullable=True,
                                 comment="[L1-外部] 无票销售含税成交单价，未登记时为空",
                                 info={"source": "external"})

    order = relationship("SaleOrder", back_populates="items")
    product = relationship("Product", back_populates="sale_items")

    __table_args__ = (
        # 同一销售单内同一商品只能出现一次
        UniqueConstraint('order_id', 'product_id', name='uix_sale_item_order_product'),
    )



class Inventory(Base):
    __tablename__ = "inventory"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, comment="商品ID")
    quantity_l4 = Column(Integer, default=0, comment="[L4-派生] 当前库存，业务层禁止为负", info={"source":"derived"})
    average_cost_l4 = Column(Numeric(14, 6), default=Decimal('0'), comment="[L4-派生] 移动加权平均成本", info={"source":"derived"})
    total_value_l4 = Column(Numeric(14, 2), default=Decimal('0'), comment="[L4-派生] 库存总金额", info={"source":"derived"})
    last_updated = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    product = relationship("Product", back_populates="inventory")

    __table_args__ = (
        UniqueConstraint('account_id', 'product_id', name='uix_inventory_account_product'),
    )


class StockMove(Base):
    __tablename__ = "stock_moves"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, comment="商品ID")
    quantity_l1 = Column(Numeric(12, 0), nullable=False, comment="[L1-外部] 入库为正，出库为负(值来自源单据)", info={"source":"external"})
    unit_cost_l2 = Column(Numeric(14, 6), default=Decimal('0'), comment="[L2-计算] 移动加权平均单价", info={"source":"engine"})
    total_cost_l2 = Column(Numeric(14, 2), default=Decimal('0'), comment="[L2-计算] 行总金额", info={"source":"engine"})
    source_type = Column(String(30), nullable=False, comment="来源单据类型（EntityType 成员值）: purchase_order/sale_order/inventory_adjustment/reversal/project_issue")
    source_id = Column(Integer, nullable=False, comment="来源单据ID（与 source_type 成对）")
    ref_source_id = Column(Integer, nullable=True, index=True, comment="原始单据ID（部分退货时记录原销售/采购单ID，用于关联）")
    cause_source_type = Column(String(30), nullable=True, comment="冲红起因单据类型（EntityType 成员值），与 cause_source_id 成对；整单取消等无独立起因单据时为空")
    cause_source_id = Column(Integer, nullable=True, index=True, comment="冲红起因单据ID（与 cause_source_type 成对，必须查得回原表）")
    move_date_l1 = Column(DateTime, nullable=True, comment="[L1-外部] 业务日期（取自源单据）", info={"source":"external"})
    cost_basis_json = Column(JSON, nullable=True, comment="出库成本舍入依据：清空按剩余可结转成本结转时的原均价、计算额、余值、尾差")
    adjustment_request_key = Column(String(128), nullable=True, comment="仅盘点首次不可变请求键；历史NULL不猜")
    adjustment_request_fingerprint = Column(String(64), nullable=True, comment="仅盘点首次原请求摘要")
    adjustment_target_quantity = Column(Numeric(12,0), nullable=True, comment="盘点实际观察后的目标数量")
    adjustment_approved_requested = Column(Boolean,nullable=True,comment="首次盘点是否明确同时审批，不由后来状态推断")
    __table_args__ = (Index("uq_stock_moves_account_adjustment_request", "account_id", "adjustment_request_key",
                            unique=True, sqlite_where=text("adjustment_request_key IS NOT NULL")),)
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")


class ReturnAllocation(Base):
    """退货累计分摊依据与结果（#104）；每次退货一行，可追溯、可幂等。"""
    __tablename__ = "return_allocations"

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    order_type = Column(String(20), nullable=False, comment="purchase_order/sale_order")
    order_id = Column(Integer, nullable=False, index=True)
    product_id = Column(Integer, nullable=False, index=True)
    return_type = Column(String(30), nullable=True, comment="分摊来源单据类型，历史证据不足时为空")
    return_id = Column(Integer, nullable=False, comment="本次退货/红冲的来源ID")
    return_date = Column(Date, nullable=False)
    quantity = Column(Numeric(12, 0), nullable=False)
    original_quantity = Column(Numeric(12, 0), nullable=False)
    cumulative_quantity = Column(Numeric(12, 0), nullable=False)
    original_cost = Column(Numeric(14, 2), nullable=False)
    prior_cost = Column(Numeric(14, 2), nullable=False)
    current_cost = Column(Numeric(14, 2), nullable=False)
    original_tax = Column(Numeric(14, 2), nullable=False)
    prior_tax = Column(Numeric(14, 2), nullable=False)
    current_tax = Column(Numeric(14, 2), nullable=False)
    basis_json = Column(JSON, nullable=True, comment="分摊依据：比例、舍入、原流水/原票行")
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint('account_id', 'order_type', 'order_id', 'product_id', 'return_type', 'return_id',
                         name='uix_return_allocation_source'),
    )


class OperationLog(Base):
    __tablename__ = "operation_logs"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    operation = Column(String(20), nullable=False, comment="操作: create/update/delete/adjust")
    entity_type = Column(String(50), nullable=False, comment="实体类型")
    entity_id = Column(Integer, nullable=False, comment="实体ID")
    detail = Column(Text, default="", comment="操作详情")
    business_source = Column(JSON, nullable=True, comment="具体业务来源标识；旧日志未知时为空")
    # 操作人由调用方声明；不给列默认，缺值撞 NOT NULL 报错，而不是补一个看起来真实的身份（#243）
    operator = Column(String(20), nullable=False, comment="操作者；由调用方带入")
    created_at = Column(DateTime, default=datetime.now)


class AuditLog(Base):
    """审计日志 — 记录实体变更前后状态（通过 SQLAlchemy 事件自动写入）"""
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, index=True, nullable=True, comment="所属账本")
    # 操作者由审计上下文带入；取不到时留 NULL（展示层读作「操作人未登记」），
    # 不落猜出来的 'system'——审计里一个假身份等于事后无法追责（#243）
    operator = Column(String(50), nullable=True, comment="操作者；NULL=未登记")
    action = Column(String(20), nullable=False, comment="create / update / delete")
    entity_type = Column(String(50), nullable=False, comment="实体类型")
    entity_id = Column(Integer, nullable=True, comment="实体ID")
    before_data = Column(JSON, nullable=True, comment="变更前（JSON）")
    after_data = Column(JSON, nullable=True, comment="变更后（JSON）")
    changed_fields = Column(JSON, nullable=True, comment="变更字段列表")
    created_at = Column(DateTime, default=datetime.now, index=True)


# 个人流水账（仅 personal 账本使用）
class PersonalTransaction(Base):
    __tablename__ = "personal_transactions"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    type = Column(String(10), nullable=False, comment="类型: income/expense")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 金额", info={"source":"external"})
    category = Column(String(50), default="", comment="分类")
    description = Column(Text, default="", comment="描述")
    image_url = Column(String(500), default="", comment="附件图片URL")
    date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 交易日期（BR-21必填，禁止ORM层默认值）", info={"source":"external"})
    is_reversed = Column(Boolean, default=False, comment="是否已冲红/作废")
    created_at = Column(DateTime, default=datetime.now)


# 发票管理
class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    invoice_no = Column(String(50), nullable=False, comment="发票号码")
    # 发票代码选填；填了就与号码组成同账本唯一。空串/NULL 走无代码唯一索引。
    invoice_code = Column(String(50), nullable=True, default="", comment="发票代码（选填；填了与号码同账本唯一）")
    direction = Column(String(10), nullable=False, comment="方向: in 进项 / out 销项")
    invoice_type = Column(String(20), nullable=False, comment="类型: ordinary 普票 / special 专票")
    tax_rate_l1 = Column(Numeric(12, 3), nullable=True, comment="[L1-外部] 整票税率（单税率摘要；多税率票为空）", info={"source":"external"})
    amount_without_tax_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 不含税金额", info={"source":"external"})
    tax_amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 税额", info={"source":"external"})
    amount_with_tax_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 价税合计", info={"source":"external"})
    counterparty_name = Column(String(200), nullable=False, comment="对方名称")
    seller_name = Column(String(200), nullable=False, default="", comment="销方名称")
    buyer_name = Column(String(200), nullable=False, default="", comment="买方名称")
    issue_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 开票日期", info={"source":"external"})
    pdf_path = Column(String(500), nullable=True, comment="PDF文件路径")
    image_url = Column(String(500), default="", comment="附件图片URL")
    certification_status_l3 = Column(String(20), nullable=False, comment="[L3-政策] 认证状态: pending / certified / n_a", info={"source":"policy"})
    certification_date_l3 = Column(DateTime, nullable=True, comment="[L3-政策] 认证日期", info={"source":"policy"})
    related_order_id = Column(Integer, nullable=True, comment="关联订单ID")
    # 「关联单据」不是「来源单据」：发票可以先于业务单存在，红字的真来源另有
    # related_original_invoice_id，所以本列不并入来源引用形状（#203 第 11 条的排除项）。
    related_order_type = Column(String(20), nullable=True, comment="关联订单类型（非来源引用）: sale_order/purchase_order/expense/fixed_asset")
    related_original_invoice_id = Column(Integer, nullable=True, comment="红字发票关联的原发票ID")
    is_red_invoice = Column(Boolean, nullable=False, comment="真=红字发票（负数金额冲销票）；专票/普票看 invoice_type，本列只管红字")
    change_type_l1 = Column(String(20), nullable=False, info={"source": "external"}, comment="[L1-外部] 变更类型: normal/correction/return/allowance")
    original_business_date_l1 = Column(Date, nullable=True, info={"source": "external"}, comment="[L1-外部] 原业务发生日期")
    change_date_l1 = Column(Date, nullable=True, info={"source": "external"}, comment="[L1-外部] 实际退货/折让日期")
    booked_date_l1 = Column(Date, nullable=True, info={"source": "engine"}, comment="[L1-外部] 红冲实际记账日期（记账时点由录入确定，不是引擎算出来的）")
    review_status_l1 = Column(String(20), nullable=False, info={"source": "engine"}, comment="[L1-外部] 红票复核状态: not_required/pending/confirmed（人工复核结论）")
    review_reason_l1 = Column(Text, default="", info={"source": "engine"}, comment="[L1-外部] 待核原因（人工录入）")
    is_reversed = Column(Boolean, default=False, comment="是否已被冲红")
    reversed_at = Column(DateTime, nullable=True, comment="冲红时间")
    notes = Column(Text, default="", comment="备注")
    created_at = Column(DateTime, default=datetime.now)

    items = relationship("InvoiceItem", back_populates=EntityType.INVOICE.value, cascade="all, delete-orphan")

    __table_args__ = (
        # 有代码：代码+号码同账本唯一；无代码：号码同账本唯一。
        # 两个部分唯一索引互斥，避免「有代码票」和「无代码票」在同一号码上误判。
        Index('uix_account_invoice_no_only', 'account_id', 'invoice_no', unique=True,
              sqlite_where=text("invoice_code IS NULL OR invoice_code = ''")),
        Index('uix_account_invoice_code_no', 'account_id', 'invoice_code', 'invoice_no', unique=True,
              sqlite_where=text("invoice_code IS NOT NULL AND invoice_code <> ''")),
        # DB 层兜底:防止 agent 越过 handler 直接写非法 related_order_type
        CheckConstraint(
            "related_order_type IS NULL OR related_order_type IN ('sale_order','purchase_order','expense','fixed_asset')",
            name='ck_invoice_related_order_type'
        ),
    )


class InvoiceItem(Base):
    __tablename__ = "invoice_items"

    id = Column(Integer, primary_key=True, index=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=False, comment="发票ID")
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, comment="商品ID")
    quantity_l1 = Column(Integer, nullable=False, comment="[L1-外部] 数量", info={"source":"external"})
    unit_price_l1 = Column(Numeric(12, 6), nullable=False, comment="[L1-外部] 单价", info={"source":"external"})
    tax_rate_l1 = Column(Numeric(12, 3), nullable=False, comment="[L1-外部] 税率", info={"source":"external"})
    total_price_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 不含税小计", info={"source":"external"})
    tax_amount_l1 = Column(Numeric(12, 2), nullable=True, comment="[L1-外部] 票面行税额；旧票为空", info={"source":"external"})
    amount_with_tax_l1 = Column(Numeric(12, 2), nullable=True, comment="[L1-外部] 票面行含税金额；旧票为空", info={"source":"external"})
    original_invoice_item_id = Column(Integer, ForeignKey("invoice_items.id"), nullable=True, index=True, comment="红字行对应的原蓝票行ID")

    invoice = relationship("Invoice", back_populates="items")
    product = relationship("Product")
    original_item = relationship("InvoiceItem", remote_side=[id], foreign_keys=[original_invoice_item_id])

    __table_args__ = (
        # 红票同一原行每张票只允许一行；普通票全为空不受影响
        UniqueConstraint('invoice_id', 'original_invoice_item_id', name='uix_invoice_item_original'),
        # 蓝票（未关联原票行）同票同商品唯一；红票行带原票行 ID，不进本索引，
        # 因此红票多行分别冲不同蓝票行仍放行（红冲迁移不能恢复整表唯一）。
        Index('uq_invoice_items_blue_product', 'invoice_id', 'product_id', unique=True,
              sqlite_where=text("original_invoice_item_id IS NULL")),
    )


# 无票采购后补发票的差额显式登记（#316）：link_existing 只建立关联不做账务，
# 发票价税合计与采购单价税合计的差额在这里落行；pending 期间派生业务待办，
# 人工处理后置 resolved，金额一致不登记
class PurchaseInvoiceDiscrepancy(Base):
    __tablename__ = "purchase_invoice_discrepancies"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=False, comment="后补的进项发票ID")
    purchase_order_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=False, comment="被关联的采购单ID")
    invoice_total_l1 = Column(Numeric(14, 2), nullable=False, info={"source": "external"},
                              comment="[L1-外部] 登记时的发票价税合计快照")
    purchase_total_l1 = Column(Numeric(14, 2), nullable=False, info={"source": "external"},
                               comment="[L1-外部] 登记时的采购单价税合计快照")
    difference_l1 = Column(Numeric(14, 2), nullable=False, info={"source": "engine"},
                           comment="[L1-外部] 发票减采购的差额，登记时由前两项相减填充，不随后续变化重算")
    status = Column(String(20), nullable=False, comment="处理状态: pending 待人工处理 / resolved 已标记处理")
    notes = Column(Text, nullable=True, comment="处理备注；空=未填")
    resolved_by = Column(String(100), nullable=True, comment="标记处理的操作人；空=未处理")
    resolved_at = Column(DateTime, nullable=True, comment="标记处理时间；空=未处理")
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        # 同一（发票, 采购单）只登记一次：幂等主查在登记入口，唯一索引做 DB 兜底
        UniqueConstraint('invoice_id', 'purchase_order_id',
                         name='uix_purchase_invoice_discrepancy_pair'),
    )


# 周期费用计划（第二批）：用户维护的"每月应当有这笔费用"的声明，不是费用单也不是付款。
# 计划与费用单、付款三件分开：计划只回答"这个属期应该有没有、金额是估计还是已确认"，
# 绝不自动生成费用、凭证或银行流水；补录一律经 CreateExpense 正式命令。
class RecurringExpensePlan(Base):
    __tablename__ = "recurring_expense_plans"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    category = Column(String(50), nullable=False,
                      comment="费用类别，取值见真相源 enums.EXPENSE_CATEGORIES（如房租/水电）")
    functional_category = Column(String(20), nullable=False,
                                comment="功能分类，取值见 enums.EXPENSE_FUNCTIONAL_CATEGORIES")
    period_start = Column(String(7), nullable=False, comment="[L1-外部] 计划生效属期 YYYY-MM（含）")
    period_end = Column(String(7), nullable=True,
                        comment="[L1-外部] 计划结束属期 YYYY-MM（含）；空=长期有效，不猜结束月")
    amount_kind = Column(String(20), nullable=False,
                         comment="金额性质: confirmed 已确认固定金额 / estimated 估计金额 / unknown 金额未知")
    amount_l1 = Column(Numeric(12, 2), nullable=True,
                       comment="[L1-外部] 计划金额；unknown 时必须为空，不填 0（0 是金额值不是'不知道'）")
    fact_source = Column(String(500), nullable=False,
                         comment="[L1-外部] 事实来源：谁在何时依据什么确定该计划（必填）")
    # 不写列默认值（G-44）：是否适用是用户登记的显式事实，由写入端给出
    is_active = Column(Boolean, nullable=False,
                       comment="是否适用；False=本计划暂停，不参与缺漏提示")
    notes = Column(Text, nullable=True, comment="备注；空=未填")
    # 不写列默认值（G-44）：请求号与写入人是调用方带来的显式事实，重放不覆盖
    request_id = Column(String(100), nullable=True,
                        comment="客户端生成的幂等请求号；同账本唯一，选填；空=不参与重试判定")
    created_by = Column(String(100), nullable=True,
                        comment="首次登记操作人；重放沿用首次值，不覆盖")
    payload_fingerprint = Column(String(64), nullable=True,
                                 comment="HTTP 请求体原始字节的 SHA-256；同请求号换字节据此拒绝")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        CheckConstraint("amount_kind IN ('confirmed','estimated','unknown')",
                        name="ck_recurring_plan_amount_kind"),
        # 金额未知必须留空，已确认/估计必须有金额：不允许用 0 冒充未知
        CheckConstraint(
            "(amount_kind = 'unknown' AND amount_l1 IS NULL) "
            "OR (amount_kind <> 'unknown' AND amount_l1 IS NOT NULL)",
            name="ck_recurring_plan_amount_matches_kind"),
        Index("ix_recurring_expense_plans_account_period",
              "account_id", "period_start"),
        # 同账本同请求号只能落一条；空值不参与约束，跨账套各算各的
        Index("uq_recurring_expense_plans_account_request_id",
              "account_id", "request_id", unique=True,
              sqlite_where=text("request_id IS NOT NULL AND request_id <> ''")),
    )


# 周期费用计划的逐月落实状态：某属期"不适用/未提供"是用户显式判定，不是程序推断。
# 有计划但没有本行 = 该属期尚未处理（缺漏提示的来源）；有行 = 用户已明确表态。
class RecurringExpensePlanPeriod(Base):
    __tablename__ = "recurring_expense_plan_periods"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    plan_id = Column(Integer, ForeignKey("recurring_expense_plans.id"), nullable=False,
                     index=True, comment="所属周期费用计划")
    period = Column(String(7), nullable=False, comment="[L1-外部] 属期 YYYY-MM")
    state = Column(String(20), nullable=False,
                   comment="该属期状态: not_applicable 不适用 / missing 确认未发生 / expense_linked 已落实费用")
    expense_id = Column(Integer, ForeignKey("expenses.id"), nullable=True,
                        comment="已落实时关联的费用单；其余状态为空")
    decided_by = Column(String(100), nullable=True, comment="做出该判定的操作人")
    decided_at = Column(DateTime, default=datetime.now, comment="判定时间")
    notes = Column(Text, nullable=True, comment="判定依据；空=未填")
    # 以下五列不写列默认值（G-44）：金额、请求号与撤销状态都是调用方带来的显式事实
    amount_l1 = Column(Numeric(12, 2), nullable=True,
                       comment="[L1-外部] 用户关联时确认的该属期分摊金额；撤销后保留留痕")
    request_id = Column(String(100), nullable=True,
                        comment="关联请求号（批量关联一次请求的多行同号）；撤销后保留留痕")
    payload_fingerprint = Column(String(64), nullable=True,
                                 comment="关联请求体原始字节的 SHA-256；同请求号换字节据此拒绝")
    cancelled_by = Column(String(100), nullable=True, comment="撤销关联的操作人；空=关联未撤销")
    cancelled_at = Column(DateTime, nullable=True,
                          comment="撤销关联时间；非空=该行关联已撤销，缺口提示视同无判定")

    __table_args__ = (
        CheckConstraint("state IN ('not_applicable','missing','expense_linked')",
                        name="ck_recurring_plan_period_state"),
        # 关联形状 DB 层兜底：未落实两态不得带关联痕迹；已落实必须带费用单与分摊金额
        CheckConstraint(
            "(state IN ('not_applicable','missing') "
            "AND expense_id IS NULL AND amount_l1 IS NULL AND cancelled_at IS NULL) "
            "OR (state = 'expense_linked' "
            "AND expense_id IS NOT NULL AND amount_l1 IS NOT NULL)",
            name="ck_recurring_plan_period_link_shape"),
        UniqueConstraint("plan_id", "period", name="uix_recurring_plan_period"),
    )


# 资料收件：上传原件与正式发票之间的草稿记录（任务03）
class InvoiceIntake(Base):
    __tablename__ = "invoice_intakes"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    source = Column(String(20), nullable=False, comment="来源: upload/assistant/manual")
    status = Column(String(20), nullable=False, index=True, comment="状态: pending/linked/posted")
    file_path = Column(String(500), nullable=True, comment="原件路径")
    original_filename = Column(String(255), nullable=True, comment="原始文件名")
    file_sha256 = Column(String(64), nullable=True, index=True, comment="原件指纹")
    invoice_no = Column(String(50), nullable=True, comment="票面发票号码（草稿，可为空）")
    direction = Column(String(10), nullable=True, comment="票面方向: in/out（草稿）")
    invoice_type = Column(String(20), nullable=True, comment="票面类型: ordinary/special（草稿）")
    counterparty_name = Column(String(200), nullable=True, comment="票面对手方名称（草稿）")
    seller_name = Column(String(200), nullable=True, comment="票面销方名称（草稿）")
    buyer_name = Column(String(200), nullable=True, comment="票面买方名称（草稿）")
    issue_date = Column(DateTime, nullable=True, comment="票面开票日期（草稿）")
    business_date = Column(DateTime, nullable=True, comment="销售/采购业务日期（草稿，与开票日期分开）")
    tax_rate = Column(Numeric(12, 3), nullable=True, comment="票面税率（草稿）")
    amount_without_tax = Column(Numeric(12, 2), nullable=True, comment="不含税金额（草稿）")
    tax_amount = Column(Numeric(12, 2), nullable=True, comment="票面税额（草稿）")
    amount_with_tax = Column(Numeric(12, 2), nullable=True, comment="价税合计（草稿）")
    notes = Column(Text, default="", comment="备注")
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=True, comment="入账后关联的正式发票")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    extraction = relationship('InvoiceIntakeExtraction', uselist=False, cascade='all, delete-orphan')

    __table_args__ = (
        UniqueConstraint('account_id', 'invoice_no', name='uix_account_intake_invoice_no'),
        UniqueConstraint('account_id', 'file_sha256', name='uix_account_intake_file_sha256'),
        CheckConstraint("status IN ('pending','linked','posted')", name='ck_intake_status'),
        CheckConstraint("source IN ('upload','assistant','manual')", name='ck_intake_source'),
    )



class IntakeBusiness(Base):
    """确认事实、预演和执行引用；草稿不等于业务已经落地。"""
    __tablename__ = 'intake_businesses'
    id = Column(Integer, primary_key=True)
    intake_id = Column(Integer, ForeignKey('invoice_intakes.id'), nullable=False, unique=True)
    revision = Column(Integer, nullable=False)
    facts = Column(JSON, nullable=False)
    history = Column(JSON, nullable=False)
    status = Column(String(20), nullable=False)
    preview_token = Column(String(64), nullable=True)
    preview_fingerprint = Column(String(64), nullable=True)
    preview_authority = Column(String(64), nullable=True)
    preview = Column(JSON, nullable=True)
    result = Column(JSON, nullable=True)
    last_error = Column(JSON, nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class InvoiceIntakeExtraction(Base):
    """候选提取与人工草稿独立保存，不改变正式发票。"""
    __tablename__ = 'invoice_intake_extractions'
    id = Column(Integer, primary_key=True)
    intake_id = Column(Integer, ForeignKey('invoice_intakes.id'), nullable=False, unique=True)
    result = Column(JSON, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


# 费用表（企业所得税用：无票支出记录）
class Expense(Base):
    __tablename__ = "expenses"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    category = Column(String(50), nullable=False, comment="类别，取值见真相源 enums.EXPENSE_CATEGORIES（如房租/水电/工资）")
    functional_category = Column(String(20), nullable=False, comment="功能分类: 销售费用/管理费用/财务费用/税金及附加（真相源 enums.EXPENSE_FUNCTIONAL_CATEGORIES）")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 金额", info={"source":"external"})
    expense_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 支出日期", info={"source":"external"})
    payment_method = Column(String(20), nullable=False, comment="支付方式: company / private_advance")
    payment_status = Column(String(20), nullable=False, comment="付款状态: unpaid/partial/paid")
    payment_id = Column(Integer, ForeignKey("payments.id"), nullable=True, comment="付款记录ID")
    description = Column(String(500), default="", comment="描述")
    image_url = Column(String(500), default="", comment="附件图片URL")
    is_reversed = Column(Boolean, default=False, comment="是否已被冲红")
    reversed_at = Column(DateTime, nullable=True, comment="冲红时间")
    request_id = Column(String(100), nullable=True,
                        comment="前端生成的幂等键；同账本唯一，空值不参与唯一索引")
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")

    __table_args__ = (
        Index("uq_expenses_account_request_id", "account_id", "request_id",
              unique=True,
              sqlite_where=text("request_id IS NOT NULL AND request_id <> ''")),
    )

    payment = relationship("Payment", backref=EntityType.EXPENSE.value, foreign_keys=[payment_id])


class ExpensePaymentAllocation(Base):
    """一笔真实付款分摊到多张费用单的分摊关系。

    付款凭证按每条分摊生成 2202 借方行并逐条核销对应费用；冲红付款时
    镜像负数行，使“累计已付”可以直接求和而不必回看付款是否冲红。
    """
    __tablename__ = "expense_payment_allocations"
    __table_args__ = (
        UniqueConstraint("payment_id", "expense_id",
                         name="uq_expense_payment_allocations_payment_expense"),
        Index("ix_expense_payment_allocations_account_expense", "account_id", "expense_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    payment_id = Column(Integer, ForeignKey("payments.id"), nullable=False, index=True, comment="付款记录ID")
    expense_id = Column(Integer, ForeignKey("expenses.id"), nullable=False, index=True, comment="费用ID")
    amount_l1 = Column(Numeric(12, 2), nullable=False,
                       comment="[L1-外部] 分摊到该费用的付款金额；冲红付款镜像为负数",
                       info={"source": "external"})
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")


class CashFlowTransaction(Base):
    __tablename__ = "cash_flow_transactions"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    type = Column(String(10), nullable=False, comment="类型: inflow/outflow")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 金额", info={"source":"external"})
    # 分类由引擎按业务事实派生（#216），唯一入口 enums.derive_flow_category；无列默认值，
    # 缺值抛 TRUTH_SOURCE_FIELD_MISSING，不得用相近分类顶替
    flow_category_l2 = Column(String(20), nullable=False, comment="[L2-计算] 现金流量分类: operating/investing/financing", info={"source":"engine"})
    cash_flow_item_code_l2 = Column(String(10), nullable=True, comment="[L2-计算] 现金流量表项目代码: CF01~CF19", info={"source":"engine"})
    description = Column(Text, default="", comment="描述")
    transaction_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 交易日期", info={"source":"external"})
    source_type = Column(String(30), nullable=True, comment="来源单据类型（EntityType 成员值: payment/receipt/...）；对外字段名 related_entity_type 经 validation_alias 映射到本列")
    source_id = Column(Integer, nullable=True, comment="来源单据ID（与 source_type 成对）")
    is_reversed = Column(Boolean, default=False, comment="是否已被冲红")
    reversed_at = Column(DateTime, nullable=True, comment="冲红时间")
    created_at = Column(DateTime, default=datetime.now)

    account = relationship("Account", backref="cash_flow_transactions")


# ═══════════════════════════════════════════════════════════
# 权责发生制新增表
# ═══════════════════════════════════════════════════════════

class BankAccount(Base):
    """银行账户"""
    __tablename__ = "bank_accounts"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    bank_name = Column(String(100), nullable=False, comment="银行名称")
    account_number = Column(String(50), nullable=False, comment="银行账号")
    balance_l4 = Column(Numeric(12, 2), nullable=False, comment="[L4-派生] 当前余额", info={"source":"derived"})
    description = Column(String(500), default="", comment="描述")
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")

    account = relationship("Account", backref="bank_accounts")


class BankTransaction(Base):
    """银行流水"""
    __tablename__ = "bank_transactions"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=False, index=True, comment="银行账户")
    transaction_type = Column(String(10), nullable=False, comment="类型: inflow/outflow")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 金额", info={"source":"external"})
    balance_after_l4 = Column(Numeric(12, 2), nullable=False, comment="[L4-派生] 交易后余额", info={"source":"derived"})
    transaction_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 交易日期", info={"source":"external"})
    description = Column(String(500), default="", comment="描述")
    reference_no = Column(String(100), default="", comment="银行流水号")
    # 分类由引擎按业务事实派生（#216），唯一入口 enums.derive_flow_category；无列默认值，
    # 缺值抛 TRUTH_SOURCE_FIELD_MISSING，不得用相近分类顶替
    flow_category_l2 = Column(String(20), nullable=False, comment="[L2-计算] 现金流量分类: operating/investing/financing", info={"source":"engine"})
    cash_flow_item_code_l2 = Column(String(10), nullable=True, comment="[L2-计算] 现金流量表项目代码: CF01~CF19", info={"source":"engine"})
    source_type = Column(String(30), nullable=True, comment="来源单据类型（EntityType 成员值: payment/receipt/...）；对外字段名 related_entity_type 经 validation_alias 映射到本列")
    source_id = Column(Integer, nullable=True, comment="来源单据ID（与 source_type 成对）")
    # 无声明默认：录入入口显式写 False，旧库缺失列由回填登记补 0，
    # 避免 NULL 逃出部分唯一索引的 is_reversed = 0 条件。
    is_reversed = Column(Boolean, nullable=False, comment="是否已冲红；冲红后同流水号可重录")
    reversed_at = Column(DateTime, nullable=True, comment="冲红时间")
    # 客户端幂等请求号（#306，形态照 Payment.client_request_id_l1）：调用方传键，
    # 不做内容派生（派生键会误拦真实的同日同额两笔）。流水行不可 UPDATE（immutable
    # 触发器），同键重放走「查到即返回首次结果」，不改已落行。
    client_request_id_l1 = Column(String(100), nullable=True,
        comment="[L1-外部] 客户端生成的幂等请求号；同账本唯一，选填；空=不参与重试判定",
        info={"source":"external"})
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        # 同账本+同银行账户下，未冲红的流水号唯一；冲红后同号可重录
        Index("uq_bank_transactions_account_ref_active",
              "account_id", "bank_account_id", "reference_no",
              unique=True,
              sqlite_where=text(
                  "is_reversed = 0 AND reference_no IS NOT NULL AND trim(reference_no) <> ''")),
        # 同账本同幂等请求号只落一条（#306）；空值不参与约束。应用层主查 +
        # 此索引兜并发窗口（payment_idempotency 同口径）
        Index("uq_bank_transactions_account_client_request_l1",
              "account_id", "client_request_id_l1", unique=True,
              sqlite_where=text("client_request_id_l1 IS NOT NULL")),
    )

    account = relationship("Account", backref="bank_transactions")
    bank_account = relationship("BankAccount", backref="transactions")


class Payment(Base):
    """付款记录"""
    __tablename__ = "payments"
    __table_args__ = (
        Index("uq_payments_account_client_request_l1", "account_id", "client_request_id_l1",
              unique=True, sqlite_where=text("client_request_id_l1 IS NOT NULL")),
        Index("uq_payments_account_idempotency", "account_id", "idempotency_key",
              unique=True, sqlite_where=text("idempotency_key IS NOT NULL")),
    )

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    payment_type = Column(String(20), nullable=False, comment="付款类型: expense/purchase/salary/tax(缴税清负债)")
    # 来源 = 这笔钱真正从哪来（银行流水）；与「核销对象」是两个概念（§2.11）。
    # 有银行流水时写 bank_entry + bank_transactions.id，无流水（现金/私人垫付）两列留 NULL，
    # 由序列化侧落显式缺口 source_ref.source_gap，不得用核销对象顶替、不得写 'none' 字面量。
    source_type = Column(String(30), nullable=True, comment="来源类型（EntityType 成员值: bank_entry）；无银行流水为空=显式缺口")
    source_id = Column(Integer, nullable=True, comment="来源标识（bank_transactions.id，与 source_type 成对）")
    # 核销对象 = 这笔付款冲的是哪张单（费用/采购单/固定资产/税种）。与来源分列，两者都不许兼作对方。
    # 可空是因为预收/私人垫付这类业务本来就没有核销对象；必填性由写入端决定，不由列决定。
    # 与 personal_advances.settled_entity_* 同形不同义：那边是「这笔垫付代付的原业务」，
    # 这边是「这笔付款核销的是哪张单」；同名是因为两处都是「被这笔钱了结的对象」，
    # 不是同一列的两份抄本，取值空间也不同（这边不含 tax_late_fee）。
    settled_entity_type = Column(String(30), nullable=True, comment="核销对象类型（EntityType 成员值: expense/purchase_order/fixed_asset/tax_payable）；无核销对象为空；与 personal_advances.settled_entity_* 同形不同义")
    settled_entity_id = Column(Integer, nullable=True, comment="核销对象标识（与 settled_entity_type 成对）")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 付款金额(工资场景为实发金额)", info={"source":"external"})
    withholding_tax_amount_l1 = Column(Numeric(12, 2), nullable=False,
        comment="[L1-外部] 代扣个人所得税(工资场景,非工资为0)",
        info={"source":"external"})
    payment_method = Column(String(20), nullable=False, comment="付款方式: company/private_advance")
    client_request_id_l1 = Column(String(100), nullable=True,
        comment="[L1-外部] 付款业务唯一标识（幂等键）；同一账本内重复提交只落一笔",
        info={"source":"external"})
    payment_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 付款日期", info={"source":"external"})
    tax_type = Column(String(20), nullable=True, comment="[L1-外部] 缴款税种: vat/surcharge/income_tax/iit；历史缴款为空表示未归属", info={"source":"external"})
    tax_period = Column(String(10), nullable=True, comment="[L1-外部] 缴款属期: YYYY-MM 或 YYYY-Qn 或 YYYY(所得税年度)，与申报快照一致", info={"source":"external"})
    tax_declaration_id = Column(Integer, nullable=True, comment="原缴款所据申报版本真实ID；由tax_type区分申报表，旧NULL待核，不按属期猜")
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=True, comment="银行账户")
    bank_transaction_id = Column(Integer, ForeignKey("bank_transactions.id"), nullable=True, comment="银行流水")
    description = Column(String(500), default="", comment="描述")
    idempotency_key = Column(String(120), nullable=True, comment="业务幂等键；同账本唯一，重复提交返回原记录")
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")

    account = relationship("Account", backref="payments")
    bank_account = relationship("BankAccount", backref="payments")
    bank_transaction = relationship("BankTransaction", backref=EntityType.PAYMENT.value)


class Receipt(Base):
    """收款记录"""
    __tablename__ = "receipts"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    receipt_type = Column(String(20), nullable=False, comment="收款类型: sale")
    # 来源 = 这笔钱真正从哪来（银行流水）；与「核销对象」是两个概念（§2.11）。
    # 有银行流水时写 bank_entry + bank_transactions.id，无流水（现金/私人垫付）两列留 NULL，
    # 由序列化侧落显式缺口 source_ref.source_gap，不得用核销对象顶替、不得写 'none' 字面量。
    source_type = Column(String(30), nullable=True, comment="来源类型（EntityType 成员值: bank_entry）；无银行流水为空=显式缺口")
    source_id = Column(Integer, nullable=True, comment="来源标识（bank_transactions.id，与 source_type 成对）")
    # 核销对象 = 这笔收款冲的是哪张单（销售单）。与来源分列，两者都不许兼作对方。
    # 可空是因为预收/现金直收这类业务本来就没有核销对象；必填性由写入端决定，不由列决定。
    # 与 personal_advances.settled_entity_* 同形不同义：那边是「这笔垫付代付的原业务」，
    # 这边是「这笔收款核销的是哪张单」；同名是因为两处都是「被这笔钱了结的对象」。
    settled_entity_type = Column(String(30), nullable=True, comment="核销对象类型（EntityType 成员值: sale_order）；无核销对象为空；与 personal_advances.settled_entity_* 同形不同义")
    settled_entity_id = Column(Integer, nullable=True, comment="核销对象标识（与 settled_entity_type 成对）")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 收款金额", info={"source":"external"})
    receipt_method = Column(String(20), nullable=False, comment="收款方式: company/private_advance")
    receipt_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 收款日期", info={"source":"external"})
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=True, comment="银行账户")
    bank_transaction_id = Column(Integer, ForeignKey("bank_transactions.id"), nullable=True, comment="银行流水")
    description = Column(String(500), default="", comment="描述")
    idempotency_key = Column(String(120), nullable=True, comment="业务幂等键；同账本唯一，重复提交返回原记录")
    created_at = Column(DateTime, default=datetime.now, comment="创建时间")

    account = relationship("Account", backref="receipts")
    bank_account = relationship("BankAccount", backref="receipts")
    bank_transaction = relationship("BankTransaction", backref=EntityType.RECEIPT.value)

    __table_args__ = (
        Index("uq_receipts_account_idempotency", "account_id", "idempotency_key",
              unique=True, sqlite_where=text("idempotency_key IS NOT NULL")),
    )


# 其他应付款/个人垫付（公司账本专用，与 personal_transactions 个人流水不同）
# 业务场景：老板/员工用个人资金替公司垫付费用，公司形成一笔对个人的"其他应付款"负债（2241）
class PersonalAdvance(Base):
    """个人垫付记录（其他应付款）

    生成凭证：dr debit_account_code(默认6601管理费用) cr 2241 其他应付款
    偿还时由 PersonalAdvanceRepayment 记录，生成 dr 2241 cr 1002/1001 反向分录。
    """
    __tablename__ = "personal_advances"
    __table_args__ = (
        # 金额按录入形态二选一：手工建单落 amount_l1，关联单据（费用/付款/采购/固资）派生的落 amount_l2。
        # 两列都空或多于一个非空都说明形态没落对，DB 层直接拒绝。
        CheckConstraint("(amount_l1 IS NULL) <> (amount_l2 IS NULL)",
                        name="ck_personal_advances_amount_shape"),
    )

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    advance_no = Column(String(30), index=True, comment="垫付单号 PA-YYYY-0001")
    advancer_name = Column(String(100), nullable=False, comment="垫付人姓名（自由填写）")
    amount_l1 = Column(Numeric(12, 2), nullable=True, comment="[L1-外部] 手工建单录入的垫付金额；关联单据生成的垫付为空", info={"source":"external"})
    amount_l2 = Column(Numeric(12, 2), nullable=True, comment="[L2-引擎] 关联单据（费用/付款/采购/固资）派生的垫付金额；手工建单的垫付为空", info={"source":"computed"})
    advance_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 垫付日期", info={"source":"external"})

    # 借方科目编码：默认 6601 管理费用，可选 1405 库存商品 / 1601 固定资产 / 6602 销售费用 等
    # 由 PERSONAL_ADVANCE_DEBIT_ACCOUNTS 白名单校验（enums.py 单一真相源）
    debit_account_code = Column(String(20), nullable=False, comment="借方科目编码")
    # 「已结清对象」不是来源引用：6711 税收滞纳金没有对应单据，标识允许为空，
    # 且取值 tax_late_fee 不是 EntityType 成员——与 SourceRef「标识非空且查得回原表」
    # 冲突，所以不并入 #211 的统一形状。
    settled_entity_type = Column(String(30), nullable=True, comment="代付的原业务类型（非来源引用）；6711 税收滞纳金固定为 tax_late_fee")
    settled_entity_id = Column(Integer, nullable=True, comment="代付的原业务编号（无单据时为空）")

    description = Column(String(500), default="", comment="用途说明；6711 税收滞纳金必填属期/缴款书号/事由")
    image_url = Column(String(500), default="", comment="附件图片URL")

    # 还款状态与已还金额（paid_amount_l4 用于多次部分偿还累计）
    repayment_status = Column(String(20), nullable=False, comment="还款状态: unpaid/partial/paid")
    paid_amount_l4 = Column(Numeric(12, 2), default=Decimal('0'), comment="[L4-派生] 已偿还金额", info={"source":"derived"})

    is_reversed = Column(Boolean, default=False, comment="是否已冲红")
    reversed_at = Column(DateTime, nullable=True, comment="冲红时间")

    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    account = relationship("Account", backref="personal_advances")
    # 偿还归属的唯一真相源是分配明细（#305）：repayments 改经分配明细聚合，
    # 个人垫付单从不物理删除（冲红只翻 is_reversed），故纯只读视图即可
    repayments = relationship("PersonalAdvanceRepayment",
                               secondary="personal_advance_repayment_allocations",
                               viewonly=True,
                               order_by="PersonalAdvanceRepayment.repayment_date_l1")
    allocations = relationship("PersonalAdvanceRepaymentAllocation", back_populates="advance",
                               cascade="all, delete-orphan")

    @property
    def amount(self):
        """垫付金额的唯一读取入口：手工录入（amount_l1）与关联单据派生（amount_l2）二选一。

        DB 约束保证恰有一列非空；两列都空说明录入形态没落值，抛缺值错误，不猜、不写 0。
        """
        if self.amount_l1 is not None:
            return Decimal(str(self.amount_l1))
        if self.amount_l2 is not None:
            return Decimal(str(self.amount_l2))
        from errors import BusinessError, ErrorCode
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "PersonalAdvance.amount",
                  "field_label": f"个人垫付单 {self.advance_no} 的垫付金额"},
        )

    @property
    def remaining_amount(self):
        """未偿还余额 = 垫付金额 - 已偿还金额（冲红的垫付单余额为0）"""
        if self.is_reversed:
            return Decimal('0')
        return (self.amount - Decimal(str(self.paid_amount_l4 or 0))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


class PersonalAdvanceRepayment(Base):
    """个人垫付偿还记录

    每次偿还生成一笔：dr 2241 其他应付款 cr 1002 银行存款 / 1001 库存现金。
    两种形态：
    - 指定垫付单（advance_id 非空）：支持部分偿还、多次累计，带 bank_account_id 时新建银行流水。
    - 待分配（advance_id 为空）：关联一条已存在的支出流水，只补凭证、不新建流水；
      金额与日期取流水真相源，垫付台账不推进，差额由读侧显式展示为待分配偿还款。
    """
    __tablename__ = "personal_advance_repayments"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    advance_id = Column(Integer, ForeignKey("personal_advances.id"), nullable=True, index=True, comment="关联垫付单；待分配偿还为空=尚未指定冲哪张单，不是 0 也不是默认单；明细归属真相在分配明细表，本列只是直接偿还形态的原始落点，读侧不得再按它判归属")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 偿还金额", info={"source":"external"})
    repayment_date_l1 = Column(DateTime, nullable=False, comment="[L1-外部] 偿还日期", info={"source":"external"})
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=True, comment="银行账户")
    bank_transaction_id = Column(Integer, ForeignKey("bank_transactions.id"), nullable=True, comment="银行流水；待分配偿还必填（关联已有流水，不新建支出）")
    description = Column(String(500), default="", comment="描述")
    # 分配推进状态：待分配额随分配明细递减，归零转 allocated（真相源是分配明细，本列是派生标记）
    allocation_status = Column(String(20), nullable=False,
                               comment="分配推进状态: pending 未分完 / allocated 已全额分配（真相源 enums.RepaymentAllocationStatus，由分配明细派生）")
    is_reversed = Column(Boolean, default=False, comment="是否已冲红")
    reversed_at = Column(DateTime, nullable=True, comment="冲红时间")
    created_at = Column(DateTime, default=datetime.now)

    allocations = relationship("PersonalAdvanceRepaymentAllocation", back_populates="repayment",
                               cascade="all, delete-orphan")
    bank_account = relationship("BankAccount", foreign_keys=[bank_account_id])
    bank_transaction = relationship("BankTransaction", foreign_keys=[bank_transaction_id])


class PersonalAdvanceRepaymentAllocation(Base):
    """偿还分配明细（#305）——偿还记录 ↔ 垫付单 ↔ 分配金额

    明细归属的唯一真相源：一笔偿还可拆多行分给多张垫付单，每行可部分金额；
    advance.paid_amount_l4 / repayment_status 与 repayment.allocation_status 都由本表
    活跃行（未回滚）派生。分配不产生凭证、不动 2241 总账，只改归属。
    回滚（撤销分配、红冲偿还）翻 is_reversed 保留审计轨迹，不物理删行。
    """
    __tablename__ = "personal_advance_repayment_allocations"
    __table_args__ = (
        Index("uq_repayment_allocations_repayment_advance", "repayment_id", "advance_id",
              unique=True, sqlite_where=text("is_reversed = 0")),
        Index("ix_repayment_allocations_account_advance", "account_id", "advance_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    repayment_id = Column(Integer, ForeignKey("personal_advance_repayments.id"), nullable=False, index=True, comment="偿还记录ID")
    advance_id = Column(Integer, ForeignKey("personal_advances.id"), nullable=False, index=True, comment="分配目标垫付单ID")
    amount_l1 = Column(Numeric(12, 2), nullable=False,
                       comment="[L1-外部] 分配到该垫付单的金额（明细归属真相）", info={"source":"external"})
    # 来源引用（§2.11/#211 指针形状）：本行归属来自哪张偿还记录，类型取 EntityType 成员值
    source_type = Column(String(30), nullable=False, comment="来源单据类型（EntityType 成员值: personal_advance_repayment）")
    source_id = Column(Integer, nullable=False, comment="来源单据ID（personal_advance_repayments.id，与 source_type 成对）")
    is_reversed = Column(Boolean, comment="是否已回滚（撤销分配/红冲偿还时翻位保留审计）；写入端显式落 False/True，不走声明层默认值")
    reversed_at = Column(DateTime, nullable=True, comment="回滚时间")
    created_at = Column(DateTime, default=datetime.now)

    repayment = relationship("PersonalAdvanceRepayment", back_populates="allocations")
    advance = relationship("PersonalAdvance", back_populates="allocations")


# ═══════════════════════════════════════════════════════════
# 项目成本归集（ADR-0007 方案 B：独立两表，不改 StockMove/Expense）
# ═══════════════════════════════════════════════════════════

class Project(Base):
    """项目主档（成本归集对象）"""
    __tablename__ = "projects"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    name = Column(String(100), nullable=False, comment="项目名称")
    status = Column(String(20), nullable=False,
                    comment="状态: active 进行中 / closed 已关闭（真相源 enums.ProjectStatus）")
    created_at = Column(DateTime, default=datetime.now)

    account = relationship("Account", backref="projects")
    cost_entries = relationship("ProjectCostEntry", back_populates="project")

    __table_args__ = (
        UniqueConstraint('account_id', 'name', name='uix_project_account_name'),
        CheckConstraint(
            "status IN ('active','closed')",
            name='ck_project_status',
        ),
    )


class ProjectCostEntry(Base):
    """项目成本归集行 — 项目成本明细的唯一台账

    硬件：项目领用命令 借 4001 生产成本/贷 1403 或 1405（存货出库流水为来源）；
    外包/人工：不进存货，付款即挂行（借 4001）。项目完工结转 借 6401/贷 4001。
    防双重结转：source_type/source_id 是来源互斥护栏的挂点——sale_order 流水
    （销售出库自动结转）禁止被归集行引用；取值须用 EntityType 成员 .value（G-32）。
    """
    __tablename__ = "project_cost_entries"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, comment="所属项目")
    entry_type = Column(String(30), nullable=False,
                        comment="归集行类型: issue_materials/outsource_services/labor（真相源 enums.ProjectCostEntryType）")
    amount_l1 = Column(Numeric(12, 2), nullable=False, comment="[L1-外部] 归集金额（领用取移动加权，禁手写推导）", info={"source": "external"})
    source_type = Column(String(30), nullable=True, comment="来源实体类型（EntityType 成员值；sale_order 流水禁止引用）")
    source_id = Column(Integer, nullable=True, index=True, comment="来源单据ID（与 source_type 成对）")
    voucher_ref = Column(Integer, ForeignKey("account_moves.id"), nullable=True, comment="关联过账凭证 account_moves.id")
    notes = Column(Text, default="", comment="备注")
    idempotency_key = Column(String(120), nullable=True,
                             comment="业务幂等键（#165）；同账本唯一，HTTP 重发同一 key 返回首次结果，不产生第二张归集行与第二次出库")
    created_at = Column(DateTime, default=datetime.now)

    project = relationship("Project", back_populates="cost_entries")

    __table_args__ = (
        Index("ix_project_cost_entries_account_project", "account_id", "project_id"),
        Index("ix_project_cost_entries_source", "source_type", "source_id"),
        Index("uq_project_cost_entries_account_idempotency", "account_id", "idempotency_key",
              unique=True, sqlite_where=text("idempotency_key IS NOT NULL")),
    )


class ProjectCostTransfer(Base):
    """项目完工结转批次（#166 / ADR-0007 主链路时点 3）

    一次结转 = 一个批次：借 6401 主营业务成本 / 贷 4001 生产成本，金额取该项目
    未结转归集行合计；逐行关联的被结转归集行走 ProjectCostTransferItem 明细表。
    「某行是否已结转」由本表 + 明细表表达（不给 ProjectCostEntry 加 transferred_* 字段）。
    幂等复用 post_journal 的 source_model=project_transfer + source_id=本批次 ID；
    红冲置 status=reversed（不删凭证/明细，审计轨迹靠新凭证 + log_op 保留，BR-8）。
    """
    __tablename__ = "project_cost_transfers"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, comment="结转的项目")
    amount_l1 = Column(Numeric(12, 2), nullable=False,
                       comment="[L1-外部] 结转金额（=本批次关联归集行金额之和，写库前逐分勾稽）",
                       info={"source": "engine"})
    entry_count = Column(Integer, nullable=False, comment="本批次结转的归集行数（勾稽/展示用）")
    status = Column(String(20), nullable=False,
                    comment="批次状态: posted 已结转 / reversed 已红冲（真相源 enums.ProjectCostTransferStatus）")
    transfer_date = Column(Date, nullable=False, comment="结转业务日期（凭证日）")
    voucher_ref = Column(Integer, ForeignKey("account_moves.id"), nullable=True, comment="正向结转凭证 account_moves.id")
    notes = Column(Text, default="", comment="备注")
    created_at = Column(DateTime, default=datetime.now)

    account = relationship("Account", backref="cost_transfers")
    project = relationship("Project", backref="cost_transfers")
    items = relationship("ProjectCostTransferItem", back_populates="transfer",
                         cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_project_cost_transfers_account_project", "account_id", "project_id"),
        Index("ix_project_cost_transfers_account_status", "account_id", "status"),
        CheckConstraint(
            "status IN ('posted','reversed')",
            name='ck_project_cost_transfer_status',
        ),
    )


class ProjectCostTransferItem(Base):
    """结转明细行：逐行关联被本次批次结转的归集行（#166）

    「归集行已结转」= 存在一条指向它、且父批次 status='posted' 的明细行；
    父批次被红冲（status='reversed'）后，本行不再计入"已结转"，对应归集行重新未结转。
    amount_l1 是结转当时的行金额快照（真相源取归集行 amount_l1，不重算）。
    """
    __tablename__ = "project_cost_transfer_items"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True, comment="所属账本")
    transfer_id = Column(Integer, ForeignKey("project_cost_transfers.id"), nullable=False, index=True,
                         comment="所属结转批次")
    project_cost_entry_id = Column(Integer, ForeignKey("project_cost_entries.id"), nullable=False, index=True,
                                   comment="被结转的归集行")
    amount_l1 = Column(Numeric(12, 2), nullable=False,
                       comment="[L1-外部] 结转时的归集行金额快照",
                       info={"source": "engine"})
    created_at = Column(DateTime, default=datetime.now)

    transfer = relationship("ProjectCostTransfer", back_populates="items")
    cost_entry = relationship("ProjectCostEntry", backref="transfer_items")

    __table_args__ = (
        UniqueConstraint('transfer_id', 'project_cost_entry_id',
                         name='uq_project_cost_transfer_item_entry'),
        Index("ix_project_cost_transfer_items_account", "account_id"),
    )


# ═══════════════════════════════════════════════════════════
# before_update 事件：真相源流水表禁止 UPDATE
# ═══════════════════════════════════════════════════════════

_IMMUTABLE_TABLES = {
    StockMove: ("StockMove 是库存真相源，一经生成严禁修改", set()),
    FixedAssetDepreciation: ("FixedAssetDepreciation 是折旧真相源，一经生成严禁修改", set()),
    # 冲红只允许改冲红标记列，账务事实仍不可变
    BankTransaction: ("BankTransaction 是银行流水真相源，一经生成严禁修改",
                      {"is_reversed", "reversed_at"}),
    IntangibleAssetAmortization: ("IntangibleAssetAmortization 是摊销流水真相源，一经生成严禁修改", set()),
}

for _table, (_msg, _allowed_updates) in _IMMUTABLE_TABLES.items():
    def _make_guard(msg: str, allowed_updates: set):
        def _raise(mapper, connection, target):
            if allowed_updates:
                from sqlalchemy import inspect as sa_inspect
                changed = {attr.key for attr in sa_inspect(target).attrs
                           if attr.history.has_changes()}
                if not (changed - allowed_updates):
                    return
            from errors import BusinessError, ErrorCode
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": msg})
        return _raise
    event.listens_for(_table, 'before_update')(_make_guard(_msg, _allowed_updates))


# ═══════════════════════════════════════════════════════════
# Re-export 金融模型，避免 from models_finance import X 的困惑
# ═══════════════════════════════════════════════════════════
from models_finance import (  # noqa: E402
    AccountJournal as AccountJournal,
    AccountMove as AccountMove,
    AccountMoveLine as AccountMoveLine,
    AccountPartialReconcile as AccountPartialReconcile,
    AccountPeriod as AccountPeriod,
    BadDebt as BadDebt,
    Ledger as Ledger,
    LedgerAccount as LedgerAccount,
    LedgerAccountBalance as LedgerAccountBalance,
    PurchaseEstimate as PurchaseEstimate,
    PurchaseEstimateItem as PurchaseEstimateItem,
    PurchaseReturn as PurchaseReturn,
    SaleReturn as SaleReturn,
    SaleReturnItem as SaleReturnItem,
    SurchargeDeclaration as SurchargeDeclaration,
    VATDeclaration as VATDeclaration,
    VoucherSequence as VoucherSequence,
)


class BankTransactionClassification(Base):
    """银行流水的现金流量表分类认领（人工判断，不是账务事实）。

    为什么要单独一张表：`bank_transactions` 是账务事实真相源，有不可变触发器
    保护（金额、日期、账户、方向任何字段都不许改，错了走红冲）。但「这笔钱归
    现金流量表哪一行」是**判断**而不是事实——同一笔流水在不同业务理解下可以
    归到不同行，用户需要能改、也需要留下「谁在何时基于什么依据认的」。

    把判断放在独立表里，两个好处：
    1. 流水表的完全不可变不被破坏；
    2. 认领有完整审计轨迹（依据、认领人、时间），而改一个列会把这些信息丢掉。

    与流水的关系是「至多一条有效认领」：`is_active=True` 的行参与分类，
    改判或撤销时旧行置 `is_active=False` 并记撤销时间，不删（留痕）。
    """
    __tablename__ = "bank_transaction_classifications"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True,
                        comment="所属账本")
    bank_transaction_id = Column(Integer, ForeignKey("bank_transactions.id"),
                                 nullable=False, index=True, comment="被认领的银行流水")
    cash_flow_item_code_l1 = Column(
        String(10), nullable=False,
        comment="[L1-外部] 现金流量表项目码 CF01~CF18（取 CF_LINE_MAP 的键），用户认领")
    basis_l1 = Column(String(500), nullable=False,
                      comment="[L1-外部] 认领依据（银行回单/合同/业务说明）")
    # 审计字段不带 _lN 后缀：它记「谁做的」，不是「这个业务事实是什么」。
    # 层级后缀是「数值真相源」的标记，把审计文本标成 L1 会让 G-40 把它当业务键。
    operator = Column(String(50), nullable=False, comment="认领人（审计字段）")
    # 不带列默认值：认领的「有效/失效」由命令层显式写入，不在 ORM 层给一个
    # 「看起来中性」的默认值（G-44 计数层棘轮：声明层默认值只许减少）。
    is_active = Column(Boolean, nullable=False, index=True,
                       comment="当前有效认领；改判或撤销时置 False 留痕")
    revoked_at = Column(DateTime, nullable=True, comment="撤销时间")
    revoked_reason = Column(String(500), nullable=True, comment="撤销原因")
    created_at = Column(DateTime, default=datetime.now, comment="认领时间")

    bank_transaction = relationship("BankTransaction", backref="flow_classifications")
