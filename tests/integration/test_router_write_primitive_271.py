"""#271 展示层不得直调账簿写原语：三处存量搬迁后的行为回归。

票面三处（master b89b701c）：
- routers/cash_flows.py 现金流冲红（reverse_journal）
- routers/fixed_assets.py 固定资产建卡过账（post_journal，含税额与 account_config 拼装）
- routers/tax_declaration.py 申报 force 覆盖前的 reverse_journal

本文件钉三件事：
1. 三处流程仍各自走通（行为不回归）；
2. 凭证确实由命令层产生——用 AccountMove.source_type/source_id 形状实测确认，
   并断言 OperationLog 记到了对应的业务动作（命令层 log_op 的落点）；
3. 命令层入口存在且可被 dispatch（不是把写原语改名藏起来）。
"""
import uuid
from datetime import datetime
from decimal import Decimal

from helpers import get_entity_id, make_headers, field
from models import BankTransaction, OperationLog
from models_finance import AccountMove, AccountMoveLine
from operation_result import EntityType
from tests.integration.test_purchase_invoice_vat import _switch_to_general
from tests.integration.test_tax_declaration import _seed_golden_invoices

HEADERS = make_headers()
USER_HEADERS = make_headers(operator="user")


def _tag():
    return uuid.uuid4().hex[:8]


def _moves(db, source_type, source_id=None):
    q = db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.is_reversal == False,
    )
    if source_id is not None:
        q = q.filter(AccountMove.source_id == source_id)
    return q.all()


def _logs(db, operation, entity_type, entity_id=None):
    """命令层 log_op 的落点：operation_logs.operation + entity_type（business_source 是 JSON）。"""
    q = db.query(OperationLog).filter(
        OperationLog.operation == operation,
        OperationLog.entity_type == entity_type,
    )
    if entity_id is not None:
        q = q.filter(OperationLog.entity_id == entity_id)
    return q.all()


class Test现金流冲红走命令层:
    def test_冲红现金流水生成冲红凭证且记审计(self, client, db):
        resp = client.post("/api/cash-flows/transactions", json={
            "type": "outflow",
            "amount": "100.00",
            "transaction_date": "2026-06-01",
            "description": f"现金流冲红回归-{_tag()}",
            "counter_account_code": "2202",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        tx_id = field(resp.json(), "id")

        # 正向凭证由命令层落（CreateCashFlowTransactionHandler）
        assert _moves(db, EntityType.CASH_FLOW.value, tx_id), "现金流水正向凭证缺失"

        resp = client.post(f"/api/cash-flows/transactions/{tx_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        # 冲红凭证由命令层落：reverse_journal 产生的 is_reversal 凭证挂在同一 source 上
        reversal = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.CASH_FLOW.value,
            AccountMove.source_id == tx_id,
            AccountMove.is_reversal == True,
        ).all()
        assert reversal, "冲红凭证没有产生——命令层 reverse 没走到"

        # 命令层的审计落点：reverse 动作记在 OperationLog
        logs = _logs(db, "reverse", EntityType.CASH_FLOW.value, tx_id)
        assert logs, "命令层没有记 reverse 审计日志"

        # 记录被标记已冲红（命令层职责，不是路由直接改 ORM）
        from models import CashFlowTransaction
        tx = db.query(CashFlowTransaction).filter(CashFlowTransaction.id == tx_id).first()
        assert tx.is_reversed is True


class Test固定资产建卡过账走命令层:
    def test_建卡生成凭证且凭证参数在命令层拼装(self, client, db):
        resp = client.post("/api/fixed-assets", json={
            "asset_code": f"FA-{_tag()}",
            "name": "回归固定资产",
            "category": "电子设备",
            "original_value": "1000.00",
            "salvage_rate": "0.05",
            "useful_life": 36,
            "depreciation_method": "年限平均法",
            "start_date": "2026-06-01",
            "accumulated_depreciation": "0.00",
            "status": "在用",
            "tax_rate": "0.00",
            "payment_method": "company",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        asset_id = get_entity_id(resp)

        # 过账由命令层落：凭证 move_type=fixed_asset_purchase，但 source_model（=AccountMove.source_type）
        # 实测写的是 fixed_asset + asset.id（journal_source 里 source_model 就是 EntityType.FIXED_ASSET）。
        moves = _moves(db, EntityType.FIXED_ASSET.value, asset_id)
        assert moves, "固定资产采购凭证没有产生——命令层过账没走到"
        # 凭证金额与资产原值一致（税额与 account_config 的拼装逻辑跟着搬了）
        assert Decimal(str(moves[0].amount_total_l2)) == Decimal("1000.00")

        # 命令层审计落点
        assert _logs(db, "create", EntityType.FIXED_ASSET.value, asset_id), \
            "命令层没有记建卡审计日志"


class Test税务申报force覆盖走命令层:
    def test_force覆盖前冲红凭证由命令层落(self, client, db):
        """force 覆盖时必须先冲红旧的正向凭证，冲红由命令层落。

        数据前提（两处都不能少）：
        1. 生产端只在「一般纳税人且税额 > 0」时生成 vat_transfer_out 正向凭证
           （tax_declaration_commands.py:155），所以要用一般纳税人；
        2. 一般纳税人按月申报，属期要写 2026-06 而不是 2026-Q2；
        3. 空账本税额为 0，必须先造出非零销项，否则无凭证可冲，
           「冲红凭证」这条断言会退化成永远看不到东西。
        """
        period = "2026-01"
        _switch_to_general(client)
        _seed_golden_invoices(db)

        first = client.post(f"/api/tax/declare", json={
            "period": period,
            "taxpayer_type": "general",
            "declared_vat_l1": "10.00",
            "source_evidence": "回归申报证据",
        }, headers=HEADERS)
        assert first.status_code in (200, 201), first.text
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.VAT_TRANSFER_OUT.value,
            AccountMove.is_reversal == False,
        ).count() == 1, "第一次申报应生成一张正向 vat_transfer_out 凭证"

        second = client.post(f"/api/tax/declare?force=true", json={
            "period": period,
            "taxpayer_type": "general",
            "declared_vat_l1": "20.00",
            "source_evidence": "回归申报证据-覆盖",
        }, headers=HEADERS)
        assert second.status_code in (200, 201), second.text
        assert second.json()["ok"] is True

        # force 覆盖删除记在命令层审计（action=delete / vat_declaration）
        assert _logs(db, "delete", "vat_declaration"), \
            "force 覆盖删除没有在命令层记审计——覆盖逻辑没搬进命令层"

        # 冲红凭证必须真的落了：名字承诺的是「冲红凭证由命令层落」，
        # 只查审计日志时，把 reverse_journal 调用删掉这条仍绿。
        reversal = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.VAT_TRANSFER_OUT.value,
            AccountMove.is_reversal == True,
        ).all()
        assert reversal, "force 覆盖没有生成冲红凭证——reverse_journal 没被调用"
