"""GT-D10：存量账本补录从业人数/资产总额后，同一属期的所得税必须改变。

缺值时不能静默按 25% 出数：结果里要带「未确认 + 未采集项」标记；
补录（PUT /api/accounts/{id}）后同一属期按小型微利 5% 出数。
"""
from datetime import date, datetime

from models import Account, TaxpayerTypeHistory

PROFIT = 500000
REF_DATE = "2026-06-30"


def _general_account(db, code_suffix: str) -> tuple[int, dict]:
    """造一个一般纳税人账本，返回 (自增 id, headers)。

    不自造 id：由数据库自增分配，避免与其它用例的主键冲突。
    """
    account = Account(
        name=f"小微补录测试 {code_suffix}", code=f"smb-{code_suffix}",
        type="company", taxpayer_type_l3="general", urban_tax_rate_tier_l3="city",
    )
    db.add(account)
    db.flush()
    account_id = account.id
    db.add(TaxpayerTypeHistory(
        account_id=account_id, taxpayer_type_l3="general",
        effective_period="2026-01", effective_date=date(2026, 1, 1),
        basis="测试基线", confirmation_status="confirmed",
        confirmed_at=datetime(2026, 1, 1), is_initial=True))
    db.commit()
    return account_id, {"X-Account-ID": str(account_id), "X-Operator": "user"}


def test_backfill_changes_same_period_income_tax(client, db):
    account_id, headers = _general_account(db, "backfill")
    url = f"/api/accounting/income-tax?profit={PROFIT}&ref_date={REF_DATE}"

    before = client.get(url, headers=headers)
    assert before.status_code == 200, before.text
    before_result = before.json()["result"]
    assert before_result["tax_payable"] == 125000.0, "未采集两项事实时按 25% 预缴"
    assert before_result["small_micro_unconfirmed"] is True
    assert before_result["small_micro_missing"] == "从业人数、资产总额"
    assert "未采集" in before_result["reduction_item"]
    assert "按 25% 预缴" in before_result["reduction_item"]

    updated = client.put(f"/api/accounts/{account_id}", json={
        "name": "补录后账本", "employee_count": 10, "total_assets": 1000000,
    }, headers=headers)
    assert updated.status_code == 200, updated.text

    after = client.get(url, headers=headers)
    assert after.status_code == 200, after.text
    after_result = after.json()["result"]
    assert after_result["tax_payable"] == 25000.0, "补录后同一属期应按小型微利 5% 出数"
    assert after_result["small_micro_unconfirmed"] is False
    assert "小型微利企业减免" in after_result["reduction_item"]
