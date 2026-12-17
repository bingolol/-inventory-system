"""固定资产月额只取一次分；完整折旧序列寿命末期结清尾差。"""
from decimal import Decimal

from helpers import make_headers, get_account_id
from models import FixedAsset, FixedAssetDepreciation
from models_finance import AccountMove, LedgerAccountBalance, LedgerAccount, Ledger
from mcp_server import tools
from tests.integration.test_mcp_depreciation_preview_379 import _bind_account, _asset


def test_full_schedule_and_precise_first_charge(client, fresh_tables, db):
    _bind_account()
    headers = make_headers("user", account_id=get_account_id())
    # 5000.02 × .95 ÷ 36 = 131.944972…；若先把 4750.019 对分取整，
    # 则 4750.02 ÷ 36 = 131.945，被错误地进为 131.95。
    fixtures = [
        ("甲测试设备", 5000.02, 36, "131.94", "132.12", "4750.02"),
        ("乙测试设备", 5000.00, 12, "395.83", "395.87", "4750.00"),
        ("丙测试设备", 5000.06, 12, "395.84", "395.82", "4750.06"),
    ]
    expected = {}
    for name, original, life, normal, final, ceiling in fixtures:
        asset = tools.create_fixed_asset({
            "name": name, "purchase_date": "2023-12-10", "category": "电子设备",
            "cost": original, "useful_life": life, "salvage_rate": 0.05,
            "tax_rate": 0, "payment_method": "company",
        })
        assert Decimal(str(asset["monthly_depreciation"])) == Decimal(normal)
        expected[asset["asset_id"]] = (life, Decimal(normal), Decimal(final), Decimal(ceiling))

    for i in range(1, 37):
        period = f"{2024+(i-1)//12:04d}-{(i-1)%12+1:02d}"
        moves_before = db.query(AccountMove).count()
        preview = tools.batch_depreciate({"period": period, "dry_run": True})["preview"]
        assert db.query(AccountMove).count() == moves_before
        wanted = {
            asset_id: final if i == life else normal
            for asset_id, (life, normal, final, _) in expected.items() if i <= life
        }
        assert {
            row["id"]: Decimal(str(row["monthly_depreciation"]))
            for row in preview["assets"] if row["monthly_depreciation"]
        } == wanted
        result = client.post(
            "/api/fixed-assets/batch-depreciate", params={"period": period}, headers=headers,
        )
        assert result.status_code == 200, result.text
        assert db.query(AccountMove).count() == moves_before + len(wanted)
        assert {
            row.asset_id: row.amount_l2
            for row in db.query(FixedAssetDepreciation).filter_by(period=period)
        } == wanted

    db.expire_all()
    for asset_id, (life, _, _, ceiling) in expected.items():
        assert db.get(FixedAsset, asset_id).accumulated_depreciation_l4 == ceiling
        assert db.query(FixedAssetDepreciation).filter_by(asset_id=asset_id).count() == life
    assert tools.batch_depreciate({"period": "2027-01", "dry_run": True})["preview"]["count"] == 0

    ledger = db.query(Ledger).filter_by(code="test").one()
    expected_balances = {"1601": ("15000.08", "0"), "2202": ("0", "15000.08"),
                         "6601": ("14250.08", "0"), "1602": ("0", "14250.08")}
    for code, (debit, credit) in expected_balances.items():
        account = db.query(LedgerAccount).filter_by(ledger_id=ledger.id, code=code).one()
        row = db.query(LedgerAccountBalance).filter_by(ledger_account_id=account.id).one()
        assert (row.debit_total_l4, row.credit_total_l4) == (Decimal(debit), Decimal(credit))
        assert row.balance_l4 == Decimal(debit) - Decimal(credit)


def test_brought_forward_amount_alone_does_not_prove_final_month(client, fresh_tables, db):
    _bind_account()
    existing = _asset(db, "CARRY-OLD", original_value_l1=Decimal("5000.00"),
                      useful_life_l3=12, accumulated_depreciation_l4=Decimal("4354.13"))
    db.commit()
    # 期初数恰好等于 11×395.83，但没有 11 期历史明细，不推定这是最后一期。
    result = tools.batch_depreciate({"period": "2026-05", "dry_run": True})
    assert Decimal(str(result["preview"]["total"])) == Decimal("395.83")
    db.expire_all()
    assert db.get(FixedAsset, existing.id).asset_code == "CARRY-OLD"
    assert db.get(FixedAsset, existing.id).accumulated_depreciation_l4 == Decimal("4354.13")
    assert db.query(FixedAssetDepreciation).count() == 0
    assert db.query(AccountMove).count() == 0
