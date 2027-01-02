"""E 工资个税偏差修复测试

验证业务因果链 E:发放工资时借2211(应发)、贷1002(实发)、贷222108(代扣个税)

测试覆盖:
1. 科目 222108 已注册到 CHART_OF_ACCOUNTS
2. Payment 模型有 withholding_tax_amount_l1 字段
3. PaymentCreate schema 有 withholding_tax_amount 字段
4. _build_payment 凭证生成:
   - withholding_tax=0 → 2 行(向后兼容)
   - withholding_tax>0 → 3 行(借2211总额/贷1002实发/贷222108代扣)
5. API 集成:计提工资 + 发放工资(带代扣) → 凭证正确
6. 校验:非工资场景传 withholding_tax_amount → VALIDATION_ERROR
7. 冲红:反向凭证正确冲回 222108
8. 资产负债表:222108 纳入 tax_payable

运行:python -m pytest tests/transaction/test_salary_iit_withholding.py -v
"""
import sys
import pytest
from decimal import Decimal
from pathlib import Path

# 把 backend 加入 sys.path
BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


# ═══════════════════════════════════════════════════════════════
# 一、基础结构验证(不需 db)
# ═══════════════════════════════════════════════════════════════

class TestIITAccountStructure:
    """验证 222108 科目和 Payment 字段结构"""

    def test_222108科目已注册且名称类型正确(self):
        """222108 应交个人所得税：存在 + 名称含「个人所得税」+ 类型是负债。

        三条读同一份 CHART_OF_ACCOUNTS 的同一行，合并后一次遍历全断言。
        """
        from finance_integration import CHART_OF_ACCOUNTS

        rows = {code: (name, atype) for code, name, atype in CHART_OF_ACCOUNTS}
        assert "222108" in rows, "CHART_OF_ACCOUNTS 缺少 222108 应交个人所得税"
        name, atype = rows["222108"]
        assert "个人所得税" in name, f"222108 名称应为应交个人所得税,实际 {name}"
        assert atype == "liability", f"222108 类型应为 liability,实际 {atype}"

    def test_Payment模型有withholding字段(self):
        from models import Payment
        col = Payment.__table__.columns.get("withholding_tax_amount_l1")
        assert col is not None, "Payment 模型缺少 withholding_tax_amount_l1 字段"
        # 层级唯一真相是字段名后缀（#204）：列元数据里的 info["tier"] 副本已删除
        assert col.key.endswith("_l1"), "withholding_tax_amount 的层级后缀应为 _l1"
        assert col.comment.startswith("[L1-"), "列注释应带与后缀一致的层级前缀"
        assert col.info.get("source") == "external"

    def test_PaymentCreate有withholding字段(self):
        from schemas.payment import PaymentCreate
        schema = PaymentCreate.model_json_schema()
        assert "withholding_tax_amount" in schema["properties"], \
            "PaymentCreate schema 缺少 withholding_tax_amount 字段"

    def test_PaymentOut有withholding字段(self):
        from schemas.payment import PaymentOut
        # PaymentOut 用 validation_alias="withholding_tax_amount_l1",
        # JSON schema 会用 alias 名,直接检查模型字段
        assert "withholding_tax_amount" in PaymentOut.model_fields, \
            "PaymentOut 缺少 withholding_tax_amount 字段"


# ═══════════════════════════════════════════════════════════════
# 二、_build_payment 凭证生成单元测试
# ═══════════════════════════════════════════════════════════════

class TestBuildPaymentIIT:
    """_build_payment 函数凭证生成测试"""

    def test_无代扣个税生成2行凭证(self):
        """withholding_tax=0 → 2 行(借应付/贷银行),向后兼容"""
        from services.journal_layout import JournalLayoutBuilder
        engine = JournalLayoutBuilder.__new__(JournalLayoutBuilder)

        source = {
            "amount": Decimal("10000"),
            "debit_account_code": "2211",
            "payment_method": "company",
            "bank_account_id": 1,
        }
        lines, move_type, opts = engine._build_payment(source)

        assert len(lines) == 2
        assert lines[0]["account_code"] == "2211"
        assert lines[0]["debit"] == Decimal("10000")
        assert lines[1]["account_code"] == "1002"
        assert lines[1]["credit"] == Decimal("10000")

    def test_有代扣个税生成3行凭证(self):
        """withholding_tax>0 → 3 行(借2211应发/贷1002实发/贷222108代扣)"""
        from services.journal_layout import JournalLayoutBuilder
        engine = JournalLayoutBuilder.__new__(JournalLayoutBuilder)

        source = {
            "amount": Decimal("25000"),          # 实发
            "withholding_tax_amount": Decimal("5000"),  # 代扣
            "debit_account_code": "2211",
            "payment_method": "company",
            "bank_account_id": 1,
        }
        lines, move_type, opts = engine._build_payment(source)

        assert len(lines) == 3, f"应有 3 行凭证,实际 {len(lines)} 行"

        # 借方:2211 应付职工薪酬(应发 = 实发 + 代扣 = 30000)
        assert lines[0]["account_code"] == "2211"
        assert lines[0]["debit"] == Decimal("30000"), \
            f"借2211应为应发 30000,实际 {lines[0]['debit']}"

        # 贷方1:1002 银行存款(实发 = 25000)
        assert lines[1]["account_code"] == "1002"
        assert lines[1]["credit"] == Decimal("25000"), \
            f"贷1002应为实发 25000,实际 {lines[1]['credit']}"

        # 贷方2:222108 应交个人所得税(代扣 = 5000)
        assert lines[2]["account_code"] == "222108"
        assert lines[2]["credit"] == Decimal("5000"), \
            f"贷222108应为代扣 5000,实际 {lines[2]['credit']}"

    def test_三行凭证借贷平衡(self):
        """3 行凭证:借方总额 == 贷方总额"""
        from services.journal_layout import JournalLayoutBuilder
        engine = JournalLayoutBuilder.__new__(JournalLayoutBuilder)

        source = {
            "amount": Decimal("25000"),
            "withholding_tax_amount": Decimal("5000"),
            "debit_account_code": "2211",
            "payment_method": "company",
            "bank_account_id": 1,
        }
        lines, _, _ = engine._build_payment(source)

        total_debit = sum(l["debit"] for l in lines)
        total_credit = sum(l["credit"] for l in lines)
        assert total_debit == total_credit, \
            f"借贷不平:借方 {total_debit} ≠ 贷方 {total_credit}"

    def test_无银行账户用1001现金科目(self):
        """bank_account_id=None → 贷方用 1001 库存现金"""
        from services.journal_layout import JournalLayoutBuilder
        engine = JournalLayoutBuilder.__new__(JournalLayoutBuilder)

        source = {
            "amount": Decimal("25000"),
            "withholding_tax_amount": Decimal("5000"),
            "debit_account_code": "2211",
            "payment_method": "company",
            "bank_account_id": None,
        }
        lines, _, _ = engine._build_payment(source)

        assert lines[1]["account_code"] == "1001", \
            f"无银行账户时应贷 1001,实际 {lines[1]['account_code']}"

    def test_代扣科目固定为应交个人所得税(self):
        """代扣税种由 schema 唯一限定为个税，科目是凭证模板固定值，不由入参改写"""
        from services.journal_layout import JournalLayoutBuilder
        engine = JournalLayoutBuilder.__new__(JournalLayoutBuilder)

        source = {
            "amount": Decimal("25000"),
            "withholding_tax_amount": Decimal("5000"),
            "debit_account_code": "2211",
            "payment_method": "company",
            "bank_account_id": 1,
            # 该键即使被传进来也不生效：代扣科目不是可配置项
            "withholding_tax_account_code": "2241",
        }
        lines, _, _ = engine._build_payment(source)

        assert lines[2]["account_code"] == "222108", \
            f"代扣科目应固定为 222108,实际 {lines[2]['account_code']}"


# ═══════════════════════════════════════════════════════════════
# 三、API 集成测试(需 db + client)
# ═══════════════════════════════════════════════════════════════

@pytest.fixture(scope="module")
def db():
    # Independent connection for result assertions only; real HTTP uses the
    # production guarded engine on this same private, newly created file.
    from test_support.db_builder import make_temp_file_db

    _engine, sessions, cleanup = make_temp_file_db("salary_iit_")
    session = sessions()
    try:
        yield session
    finally:
        session.close()
        cleanup()


@pytest.fixture(scope="module", autouse=True)
def _bind_global_session(db):
    import database
    from sqlalchemy.orm import sessionmaker

    original_engine, original_sessions = database._engine, database.SessionLocal
    guarded = database._make_engine(str(db.get_bind().url))
    database._engine = guarded
    database.SessionLocal = sessionmaker(bind=guarded, class_=database.SecureSession, autoflush=False)
    try:
        database.init_db()
        yield
    finally:
        database.SessionLocal = original_sessions
        database._engine = original_engine
        guarded.dispose()


@pytest.fixture(scope="module")
def client(db, _bind_global_session):
    import database
    from main import app
    from test_support.http_client import IsolatedTestClient

    previous = app.dependency_overrides.get(database.get_db)

    def real_session():
        with database.SessionLocal() as session:
            yield session

    app.dependency_overrides[database.get_db] = real_session
    try:
        with IsolatedTestClient(app, token_provider=False) as c:
            yield c
    finally:
        if previous is None:
            app.dependency_overrides.pop(database.get_db, None)
        else:
            app.dependency_overrides[database.get_db] = previous


@pytest.fixture(scope="module")
def bootstrap_db(db, client):
    from helpers import get_entity_id
    from models import Account, BankAccount
    from models_finance import Ledger

    # No automatic GL creation through get_or_create_ledger_id. The public
    # empty-workspace initialization and actual login establish the source.
    initialized = client.post("/api/bootstrap/init", json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert initialized.status_code == 200, initialized.json().get("error")
    credentials = initialized.json()
    assert credentials["account_id"] == 1
    logged_in = client.post("/api/auth/login", json={
        "username": credentials["username"], "password": credentials["initial_password"],
    })
    assert logged_in.status_code == 200, logged_in.json().get("error")
    client.headers["Authorization"] = "Bearer " + logged_in.json()["access_token"]
    listed = client.get("/api/accounts")
    assert listed.status_code == 200, listed.text
    book, = listed.json()
    assert book["id"] == 1 and book["lifecycle_state"] == "active"
    assert db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).count() == 1
    assert db.get(Account, book["id"]).ledger_uid == book["ledger_uid"]
    client.headers.update({
        **HEADERS, "X-Ledger-UID": book["ledger_uid"],
        "X-Ledger-Revision": str(book["lifecycle_revision"]),
    })

    # The original test starts with 1,000,000 in the bank. Record that actual
    # opening balance and its bank allocation, not a cache-only injected balance.
    bank = client.post("/api/bank-accounts", json={
        "bank_name": "合成工资测试银行", "account_number": "6228", "balance": 0,
    })
    assert bank.status_code == 200, bank.text
    bank_id = get_entity_id(bank.json())
    assert bank_id == 1
    opening = client.post("/api/opening-balances", json={
        "date": "2026-01-01", "force": False, "cash_balance": 0,
        "bank_balance": "1000000.00", "accounts_receivable": 0,
        "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "paid_in_capital": "1000000.00", "retained_earnings": 0,
        "bank_items": [{"bank_account_id": bank_id, "amount": "1000000.00"}],
    })
    assert opening.status_code == 200, opening.text
    db.expire_all()
    assert db.get(BankAccount, bank_id).balance_l4 == Decimal("1000000.00")


def _record_salary(client, *, gross, net, withheld, expense_date, pay_date, description):
    from helpers import get_entity_id

    expense = client.post("/api/expenses", headers=HEADERS, json={
        "payment_method": "company", "payment_status": "unpaid", "category": "工资",
        "functional_category": "管理费用", "amount": gross,
        "expense_date": expense_date, "description": description,
    })
    assert expense.status_code == 200, expense.text
    expense_id = get_entity_id(expense.json())
    payment = client.post("/api/payments", headers=HEADERS, json={
        "payment_type": "salary", "related_entity_type": "expense",
        "related_entity_id": expense_id, "amount": net, "withholding_tax_amount": withheld,
        "payment_method": "company", "payment_date": pay_date,
        "bank_account_id": 1, "description": description,
    })
    assert payment.status_code == 200, payment.text
    return expense_id, get_entity_id(payment.json())


def _balance_sheet(client, date):
    response = client.get("/api/financial-reports/balance-sheet", params={"date": date}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _business_snapshot(db):
    """Independent physical business and journal rows; rejected payment must change none."""
    from models import BankAccount, BankTransaction, Expense, OperationLog, Payment
    from models_finance import AccountMove, AccountMoveLine, LedgerAccountBalance

    tables = (Expense, Payment, BankTransaction, BankAccount, AccountMove,
              AccountMoveLine, LedgerAccountBalance, OperationLog)
    with db.get_bind().connect() as conn:
        return tuple((model.__tablename__, tuple(tuple(row) for row in conn.execute(
            model.__table__.select().order_by(*model.__table__.primary_key.columns))))
            for model in tables)


class TestSalaryIITAPI:
    """工资个税 API 集成测试"""

    def test_计提工资_发放工资带代扣_凭证正确(self, client, bootstrap_db):
        """完整流程:计提工资(费用) → 发放工资(付款,带代扣个税) → 验证返回"""
        # 1. 计提工资(应发 30000)
        resp = client.post("/api/expenses", json={
            "payment_method": 'company', "payment_status": 'unpaid',
            "category": "工资",
            "amount": 30000,
            "expense_date": "2026-06-30",
            "functional_category": "管理费用",
            "description": "6月工资",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"计提工资失败: {resp.text}"
        expense_id = resp.json()["data"]["id"]

        # 2. 发放工资(实发 25000,代扣 5000)
        resp = client.post("/api/payments", json={
            "payment_method": 'company',
            "payment_type": "salary",
            "related_entity_type": "expense",
            "related_entity_id": expense_id,
            "amount": 25000,
            "withholding_tax_amount": 5000,
            "payment_date": "2026-06-30T10:00:00",
            "bank_account_id": 1,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"发放工资失败: {resp.text}"
        payment_data = resp.json()["data"]
        # PaymentOut 用 validation_alias,序列化时字段名是 withholding_tax_amount
        # 但因为 populate_by_name=True + validation_alias,输出键可能是 alias 名
        wht = payment_data.get("withholding_tax_amount") or payment_data.get("withholding_tax_amount_l1", 0)
        assert Decimal(str(wht)) == 5000.0, f"代扣个税应为 5000,实际 {wht}"

    def test_非工资场景传代扣个税报错(self, client, db, bootstrap_db):
        """payment_type=expense + withholding_tax_amount>0 → 422 VALIDATION_ERROR"""
        # 先建一个非工资费用
        resp = client.post("/api/expenses", json={
            "payment_method": 'company', "payment_status": 'unpaid',
            "category": "房租",
            "amount": 5000,
            "expense_date": "2026-06-15",
            "functional_category": "管理费用",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        expense_id = resp.json()["data"]["id"]
        before = _business_snapshot(db)

        # 付款时传 withholding_tax_amount 但 payment_type=expense
        resp = client.post("/api/payments", json={
            "payment_method": 'company',
            "payment_type": "expense",
            "related_entity_type": "expense",
            "related_entity_id": expense_id,
            "amount": 5000,
            "withholding_tax_amount": 500,  # 非工资场景不应传
            "payment_date": "2026-06-15T10:00:00",
            "bank_account_id": 1,
        }, headers=HEADERS)
        # VALIDATION_ERROR HTTP 状态码 = 422
        assert resp.status_code == 422, f"应拒绝非工资场景的代扣,实际 {resp.status_code}: {resp.text}"
        assert "withholding_tax_amount" in resp.text or "salary" in resp.text
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
        assert _business_snapshot(db) == before

    def test_工资无代扣向后兼容(self, client, db, bootstrap_db):
        """payment_type=salary + withholding_tax_amount=0(默认) → 2 行凭证,向后兼容"""
        # 计提工资
        resp = client.post("/api/expenses", json={
            "payment_method": 'company', "payment_status": 'unpaid',
            "category": "工资",
            "amount": 10000,
            "expense_date": "2026-07-15",
            "functional_category": "管理费用",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        expense_id = resp.json()["data"]["id"]

        # 发放工资(无代扣)
        resp = client.post("/api/payments", json={
            "payment_method": 'company', "withholding_tax_amount": 0,
            "payment_type": "salary",
            "related_entity_type": "expense",
            "related_entity_id": expense_id,
            "amount": 10000,
            "payment_date": "2026-07-15T10:00:00",
            "bank_account_id": 1,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"无代扣发放工资失败: {resp.text}"
        assert Decimal(str(resp.json()["data"]["withholding_tax_amount"])) == 0.0
        from models_finance import AccountMove, AccountMoveLine, LedgerAccount
        db.expire_all()
        move = db.query(AccountMove).filter_by(
            source_type="payment", source_id=resp.json()["entity_id"], is_reversal=False).one()
        rows = db.query(AccountMoveLine, LedgerAccount.code).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(AccountMoveLine.move_id == move.id).all()
        assert len(rows) == 2
        assert {code: (line.debit_l2, line.credit_l2) for line, code in rows} == {
            "2211": (Decimal("10000"), Decimal("0")),
            "1002": (Decimal("0"), Decimal("10000")),
        }



# ═══════════════════════════════════════════════════════════════
# 四、凭证验证(直接查 db)
# ═══════════════════════════════════════════════════════════════

class TestSalaryIITJournalEntries:
    """直接查 db 验证凭证行"""

    def test_发放工资带代扣_凭证三行正确(self, client, db, bootstrap_db):
        """验证真实计提+发放后，2211 借方30000、222108贷方5000、银行减少25000。"""
        from models import Account, BankAccount, Expense, Payment
        from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount

        db.expire_all()
        bank_before = db.get(BankAccount, 1).balance_l4
        bs_before = _balance_sheet(client, "2026-07-02")
        account = db.get(Account, 1)
        ledger_id = db.query(Ledger).filter_by(account_uid=account.ledger_uid).one().id
        expense_id, payment_id = _record_salary(
            client, gross="30000", net="25000", withheld="5000",
            expense_date="2026-07-01", pay_date="2026-07-02", description="IIT合成工资",
        )
        db.expire_all()
        expense, payment = db.get(Expense, expense_id), db.get(Payment, payment_id)
        assert expense.account_id == payment.account_id == 1
        assert payment.settled_entity_type == "expense" and payment.settled_entity_id == expense.id
        assert payment.amount_l1 == Decimal("25000") and payment.withholding_tax_amount_l1 == Decimal("5000")
        assert db.get(BankAccount, 1).balance_l4 == bank_before - Decimal("25000")

        # 3. 验证凭证行
        # 查付款凭证的行
        move = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == "payment",
            AccountMove.source_id == payment.id,
            AccountMove.is_reversal == False,
        ).first()
        assert move is not None, "付款凭证未生成"

        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == move.id).all()
        assert len(lines) == 3, f"付款凭证应有 3 行,实际 {len(lines)} 行"

        # 按科目分组验证
        line_map = {}
        for l in lines:
            la = db.query(LedgerAccount).filter(LedgerAccount.id == l.ledger_account_id).first()
            line_map[la.code] = (l.debit_l2 or Decimal("0"), l.credit_l2 or Decimal("0"))

        # 2211 借方 30000(应发)
        assert "2211" in line_map, f"凭证缺少 2211 行,已有: {list(line_map.keys())}"
        assert line_map["2211"][0] == Decimal("30000"), \
            f"2211 借方应为 30000,实际 {line_map['2211'][0]}"

        # 1002 贷方 25000(实发)
        assert "1002" in line_map, f"凭证缺少 1002 行,已有: {list(line_map.keys())}"
        assert line_map["1002"][1] == Decimal("25000"), \
            f"1002 贷方应为 25000,实际 {line_map['1002'][1]}"

        # 222108 贷方 5000(代扣)
        assert "222108" in line_map, f"凭证缺少 222108 行,已有: {list(line_map.keys())}"
        assert line_map["222108"][1] == Decimal("5000"), \
            f"222108 贷方应为 5000,实际 {line_map['222108'][1]}"

        # 4. 验证 222108 有贷方余额(代扣负债),且被纳入 tax_payable
        # 注意:API 测试可能也在同一 db 创建了 IIT,所以用 >= 而非 ==
        bs = _balance_sheet(client, "2026-07-02")
        assert Decimal(str(bs["personal_income_tax_liability"])) == Decimal(str(bs_before["personal_income_tax_liability"])) + Decimal("5000")
        assert Decimal(str(bs["tax_payable"])) == Decimal(str(bs_before["tax_payable"])) + Decimal("5000")
        assert Decimal(str(bs["personal_income_tax_liability"])) >= 5000.0, \
            f"BS 222108 余额应 >= 5000(本次代扣),实际 {bs['personal_income_tax_liability']}"
        # tax_payable 应包含 222108
        assert Decimal(str(bs["tax_payable"])) >= 5000.0, \
            f"tax_payable 应包含 222108 的 5000,实际 {bs['tax_payable']}"


# ═══════════════════════════════════════════════════════════════
# 五、冲红测试
# ═══════════════════════════════════════════════════════════════

class TestSalaryIITReversal:
    """冲红工资付款应正确冲回 222108"""

    def test_冲红工资付款_222108被冲回(self, client, db, bootstrap_db):
        from models import BankAccount, Expense, Payment
        from models_finance import AccountMove, AccountMoveLine, LedgerAccount

        db.expire_all()
        bank_before = db.get(BankAccount, 1).balance_l4
        bs_before = _balance_sheet(client, "2026-08-02")
        expense_id, payment_id = _record_salary(
            client, gross="20000", net="16000", withheld="4000",
            expense_date="2026-08-01", pay_date="2026-08-02", description="冲红合成工资",
        )
        db.expire_all()
        payment = db.get(Payment, payment_id)
        assert db.get(Expense, expense_id).account_id == payment.account_id == 1
        original = db.query(AccountMove).filter_by(
            source_type="payment", source_id=payment.id, is_reversal=False).one()
        actual_paid = _balance_sheet(client, "2026-08-02")
        assert Decimal(str(actual_paid["personal_income_tax_liability"])) == Decimal(str(bs_before["personal_income_tax_liability"])) + Decimal("4000")
        assert db.get(BankAccount, 1).balance_l4 == bank_before - Decimal("16000")

        # Official reversal entry: do not use reverse_single_payment to bypass
        # its command confirmation, source and cash guards.
        reversal = client.post(f"/api/payments/{payment.id}/reverse", headers=HEADERS)
        assert reversal.status_code == 200, reversal.text
        db.expire_all()
        assert db.get(BankAccount, 1).balance_l4 == bank_before
        actual_reversed = _balance_sheet(client, "2026-08-02")
        assert Decimal(str(actual_reversed["personal_income_tax_liability"])) == Decimal(str(bs_before["personal_income_tax_liability"]))

        # 3. 验证冲红凭证有 222108 借方 4000
        rev_move = db.query(AccountMove).filter(
            AccountMove.ledger_id == original.ledger_id,
            AccountMove.reversed_entry_id == original.id,
            AccountMove.is_reversal == True,
        ).first()
        assert rev_move is not None, "冲红凭证未生成"

        rev_lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == rev_move.id).all()
        assert len(rev_lines) == 3, f"冲红凭证应有 3 行,实际 {len(rev_lines)} 行"

        # 验证 222108 有借方 4000(冲回代扣负债)
        for rl in rev_lines:
            la = db.query(LedgerAccount).filter(LedgerAccount.id == rl.ledger_account_id).first()
            if la.code == "222108":
                assert rl.debit_l2 == Decimal("4000"), \
                    f"冲红 222108 借方应为 4000,实际 {rl.debit_l2}"
                return
        pytest.fail("冲红凭证缺少 222108 行")
