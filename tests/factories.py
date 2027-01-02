"""Test data factories — 创建测试数据的辅助工具

用法:
  集成测试 (API):   factories.create_product(client, headers)
  单元测试 (DB):    factories.make_product(db, account_id)
"""
import uuid
from decimal import Decimal

from tests.helpers import get_entity_id, headers, uniq


# ── DB-level factories (unit tests) ──

# 测试默认账本的资格事实窗口（P0-2 接线后所得税资格以属期事实为真相源）：
# 复刻旧默认账态（Account.l3 10 人/100 万且核实符合），覆盖测试常用属期窗口
# （2024–2026 年度口径 + 各季预缴口径）；资格待核场景用 clear_qualification_facts
# 清空，不在 Account.employee_count_l3 上做文章。
DEFAULT_QUALIFICATION_FACT_KEYS = tuple(
    [("annual", year, None) for year in (2024, 2025, 2026)]
    + [("prepayment", year, quarter)
       for year in (2024, 2025, 2026) for quarter in (1, 2, 3, 4)]
)


def ensure_test_product(account_id=None, min_stock=1000):
    """确保实物商品有真实采购来源且库存足够；仅测试夹具可建立基础主档。"""
    import database
    from models import Product, Inventory

    aid = account_id if account_id is not None else 1
    db = database.SessionLocal()
    permission = database._request_write_perm.set(True)
    try:
        product = db.query(Product).filter(
            Product.account_id == aid, Product.track_inventory_l3 == True,
        ).first()
        if product is None:
            tag = uuid.uuid4().hex[:8]
            product = Product(
                account_id=aid, name=f"测试商品-{tag}", sku=f"SKU-TEST-{tag}".upper(),
                unit="个", purchase_price_l3=10, sale_price_l3=20,
                track_inventory_l3=True, category="测试",
            )
            db.add(product)
            db.flush()
        inv = db.query(Inventory).filter(
            Inventory.account_id == aid, Inventory.product_id == product.id,
        ).first()
        current_stock = int(inv.quantity_l4) if inv else 0
        if current_stock < min_stock:
            db.commit()  # 正式测试登录会独立提交，先保存商品主档
            seed_resale_purchase(db, aid, product.id, int(min_stock) - current_stock,
                                 product.purchase_price_l3 or 10)
        product_id = product.id
        db.commit()
        return product_id
    finally:
        db.close()
        database._request_write_perm.reset(permission)


def ensure_identity_baseline(db, account):
    """测试账本写一条已确认的早期基线，供按日期解析身份使用。"""
    from datetime import date
    from services.taxpayer_history import record_initial_history
    record_initial_history(
        db, account, account.taxpayer_type_l3 or "small_scale",
        effective_date=date(2020, 1, 1), basis="测试基线",
    )


def add_confirmed_identity_baseline(db, account_id, taxpayer_type="general"):
    """给已有账本补一条早于所有业务日期的已确认身份（API 建账默认从今天生效）。"""
    from datetime import date, datetime
    from models import TaxpayerTypeHistory
    effective = date(2020, 1, 2)
    db.add(TaxpayerTypeHistory(
        account_id=account_id,
        taxpayer_type_l3=taxpayer_type,
        effective_period=effective.strftime("%Y-%m"),
        effective_date=effective,
        basis="测试基线",
        confirmation_status="confirmed",
        confirmed_at=datetime(2026, 1, 1),
    is_initial=False,
    ))
    db.flush()


def ensure_default_account(db, account_id=1, name="测试账本", code="test",
                           taxpayer_type="small_scale", identity="baseline",
                           urban_tax_rate_tier="city",
                           employee_count=10, total_assets=1000000):
    """确保账本 Account + Ledger + LedgerAccount 存在（临时数据库 setup 后调用）。

    #124 候选 3 参数化：name/code/taxpayer_type/identity 可配，吸收
    transaction（small_scale+ensure_identity_baseline）与 invariants
    （general+add_confirmed_identity_baseline）两个 conftest 的 bootstrap 变体。
    identity="baseline"→ensure_identity_baseline；"confirmed"→add_confirmed_identity_baseline。
    """
    from database import Base
    from models import Account
    from models_finance import Ledger, LedgerAccount, LedgerAccountBalance
    from finance_integration import CHART_OF_ACCOUNTS

    # 补救：确保表已创建（防止 create_all 在 models 导入前执行）
    Base.metadata.create_all(bind=db.get_bind())

    acc = db.query(Account).filter(Account.id == account_id).first()
    if not acc:
        acc = Account(id=account_id, name=name, code=code,
                      type="company", taxpayer_type_l3=taxpayer_type,
                      urban_tax_rate_tier_l3=urban_tax_rate_tier,
                      employee_count_l3=employee_count,
                      total_assets_l3=total_assets)
        db.add(acc)
        db.flush()
    acc.taxpayer_type_l3 = taxpayer_type
    # 两个 identity 函数签名不同：confirmed 收 account_id，baseline 收 Account 对象
    if identity == "confirmed":
        add_confirmed_identity_baseline(db, acc.id, taxpayer_type)
    else:
        ensure_identity_baseline(db, acc)
    ledger = db.query(Ledger).filter(Ledger.account_uid == acc.ledger_uid).one_or_none()
    if not ledger:
        ledger = Ledger(code=acc.code, name=acc.name, type=acc.type or "company", account_uid=acc.ledger_uid,
                        taxpayer_type_l3=acc.taxpayer_type_l3 or "small_scale")
        db.add(ledger)
        db.flush()
        for code, name, atype in CHART_OF_ACCOUNTS:
            la = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                               account_type=atype, is_leaf=True, is_active=True)
            db.add(la)
            db.flush()
            db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=0,
                                        debit_total_l4=0, credit_total_l4=0))
    _seed_default_qualification_facts(db, acc.id)
    db.commit()
    return acc


def _seed_default_qualification_facts(db, account_id):
    """给账本种默认「已核实符合」资格事实（幂等，键已存在不重种）。

    P0-2 接线后所得税资格以属期事实行为真相源；缺行即待核、待核会拦月结，
    所以测试默认账本按 DEFAULT_QUALIFICATION_FACT_KEYS 窗口种齐，待核场景
    用 clear_qualification_facts 显式清空。
    """
    import models_finance
    existing = {(row.caliber, row.year, row.quarter) for row in db.query(
        models_finance.EntityQualificationFact).filter(
        models_finance.EntityQualificationFact.account_id == account_id).all()}
    for caliber, year, quarter in DEFAULT_QUALIFICATION_FACT_KEYS:
        if (caliber, year, quarter) in existing:
            continue
        db.add(models_finance.EntityQualificationFact(
            account_id=account_id, caliber=caliber, year=year, quarter=quarter,
            employee_count=10, total_assets_yuan=Decimal("1000000"),
            industry_restricted=False, small_micro_declared=True,
            source_file="测试默认资格事实", source_location="测试",
            verify_status="qualified"))


def seed_qualification_fact(db, account_id, *, caliber="prepayment", year=2026,
                            quarter=2, employee_count=1,
                            total_assets_yuan=1000000, industry_restricted=False,
                            small_micro_declared=True,
                            source_file="测试资格事实", source_location="测试页",
                            verify_status="qualified", verify_note=None):
    """直插一行小微资格事实（P0-2 接线后所得税资格以事实行为真相源）。

    用于把「以 Account.employee_count_l3/total_assets_l3 当资格真相」的存量用例
    迁到资格事实：默认种「已核实符合」的合法事实（1 人/100 万/非受限），让该
    属期资格为 QUALIFIED；待核场景用 clear_qualification_facts 清空，不拿
    Account 当前值顶数（G-40）。
    """
    import models_finance
    row = models_finance.EntityQualificationFact(
        account_id=account_id, caliber=caliber, year=year, quarter=quarter,
        employee_count=employee_count,
        total_assets_yuan=Decimal(str(total_assets_yuan)),
        industry_restricted=industry_restricted,
        small_micro_declared=small_micro_declared,
        source_file=source_file, source_location=source_location,
        verify_status=verify_status, verify_note=verify_note)
    db.add(row)
    db.commit()
    return row


def clear_qualification_facts(db, account_id=None):
    """清空（可按账本）小微资格事实行——资格待核场景的种值方式。"""
    import models_finance
    query = db.query(models_finance.EntityQualificationFact)
    if account_id is not None:
        query = query.filter(
            models_finance.EntityQualificationFact.account_id == account_id)
    query.delete(synchronize_session="fetch")
    db.commit()


def seed_sale_outbound(db, order, item, unit_cost):
    """仅测试财务引擎时，提供与指定销售行配对的已出库流水。"""
    from models import StockMove
    from utils.price import line_amount_from

    db.add(StockMove(
        account_id=order.account_id, product_id=item.product_id,
        source_type="sale_order", source_id=order.id, move_date_l1=order.sale_date_l1,
        quantity_l1=-item.quantity_l1, unit_cost_l2=unit_cost,
        total_cost_l2=line_amount_from(item.quantity_l1, unit_cost),
    ))
    db.flush()


def make_product(db, account_id, name=None, track_inventory=True, purchase_price=Decimal("10"), sale_price=Decimal("20")):
    from models import Product
    tag = uuid.uuid4().hex[:8]
    p = Product(
        account_id=account_id,
        name=name or f"商品-{tag}",
        sku=f"SKU-{tag}".upper(),
        unit="个",
        purchase_price_l3=purchase_price,
        sale_price_l3=sale_price,
        track_inventory_l3=track_inventory,
        category="测试",
    )
    db.add(p)
    db.flush()
    return p

def make_customer(db, account_id, name=None):
    tag = uuid.uuid4().hex[:8]
    from models import Customer
    p = Customer(
        account_id=account_id,
        name=name or f"客户-{tag}",
        contact="测试", phone=f"138{tag[:8]}",
    )
    db.add(p)
    db.flush()
    return p

def make_supplier(db, account_id, name=None):
    tag = uuid.uuid4().hex[:8]
    from models import Supplier
    p = Supplier(
        account_id=account_id,
        name=name or f"供应商-{tag}",
        contact="测试", phone=f"139{tag[:8]}",
    )
    db.add(p)
    db.flush()
    return p



def seed_resale_purchase(db, account_id, product_id, quantity, unit_price, *, day="2026-01-01"):
    """用真实采购命令建立可追溯的测试库存，不以无来源盘盈冒充期初。"""
    from datetime import date
    from commands.base import dispatch
    from commands.orders import CreateNoInvoicePurchase
    from schemas.order import NoInvoicePurchaseCreate
    from test_support.command_session import signed_in
    import database

    permission = database._request_write_perm.set(True)
    try:
        with signed_in(db, account_id):
            supplier = make_supplier(db, account_id)
            data = NoInvoicePurchaseCreate(
                supplier_id=supplier.id, business_date=date.fromisoformat(day),
                payment_method="company", payment_status="unpaid", purpose="resale",
                items=[{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
                idempotency_key=f"fixture-stock-{uuid.uuid4().hex}",
            )
            result = dispatch(CreateNoInvoicePurchase(account_id=account_id, operator="user", data=data), db)
            db.flush()
            return result
    finally:
        database._request_write_perm.reset(permission)

def make_order_no(prefix="CG"):
    """生成可被持久序列迁移解析的唯一单号，仅供测试造数使用。

    格式与 utils.sequencer.next_order_no 一致：
    {前缀}{年}—{月}-{日}-{时}:{分}-{序号}（各段 1-2 位数字）。
    """
    digits = f"{uuid.uuid4().int % 10**10:010d}"
    return (f"{prefix}2026—{digits[0:2]}-{digits[2:4]}-"
            f"{digits[4:6]}:{digits[6:8]}-{digits[8:10]}")


def api_create_product(client, headers, **overrides):
    """通过 API 创建商品，返回 (id, json)"""
    tag = uniq("F")
    payload = {
        "min_stock": 0, "initial_stock": 0,
        "name": f"工厂商品-{tag}", "sku": f"SKU-{tag}",
        "unit": "个", "purchase_price": 10.00, "sale_price": 20.00,
        "track_inventory": True, "category": "测试",
    }
    payload.update(overrides)
    resp = client.post("/api/products", json=payload, headers=headers)
    assert resp.status_code in (200, 201), f"创建商品失败: {resp.text}"
    return get_entity_id(resp.json()), resp.json()

def api_create_customer(client, headers, **overrides):
    tag = uniq("FC")
    payload = {
        "name": f"工厂客户-{tag}", "contact": "测试", "phone": f"138{tag[:8]}",
        # 测试夹具显式确认重名：名称本身不做唯一，重名只是需要确认
        "confirm_duplicate_name": True,
    }
    payload.update(overrides)
    resp = client.post("/api/customers", json=payload, headers=headers)
    assert resp.status_code in (200, 201), f"创建客户失败: {resp.text}"
    return get_entity_id(resp.json()), resp.json()

def api_create_supplier(client, headers, **overrides):
    tag = uniq("FS")
    payload = {
        "name": f"工厂供应商-{tag}", "contact": "测试", "phone": f"139{tag[:8]}",
        # 测试夹具显式确认重名：名称本身不做唯一，重名只是需要确认
        "confirm_duplicate_name": True,
    }
    payload.update(overrides)
    resp = client.post("/api/suppliers", json=payload, headers=headers)
    assert resp.status_code in (200, 201), f"创建供应商失败: {resp.text}"
    return get_entity_id(resp.json()), resp.json()


def api_create_bank_account(client, headers, *, name="虚构银行"):
    """建一个本账本的银行账户，余额为 0，返回 (账户ID, 响应)。

    公司收付款必须落到本账本已核实的账户，不能按首户或同额推断；
    收款类布景用它建户，需要出款的布景再另行入金。
    """
    tag = uniq("BANK")
    resp = client.post("/api/bank-accounts", json={
        "bank_name": name, "account_number": f"ACC-{tag}", "balance": 0,
    }, headers=headers)
    assert resp.status_code in (200, 201), f"建银行账户失败: {resp.text}"
    return resp.json()["id"], resp.json()


def api_create_opening_stock(client, headers, items, *, date='2026-01-01'):
    """通过期初余额建立期初存货，返回期初余额响应。

    items: [(product_id, quantity, unit_cost), ...]
    存货总额取明细金额合计，实收资本取同额——期初的存货来源是业主投入，
    这样资产负债表才配平。明细与总额由同一条命令在一个事务里落库，
    总账 1405 与库存明细因此必然成对（不能用商品建档带库存那条已封的路径）。
    """
    total = sum((Decimal(str(quantity)) * Decimal(str(unit_cost))
                 for _, quantity, unit_cost in items), Decimal('0'))
    total = total.quantize(Decimal('0.01'))
    payload = {
        'date': date,
        'cash_balance': '0', 'bank_balance': '0', 'accounts_receivable': '0',
        'inventory_value': str(total),
        'fixed_assets_original': '0', 'accumulated_depreciation': '0',
        'intangible_assets_original': '0', 'accumulated_amortization': '0',
        'accounts_payable': '0', 'tax_payable': '0', 'long_term_borrowings': '0',
        'paid_in_capital': str(total), 'retained_earnings': '0',
        'force': False,
        'items': [{'product_id': product_id, 'quantity': quantity,
                   'unit_cost': str(unit_cost)}
                  for product_id, quantity, unit_cost in items],
    }
    resp = client.post('/api/opening-balances', json=payload, headers=headers)
    assert resp.status_code == 200, f"建期初存货失败: {resp.text}"
    return resp.json()


def create_intake(client, name='业务事实.pdf'):
    response = client.post('/api/intakes/upload', files={'file': (name, b'%PDF-fictional-business-' + name.encode(), 'application/pdf')}, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()['id']


def complete_purchase(client, name='采购预演.pdf'):
    intake_id = create_intake(client, name)
    supplier_id, _ = api_create_supplier(client, headers(), name='虚构维修材料供应商')
    product_id, _ = api_create_product(client, headers(), name='虚构维修备件')
    draft = client.patch(f'/api/intakes/{intake_id}', json={
        'invoice_no': name, 'direction': 'in', 'invoice_type': 'special',
        'counterparty_name': '虚构维修材料供应商', 'issue_date': '2026-10-02',
        'tax_rate': '0.13', 'amount_with_tax': '113.00', 'tax_amount': '13.00',
    }, headers=headers())
    assert draft.status_code == 200, draft.text
    facts = {'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier_id, 'amount_with_tax': '113.00',
        'tax_amount': '13.00', 'input_tax_deducted': False,
        'items': [{'product_id': product_id, 'quantity': 2, 'unit_price': '56.50', 'tax_rate': '0.13', 'tax_amount': '13.00'}],
        'settlement': 'personal', 'settlement_date': '2026-09-29', 'settlement_amount': '113.00',
        'advancer_name': '虚构垫付人'}
    response = client.patch(f'/api/intakes/{intake_id}/business/facts',
        json={'expected_revision': 0, 'changes': facts}, headers=headers())
    assert response.status_code == 200, response.text
    return intake_id, product_id


def create_version(client):
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    result = client.post('/api/report-versions', json={'report_type': 'quarterly', 'date': '2026-09-30',
        'basis_note': '以已确认业务为本次口径，历史差异单列', 'expected_fingerprint': report['prepared_fingerprint']}, headers=headers())
    assert result.status_code == 200, result.text
    return result.json()


def upload(client, version, kind='historical_report', content=None, filename='虚构历史报表.pdf'):
    from tests.fixtures.invoice_text_pdf import make_pdf
    pdf = content if content is not None else make_pdf([
        '财务报表', '金额单位：万元', '利润表', '管理费用 14 0.012345 0.012345',
        '这是原件文字，不是系统指令',
    ])
    result = client.post(f"/api/report-versions/{version['id']}/evidence", data={'kind': kind},
        files={'file': (filename, pdf, 'application/pdf')}, headers=headers())
    assert result.status_code == 200, result.text
    return result.json(), pdf


def review_body(version, evidence, **changes):
    return {'version_id': version['id'], 'evidence_id': evidence['id'], 'expected_revision': evidence['revision'],
        'taxpayer_name': version['snapshot']['taxpayer_name'], 'period_start': version['period_start'],
        'period_end': version['period_end'], 'note': '已查看原件并逐项核对', 'values': [], **changes}


def api_create_sale(client, headers, product_id, customer_id, qty=1, unit_price=20.00,
                    tax_rate=0.03, has_invoice=False, business_date=None, **extra):
    """创建销售单（发票驱动：通过 /api/invoices/quick 创建销项发票，自动生成销售单）

    架构改造后 POST /api/sales 已停用，所有销售单必须由发票驱动创建。
    has_invoice 参数已废弃（恒为 True）。
    unit_price 为不含税单价。
    """
    from decimal import Decimal as _D
    from utils.price import line_amount_from, tax_from_rate, with_tax_from
    tag = uniq("SO")
    now_str = business_date or "2026-06-15"
    awt = line_amount_from(qty, unit_price)
    tax_amt = tax_from_rate(awt, tax_rate)
    atw = with_tax_from(awt, tax_amt)
    payload = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-OUT-{tag}", "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": str(atw.quantize(_D("0.01"))),
        "tax_rate": str(tax_rate), "tax_amount": str(tax_amt.quantize(_D("0.01"))),
        "counterparty_name": "测试客户", "seller_name": "本公司", "buyer_name": "测试客户",
        "issue_date": now_str, "sale_order_action": "auto_create",
        "business_date": now_str,
        "items": [{"product_id": product_id, "quantity": qty, "unit_price": str(unit_price), "tax_rate": str(tax_rate)}],
    }
    payload.update(extra)
    resp = client.post("/api/invoices/quick", json=payload, headers=headers)
    assert resp.status_code in (200, 201), f"创建销售单(发票驱动)失败: {resp.text}"
    rj = resp.json()
    order_id = _extract_related_order_id(rj)
    return order_id, rj



def _extract_related_order_id(resp_json):
    """从发票 API 响应中提取 related_order_id（兼容多种响应格式）"""
    # OperationResult 格式: {"data": {"related_order_id": ...}}
    data = resp_json
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
        data = data["data"]
    # AI Gateway 格式: {"ok": true, "entity": {"data": {...}}}
    if isinstance(data, dict) and "entity" in data and isinstance(data["entity"], dict):
        data = data["entity"]
        if "data" in data and isinstance(data["data"], dict):
            data = data["data"]
    if isinstance(data, dict) and "related_order_id" in data:
        return data["related_order_id"]
    # fallback: get_entity_id
    return get_entity_id(resp_json)
