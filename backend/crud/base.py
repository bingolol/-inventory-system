"""公共函数：订单号生成、操作日志、库存查询"""

from __future__ import annotations

from datetime import date
from sqlalchemy.orm import Session
import models
from models import Account
from errors import BusinessError, ErrorCode
from lineage import writes
from services.taxpayer_history import record_initial_history


def log_op(db, account_id, operation, entity_type, entity_id, detail="", operator="user", business_source=None):
    """写入操作日志（只 add+flush，由调用方统一 commit）"""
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
    return db.query(models.Account).all()


def get_account(db: Session, account_id: int):
    return db.query(models.Account).filter(models.Account.id == account_id).first()


def update_account(db: Session, account, name: str):
    """只持久化账本名称；身份校验与变更编排由 services.accounts 负责。"""
    account.name = name
    db.flush()
    return account


@writes(Account.taxpayer_type_l3)
@writes(Account.urban_tax_rate_tier_l3)
@writes(Account.employee_count_l3)
@writes(Account.total_assets_l3)
def create_account(db: Session, name: str, type: str = "company", code: str = "", taxpayer_type: str = "small_scale",
                   initial_effective_date: date | None = None, *, urban_tax_rate_tier: str,
                   income_tax_method: str | None = None, vat_filing_cycle: str | None = None,
                   employee_count: int | None = None, total_assets=None):
    """创建新账本，自动生成唯一 code，并写入已确认的初始身份记录。

    urban_tax_rate_tier 为 L3 政策配置，必须由入口显式给出（city / county / other），
    写入后可在账本设置中修改；本函数不提供默认档次。
    income_tax_method / vat_filing_cycle 是个体工商户的建账配置，其他账本保持 NULL；
    是否必填由建账入口（schema）判定，本函数不代填。
    """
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


def delete_account(db: Session, account_id: int, operator: str = "system") -> bool:
    """删除账本，仅允许删除无业务数据的空账本"""
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        return False

    # 原次在生成业务单之前即需恢复；不能因账本仍为空而孤立此记录。
    from models_facts import PendingNoInvoiceAttempt

    unresolved = db.query(PendingNoInvoiceAttempt).filter_by(
        account_id=account_id, ledger_uid=account.ledger_uid).count()
    if unresolved:
        raise BusinessError(code=ErrorCode.ACCOUNT_HAS_BUSINESS_DATA,
                            data={"count": unresolved, "label": "待核对无票原次"})

    # 检查各关联表是否还有数据
    # 注意：OperationLog 是元数据（delete_account 自身会写日志），必须放最后检查，
    # 否则会先于 BankAccount 等真实业务表触发，导致错误消息与实际阻塞原因不符。
    checks = [
        (models.Product, "商品"),
        (models.Supplier, "供应商"),
        (models.Customer, "客户"),
        (models.PurchaseOrder, "采购单"),
        (models.SaleOrder, "销售单"),
        (models.Invoice, "发票"),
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
        (models.OperationLog, "操作日志"),
    ]
    for model, label in checks:
        if hasattr(model, 'account_id'):
            count = db.query(model).filter(model.account_id == account_id).count()
            if count > 0:
                raise BusinessError(
                    code=ErrorCode.ACCOUNT_HAS_BUSINESS_DATA,
                    message=f"账本存在 {count} 条{label}，无法删除",
                    data={"count": count, "label": label},
                )

    log_op(db, account_id, "delete", "account", account_id, f"删除账本: {account.name}", operator=operator)
    db.query(models.TaxpayerTypeHistory).filter_by(account_id=account_id).delete()
    db.delete(account)
    db.flush()
    return True
