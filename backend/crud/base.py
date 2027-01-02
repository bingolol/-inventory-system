"""公共函数：订单号生成、操作日志、库存查询"""

from __future__ import annotations
from ledger_identity import get_normal_account as get_account  # noqa: F401 - public CRUD entry

from datetime import date
from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session
import models
from models import Account
from enums import ACCOUNT_KIND_VALUES
from errors import BusinessError, ErrorCode
from lineage import writes
from services.taxpayer_history import record_initial_history, validate_initial_tax_fields


def require_explicit_operator(operator: str) -> None:
    """写入前必须由调用方提供操作人；身份与账套权限仍由统一授权入口核验。"""
    if not isinstance(operator, str) or not operator.strip():
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)


def log_op(db, account_id, operation, entity_type, entity_id, detail="", *, operator: str, business_source=None):
    """写入操作日志（只 add+flush，由调用方统一 commit）"""
    require_explicit_operator(operator)
    log = models.OperationLog(
        account_id=account_id,
        operation=operation,
        entity_type=entity_type,
        entity_id=entity_id,
        detail=detail,
        operator=operator,
        business_source=business_source,
    )
    db.add(log)
    db.flush()


def get_or_create_inventory(db: Session, account_id: int, product_id: int):
    """获取或创建库存记录(仅实物商品;服务类商品返回 None)

    服务类商品(track_inventory=False)无库存概念,不创建 Inventory 记录。
    此前无脑创建 quantity_l4=0 的空记录,违反 BR-7 并造成 AdjustInventory
    else 分支误改脏数据。现在统一通过 domain.product_kind 判断。
    """
    product = db.query(models.Product).filter(
        models.Product.id == product_id
    ).first()
    if product is not None:
        from domain.product_kind import should_track_inventory
        if not should_track_inventory(product):
            return None

    inv = db.query(models.Inventory).filter(
        models.Inventory.account_id == account_id,
        models.Inventory.product_id == product_id
    ).first()
    if not inv:
        inv = models.Inventory(account_id=account_id, product_id=product_id, quantity_l4=0)
        db.add(inv)
        db.flush()
    return inv


# ── Account ──

def list_accounts(db: Session):
    from ledger_identity import normal_ledger_filter
    return db.query(models.Account).filter(normal_ledger_filter()).all()




def update_account(db: Session, account, name: str):
    """只持久化账本名称；身份校验与变更编排由 services.accounts 负责。"""
    account.name = name
    db.flush()
    return account


@writes(Account.taxpayer_type_l3)
@writes(Account.vat_filing_cycle_l3)
@writes(Account.urban_tax_rate_tier_l3)
@writes(Account.employee_count_l3)
@writes(Account.total_assets_l3)
def create_account(db: Session, name: str, type: str, code: str = "", *,
                   taxpayer_type: str, urban_tax_rate_tier: str,
                   initial_effective_date: date | None = None,
                   income_tax_method: str | None = None, vat_filing_cycle: str | None = None,
                   employee_count: int | None = None, total_assets=None):
    """创建新账本，自动生成唯一 code，并写入已确认的初始身份记录。

    账套类型、纳税人身份与城建税档次必须由入口明确提供；缺失或未知值不得建账。
    urban_tax_rate_tier 为 L3 政策配置，必须由入口显式给出（city / county / other），
    写入后可在账本设置中修改；本函数不提供默认档次。
    income_tax_method / vat_filing_cycle 是个体工商户的建账配置，其他账本保持 NULL；
    是否必填由建账入口（schema）判定，本函数不代填。
    """
    if type not in ACCOUNT_KIND_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": "type", "legal_values": list(ACCOUNT_KIND_VALUES),
                  "details": f"账套类型不合法：{type}"},
        )
    validate_initial_tax_fields(taxpayer_type, urban_tax_rate_tier)
    if not code:
        # 自动生成 code：取名字拼音首字母或用递增数字
        import time
        code = f"acc_{int(time.time() * 1000) % 1000000}"
    account = models.Account(name=name, type=type, code=code, taxpayer_type_l3=taxpayer_type,
                             urban_tax_rate_tier_l3=urban_tax_rate_tier,
                             income_tax_method_l3=income_tax_method,
                             vat_filing_cycle_l3=vat_filing_cycle,
                             employee_count_l3=employee_count,
                             total_assets_l3=total_assets)
    db.add(account)
    db.flush()
    record_initial_history(db, account, taxpayer_type,
                           effective_date=initial_effective_date, basis="账本创建")
    return account


# 权限关系、真业务与可保留的初始化结构分开判定；不清除任何原始数据。
_ACCOUNT_ADMIN_ROWS = frozenset({"users", "user_accounts", "auth_audit_logs",
                                 "taxpayer_type_history", "deleted_ledger_identities",
                                 "pending_no_invoice_attempts", "operation_logs", "audit_logs"})


def _delete_blocked(count, label):
    raise BusinessError(code=ErrorCode.ACCOUNT_HAS_BUSINESS_DATA,
                        data={"count": count, "label": label})


def _guard_other_account_rows(db, account, already_checked):
    for table in sorted(models.Account.metadata.tables.values(), key=lambda t: t.name):
        if table.name in already_checked or table.name in _ACCOUNT_ADMIN_ROWS:
            continue
        if "account_id" in table.c:
            item_count = db.execute(select(func.count()).select_from(table).where(
                table.c.account_id == account.id)).scalar_one()
            if item_count:
                _delete_blocked(item_count, "其他账务或业务记录")

    identities = db.query(models.TaxpayerTypeHistory).filter_by(account_id=account.id).all()
    if len(identities) > 1 or any(not row.is_initial or row.superseded_by_id is not None
            or row.basis != "账本创建" or row.confirmation_status != "confirmed" for row in identities):
        _delete_blocked(len(identities), "纳税人身份历史")

    _require_zero_general_ledger(db, account)

    tables = inspect(db.connection()).get_table_names()
    if "pending_command_confirms" in tables:
        commands = db.execute(text(
            "SELECT COUNT(*) FROM pending_command_confirms WHERE account_id = :account_id"
        ), {"account_id": account.id}).scalar_one()
        if commands:
            _delete_blocked(commands, "待处理的确认")
    # 历史 HTTP 卡将作用域保存在 headers 列。这里只提取已记录的账本号，
    # 不读取卡内容或认证信息，也不按当前用户或工作区替无归属的旧卡补身份。
    if "pending_confirms" in tables:
        cards = db.execute(text(
            "SELECT COUNT(DISTINCT token) FROM pending_confirms, "
            "json_each(CASE WHEN json_valid(headers) THEN headers ELSE '[]' END) AS h "
            "WHERE lower(json_extract(CASE WHEN h.type='array' THEN h.value ELSE '[]' END,'$[0]')) = 'x-account-id' "
            "AND CAST(json_extract(CASE WHEN h.type='array' THEN h.value ELSE '[]' END,'$[1]') AS TEXT) = :account_id"
        ), {"account_id": str(account.id)}).scalar_one()
        if cards:
            _delete_blocked(cards, "待处理的确认")


def _require_preservable_account_audit(db, account):
    """只认可保存下来的确切本账创建和生命周期审计；任一业务快照仍阻止注销。"""
    import json

    def snapshot(value):
        try:
            result = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            return None
        return result if isinstance(result, dict) else None

    def anchored(facts):
        return bool(facts and facts.get("id") == account.id
                    and facts.get("ledger_uid") == account.ledger_uid and facts.get("code") == account.code)

    for record in db.query(models.AuditLog).filter_by(account_id=account.id).all():
        after, before = snapshot(record.after_data), snapshot(record.before_data)
        if record.entity_type != "accounts" or record.entity_id != account.id or not anchored(after):
            _delete_blocked(1, "已保存的业务审计")
        if record.action == "create" and record.before_data is None and after.get("lifecycle_revision") == 1:
            continue
        if record.action == "update" and anchored(before):
            changed = {key for key in set(before) | set(after) if before.get(key) != after.get(key)}
            old_revision, new_revision = before.get("lifecycle_revision"), after.get("lifecycle_revision")
            if (changed == {"lifecycle_state", "lifecycle_revision"} and type(old_revision) is int
                    and new_revision == old_revision + 1):
                continue
        _delete_blocked(1, "已保存的业务或配置审计")


def _require_zero_general_ledger(db, account):
    from account_codes import CHART_OF_ACCOUNTS
    from models_finance import Ledger, LedgerAccount, LedgerAccountBalance
    from sqlalchemy import or_
    from rules.ledger_cache_integrity import ledger_balance_caches_empty

    # 旧码只用于通过已存的歧义阻止注销，不作为任何总账归属事实。
    if db.query(Ledger.id).filter(Ledger.account_uid.is_(None), Ledger.code == account.code).first():
        _delete_blocked(1, "待核对的历史总账")
    ledger = db.query(Ledger).filter_by(account_uid=account.ledger_uid).one_or_none()
    if ledger is None:
        return  # 未建立任何总账且无同码歧义；其他业务与关联仍须全量校验。

    # 仅允许原标准空科目与明确零余额，检查总账和科目的实际下游关系。
    chart = db.query(LedgerAccount).filter_by(ledger_id=ledger.id).all()
    expected = {code: (name, kind) for code, name, kind in CHART_OF_ACCOUNTS}
    if len(chart) != len(expected) or any(expected.get(row.code) != (row.name, row.account_type)
            or not row.is_leaf or not row.is_active or row.parent_id is not None for row in chart):
        _delete_blocked(1, "非标准或无法核实的总账科目")
    chart_ids = [row.id for row in chart]
    balances = db.query(LedgerAccountBalance).filter(LedgerAccountBalance.ledger_account_id.in_(chart_ids)).all()
    if {row.ledger_account_id for row in balances} != set(chart_ids):
        _delete_blocked(1, "非零或无法核实的总账余额")

    excluded = {"ledgers", "ledger_accounts", "ledger_account_balances"}
    for table in models.Account.metadata.tables.values():
        if table.name in excluded:
            continue
        conditions = [table.c.ledger_id == ledger.id] if "ledger_id" in table.c else []
        for key in table.foreign_keys:
            if key.target_fullname == "ledger_accounts.id":
                conditions.append(key.parent.in_(chart_ids))
            elif key.target_fullname == "ledgers.id" and key.parent.name != "ledger_id":
                conditions.append(key.parent == ledger.id)
        if conditions and db.execute(select(table.c[0]).where(or_(*conditions)).limit(1)).first() is not None:
            _delete_blocked(1, "凭证、期间或其他总账关联")
    # Actual historical source absence is authoritative. A physically nonzero
    # cache is also an explicit contradiction, never used to infer emptiness.
    if not ledger_balance_caches_empty(balances):
        _delete_blocked(1, "非零或无法核实的总账余额")


def validate_empty_account_retirement(db: Session, account: models.Account) -> None:
    """检查管理员持写锁指定的空账；只验证，不删除、过账或提交任何数据。"""
    account_id = account.id
    if db.query(models.User.id).filter_by(account_id=account_id).first() is not None:
        raise BusinessError(code=ErrorCode.ACCOUNT_DEFAULT_IN_USE, data={"account_id": account_id})
    if db.query(models.UserAccount.id).filter_by(account_id=account_id).first() is not None:
        _delete_blocked(1, "仍有效的账套成员关系")
    from ledger_authority import active_mcp_device_principal
    from instance_identity import get_runtime_identity
    from datetime import datetime
    identity = get_runtime_identity()
    devices = db.query(models.McpDeviceGrant.id).filter_by(scoped_account_id=account_id,
                   ledger_uid=account.ledger_uid, revoked_at=None).all()
    connection = db.connection()
    for (device_id,) in devices:
        live = active_mcp_device_principal(
            lambda sql, params: connection.exec_driver_sql(sql, params).fetchone(),
            workspace_id=identity["workspace_id"], restore_epoch=identity["restore_epoch"],
            now=datetime.now().isoformat(sep=" "), pairing_id=device_id)
        if live is not None:
            _delete_blocked(1, "仍有效的外部助手授权")

    # 原次在生成业务单之前即需恢复；不能因账本仍为空而孤立此记录。
    from models_facts import PendingNoInvoiceAttempt

    unresolved = db.query(PendingNoInvoiceAttempt).filter_by(
        account_id=account_id, ledger_uid=account.ledger_uid).count()
    if unresolved:
        raise BusinessError(code=ErrorCode.ACCOUNT_HAS_BUSINESS_DATA,
                            data={"count": unresolved, "label": "待核对无票原次"})

    # 有业务原件或配置存在即不能注销；请使用仍可查询的封存。
    from models_attachments import BusinessImageAttachment

    checks = [
        (models.Product, "商品"),
        (models.Supplier, "供应商"),
        (models.Customer, "客户"),
        (models.PurchaseOrder, "采购单"),
        (models.SaleOrder, "销售单"),
        (models.Invoice, "发票"),
        (models.InvoiceIntake, "收件原件"),
        (BusinessImageAttachment, "已保存附件"),
        (models.Expense, "费用"),
        (models.PersonalTransaction, "个人流水"),
        (models.OpeningBalance, "期初余额"),
        (models.Inventory, "库存"),
        (models.CashFlowTransaction, "现金流"),
        (models.BankAccount, "银行账户"),
        (models.BankTransaction, "银行流水"),
        (models.Payment, "付款记录"),
        (models.Receipt, "收款记录"),
        (models.FixedAsset, "固定资产"),
        (models.IntangibleAsset, "无形资产"),
    ]
    for model, label in checks:
        if hasattr(model, 'account_id'):
            count = db.query(model).filter(model.account_id == account_id).count()
            if count > 0:
                _delete_blocked(count, label)
    _guard_other_account_rows(db, account, {model.__tablename__ for model, _ in checks})
    _require_preservable_account_audit(db, account)
    for operation in db.query(models.OperationLog).filter_by(account_id=account_id).all():
        if (operation.entity_type != "account" or operation.entity_id != account_id
                or operation.business_source is not None
                or not ((operation.operation == "create"
                         and operation.detail == "明确创建新账套及标准零余额总账")
                        or (operation.operation == "update" and operation.detail.startswith("账套状态：")))):
            _delete_blocked(1, "已有业务或账户配置操作历史")
