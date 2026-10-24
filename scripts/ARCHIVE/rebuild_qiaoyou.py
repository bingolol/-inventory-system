"""
巧游电子科技有限公司 - 完整业务录入脚本
从2025-12到2026-07-15的所有业务，一次性录入

执行前:
1. 主库已清理巧游电子(account_id=2)的所有业务数据
2. 账户 taxpayer_type_l3 已重置为 small_scale
3. 期初余额=0（新公司2025-11-28成立）

执行顺序:
- Phase 0: 基础档案（银行账户、客户、商品）
- Phase 1: 2025-12业务 → 12月月结 → Q4附加税/VAT申报
- Phase 2: 2026-Q1业务（1-3月）→ Q1月结
- Phase 3: Q1缴税（陈洪亮垫付）
- Phase 4: 2026-Q2业务（4-6月小规模期间）→ Q2月结+小规模VAT+附加税申报
- Phase 5: 6月17日转一般纳税人 → 6月业务 → 6月月结+一般纳税人VAT+附加税申报
- Phase 6: 7月缴税（陈洪亮垫付）
"""
import os
import sys
from datetime import datetime
from decimal import Decimal

# 添加 backend 到 path
BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

# 必须在导入 database 之前设置环境，避免锁定
import database
database._request_write_perm.set(True)

from database import SessionLocal
from uow import unit_of_work
from commands.base import dispatch
from commands import (
    CreateInvoice, CreateProduct, CreatePartner,
    CreateReceipt, CreateExpense, CreateBankEntry, CreatePersonalAdvance,
    MonthEndClose,
)
from commands.cash_commands import CreateReceipt as CR
from commands.tax_declaration_commands import DeclareVAT, DeclareSurcharge
from schemas.receipt import ReceiptCreate
from schemas.expense import ExpenseCreate
from schemas.personal_advance import PersonalAdvanceCreate
from schemas.finance import FixedAssetCreate
from models import Account, BankAccount, Product, Customer, SaleOrder
from models_finance import VATDeclaration, SurchargeDeclaration
import crud

ACCOUNT_ID = 1
OPERATOR = "rebuild_script"

# ─────────────────────────────────────────────────────
# 辅助函数
# ─────────────────────────────────────────────────────
def log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{level}] {msg}")

def get_account(db):
    """获取巧游电子账户"""
    return db.query(Account).filter(Account.id == ACCOUNT_ID).one()

def get_bank_account(db):
    """获取巧游电子的银行账户ID"""
    ba = db.query(BankAccount).filter(BankAccount.account_id == ACCOUNT_ID).first()
    return ba.id if ba else None

def get_product_by_name(db, name):
    """按名称查找商品"""
    return db.query(Product).filter(Product.account_id == ACCOUNT_ID, Product.name == name).first()

def get_sale_order_by_no(db, order_no):
    """按订单号查找销售单"""
    return db.query(SaleOrder).filter(SaleOrder.account_id == ACCOUNT_ID, SaleOrder.order_no == order_no).first()

def create_invoice_out(db, invoice_no, invoice_type, tax_rate, amount_with_tax, tax_amount,
                       counterparty_name, seller_name, buyer_name, issue_date,
                       product_id, quantity=1, sale_order_action="auto_create",
                       notes="", unit_price=None):
    """创建销售发票（direction=out）"""
    if unit_price is None:
        unit_price = (Decimal(str(amount_with_tax)) - Decimal(str(tax_amount))) / quantity
    cmd = CreateInvoice(
        account_id=ACCOUNT_ID,
        operator=OPERATOR,
        invoice_no=invoice_no,
        direction="out",
        invoice_type=invoice_type,
        tax_rate=Decimal(str(tax_rate)),
        amount_without_tax=Decimal(str(amount_with_tax)) - Decimal(str(tax_amount)),
        tax_amount=Decimal(str(tax_amount)),
        amount_with_tax=Decimal(str(amount_with_tax)),
        counterparty_name=counterparty_name,
        seller_name=seller_name,
        buyer_name=buyer_name,
        issue_date=issue_date,
        items=[{"product_id": product_id, "quantity": quantity, "unit_price": str(unit_price), "tax_rate": str(tax_rate)}],
        sale_order_action=sale_order_action,
        notes=notes,
    )
    return dispatch(cmd, db)

def create_invoice_in(db, invoice_no, invoice_type, tax_rate, amount_with_tax, tax_amount,
                      counterparty_name, seller_name, buyer_name, issue_date,
                      product_id, quantity=1, purchase_order_action="auto_create",
                      payment_method="company", notes="", unit_price=None):
    """创建进项发票（direction=in）"""
    if unit_price is None:
        unit_price = (Decimal(str(amount_with_tax)) - Decimal(str(tax_amount))) / quantity
    cmd = CreateInvoice(
        account_id=ACCOUNT_ID,
        operator=OPERATOR,
        invoice_no=invoice_no,
        direction="in",
        invoice_type=invoice_type,
        tax_rate=Decimal(str(tax_rate)),
        amount_without_tax=Decimal(str(amount_with_tax)) - Decimal(str(tax_amount)),
        tax_amount=Decimal(str(tax_amount)),
        amount_with_tax=Decimal(str(amount_with_tax)),
        counterparty_name=counterparty_name,
        seller_name=seller_name,
        buyer_name=buyer_name,
        issue_date=issue_date,
        items=[{"product_id": product_id, "quantity": quantity, "unit_price": str(unit_price), "tax_rate": str(tax_rate)}],
        purchase_order_action=purchase_order_action,
        payment_method=payment_method,
        notes=notes,
    )
    return dispatch(cmd, db)

def create_receipt(db, amount, receipt_date, related_entity_id, description, bank_account_id=None):
    """创建收款"""
    data = ReceiptCreate(
        receipt_type="sale",
        related_entity_type="sale_order",
        related_entity_id=related_entity_id,
        amount=Decimal(str(amount)),
        receipt_method="company",
        receipt_date=datetime.strptime(receipt_date, "%Y-%m-%d"),
        bank_account_id=bank_account_id,
        description=description,
    )
    cmd = CreatePersonalAdvance.__mro__  # 占位避免 lint
    from commands.cash_commands import CreateReceipt
    cmd = CreateReceipt(account_id=ACCOUNT_ID, operator=OPERATOR, data=data)
    return dispatch(cmd, db)

def create_personal_advance(db, advancer_name, amount, advance_date, debit_account_code, description):
    """创建个人垫付"""
    data = PersonalAdvanceCreate(
        advancer_name=advancer_name,
        amount=Decimal(str(amount)),
        advance_date=datetime.strptime(advance_date, "%Y-%m-%d").date(),
        debit_account_code=debit_account_code,
        description=description,
    )
    cmd = CreatePersonalAdvance(account_id=ACCOUNT_ID, operator=OPERATOR, data=data)
    return dispatch(cmd, db)

def create_bank_entry(db, entry_type, amount, transaction_date, description, bank_account_id=None):
    """创建银行条目"""
    cmd = CreateBankEntry(
        account_id=ACCOUNT_ID,
        operator=OPERATOR,
        entry_type=entry_type,
        amount=float(amount),
        transaction_date=transaction_date,
        description=description,
        bank_account_id=bank_account_id,
    )
    return dispatch(cmd, db)

def create_expense(db, category, functional_category, amount, expense_date, payment_method, description):
    """创建费用"""
    data = ExpenseCreate(
        category=category,
        functional_category=functional_category,
        amount=Decimal(str(amount)),
        expense_date=datetime.strptime(expense_date, "%Y-%m-%d"),
        payment_method=payment_method,
        description=description,
    )
    from commands.cash_commands import CreateExpense
    cmd = CreateExpense(account_id=ACCOUNT_ID, operator=OPERATOR, expense=data)
    return dispatch(cmd, db)

def create_fixed_asset(db, asset_code, name, category, original_value, salvage_rate,
                       useful_life, start_date, payment_method="company"):
    """创建固定资产"""
    data = FixedAssetCreate(
        asset_code=asset_code,
        name=name,
        category=category,
        original_value=Decimal(str(original_value)),
        salvage_rate=Decimal(str(salvage_rate)),
        useful_life=useful_life,
        start_date=start_date,
        payment_method=payment_method,
    )
    asset = crud.create_fixed_asset(db, ACCOUNT_ID, data, operator=OPERATOR)
    # 过账凭证
    from finance_integration import post_journal
    journal_source = {
        "asset_id": asset.id,
        "original_value": Decimal(str(original_value)),
        "date": start_date,
        "source_model": "fixed_asset",
        "source_id": asset.id,
        "payment_method": payment_method,
    }
    post_journal(db, ACCOUNT_ID, "fixed_asset_purchase", journal_source)
    return asset

def declare_vat(db, period, taxpayer_type):
    """增值税申报"""
    cmd = DeclareVAT(account_id=ACCOUNT_ID, operator=OPERATOR, period=period, taxpayer_type=taxpayer_type)
    return dispatch(cmd, db)

def declare_surcharge(db, period, urban_tax, edu_surcharge, local_edu_surcharge, notes=""):
    """附加税申报"""
    cmd = DeclareSurcharge(
        account_id=ACCOUNT_ID,
        operator=OPERATOR,
        period=period,
        urban_construction_tax_l1=Decimal(str(urban_tax)),
        education_surcharge_l1=Decimal(str(edu_surcharge)),
        local_education_surcharge_l1=Decimal(str(local_edu_surcharge)),
        notes=notes,
    )
    return dispatch(cmd, db)

def month_end_close(db, period, force=False):
    """月结"""
    cmd = MonthEndClose(account_id=ACCOUNT_ID, operator=OPERATOR, period=period, force=force)
    return dispatch(cmd, db)

def update_taxpayer_type(db, taxpayer_type):
    """更新纳税人类型"""
    account = get_account(db)
    account.taxpayer_type_l3 = taxpayer_type
    db.flush()
    log(f"账户 taxpayer_type_l3 已更新为 {taxpayer_type}")


# ─────────────────────────────────────────────────────
# Phase 0: 基础档案
# ─────────────────────────────────────────────────────
def phase_0_setup(db):
    log("=" * 60)
    log("Phase 0: 基础档案")
    log("=" * 60)

    # 创建公司账号（如不存在）
    account = db.query(Account).filter(Account.id == ACCOUNT_ID).first()
    if not account:
        account = Account(
            id=ACCOUNT_ID,
            name="四川省宜宾市南溪区巧游电子科技有限责任公司",
            type="company",
            code="qiaoyou_electronics",
            taxpayer_type_l3="small_scale",
            taxpayer_id_l1="91511503MAK22E274C",
            taxpayer_name_l1="四川省宜宾市南溪区巧游电子科技有限责任公司",
            surcharge_halved_l3=False,
        )
        db.add(account)
        db.flush()
        log(f"创建公司账号: id={account.id}")

    # 银行账户
    if not get_bank_account(db):
        ba = BankAccount(
            account_id=ACCOUNT_ID,
            bank_name="中国农业银行股份有限公司宜宾南溪支行",
            account_number="22478401040025143",
            balance_l4=Decimal("0"),
            description="基本户 编号J9033232452301",
        )
        db.add(ba)
        db.flush()
        log(f"创建银行账户: {ba.bank_name} (id={ba.id})")

    # 客户 - 南山射钉
    cust1 = db.query(Customer).filter(Customer.account_id == ACCOUNT_ID, Customer.name == "四川南山射钉紧固器材有限公司").first()
    if not cust1:
        cmd = CreatePartner(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            partner_type="customer",
            name="四川南山射钉紧固器材有限公司",
            notes="识别号 91511500621607323C",
        )
        cust1 = dispatch(cmd, db)
        log(f"创建客户: {cust1.name} (id={cust1.id})")

    # 客户 - 联通
    cust2 = db.query(Customer).filter(Customer.account_id == ACCOUNT_ID, Customer.name.like("%联通%")).first()
    if not cust2:
        cmd = CreatePartner(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            partner_type="customer",
            name="中国联通宜宾分公司",
        )
        cust2 = dispatch(cmd, db)
        log(f"创建客户: {cust2.name} (id={cust2.id})")

    # 商品 - 服务类（track_inventory=False）
    products = [
        ("线切割维修", "次", 495.05),
        ("维修扫地机换电池", "组", 1485.15),
        ("一体机变频器维修", "次", 990.10),
        ("行车维修", "次", 4950.50),
        ("温度模块维修", "次", 1188.12),
        ("除湿机压缩机更换", "次", 2376.24),
        ("PLC工时费+欧姆龙模块", "次", 1782.18),
        ("信息系统服务", "次", 20600.00),  # 一般纳税人6%税率
        # 进项发票对应商品（用于采购）
        ("技术服务费-小米", "次", 124.71),  # 小米专票
        ("安全带-京东工业", "个", 37.15),   # 京东工业普票
        ("定时器-成都京东", "个", 24.67),   # 成都京东普票
    ]
    for name, unit, price in products:
        p = get_product_by_name(db, name)
        if not p:
            cmd = CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name=name, unit=unit, sale_price=price,
                track_inventory=False,  # 服务类不入库
            )
            p = dispatch(cmd, db)
            log(f"创建商品: {p.name} (id={p.id})")

    # 白条成本对应的商品（硬件销售成本类，不入库直接费用化）
    white_slip_products = [
        ("白条-硬件设备成本", "批", 5387.00),  # 6月联通项目硬件成本
        ("白条-安装费", "次", 1500.00),        # 6月联通项目安装费
        ("白条-销售佣金", "次", 3500.00),      # 6月联通项目销售佣金
    ]
    for name, unit, price in white_slip_products:
        p = get_product_by_name(db, name)
        if not p:
            cmd = CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name=name, unit=unit, sale_price=price,
                track_inventory=False,
            )
            p = dispatch(cmd, db)
            log(f"创建白条商品: {p.name} (id={p.id})")


# ─────────────────────────────────────────────────────
# Phase 1: 2025-12 业务
# ─────────────────────────────────────────────────────
def phase_1_dec_2025(db):
    log("=" * 60)
    log("Phase 1: 2025-12 业务")
    log("=" * 60)
    bank_id = get_bank_account(db)

    # 1. 2025-12-12 两张销售专票
    p1 = get_product_by_name(db, "线切割维修")
    inv1 = create_invoice_out(db,
        invoice_no="25512000000304166686", invoice_type="special", tax_rate="0.01",
        amount_with_tax="500", tax_amount="4.95",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2025-12-12", product_id=p1.id,
        notes="线切割维修")
    log(f"发票1: 线切割维修 500元 (id={inv1.id if hasattr(inv1, 'id') else inv1.get('id', '?')})")

    p2 = get_product_by_name(db, "维修扫地机换电池")
    inv2 = create_invoice_out(db,
        invoice_no="25512000000304163606", invoice_type="special", tax_rate="0.01",
        amount_with_tax="1500", tax_amount="14.85",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2025-12-12", product_id=p2.id,
        notes="维修扫地机换电池")
    log(f"发票2: 维修扫地机 1500元")

    # 2. 2025-12-18 收款
    so1 = get_sale_order_by_no(db, "XS2025—12-12-00:00-01")
    if not so1:
        # 查最新两个销售单
        sos = db.query(SaleOrder).filter(SaleOrder.account_id == ACCOUNT_ID).order_by(SaleOrder.id.desc()).limit(2).all()
        so1 = sos[-1] if sos else None
    if so1:
        create_receipt(db, "500", "2025-12-18", so1.id, "12月18日收到南山射钉厂转账,对应发票25512000000304166686(线切割维修)", bank_id)
        log(f"收款1: 500元 关联SO#{so1.id}")

    so2 = get_sale_order_by_no(db, "XS2025—12-12-00:00-02")
    if not so2:
        sos = db.query(SaleOrder).filter(SaleOrder.account_id == ACCOUNT_ID).order_by(SaleOrder.id.desc()).limit(2).all()
        so2 = sos[0] if sos else None
    if so2:
        create_receipt(db, "1500", "2025-12-18", so2.id, "12月18日收到南山射钉厂转账,对应发票25512000000304163606(维修扫地机换电池)", bank_id)
        log(f"收款2: 1500元 关联SO#{so2.id}")

    # 3. 2025-12-21 银行利息
    create_bank_entry(db, "interest_income", "0.01", "2025-12-21", "银行存款利息收入", bank_id)
    log("银行利息: 0.01元")

    # 4. 2025-12-24 银行费用
    create_bank_entry(db, "bank_fee", "50", "2025-12-24", "银行开户费", bank_id)
    log("银行开户费: 50元")
    create_bank_entry(db, "bank_fee", "22.80", "2025-12-24", "银行信息费", bank_id)
    log("银行信息费: 22.80元")

    # 5. 2025-12-31 陈洪亮垫付房租水电（水电=120）
    create_personal_advance(db, "陈洪亮", "1300", "2025-12-31", "6601", "12月房租(陈洪亮个人垫付)")
    log("个人垫付-12月房租: 1300元")
    create_personal_advance(db, "陈洪亮", "120", "2025-12-31", "6601", "12月水电费(陈洪亮个人垫付)")
    log("个人垫付-12月水电: 120元")

    # 6. Q4 VAT申报（必须先于附加税）
    declare_vat(db, "2025-Q4", "small_scale")
    log("Q4 VAT申报完成")

    # 7. Q4附加税申报（城建税=19.80×7%×50%=0.69）
    declare_surcharge(db, "2025-Q4", "0.69", "0", "0", "Q4城建税 缴款书351156260100023441")
    log("Q4附加税申报: 城建税0.69元")

    # 8. 2025-12月结
    month_end_close(db, "2025-12", force=True)
    log("2025-12月结完成")


# ─────────────────────────────────────────────────────
# Phase 2: 2026 Q1 业务
# ─────────────────────────────────────────────────────
def phase_2_q1_2026(db):
    log("=" * 60)
    log("Phase 2: 2026 Q1 业务（1-3月）")
    log("=" * 60)
    bank_id = get_bank_account(db)

    # 2026-01-07 陈洪亮垫付Q4税
    create_personal_advance(db, "陈洪亮", "19.80", "2026-01-07", "222103", "陈洪亮垫付Q4增值税（缴款书351156260100023441）")
    log("个人垫付-Q4增值税: 19.80元")
    create_personal_advance(db, "陈洪亮", "0.69", "2026-01-07", "222110", "陈洪亮垫付Q4城建税（缴款书351156260100023441）")
    log("个人垫付-Q4城建税: 0.69元")

    # 2026-01-15 房租水电
    create_personal_advance(db, "陈洪亮", "1300", "2026-01-15", "6601", "2026年1月房租")
    log("个人垫付-1月房租: 1300元")
    create_personal_advance(db, "陈洪亮", "120", "2026-01-15", "6601", "2026年1月水电费")
    log("个人垫付-1月水电: 120元")

    # 2026-01-19 两张销售专票
    p3 = get_product_by_name(db, "一体机变频器维修")
    create_invoice_out(db,
        invoice_no="26512000000246621721", invoice_type="special", tax_rate="0.01",
        amount_with_tax="1000", tax_amount="9.90",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2026-01-19", product_id=p3.id,
        notes="变频器维修")
    log("发票3: 变频器维修 1000元")

    p4 = get_product_by_name(db, "行车维修")
    create_invoice_out(db,
        invoice_no="26512000000246592186", invoice_type="special", tax_rate="0.01",
        amount_with_tax="5000", tax_amount="49.50",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2026-01-19", product_id=p4.id,
        notes="行车维修")
    log("发票4: 行车维修 5000元")

    # 2026-01-24 银行账户年费
    create_bank_entry(db, "bank_fee", "150", "2026-01-24", "银行账户年费", bank_id)
    log("银行账户年费: 150元")

    # 2026-02-05 收款
    sos = db.query(SaleOrder).filter(SaleOrder.account_id == ACCOUNT_ID, SaleOrder.order_no.like("XS2026—1-19%")).order_by(SaleOrder.id).all()
    if len(sos) >= 2:
        create_receipt(db, "1000", "2026-02-05", sos[0].id, "南山射钉厂付变频器维修款（发票26512000000246621721）", bank_id)
        log(f"收款3: 1000元 关联SO#{sos[0].id}")
        create_receipt(db, "5000", "2026-02-05", sos[1].id, "南山射钉厂付行车维修款（发票26512000000246592186）", bank_id)
        log(f"收款4: 5000元 关联SO#{sos[1].id}")

    # 2026-02-15 房租水电
    create_personal_advance(db, "陈洪亮", "1300", "2026-02-15", "6601", "2026年2月房租")
    log("个人垫付-2月房租: 1300元")
    create_personal_advance(db, "陈洪亮", "120", "2026-02-15", "6601", "2026年2月水电费")
    log("个人垫付-2月水电: 120元")

    # 2026-03-14 销售专票
    p5 = get_product_by_name(db, "温度模块维修")
    create_invoice_out(db,
        invoice_no="26514000000054632956", invoice_type="special", tax_rate="0.01",
        amount_with_tax="1200", tax_amount="11.88",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2026-03-14", product_id=p5.id,
        notes="温度模块维修")
    log("发票5: 温度模块维修 1200元")

    # 2026-03-15 房租水电
    create_personal_advance(db, "陈洪亮", "1300", "2026-03-15", "6601", "2026年3月房租")
    log("个人垫付-3月房租: 1300元")
    create_personal_advance(db, "陈洪亮", "120", "2026-03-15", "6601", "2026年3月水电费")
    log("个人垫付-3月水电: 120元")

    # 2026-03-21 银行利息
    create_bank_entry(db, "interest_income", "0.60", "2026-03-21", "银行利息收入", bank_id)
    log("银行利息: 0.60元")

    # 2026-03-21 电脑CPU+主板
    create_personal_advance(db, "陈洪亮", "2518.90", "2026-03-21", "6601", "购买电脑CPU及主板（公司办公用）")
    log("个人垫付-电脑CPU+主板: 2518.90元")

    # 2026-03-27 电脑机箱
    create_personal_advance(db, "陈洪亮", "69.90", "2026-03-27", "6601", "购买电脑机箱（公司办公用）")
    log("个人垫付-电脑机箱: 69.90元")

    # Q1月结（小规模按季度月结，3月月结即可，但系统按月月结）
    # 执行1月、2月、3月月结
    for m in ["2026-01", "2026-02", "2026-03"]:
        month_end_close(db, m, force=True)
        log(f"{m}月结完成")


# ─────────────────────────────────────────────────────
# Phase 3: Q1 缴税
# ─────────────────────────────────────────────────────
def phase_3_q1_tax(db):
    log("=" * 60)
    log("Phase 3: Q1 缴税（陈洪亮垫付）")
    log("=" * 60)

    # Q1 VAT申报 + 附加税申报
    declare_vat(db, "2026-Q1", "small_scale")
    log("Q1 VAT申报完成")
    # Q1城建税 = 71.28 × 7% × 50% = 2.49
    declare_surcharge(db, "2026-Q1", "2.49", "0", "0", "Q1城建税 缴款书351156260400069913")
    log("Q1附加税申报: 城建税2.49元")

    # 2026-04-19 陈洪亮垫付Q1税
    create_personal_advance(db, "陈洪亮", "71.28", "2026-04-19", "222103", "Q1增值税缴款（缴款书351156260400069913）")
    log("个人垫付-Q1增值税: 71.28元")
    create_personal_advance(db, "陈洪亮", "2.49", "2026-04-19", "222110", "Q1城建税缴款（缴款书351156260400069913）")
    log("个人垫付-Q1城建税: 2.49元")


# ─────────────────────────────────────────────────────
# Phase 4: 2026 Q2 业务（小规模期间 4-1 ~ 6-16）
# ─────────────────────────────────────────────────────
def phase_4_q2_small_scale(db):
    log("=" * 60)
    log("Phase 4: 2026 Q2 业务（小规模期间 4-1 ~ 6-16）")
    log("=" * 60)
    bank_id = get_bank_account(db)

    # 2026-04-04 购买固定资产-显示器（陈洪亮垫付）
    create_fixed_asset(db,
        asset_code="FA-2026-0001", name="雷鸟Q7显示器", category="办公设备",
        original_value="1665.67", salvage_rate="0.05", useful_life=36,
        start_date="2026-04-04", payment_method="private_advance")
    log("固定资产: 雷鸟Q7显示器 1665.67元")

    # 2026-04-21 两张销售专票
    p6 = get_product_by_name(db, "除湿机压缩机更换")
    create_invoice_out(db,
        invoice_no="26512000001644328636", invoice_type="special", tax_rate="0.01",
        amount_with_tax="2400", tax_amount="23.76",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2026-04-21", product_id=p6.id,
        notes="除湿机更换压缩机")
    log("发票6: 除湿机压缩机 2400元")

    p7 = get_product_by_name(db, "PLC工时费+欧姆龙模块")
    create_invoice_out(db,
        invoice_no="26512000001644158521", invoice_type="special", tax_rate="0.01",
        amount_with_tax="1800", tax_amount="17.82",
        counterparty_name="四川南山射钉紧固器材有限公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="四川南山射钉紧固器材有限公司",
        issue_date="2026-04-21", product_id=p7.id,
        notes="PLC工时费+欧姆龙模块")
    log("发票7: PLC工时费 1800元")

    # 2026-04-30 房租水电
    create_personal_advance(db, "陈洪亮", "1300", "2026-04-30", "6601", "2026年4月房租")
    create_personal_advance(db, "陈洪亮", "120", "2026-04-30", "6601", "2026年4月水电费")
    log("个人垫付-4月房租水电: 1300+120元")

    # 2026-05-20 收款（3月温度模块+4月两张）
    sos = db.query(SaleOrder).filter(
        SaleOrder.account_id == ACCOUNT_ID,
        SaleOrder.order_no.like("XS2026%")
    ).order_by(SaleOrder.id).all()
    # 找到3月14日、4月21日两张
    so_temp = None
    so_dehumidifier = None
    so_plc = None
    for so in sos:
        if "3-14" in so.order_no:
            so_temp = so
        elif "4-21" in so.order_no and so_dehumidifier is None:
            so_dehumidifier = so
        elif "4-21" in so.order_no:
            so_plc = so

    if so_temp:
        create_receipt(db, "1200", "2026-05-20", so_temp.id, "3月14日温度模块维修收款", bank_id)
        log(f"收款5: 1200元 关联SO#{so_temp.id}")
    if so_dehumidifier:
        create_receipt(db, "2400", "2026-05-20", so_dehumidifier.id, "4月21日除湿机更换压缩机收款", bank_id)
        log(f"收款6: 2400元 关联SO#{so_dehumidifier.id}")
    if so_plc:
        create_receipt(db, "1800", "2026-05-20", so_plc.id, "4月21日PLC工时费+欧姆龙模块收款", bank_id)
        log(f"收款7: 1800元 关联SO#{so_plc.id}")

    # 2026-05-31 房租水电
    create_personal_advance(db, "陈洪亮", "1300", "2026-05-31", "6601", "2026年5月房租")
    create_personal_advance(db, "陈洪亮", "120", "2026-05-31", "6601", "2026年5月水电费")
    log("个人垫付-5月房租水电: 1300+120元")

    # 4月、5月月结
    for m in ["2026-04", "2026-05"]:
        month_end_close(db, m, force=True)
        log(f"{m}月结完成")


# ─────────────────────────────────────────────────────
# Phase 5: 6月业务（6-17转一般纳税人）
# ─────────────────────────────────────────────────────
def phase_5_june_general(db):
    log("=" * 60)
    log("Phase 5: 6月业务（6-17转一般纳税人）")
    log("=" * 60)
    bank_id = get_bank_account(db)

    # 2026-06-17 切换纳税人类型
    update_taxpayer_type(db, "general")

    # 2026-06-17 陈洪亮垫付2025年度所得税（87.76，多缴64.92）
    create_personal_advance(db, "陈洪亮", "87.76", "2026-06-17", "222105", "陈洪亮垫付2025年度所得税（缴款书351156260600035127）")
    log("个人垫付-2025年度所得税: 87.76元")

    # 2026-06-17 销售专票给联通（6%税率）
    p8 = get_product_by_name(db, "信息系统服务")
    create_invoice_out(db,
        invoice_no="26512000001644328699", invoice_type="special", tax_rate="0.06",
        amount_with_tax="21836", tax_amount="1236",
        counterparty_name="中国联通宜宾分公司",
        seller_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        buyer_name="中国联通宜宾分公司",
        issue_date="2026-06-17", product_id=p8.id,
        notes="信息系统服务费")
    log("发票8: 联通信息系统服务 21836元")

    # 2026-06-21 收款
    sos = db.query(SaleOrder).filter(
        SaleOrder.account_id == ACCOUNT_ID,
        SaleOrder.order_no.like("XS2026—6-17%")
    ).order_by(SaleOrder.id).all()
    if sos:
        create_receipt(db, "21836", "2026-06-21", sos[0].id, "联通公司支付信息系统服务费", bank_id)
        log(f"收款8: 21836元 关联SO#{sos[0].id}")

    # 2026-06-21 银行利息
    create_bank_entry(db, "interest_income", "1.23", "2026-06-21", "银行存款利息收入", bank_id)
    log("银行利息: 1.23元")

    # 2026-06-25 小米专票进项（7.48留抵7月，陈洪亮垫付）
    p_xiaomi = get_product_by_name(db, "技术服务费-小米")
    create_invoice_in(db,
        invoice_no="26117000000605776711", invoice_type="special", tax_rate="0.06",
        amount_with_tax="132.19", tax_amount="7.48",
        counterparty_name="北京小米移动软件有限公司",
        seller_name="北京小米移动软件有限公司",
        buyer_name="四川省宜宾市南溪区巧游电子科技有限责任公司",
        issue_date="2026-06-25", product_id=p_xiaomi.id,
        payment_method="private_advance",
        notes="小米大模型技术服务费 7.48进项税留抵7月")
    log("进项发票: 小米专票 132.19元（税7.48）")

    # 2026-06-26 陈洪亮垫付Q1所得税
    create_personal_advance(db, "陈洪亮", "6.40", "2026-06-26", "222105", "Q1所得税正税-应交部分（缴款书351156260600038409）")
    log("个人垫付-Q1所得税正税: 6.40元")
    create_personal_advance(db, "陈洪亮", "112.41", "2026-06-26", "1221", "Q1所得税正税-多缴部分挂账（申报错误更正后多缴，抵缴下期，缴款书351156260600038409）")
    log("个人垫付-Q1所得税多缴挂账: 112.41元")
    create_personal_advance(db, "陈洪亮", "3.98", "2026-06-26", "6711", "Q1所得税滞纳金（缴款书351156260600038409）")
    log("个人垫付-Q1所得税滞纳金: 3.98元")

    # 2026-06-30 房租水电
    create_personal_advance(db, "陈洪亮", "1300", "2026-06-30", "6601", "2026年6月房租")
    create_personal_advance(db, "陈洪亮", "120", "2026-06-30", "6601", "2026年6月水电费")
    log("个人垫付-6月房租水电: 1300+120元")

    # 白条成本入账（6月联通项目成本）
    # 硬件设备成本5387
    create_expense(db, "材料", "管理费用", "5387", "2026-06-17", "private_advance", "联通项目硬件设备成本（白条，年度汇算清缴调增）：华为交换机、锐捷路由、大华硬盘录像机、希捷硬盘、光纤等")
    log("白条成本-硬件设备: 5387元")
    # 安装费1500
    create_expense(db, "维修", "管理费用", "1500", "2026-06-17", "private_advance", "联通项目安装费（白条，微信转账给农民工，年度汇算清缴调增）")
    log("白条成本-安装费: 1500元")
    # 销售佣金3500
    create_expense(db, "其他", "销售费用", "3500", "2026-06-17", "private_advance", "联通项目销售佣金（白条，超合同5%限额需全额调增）")
    log("白条成本-销售佣金: 3500元")

    # Q2小规模口径VAT申报（4-1~6-16业务，销售额4158.42，税41.58）
    declare_vat(db, "2026-Q2", "small_scale")
    log("Q2 VAT申报（小规模口径）完成")
    # Q2附加税：城建税=41.58×7%×50%=1.45，教育费附加/地方教育附加免征
    declare_surcharge(db, "2026-Q2", "1.45", "0", "0", "Q2城建税 缴款书351156260600038409 均为陈洪亮个人垫付")
    log("Q2附加税申报: 城建税1.45元")

    # 6月月结
    month_end_close(db, "2026-06", force=True)
    log("2026-06月结完成")

    # 6月一般纳税人VAT申报（6-17~6-30，销项1236，进项0因为小米专票未认证）
    declare_vat(db, "2026-06", "general")
    log("6月VAT申报（一般纳税人）完成")
    # 6月附加税：城建税=1236×7%×50%=43.26，教育费附加/地方教育附加免征（月销售额<10万）
    declare_surcharge(db, "2026-06", "43.26", "0", "0", "6月城建税（一般纳税人期间）缴款书351156260600038409")
    log("6月附加税申报: 城建税43.26元")


# ─────────────────────────────────────────────────────
# Phase 6: 7月缴税（陈洪亮垫付）
# ─────────────────────────────────────────────────────
def phase_6_july_tax(db):
    log("=" * 60)
    log("Phase 6: 7月缴税（陈洪亮垫付）")
    log("=" * 60)

    # 2026-07-15 陈洪亮垫付6月税
    create_personal_advance(db, "陈洪亮", "1236", "2026-07-15", "222107", "6月一般纳税人增值税（缴款书351156260600038409）")
    log("个人垫付-6月增值税: 1236元")
    create_personal_advance(db, "陈洪亮", "43.26", "2026-07-15", "222110", "6月城建税（缴款书351156260600038409）")
    log("个人垫付-6月城建税: 43.26元")
    create_personal_advance(db, "陈洪亮", "41.58", "2026-07-15", "222103", "Q2小规模期间增值税（缴款书351156260600038409）")
    log("个人垫付-Q2小规模增值税: 41.58元")


# ─────────────────────────────────────────────────────
# 主函数
# ─────────────────────────────────────────────────────
def main():
    log("=" * 60)
    log("巧游电子重新录入开始")
    log("=" * 60)

    # 支持从指定 Phase 继续（跳过已完成）
    start_phase = int(os.environ.get("START_PHASE", "0"))

    db = SessionLocal()
    try:
        if start_phase <= 0:
            with unit_of_work(db):
                phase_0_setup(db)
            log("Phase 0 完成")

        if start_phase <= 1:
            with unit_of_work(db):
                phase_1_dec_2025(db)
            log("Phase 1 完成")

        if start_phase <= 2:
            with unit_of_work(db):
                phase_2_q1_2026(db)
            log("Phase 2 完成")

        if start_phase <= 3:
            with unit_of_work(db):
                phase_3_q1_tax(db)
            log("Phase 3 完成")

        if start_phase <= 4:
            with unit_of_work(db):
                phase_4_q2_small_scale(db)
            log("Phase 4 完成")

        if start_phase <= 5:
            with unit_of_work(db):
                phase_5_june_general(db)
            log("Phase 5 完成")

        if start_phase <= 6:
            with unit_of_work(db):
                phase_6_july_tax(db)
            log("Phase 6 完成")

        log("=" * 60)
        log("全部录入完成！")
        log("=" * 60)

    except Exception as e:
        log(f"ERROR: {e}", "ERROR")
        import traceback
        traceback.print_exc()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
