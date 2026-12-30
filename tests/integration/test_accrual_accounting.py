"""权责发生制改造测试 - TDD 循环

Behavior 1: 银行账户 CRUD
Behavior 2: 银行流水录入
Behavior 3: 费用发生（权责发生制）
Behavior 4: 费用付款
"""

import pytest
from decimal import Decimal

from test_support.http_client import IsolatedTestClient as TestClient

from main import app
from database import get_db, Base
import database
import models
from models_finance import Ledger, LedgerAccount, LedgerAccountBalance
from finance_integration import CHART_OF_ACCOUNTS
from tests.helpers import get_entity_id
from tests.factories import ensure_identity_baseline


def _extract_related_order_id(resp_json):
    """从发票 API 响应中提取 related_order_id（兼容 OperationResult 和 AI Gateway 格式）"""
    data = resp_json
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
        data = data["data"]
    if isinstance(data, dict) and "entity" in data and isinstance(data["entity"], dict):
        data = data["entity"]
        if "data" in data and isinstance(data["data"], dict):
            data = data["data"]
    if isinstance(data, dict) and "related_order_id" in data and data["related_order_id"]:
        return data["related_order_id"]
    return get_entity_id(resp_json)


# 测试数据库：临时文件库与其会话工厂由 db_builder 一并返回，不再在导入期另建一个
# sessionmaker（两处各绑一次引擎，改动时容易只改一处）。
from test_support.db_builder import make_temp_file_db
test_engine, TestingSessionLocal, _db_cleanup = make_temp_file_db("accrual_")


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """每个测试前重建数据库"""
    monkeypatch.setattr(database, '_engine', test_engine)
    monkeypatch.setattr(database, 'SessionLocal', TestingSessionLocal)
    Base.metadata.create_all(bind=test_engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield
    Base.metadata.drop_all(bind=test_engine)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def auto_create_account_ledger(setup_db):
    """在每个测试前自动创建测试账本、会计科目表和科目（post_journal 依赖）"""
    db = TestingSessionLocal()
    account = models.Account(id=1, name="测试账本", code="test_accrual", type="company", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(account)
    db.flush()
    ensure_identity_baseline(db, account)
    ledger = Ledger(code="test_accrual", name="测试账本", type="company", taxpayer_type_l3="small_scale")
    db.add(ledger)
    db.flush()
    for code, name, acct_type in CHART_OF_ACCOUNTS:
        la = LedgerAccount(
            ledger_id=ledger.id, code=code, name=name,
            account_type=acct_type, is_leaf=True, is_active=True,
        )
        db.add(la)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=0, debit_total_l4=0, credit_total_l4=0))
    db.commit()
    db.close()


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


# ═══════════════════════════════════════════════════════════
# Behavior 1: 银行账户 CRUD（Critical）
# ═══════════════════════════════════════════════════════════

def _setup_opening_balance(client, bank_balance=100000):
    """合法先登记期初总额、开户零值、明确分配同一原期初。"""
    ob = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "paid_in_capital": 0, "force": False,
        "date": "2026-01-01",
        "bank_balance": bank_balance,
        "retained_earnings": bank_balance,
    }, headers={"X-Account-ID": "1"})
    resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})
    assert ob.status_code == 200 and resp.status_code == 200
    opening_id = get_entity_id(ob.json())
    bank_id = get_entity_id(resp.json())
    bound = client.post(f"/api/opening-balances/{opening_id}/bind-banks",
                        headers={"X-Account-ID": "1"}, json={
                            "bank_items": [{"bank_account_id": bank_id, "amount": bank_balance}],
                        })
    assert bound.status_code == 200, bound.text
    return resp


def test_create_bank_account(client):
    """创建银行账户"""
    response = client.post("/api/bank-accounts", json={
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
        "balance": 0,
        "description": "公司基本户"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = response.json()
    assert data["bank_name"] == "工商银行"
    assert data["account_number"] == "6222021234567890123"
    assert data["balance"] == "0.00"


def test_second_bank_account_does_not_duplicate_opening_balance(client):
    """期初银行余额只同步到首个银行账户，第二账户从 0 起，流入后不叠加期初。"""
    _setup_opening_balance(client, 100000)  # 首个账户承接 100000 期初

    resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "建设银行",
        "account_number": "6227001234567890123",
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    second = resp.json()
    assert second["balance"] == "0.00", "第二个银行账户不得再次同步期初银行余额"

    inflow = client.post("/api/bank-transactions", json={
        "bank_account_id": get_entity_id(second),
        "transaction_type": "inflow",
        "amount": 5000,
        "transaction_date": "2026-02-01",
        "description": "第二账户流入",
        "reference_no": "BANK-SECOND-IN",
    }, headers={"X-Account-ID": "1"})
    assert inflow.status_code == 200, inflow.text
    # 该账户没有带来源的余额依据 → 逐笔余额显式未知，不拿账户缓存或 0 顶替。
    # 「期初不重复同步到第二账户」由上面 second["balance"] 与下面账户子账合计钉住。
    assert inflow.json()["balance_after"] is None
    assert inflow.json()["balance_status"] == "no_basis"

    accounts = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()["items"]
    assert sum(Decimal(item["balance"]) for item in accounts) == Decimal("105000.00"), \
        "账户子账合计 = 期初 100000 + 第二账户流入 5000"


def test_list_bank_accounts(client):
    """查询银行账户列表"""
    # 先创建
    client.post("/api/bank-accounts", json={
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
        "balance": 0
    }, headers={"X-Account-ID": "1"})

    # 查询
    response = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) == 1
    assert data["items"][0]["bank_name"] == "工商银行"


def test_update_bank_account(client):
    """更新银行账户"""
    # 先创建
    create_resp = client.post("/api/bank-accounts", json={
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
        "balance": 0
    }, headers={"X-Account-ID": "1"})
    account_id = get_entity_id(create_resp.json())

    # 更新（余额不能直接编辑，只能通过银行流水调整）
    response = client.put(f"/api/bank-accounts/{account_id}", json={
        "bank_name": "工商银行-更新"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    assert response.json()["bank_name"] == "工商银行-更新"


# ═══════════════════════════════════════════════════════════
# Behavior 3: 删除银行账户时检查关联数据（Architecture Refactor）
# ═══════════════════════════════════════════════════════════

def test_delete_bank_account_with_transactions_should_fail(client):
    """有银行流水的银行账户不能直接删除"""
    # 1. 创建银行账户（balance=0）
    resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "测试银行",
        "account_number": "TEST-001",
    }, headers={"X-Account-ID": "1"})
    ba_id = get_entity_id(resp.json())

    # 2. 录入银行流水（先充值 inflow，才能 outflow）
    client.post("/api/bank-transactions", json={
        "bank_account_id": ba_id,
        "transaction_type": "inflow",
        "amount": 100000,
        "transaction_date": "2026-03-01",
        "description": "充值",
        "reference_no": "BANK-REF-001"
    }, headers={"X-Account-ID": "1"})
    client.post("/api/bank-transactions", json={
        "bank_account_id": ba_id,
        "transaction_type": "outflow",
        "amount": 10000,
        "transaction_date": "2026-03-01",
        "description": "测试支出",
        "reference_no": "BANK-REF-002"
    }, headers={"X-Account-ID": "1"})

    # 3. 尝试删除银行账户（应失败）
    response = client.delete(f"/api/bank-accounts/{ba_id}", headers={"X-Account-ID": "1"})
    assert response.status_code == 409  # 有关联数据，不能删除


def test_delete_bank_account(client):
    """删除银行账户"""
    # 先创建
    create_resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})
    account_id = get_entity_id(create_resp.json())

    # 删除
    response = client.delete(f"/api/bank-accounts/{account_id}", headers={"X-Account-ID": "1"})
    assert response.status_code == 200

    # 验证已删除
    list_resp = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    assert len(list_resp.json()["items"]) == 0


# ═══════════════════════════════════════════════════════════
# Behavior 2: 银行流水录入（Critical）
# ═══════════════════════════════════════════════════════════

def test_create_bank_transaction(client):
    """录入银行流水"""
    # 先创建银行账户
    account_resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})
    bank_account_id = get_entity_id(account_resp.json())

    # 录入银行流水（收入）
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_account_id,
        "transaction_type": "inflow",
        "amount": 50000,
        "transaction_date": "2026-06-19",
        "description": "销售收款",
        "reference_no": "BANK-REF-002"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = response.json()
    assert data["transaction_type"] == "inflow"
    assert data["amount"] == "50000.00"
    # 无余额依据时逐笔余额显式未知；写入侧仍按 0 + 50000 累计账户余额
    assert data["balance_after"] is None
    assert data["balance_status"] == "no_basis"
    accounts = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()["items"]
    assert next(a for a in accounts if a["id"] == bank_account_id)["balance"] == "50000.00"


def test_create_bank_transaction_outflow(client):
    """录入银行流水（支出）"""
    # 先创建银行账户（balance=0）
    account_resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})
    bank_account_id = get_entity_id(account_resp.json())

    # 先充值才能支出
    client.post("/api/bank-transactions", json={
        "bank_account_id": bank_account_id,
        "transaction_type": "inflow",
        "amount": 100000,
        "transaction_date": "2026-06-18",
        "description": "充值",
        "reference_no": "BANK-REF-FUND"
    }, headers={"X-Account-ID": "1"})

    # 录入银行流水（支出）
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_account_id,
        "transaction_type": "outflow",
        "amount": 30000,
        "transaction_date": "2026-06-19",
        "description": "采购付款",
        "reference_no": "BANK-REF-003"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = response.json()
    assert data["transaction_type"] == "outflow"
    assert data["amount"] == "30000.00"
    # 无余额依据时逐笔余额显式未知；写入侧仍按 100000 - 30000 累计账户余额
    assert data["balance_after"] is None
    assert data["balance_status"] == "no_basis"
    accounts = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()["items"]
    assert next(a for a in accounts if a["id"] == bank_account_id)["balance"] == "70000.00"


# ═══════════════════════════════════════════════════════════
# Behavior 3: 费用发生（权责发生制）（Critical）
# ═══════════════════════════════════════════════════════════

def test_create_expense_accrual(client):
    """费用发生时，记录费用但不涉及付款"""
    response = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 10000,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": "6月房租"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["operation"] == "create"
    assert data["entity_type"] == "expense"
    inner = data.get("data", data)
    assert inner["category"] == "房租"
    assert inner["amount"] == 10000.0
    assert inner["payment_status"] == "unpaid"  # 权责发生制：费用发生时未付款
    assert "ai_hint" in data


# ═══════════════════════════════════════════════════════════
# Behavior 4: 费用付款（Critical）
# ═══════════════════════════════════════════════════════════

@pytest.mark.parametrize("amount, expected_balance, description", [
    pytest.param(10000, "90000.00", "6月房租", id="amount-10000"),
    pytest.param(1000, "99000.00", "测试费用", id="amount-1000"),
])
def test_pay_expense(client, amount, expected_balance, description):
    """费用付款：建付款记录 + 更新费用状态 + 银行余额减少（两档金额同一路径）"""
    # 先通过期初余额创建银行账户（余额=100000）
    _setup_opening_balance(client, 100000)
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account_id = bank_list.json()["items"][0]["id"]

    # 创建费用
    expense_resp = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": amount,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": description,
    }, headers={"X-Account-ID": "1"})
    expense_id = expense_resp.json().get("data", expense_resp.json())["id"]

    # 费用付款
    payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": amount,
        "payment_method": "company",
        "payment_date": "2026-06-20",
        "bank_account_id": bank_account_id,
        "description": f"支付{description}",
    }, headers={"X-Account-ID": "1"})

    assert payment_resp.status_code == 200, payment_resp.text
    payment_data = payment_resp.json()
    assert payment_data.get("data", payment_data)["amount"] == Decimal(str(amount))

    # 验证：费用状态已更新
    expense_list = client.get("/api/expenses", headers={"X-Account-ID": "1"})
    expense = expense_list.json()["items"][0]
    assert expense["payment_status"] == "paid"

    # 验证：银行账户余额已减少
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account = bank_list.json()["items"][0]
    assert bank_account["balance"] == expected_balance


# ═══════════════════════════════════════════════════════════
# Behavior 5: 采购发生（权责发生制）（High）
# ═══════════════════════════════════════════════════════════

def test_create_purchase_accrual(client):
    """采购发生时，记录采购但不涉及付款"""
    # 先创建供应商和商品
    client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": "供应商A",
        "contact": "张三",
        "phone": "13800138000"
    }, headers={"X-Account-ID": "1"})

    client.post("/api/products", json={
        "unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "商品A", "sku": "ACC-PROD-A",
        "category": "类别A",
        "purchase_price": 100,
        "sale_price": 150
    }, headers={"X-Account-ID": "1"})

    # 创建采购单（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
    # 不含税合计 = 100 * 100 = 10000
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-IN-ACCRUAL-PUR1",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "10000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "供应商A", "seller_name": "供应商A", "buyer_name": "本公司",
        "issue_date": "2026-06-19", "purchase_order_action": "auto_create",
        "business_date": "2026-06-19",
        "payment_method": "company",
        "items": [{"product_id": 1, "quantity": 100, "unit_price": "100.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    purchase_id = _extract_related_order_id(response.json())
    # 验证：采购发生时未付款（权责发生制）
    pur_resp = client.get(f"/api/purchases/{purchase_id}", headers={"X-Account-ID": "1"})
    assert pur_resp.json()["payment_status"] == "unpaid"


# ═══════════════════════════════════════════════════════════
# Behavior 6: 采购付款（High）
# ═══════════════════════════════════════════════════════════

def test_pay_purchase(client):
    """采购付款时，创建付款记录、银行流水，更新采购单状态"""
    # 先通过期初余额创建银行账户（余额=100000）
    _setup_opening_balance(client, 100000)
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account_id = bank_list.json()["items"][0]["id"]

    # 创建供应商
    supplier_resp = client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": "供应商C",
        "contact": "王五",
        "phone": "13700137000"
    }, headers={"X-Account-ID": "1"})
    supplier_id = get_entity_id(supplier_resp.json())

    # 创建商品
    product_resp = client.post("/api/products", json={
        "unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "商品C", "sku": "ACC-PROD-C",
        "category": "类别C",
        "purchase_price": 50,
        "sale_price": 80
    }, headers={"X-Account-ID": "1"})
    product_id = product_resp.json()["entity_id"]

    # 创建采购单（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
    # 不含税合计 = 200 * 50 = 10000
    purchase_resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-IN-ACCRUAL-PAY1",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "10000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "供应商C", "seller_name": "供应商C", "buyer_name": "本公司",
        "issue_date": "2026-06-19", "purchase_order_action": "auto_create",
        "business_date": "2026-06-19",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 200, "unit_price": "50.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})

    assert purchase_resp.status_code == 200
    purchase_id = _extract_related_order_id(purchase_resp.json())

    # 采购付款
    payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": 10000,
        "payment_method": "company",
        "payment_date": "2026-06-20",
        "bank_account_id": bank_account_id,
        "description": "支付采购款"
    }, headers={"X-Account-ID": "1"})

    assert payment_resp.status_code == 200

    # 验证：银行账户余额已减少
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account = bank_list.json()["items"][0]
    assert bank_account["balance"] == "90000.00"  # 100000 - 10000


# ═══════════════════════════════════════════════════════════
# Behavior 7: 销售发生（权责发生制）（High）
# ═══════════════════════════════════════════════════════════

def test_create_sale_accrual(client):
    """销售发生时，记录销售但不涉及收款"""
    # 先创建供应商、客户和商品
    client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": "供应商X",
        "contact": "供应商联系人",
        "phone": "13000130000"
    }, headers={"X-Account-ID": "1"})

    client.post("/api/customers", json={"confirm_duplicate_name": False,
        "name": "客户A",
        "contact": "赵六",
        "phone": "13600136000"
    }, headers={"X-Account-ID": "1"})

    client.post("/api/products", json={
        "unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "商品D", "sku": "ACC-PROD-D",
        "category": "类别D",
        "purchase_price": 100,
        "sale_price": 150
    }, headers={"X-Account-ID": "1"})

    # 先采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
    # 不含税合计 = 100 * 100 = 10000
    client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-IN-ACCRUAL-SALE1",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "10000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "供应商X", "seller_name": "供应商X", "buyer_name": "本公司",
        "issue_date": "2026-06-18", "purchase_order_action": "auto_create",
        "business_date": "2026-06-18",
        "payment_method": "company",
        "items": [{"product_id": 1, "quantity": 100, "unit_price": "100.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})

    # 创建销售单（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
    # 不含税合计 = 50 * 150 = 7500
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-OUT-ACCRUAL-SALE1",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "7500.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "客户A", "seller_name": "本公司", "buyer_name": "客户A",
        "issue_date": "2026-06-19", "sale_order_action": "auto_create",
        "business_date": "2026-06-19",
        "items": [{"product_id": 1, "quantity": 50, "unit_price": "150.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    sale_id = _extract_related_order_id(response.json())
    # 验证：销售发生时未收款（权责发生制）
    sale_detail = client.get(f"/api/sales/{sale_id}", headers={"X-Account-ID": "1"})
    assert sale_detail.json()["payment_status"] == "unpaid"


# ═══════════════════════════════════════════════════════════
# Behavior 8: 销售收款（High）
# ═══════════════════════════════════════════════════════════

def test_receive_sale(client):
    """销售收款时，创建收款记录、银行流水，更新销售单状态"""
    # 先通过期初余额创建银行账户（余额=50000）
    _setup_opening_balance(client, 50000)
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account_id = bank_list.json()["items"][0]["id"]

    # 创建供应商
    client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": "供应商Y",
        "contact": "供应商联系人2",
        "phone": "13100131000"
    }, headers={"X-Account-ID": "1"})

    # 创建客户
    client.post("/api/customers", json={"confirm_duplicate_name": False,
        "name": "客户B",
        "contact": "钱七",
        "phone": "13500135000"
    }, headers={"X-Account-ID": "1"})

    # 创建商品
    client.post("/api/products", json={
        "unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "商品E", "sku": "ACC-PROD-E",
        "category": "类别E",
        "purchase_price": 80,
        "sale_price": 120
    }, headers={"X-Account-ID": "1"})

    # 先采购入库（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
    # 不含税合计 = 200 * 80 = 16000
    client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-IN-ACCRUAL-RECV1",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "16000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "供应商Y", "seller_name": "供应商Y", "buyer_name": "本公司",
        "issue_date": "2026-06-18", "purchase_order_action": "auto_create",
        "business_date": "2026-06-18",
        "payment_method": "company",
        "items": [{"product_id": 1, "quantity": 200, "unit_price": "80.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})

    # 创建销售单（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
    # 不含税合计 = 100 * 120 = 12000
    sale_resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-OUT-ACCRUAL-RECV1",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "12000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "客户B", "seller_name": "本公司", "buyer_name": "客户B",
        "issue_date": "2026-06-19", "sale_order_action": "auto_create",
        "business_date": "2026-06-19",
        "items": [{"product_id": 1, "quantity": 100, "unit_price": "120.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})

    assert sale_resp.status_code == 200
    sale_id = _extract_related_order_id(sale_resp.json())

    # 销售收款
    receipt_resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": 12000,
        "receipt_method": "company",
        "receipt_date": "2026-06-20",
        "bank_account_id": bank_account_id,
        "description": "收取销售款"
    }, headers={"X-Account-ID": "1"})

    assert receipt_resp.status_code == 200

    # 验证：银行账户余额已增加
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account = bank_list.json()["items"][0]
    assert bank_account["balance"] == "62000.00"  # 50000 + 12000


def test_receive_sale_with_bank_reverses_to_same_bank(client):
    """收款落到指定的本账本银行账户，红冲必须退回同一银行。"""
    _setup_opening_balance(client, 50000)
    bank_id = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()["items"][0]["id"]

    client.post("/api/suppliers", json={"confirm_duplicate_name": False, "name": "默认银行供应商"}, headers={"X-Account-ID": "1"})
    client.post("/api/customers", json={"confirm_duplicate_name": False, "name": "默认银行客户"}, headers={"X-Account-ID": "1"})
    product = client.post("/api/products", json={
        "unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "默认银行商品", "sku": "ACC-DEFAULT-BANK", "purchase_price": 80, "sale_price": 100,
    }, headers={"X-Account-ID": "1"})
    product_id = get_entity_id(product.json())

    purchase = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-IN-DEFAULT-BANK", "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "16000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "默认银行供应商", "seller_name": "默认银行供应商", "buyer_name": "本公司",
        "issue_date": "2026-06-18", "purchase_order_action": "auto_create",
        "business_date": "2026-06-18",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 200, "unit_price": "80.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})
    assert purchase.status_code == 200

    sale = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-OUT-DEFAULT-BANK", "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "100.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "默认银行客户", "seller_name": "本公司", "buyer_name": "默认银行客户",
        "issue_date": "2026-06-19", "sale_order_action": "auto_create",
        "business_date": "2026-06-19",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})
    assert sale.status_code == 200
    sale_id = _extract_related_order_id(sale.json())

    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale_id, "amount": "100.00", "receipt_date": "2026-06-20T00:00:00",
        "receipt_method": "company", "bank_account_id": bank_id,
        "description": "默认银行收款测试",
    }, headers={"X-Account-ID": "1"})
    assert receipt.status_code == 200
    receipt_id = get_entity_id(receipt.json())
    saved = client.get(f"/api/receipts/{receipt_id}", headers={"X-Account-ID": "1"}).json()
    assert saved["bank_account_id"] == bank_id
    assert saved["bank_transaction_id"] is not None
    assert client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()["items"][0]["balance"] == "50100.00"

    reversed_receipt = client.post(f"/api/receipts/{receipt_id}/reverse", headers={"X-Account-ID": "1"})
    assert reversed_receipt.status_code == 200
    assert client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()["items"][0]["balance"] == "50000.00"


# ═══════════════════════════════════════════════════════════
# Behavior 9: 资产负债表改造（Medium）
# ═══════════════════════════════════════════════════════════

def test_balance_sheet_includes_unpaid_expenses(client):
    """资产负债表应包含未付费用作为应付账款"""
    # 设置期初余额（确保资产负债表平衡）
    client.post("/api/opening-balances", json={
        "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "long_term_borrowings": 0, "paid_in_capital": 0, "force": False,
        "date": "2026-01-01",
        "cash_balance": 0,
        "bank_balance": 100000,
        "accounts_receivable": 0,
        "inventory_value": 0,
        "accounts_payable": 0,
        "tax_payable": 0,
        "retained_earnings": 100000
    }, headers={"X-Account-ID": "1"})

    # 创建银行账户
    client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})

    # 创建费用（未付款）
    client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 10000,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": "6月房租"
    }, headers={"X-Account-ID": "1"})

    # 查询资产负债表
    response = client.get("/api/financial-reports/balance-sheet?date=2026-06-30", headers={"X-Account-ID": "1"})
    assert response.status_code == 200
    data = response.json()

    # 验证：应付账款恰为未付费用（#122 种子精确值）
    assert data["accounts_payable"] == 10000.0


# ═══════════════════════════════════════════════════════════
# Behavior 10: 利润表改造（Medium）
# ═══════════════════════════════════════════════════════════

def test_income_statement_includes_unpaid_expenses(client):
    """利润表应包含未付费用（权责发生制）"""
    # 创建费用（未付款）
    client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "工资",
        "functional_category": "管理费用",
        "amount": 5000,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": "6月工资"
    }, headers={"X-Account-ID": "1"})

    # 查询利润表
    response = client.get("/api/financial-reports/income-statement?start_date=2026-06-01&end_date=2026-06-30", headers={"X-Account-ID": "1"})
    assert response.status_code == 200
    data = response.json()

    # 验证：管理费用恰为未付费用（#122 种子精确值）
    assert data["administrative_expenses"] == 5000.0


# ═══════════════════════════════════════════════════════════
# Behavior 11: 现金流量表改造（Medium）
# ═══════════════════════════════════════════════════════════

def test_cash_flow_statement_from_bank_transactions(client):
    """无正式来源或项目码的手工银行流水只报缺口，不按摘要猜入金额。"""
    # 创建银行账户（balance=0）
    resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})
    ba_id = get_entity_id(resp.json())

    # 录入银行流水（收入）
    client.post("/api/bank-transactions", json={
        "bank_account_id": ba_id,
        "transaction_type": "inflow",
        "amount": 50000,
        "transaction_date": "2026-06-19",
        "description": "销售收款",
        "reference_no": "BANK-REF-004"
    }, headers={"X-Account-ID": "1"})

    # 录入银行流水（支出）
    client.post("/api/bank-transactions", json={
        "bank_account_id": ba_id,
        "transaction_type": "outflow",
        "amount": 30000,
        "transaction_date": "2026-06-20",
        "description": "采购付款",
        "reference_no": "BANK-REF-005"
    }, headers={"X-Account-ID": "1"})

    # 查询现金流量表
    response = client.get("/api/cash-flows/statement?start_date=2026-06-01&end_date=2026-06-30", headers={"X-Account-ID": "1"})
    assert response.status_code == 200
    data = response.json()

    # 摘要“销售收款/采购付款”不是已确认分类，两笔都不得进入金额或来源。
    assert data["operating_activities"]["inflows"] == 0.0
    assert data["operating_activities"]["outflows"] == 0.0
    assert data["net_cash_flow"] == 0.0
    assert len(data["classification_issues"]) == 2
    assert {issue["source_type"] for issue in data["classification_issues"]} == {"bank_entry"}
    assert not any(data["detail_sources"].values())


# ═══════════════════════════════════════════════════════════
# 边界情况测试
# ═══════════════════════════════════════════════════════════

@pytest.mark.parametrize("amount, label", [
    pytest.param(0, "测试0金额", id="zero"),
    pytest.param(-100, "测试负数金额", id="negative"),
])
def test_expense_amount_must_be_positive(client, amount, label):
    """费用金额必须 > 0：0 与负数走同一条 gt=0 约束，都该被拒。"""
    response = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": amount,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": label,
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 422, response.text


def test_payment_exceeds_expense_amount(client):
    """付款金额超过费用金额 → 阻断并提示核实归属"""
    # 通过期初余额创建银行账户
    _setup_opening_balance(client, 100000)
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    ba_id = bank_list.json()["items"][0]["id"]

    # 创建费用
    expense_resp = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 1000,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": "测试费用"
    }, headers={"X-Account-ID": "1"})
    expense_id = expense_resp.json().get("data", expense_resp.json())["id"]

    # 尝试付款金额超过费用金额
    payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": 2000,  # 超过费用金额
        "payment_method": "company",
        "payment_date": "2026-06-20",
        "bank_account_id": ba_id,
        "description": "超额付款"
    }, headers={"X-Account-ID": "1"})

    assert payment_resp.status_code == 422, payment_resp.text
    assert "超过剩余应付" in payment_resp.text, payment_resp.text

    # 超额付款不得落账，银行余额不变
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account = bank_list.json()["items"][0]
    assert bank_account["balance"] == "100000.00"


def test_duplicate_payment(client):
    """重复付款同一笔费用 → 应该被允许（支持多次付款）"""
    # 通过期初余额创建银行账户
    _setup_opening_balance(client, 100000)
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    ba_id = bank_list.json()["items"][0]["id"]

    # 创建费用
    expense_resp = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 1000,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": "测试费用"
    }, headers={"X-Account-ID": "1"})
    expense_id = expense_resp.json().get("data", expense_resp.json())["id"]

    # 尝试使用不存在的银行账户付款
    payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": 500,
        "payment_method": "company",
        "payment_date": "2026-06-20",
        "bank_account_id": ba_id,
        "description": "第一次付款"
    }, headers={"X-Account-ID": "1"})
    assert payment_resp.status_code == 200

    # 第二次付款
    payment2_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": 500,
        "payment_method": "company",
        "payment_date": "2026-06-21",
        "bank_account_id": ba_id,
        "description": "第二次付款"
    }, headers={"X-Account-ID": "1"})
    assert payment2_resp.status_code == 200

    # 验证：银行余额减少的是两次付款的总和
    bank_list = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    bank_account = bank_list.json()["items"][0]
    assert bank_account["balance"] == "99000.00"  # 100000 - 500 - 500


# ═══════════════════════════════════════════════════════════
# 事务回滚测试
# ═══════════════════════════════════════════════════════════

def test_payment_rollback_on_bank_account_not_found(client):
    """付款时银行账户不存在 → 事务回滚，费用状态不变"""
    # 创建费用
    expense_resp = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 1000,
        "expense_date": "2026-06-19",
        "payment_method": "company",
        "description": "测试费用"
    }, headers={"X-Account-ID": "1"})
    expense_id = expense_resp.json().get("data", expense_resp.json())["id"]

    # 尝试使用不存在的银行账户付款
    payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": 1000,
        "payment_method": "company",
        "payment_date": "2026-06-20",
        "bank_account_id": 999,  # 不存在
        "description": "测试不存在的银行账户"
    }, headers={"X-Account-ID": "1"})

    assert payment_resp.status_code == 404

    # 验证：费用状态仍然是 unpaid（事务回滚）
    expense_list = client.get("/api/expenses", headers={"X-Account-ID": "1"})
    expense = expense_list.json()["items"][0]
    assert expense["payment_status"] == "unpaid"


# ═══════════════════════════════════════════════════════════
# 完整业务流程测试
# ═══════════════════════════════════════════════════════════

def test_full_business_flow(client):
    """完整业务流程：期初余额→采购→销售→费用→付款→报表"""
    
    # ── 1. 设置期初余额 ──
    ob = client.post("/api/opening-balances", json={
        "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "long_term_borrowings": 0, "force": False,
        "date": "2026-01-01",
        "cash_balance": 0,
        "bank_balance": 200000,
        "accounts_receivable": 0,
        "inventory_value": 0,
        "accounts_payable": 0,
        "tax_payable": 0,
        "paid_in_capital": 0,
        "retained_earnings": 200000
    }, headers={"X-Account-ID": "1"})

    # ── 2. 创建银行账户（balance 通过期初余额同步） ──
    bank_resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": "6222021234567890123",
    }, headers={"X-Account-ID": "1"})
    assert bank_resp.status_code == 200
    bank_account_id = bank_resp.json()["id"]
    assert ob.status_code == 200
    bound = client.post(f"/api/opening-balances/{get_entity_id(ob.json())}/bind-banks",
                        headers={"X-Account-ID": "1"},
                        json={"bank_items": [{"bank_account_id": bank_account_id, "amount": 200000}]})
    assert bound.status_code == 200, bound.text

    # ── 3. 创建供应商和客户 ──
    supplier_resp = client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": "供应商A",
        "contact": "张三",
        "phone": "13800138000"
    }, headers={"X-Account-ID": "1"})
    assert supplier_resp.status_code == 200
    _supd = supplier_resp.json()
    supplier_id = _supd.get("data", _supd)["id"]

    customer_resp = client.post("/api/customers", json={"confirm_duplicate_name": False,
        "name": "客户A",
        "contact": "李四",
        "phone": "13900139000"
    }, headers={"X-Account-ID": "1"})
    assert customer_resp.status_code == 200
    _custd = customer_resp.json()
    customer_id = _custd.get("data", _custd)["id"]

    # ── 4. 创建商品 ──
    product_resp = client.post("/api/products", json={
        "unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "商品A", "sku": "ACC-FULL-A",
        "category": "电子产品",
        "purchase_price": 100,
        "sale_price": 150
    }, headers={"X-Account-ID": "1"})
    assert product_resp.status_code == 200
    product_id = product_resp.json()["entity_id"]

    # ── 5. 采购入库（未付款）（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）──
    # 不含税合计 = 100 * 100 = 10000
    purchase_resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-IN-ACCRUAL-FULL1",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "10000.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "供应商A", "seller_name": "供应商A", "buyer_name": "本公司",
        "issue_date": "2026-06-10", "purchase_order_action": "auto_create",
        "business_date": "2026-06-10",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 100, "unit_price": "100.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})
    assert purchase_resp.status_code == 200
    purchase_id = _extract_related_order_id(purchase_resp.json())
    # 验证：采购发生时未付款（权责发生制）
    _pur_resp = client.get(f"/api/purchases/{purchase_id}", headers={"X-Account-ID": "1"})
    assert _pur_resp.json()["payment_status"] == "unpaid"

    # ── 6. 采购付款 ──
    purchase_payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": 10000,
        "payment_method": "company",
        "payment_date": "2026-06-15",
        "bank_account_id": bank_account_id,
        "description": "支付采购款"
    }, headers={"X-Account-ID": "1"})
    assert purchase_payment_resp.status_code == 200

    # ── 7. 销售出库（未收款）（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）──
    # 不含税合计 = 50 * 150 = 7500
    sale_resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "INV-OUT-ACCRUAL-FULL1",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "7500.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "客户A", "seller_name": "本公司", "buyer_name": "客户A",
        "issue_date": "2026-06-20", "sale_order_action": "auto_create",
        "business_date": "2026-06-20",
        "items": [{"product_id": product_id, "quantity": 50, "unit_price": "150.00", "tax_rate": "0"}],
    }, headers={"X-Account-ID": "1"})
    assert sale_resp.status_code == 200
    sale_id = _extract_related_order_id(sale_resp.json())
    # 验证：销售发生时未收款（权责发生制）
    _sale_resp = client.get(f"/api/sales/{sale_id}", headers={"X-Account-ID": "1"})
    assert _sale_resp.json()["payment_status"] == "unpaid"

    # ── 8. 销售收款 ──
    sale_receipt_resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": 7500,
        "receipt_method": "company",
        "receipt_date": "2026-06-25",
        "bank_account_id": bank_account_id,
        "description": "收取销售款"
    }, headers={"X-Account-ID": "1"})
    assert sale_receipt_resp.status_code == 200

    # ── 9. 费用发生（未付款）──
    expense_resp = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 5000,
        "expense_date": "2026-06-28",
        "payment_method": "company",
        "description": "6月房租"
    }, headers={"X-Account-ID": "1"})
    assert expense_resp.status_code == 200
    _ed = expense_resp.json()
    _edata = _ed.get("data", _ed)
    expense_id = _edata["id"]
    assert _edata["payment_status"] == "unpaid"

    # ── 10. 费用付款 ──
    expense_payment_resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": expense_id,
        "amount": 5000,
        "payment_method": "company",
        "payment_date": "2026-06-30",
        "bank_account_id": bank_account_id,
        "description": "支付房租"
    }, headers={"X-Account-ID": "1"})
    assert expense_payment_resp.status_code == 200

    # ── 11. 查询资产负债表 ──
    balance_sheet_resp = client.get("/api/financial-reports/balance-sheet?date=2026-06-30", headers={"X-Account-ID": "1"})
    assert balance_sheet_resp.status_code == 200
    balance_sheet = balance_sheet_resp.json()

    # 验证：货币资金 = 200000 - 10000 + 7500 - 5000 = 192500
    assert balance_sheet["monetary_funds"] == 192500.0

    # 验证：应付账款 = 0（采购已付款，费用已付款）
    assert balance_sheet["accounts_payable"] == 0.0

    # ── 12. 查询利润表 ──
    income_resp = client.get("/api/financial-reports/income-statement?start_date=2026-06-01&end_date=2026-06-30", headers={"X-Account-ID": "1"})
    assert income_resp.status_code == 200
    income = income_resp.json()

    # 验证：营业收入 = 50 * 150 = 7500
    assert income["revenue"] == 7500.0

    # 验证：营业成本 = 50 * 100 = 5000
    assert income["cost_of_goods_sold"] == 5000.0

    # 验证：管理费用 = 5000
    assert income["administrative_expenses"] == 5000.0

    # ── 13. 查询现金流量表 ──
    cash_flow_resp = client.get("/api/cash-flows/statement?start_date=2026-06-01&end_date=2026-06-30", headers={"X-Account-ID": "1"})
    assert cash_flow_resp.status_code == 200
    cash_flow = cash_flow_resp.json()

    # 验证：经营活动现金流入（#122 种子精确值：销售收款）
    assert cash_flow["operating_activities"]["inflows"] == 7500.0

    # 验证：经营活动现金流出（#122 种子精确值：采购付款 + 费用付款）
    assert cash_flow["operating_activities"]["outflows"] == 15000.0

    # ── 14. 查询银行余额 ──
    bank_list_resp = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"})
    assert bank_list_resp.status_code == 200
    bank_account = bank_list_resp.json()["items"][0]

    # 验证：银行余额 = 200000 - 10000 + 7500 - 5000 = 192500
    assert bank_account["balance"] == "192500.00"


# ═══════════════════════════════════════════════════════════
# 资产负债表货币资金计算（Architecture Refactor）
# ═══════════════════════════════════════════════════════════

def test_balance_sheet_monetary_funds_with_bank_accounts(client):
    """资产负债表货币资金应包含银行账户余额"""
    # 1. 设置期初余额（银行余额=100000）
    ob = client.post("/api/opening-balances", json={
        "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "long_term_borrowings": 0, "force": False,
        "date": "2026-01-01",
        "cash_balance": 0,
        "bank_balance": 100000,
        "accounts_receivable": 0,
        "inventory_value": 0,
        "accounts_payable": 0,
        "tax_payable": 0,
        "paid_in_capital": 50000,
        "retained_earnings": 50000
    }, headers={"X-Account-ID": "1"})

    # 2. 创建银行账户（balance 通过期初余额同步）
    bank = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "测试银行",
        "account_number": "TEST-001",
    }, headers={"X-Account-ID": "1"})
    assert ob.status_code == bank.status_code == 200
    bound = client.post(f"/api/opening-balances/{get_entity_id(ob.json())}/bind-banks",
                        headers={"X-Account-ID": "1"},
                        json={"bank_items": [{"bank_account_id": get_entity_id(bank.json()), "amount": 100000}]})
    assert bound.status_code == 200, bound.text


    # 3. 查询资产负债表
    response = client.get("/api/financial-reports/balance-sheet?date=2026-06-30", headers={"X-Account-ID": "1"})
    assert response.status_code == 200
    data = response.json()

    # 4. 验证：货币资金 = 银行余额 = 100000
    assert data["monetary_funds"] == 100000.0


def test_balance_sheet_monetary_funds_reflects_payments(client):
    """资产负债表货币资金应反映付款变化"""
    # 1. 设置期初余额（资产=负债+权益：100000 = 0 + 100000）
    ob = client.post("/api/opening-balances", json={
        "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "long_term_borrowings": 0, "force": False,
        "date": "2026-01-01",
        "cash_balance": 0,
        "bank_balance": 100000,
        "accounts_receivable": 0,
        "inventory_value": 0,
        "accounts_payable": 0,
        "tax_payable": 0,
        "paid_in_capital": 50000,
        "retained_earnings": 50000
    }, headers={"X-Account-ID": "1"})

    # 2. 创建银行账户（balance 通过期初余额同步）──
    bank = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "测试银行",
        "account_number": "TEST-001",
    }, headers={"X-Account-ID": "1"})
    assert ob.status_code == bank.status_code == 200
    bound = client.post(f"/api/opening-balances/{get_entity_id(ob.json())}/bind-banks",
                        headers={"X-Account-ID": "1"},
                        json={"bank_items": [{"bank_account_id": get_entity_id(bank.json()), "amount": 100000}]})
    assert bound.status_code == 200, bound.text


    # 3. 创建费用（已付款，从银行扣款）
    client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "房租",
        "functional_category": "管理费用",
        "amount": 20000,
        "expense_date": "2026-03-01",
        "payment_method": "company",
        "description": "测试费用"
    }, headers={"X-Account-ID": "1"})

    # 4. 费用付款（从银行扣款）
    client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense",
        "related_entity_type": "expense",
        "related_entity_id": 1,
        "amount": 20000,
        "payment_method": "company",
        "payment_date": "2026-03-01",
        "bank_account_id": 1
    }, headers={"X-Account-ID": "1"})

    # 5. 查询资产负债表
    response = client.get("/api/financial-reports/balance-sheet?date=2026-06-30", headers={"X-Account-ID": "1"})
    assert response.status_code == 200
    data = response.json()

    # 6. 验证：货币资金 = 100000 - 20000 = 80000
    assert data["monetary_funds"] == 80000.0


# ═══════════════════════════════════════════════════════════
# Behavior 2: 禁止直接编辑余额（Architecture Refactor）
# ═══════════════════════════════════════════════════════════

def test_bank_account_balance_cannot_be_edited_directly(client):
    """银行账户余额不能通过 PUT 接口直接修改"""
    # 1. 创建银行账户（余额=0）
    resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "测试银行",
        "account_number": "TEST-001",
    }, headers={"X-Account-ID": "1"})
    ba_id = get_entity_id(resp.json())

    # 2. 尝试直接修改余额
    response = client.put(f"/api/bank-accounts/{ba_id}", json={
        "balance": 999999
    }, headers={"X-Account-ID": "1"})

    # 3. 验证：余额没有被修改（忽略 balance 字段）
    assert response.status_code == 200
    accounts = client.get("/api/bank-accounts", headers={"X-Account-ID": "1"}).json()
    account = accounts["items"][0]
    assert account["balance"] == "0.00"  # 余额不变（初始=0）
