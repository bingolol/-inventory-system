"""无票固定资产（直接路由）应付结算与个人垫付明细回归。

场景来自真实业务：显示器 600 元无票采购，暂估启用 2026-04-30，
实际个人支付 2026-04-04（早于启用日），随后通过正式付款接口登记个人垫付。
直接路由凭证 source_type=fixed_asset，与采购/收件路径的
fixed_asset_purchase 并存，应付定位与核销必须兼容两种来源。
"""
from decimal import Decimal

from helpers import get_entity_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers(operator="user", account_id=1)


def _seed_bank(client, balance="2000.00"):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构资产垫付银行", "account_number": "6222600000000430",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        "date": "2026-01-01", "bank_balance": balance, "paid_in_capital": balance,
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _create_asset(client, **overrides):
    payload = {
        "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用',
        "asset_code": "FA-ADV-1", "name": "虚构显示器", "category": "电子设备",
        "original_value": "600.00", "salvage_rate": "0.05", "useful_life": 36,
        "start_date": "2026-04-30", "tax_rate": "0", "payment_method": "company",
    }
    payload.update(overrides)
    response = client.post("/api/fixed-assets", json=payload, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _pay_fixed_asset(client, asset_id, amount, *, method="private_advance",
                     advancer="虚构垫付人", payment_date="2026-04-04",
                     bank_id=None, description="个人垫付显示器款"):
    payload = {
        "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "fixed_asset",
        "related_entity_id": asset_id, "amount": amount,
        "payment_method": method, "payment_date": payment_date,
        "description": description,
    }
    if method == "private_advance":
        payload["advancer_name"] = advancer
    elif bank_id is not None:
        payload["bank_account_id"] = bank_id
    return client.post("/api/payments", json=payload, headers=H)


def _balance_sheet(client, date):
    response = client.get(
        f"/api/financial-reports/balance-sheet?date={date}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _source_lines(db, source_type, source_id):
    return db.query(AccountMoveLine, LedgerAccount).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,
    ).all()


def _advance_details(db, settled_type, settled_id):
    from models import PersonalAdvance
    return db.query(PersonalAdvance).filter(
        PersonalAdvance.account_id == 1,
        PersonalAdvance.settled_entity_type == settled_type,
        PersonalAdvance.settled_entity_id == settled_id,
    ).all()


def test_no_invoice_asset_settled_by_earlier_personal_payment(client, db):
    """公司应付建卡 + 个人垫付付款（日期早于暂估启用）应结算该资产应付。"""
    bank_id = _seed_bank(client)
    asset_id = _create_asset(client)

    response = _pay_fixed_asset(client, asset_id, "600.00")
    assert response.status_code == 200, response.text
    payment_id = response.json()["entity_id"]

    # 付款凭证：借 2202 / 贷 2241，且 2202 行往来与资产应付一致
    payment_lines = _source_lines(db, "payment", payment_id)
    debit_2202 = [(line, acc) for line, acc in payment_lines
                  if acc.code == "2202" and line.debit_l2 > 0]
    credit_2241 = [(line, acc) for line, acc in payment_lines
                   if acc.code == "2241" and line.credit_l2 > 0]
    assert len(debit_2202) == 1
    assert len(credit_2241) == 1
    assert Decimal(str(debit_2202[0][0].debit_l2)) == Decimal("600.00")

    # 资产应付贷方行存在（fixed_asset 或 fixed_asset_purchase 来源均可）
    payable = [(line, acc) for line, acc in _source_lines(db, "fixed_asset", asset_id)
               if acc.code == "2202" and line.credit_l2 > 0]
    assert len(payable) == 1
    # 双方按同资产往来核销结清
    assert payable[0][0].reconciled is True
    assert debit_2202[0][0].reconciled is True
    assert Decimal(str(payable[0][0].amount_residual_l2)) == Decimal("0")

    # 付款流程同步生成挂付款单的垫付明细
    details = _advance_details(db, "payment", payment_id)
    assert len(details) == 1
    assert Decimal(str(details[0].amount)) == Decimal("600.00")

    # 垫付明细偿还后 2241 结清
    repay = client.post(f"/api/personal-advances/{details[0].id}/repay", json={
        "amount": "600.00", "repayment_date": "2026-05-01",
        "bank_account_id": bank_id, "description": "归还垫付款",
    }, headers=H)
    assert repay.status_code == 200, repay.text
    assert Decimal(str(_balance_sheet(client, "2026-05-05")["other_payable"])) == Decimal("0")


def test_payment_date_before_activation_reflected_in_cutoff_reports(client, db):
    """付款(04-04)早于暂估启用(04-30)：截止 04-15 垫付负债在册，启用日负债对平。"""
    bank_id = _seed_bank(client)
    asset_id = _create_asset(client)
    response = _pay_fixed_asset(client, asset_id, "600.00")
    assert response.status_code == 200, response.text

    mid = _balance_sheet(client, "2026-04-15")
    assert Decimal(str(mid["other_payable"])) == Decimal("600.00")

    full = _balance_sheet(client, "2026-04-30")
    assert Decimal(str(full["other_payable"])) == Decimal("600.00")
    assert Decimal(str(full["accounts_payable"])) == Decimal("0")


def test_private_advance_asset_creates_advance_detail(client, db):
    """直接建卡选个人垫付：贷 2241 凭证之外必须同步生成垫付明细，且不重复过账。"""
    bank_id = _seed_bank(client)
    asset_id = _create_asset(client, payment_method="private_advance",
                             advancer_name="虚构垫付人")

    details = _advance_details(db, "fixed_asset", asset_id)
    assert len(details) == 1
    detail = details[0]
    assert detail.advancer_name == "虚构垫付人"
    assert Decimal(str(detail.amount)) == Decimal("600.00")
    assert detail.debit_account_code == "1601"
    assert detail.repayment_status == "unpaid"

    # 明细不单独过账：2241 负债由资产凭证承载，防止重复挂账
    own_moves = db.query(AccountMove).filter(
        AccountMove.source_type == "personal_advance",
        AccountMove.source_id == detail.id,
    ).all()
    assert own_moves == []

    credit_2241 = [(line, acc) for line, acc in _source_lines(db, "fixed_asset", asset_id)
                   if acc.code == "2241" and line.credit_l2 > 0]
    assert len(credit_2241) == 1

    # 走垫付明细偿还
    repay = client.post(f"/api/personal-advances/{detail.id}/repay", json={
        "amount": "600.00", "repayment_date": "2026-05-01",
        "bank_account_id": bank_id,
    }, headers=H)
    assert repay.status_code == 200, repay.text
    assert Decimal(str(_balance_sheet(client, "2026-05-05")["other_payable"])) == Decimal("0")


def test_fixed_asset_payment_repeat_blocked(client, db):
    """同一固定资产第二笔付款必须被拦（除幂等重放外）。"""
    asset_id = _create_asset(client, asset_code="FA-ADV-2")
    first = _pay_fixed_asset(client, asset_id, "600.00")
    assert first.status_code == 200, first.text

    replay = _pay_fixed_asset(client, asset_id, "600.00")
    assert replay.status_code == 200, replay.text
    assert replay.json()["_idempotent"] is True

    different = _pay_fixed_asset(client, asset_id, "1.00", payment_date="2026-04-05")
    assert different.status_code == 422, different.text
    assert "固定资产付款暂不支持分期或重复付款" in different.text, different.text


def test_fixed_asset_payment_overpay_blocked(client, db):
    """付款不得超过该资产已入账应付，防止无票资产虚增付款。"""
    asset_id = _create_asset(client)
    response = _pay_fixed_asset(client, asset_id, "999.00")
    assert response.status_code == 422, response.text
    assert "超过" in response.text, response.text


def test_payment_blocked_on_private_advance_asset(client, db):
    """个人垫付口径资产的 2241 已由垫付承载，不允许再走付款接口重复结算。"""
    asset_id = _create_asset(client, payment_method="private_advance",
                             advancer_name="虚构垫付人")
    response = _pay_fixed_asset(client, asset_id, "600.00", method="company",
                                payment_date="2026-05-01")
    assert response.status_code == 422, response.text
    assert "个人垫付" in response.text, response.text


def test_payment_missing_asset_errors(client, db):
    response = _pay_fixed_asset(client, 99999, "600.00")
    assert response.status_code == 404, response.text
    assert "ORDER_NOT_FOUND" in response.text, response.text


def test_asset_linked_detail_reverse_blocked(client, db):
    """资产关联明细无自有凭证，直接红冲必须被拦并指向资产删除。"""
    asset_id = _create_asset(client, payment_method="private_advance",
                             advancer_name="虚构垫付人")
    detail = _advance_details(db, "fixed_asset", asset_id)[0]
    response = client.post(f"/api/personal-advances/{detail.id}/reverse", headers=H)
    assert response.status_code == 422, response.text
    assert "固定资产" in response.text, response.text


def test_delete_asset_locked_by_middleware(client, db):
    """固定资产不可删除（系统锁定走处置），垫付明细只能随资产生命周期管理。"""
    asset_id = _create_asset(client, payment_method="private_advance",
                             advancer_name="虚构垫付人")
    from models import FixedAsset, OperationLog, PersonalAdvance
    from test_support.auth import TEST_ADMIN_USERNAME

    log = db.query(OperationLog).filter_by(
        account_id=1, entity_type="fixed_asset", entity_id=asset_id, operation="create",
    ).one()
    assert log.operator == TEST_ADMIN_USERNAME

    def snapshot():
        return {
            model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
            for model in (FixedAsset, PersonalAdvance, AccountMove, AccountMoveLine, OperationLog)
        }

    before = snapshot()
    db.rollback()
    response = client.delete(f"/api/fixed-assets/{asset_id}", headers=H)
    assert response.status_code == 403, response.text
    assert "READONLY_DATA" in response.text, response.text
    assert snapshot() == before


def test_dispose_keeps_advance_detail_repayable(client, db):
    """处置个人垫付建卡资产不消除 2241 负债，垫付明细仍可偿还结清。"""
    bank_id = _seed_bank(client)
    asset_id = _create_asset(client, payment_method="private_advance",
                             advancer_name="虚构垫付人")
    detail = _advance_details(db, "fixed_asset", asset_id)[0]
    dispose = client.post(
        f"/api/fixed-assets/{asset_id}/dispose?disposal_price=0&disposal_date=2026-09-30",
        headers=H)
    assert dispose.status_code == 200, dispose.text

    db.refresh(detail)
    assert detail.is_reversed is False

    repay = client.post(f"/api/personal-advances/{detail.id}/repay", json={
        "amount": "600.00", "repayment_date": "2026-10-05",
        "bank_account_id": bank_id,
    }, headers=H)
    assert repay.status_code == 200, repay.text
    assert Decimal(str(_balance_sheet(client, "2026-10-10")["other_payable"])) == Decimal("0")
