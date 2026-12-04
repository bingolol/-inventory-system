"""#340 片 A：销售退货必须落真实 SaleReturn 单据，来源标识都能回查原表。

原先 `return_sale_order` 用 `int(time.time() * 1000)` 当退货来源标识，那个号在库里
查不回任何表（`sale_returns` 全仓没有创建入口），写进三处落库值：
`return_allocations.return_id`、`stock_moves.source_id`、`account_moves.source_id`。

本文件钉住：
- `return_allocations.return_id` 与 `account_moves.source_id` 都指向 `sale_returns.id`；
- 退货单含税合计与过账用的 `total_with_tax` 同源（凭证 1122 贷方就是过账口径）；
- 反向 StockMove 的 `cause_source_type` / `cause_source_id` 成对且指向退货单。

反向流水的 `source_type` / `source_id` 是冲红族 + 幂等键，真实来源引用走
`cause_source_*` 两列。幂等键当前仍是合成时间戳：改传 `sale_returns.id` 会与
整单取消写出的反向流水撞键（两者共用 `sale_order_reversal` 族，取值域分别是
`sale_orders.id` 与 `sale_returns.id`），导致退货静默不回补库存，故未改。
"""
import uuid
from decimal import Decimal

from factories import api_create_product
from models import Inventory, ReturnAllocation, StockMove
from models_finance import (
    AccountMove, AccountMoveLine, LedgerAccount, SaleReturn, SaleReturnItem,
)
from tests.integration.test_invoice_line_tax import _seed_stock
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _post_quick(client, payload):
    return client.post('/api/invoices/quick', json=payload, headers=_headers())


def _make_sale_order(client, product=None):
    """已完成的销售单：3 件 × 33.333333，价税合计 113.00。"""
    if product is None:
        product = api_create_product(client, _headers())[0]
        _seed_stock(product, quantity=100, unit_cost='50.00')
    created = _post_quick(client, {
        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'RET340-{uuid.uuid4().hex[:10]}', 'direction': 'out',
        'invoice_type': 'ordinary', 'amount_with_tax': '113.00',
        'tax_rate': '0.13', 'tax_amount': '13.00',
        'counterparty_name': '虚构客户', 'seller_name': '本账本',
        'buyer_name': '虚构客户', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'sale_order_action': 'auto_create',
        'items': [{'product_id': product, 'quantity': 3,
                   'unit_price': '33.333333', 'tax_rate': '0.13',
                   'tax_amount': '13.00', 'amount_with_tax': '113.00'}],
    })
    assert created.status_code == 200, created.text
    return product, created.json()['data']['related_order_id']


def _return(client, order_id, product, quantity, reason):
    response = client.post(
        f'/api/sales/{order_id}/return', headers=_headers(),
        json={'return_date': '2026-06-20', 'reason': reason,
              'items': [{'product_id': product, 'quantity': quantity}]})
    assert response.status_code == 200, response.text
    return response


def _receivable_credit(db, move_id):
    """退货凭证 1122 应收账款贷方 = 过账用的 total_with_tax。"""
    line = db.query(AccountMoveLine).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move_id,
             LedgerAccount.code == '1122').first()
    assert line is not None, "退货凭证缺 1122 应收账款行"
    return Decimal(str(line.credit_l2))


def test_退货三处来源标识都查得回退货单(client, db):
    _switch_to_general(client)
    product, order_id = _make_sale_order(client)
    _return(client, order_id, product, 1, '质量退货')

    db.expire_all()
    sale_returns = db.query(SaleReturn).filter(
        SaleReturn.original_order_id == order_id).all()
    assert len(sale_returns) == 1, f"一次退货应落一张退货单，实际 {len(sale_returns)} 张"
    sale_return = sale_returns[0]
    assert sale_return.return_no.startswith('XT'), (
        f"退货单号应走 XT 前缀，实际 {sale_return.return_no}")
    assert sale_return.return_date_l1 is not None
    assert sale_return.reason == '质量退货'

    # ① return_allocations.return_id
    allocations = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'sale_order',
        ReturnAllocation.order_id == order_id,
    ).all()
    assert allocations, "退货应写分摊记录"
    for row in allocations:
        assert db.query(SaleReturn).filter(
            SaleReturn.id == row.return_id).first() is not None, (
            f"return_allocations.return_id={row.return_id} 查不回 sale_returns")
        assert row.return_id == sale_return.id

    # ② account_moves.source_id（退货凭证）
    return_moves = db.query(AccountMove).filter(
        AccountMove.source_type == 'sale_return').all()
    assert len(return_moves) == 1, f"应有一张退货凭证，实际 {len(return_moves)} 张"
    assert db.query(SaleReturn).filter(
        SaleReturn.id == return_moves[0].source_id).first() is not None, (
        f"account_moves.source_id={return_moves[0].source_id} 查不回 sale_returns")
    assert return_moves[0].source_id == sale_return.id

    # 退货单含税合计与过账口径同源：凭证 1122 贷方就是 post_journal 的 total_with_tax
    assert Decimal(str(sale_return.total_with_tax_l1)) == _receivable_credit(
        db, return_moves[0].id), (
        f"退货单含税合计 {sale_return.total_with_tax_l1} 与过账口径 "
        f"{_receivable_credit(db, return_moves[0].id)} 不一致")

    # 退货明细跟着退货单走
    items = db.query(SaleReturnItem).filter(
        SaleReturnItem.return_id == sale_return.id).all()
    assert len(items) == 1
    assert items[0].product_id == product
    assert items[0].quantity_l1 == 1


def test_两次退货各落一张退货单且来源不串(client, db):
    """多次部分退货：每张退货单独立，分摊与凭证来源各自对得上。"""
    _switch_to_general(client)
    product, order_id = _make_sale_order(client)
    _return(client, order_id, product, 1, '第一次退货')
    _return(client, order_id, product, 1, '第二次退货')

    db.expire_all()
    sale_returns = db.query(SaleReturn).filter(
        SaleReturn.original_order_id == order_id).order_by(SaleReturn.id).all()
    assert len(sale_returns) == 2, f"两次退货应落两张退货单，实际 {len(sale_returns)} 张"
    return_ids = {row.id for row in sale_returns}
    assert len(return_ids) == 2, "两张退货单 id 必须不同"

    allocations = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'sale_order',
        ReturnAllocation.order_id == order_id,
    ).all()
    assert len(allocations) == 2
    assert {row.return_id for row in allocations} == return_ids, (
        "两次退货的分摊记录应各指自己的退货单")

    return_moves = db.query(AccountMove).filter(
        AccountMove.source_type == 'sale_return').all()
    assert len(return_moves) == 2
    assert {move.source_id for move in return_moves} == return_ids, (
        "两张退货凭证应各指自己的退货单")


def test_反向流水的冲红起因来源成对且指向退货单(client, db):
    """cause_source_type / cause_source_id 成对，且标识查得回 sale_returns。"""
    _switch_to_general(client)
    product, order_id = _make_sale_order(client)
    _return(client, order_id, product, 1, '起因来源退货')

    db.expire_all()
    sale_return = db.query(SaleReturn).filter(
        SaleReturn.original_order_id == order_id).one()
    reversals = db.query(StockMove).filter(
        StockMove.source_type == 'sale_order_reversal',
        StockMove.ref_source_id == order_id,
        StockMove.product_id == product,
    ).all()
    assert reversals, "退货应写反向库存流水"
    for move in reversals:
        assert move.cause_source_type == 'sale_return', (
            f"起因类型应为 sale_return，实际 {move.cause_source_type!r}")
        assert move.cause_source_id is not None, "起因标识不能为空"
        assert db.query(SaleReturn).filter(
            SaleReturn.id == move.cause_source_id).first() is not None, (
            f"cause_source_id={move.cause_source_id} 查不回 sale_returns")
        assert move.cause_source_id == sale_return.id


def _reversals(db, product):
    return db.query(StockMove).filter(
        StockMove.source_type == 'sale_order_reversal',
        StockMove.product_id == product,
    ).all()


def _stock_qty(db, product):
    return db.query(Inventory).filter(
        Inventory.product_id == product).one().quantity_l4


def test_同一销售单先退货再整单取消两条反向流水都写出(client, db):
    """退货与整单取消共用 sale_order_reversal 族，幂等键不能互相吃掉对方。"""
    _switch_to_general(client)
    product, order_id = _make_sale_order(client)
    _return(client, order_id, product, 1, '先退货')
    cancelled = client.post(f'/api/sales/{order_id}/cancel', headers=_headers())
    assert cancelled.status_code == 200, cancelled.text

    db.expire_all()
    reversals = _reversals(db, product)
    assert len(reversals) == 2, (
        f"退货与整单取消应各写一条反向流水，实际 {len(reversals)} 条："
        f"{[(m.source_id, str(m.quantity_l1)) for m in reversals]}")
    by_qty = {int(m.quantity_l1): m for m in reversals}
    assert set(by_qty) == {1, 3}, by_qty.keys()
    # 退货那条带冲红起因来源；取消没有独立起因单据，两列都为空
    assert by_qty[1].cause_source_type == 'sale_return'
    assert by_qty[1].cause_source_id is not None
    assert by_qty[3].cause_source_type is None
    assert by_qty[3].cause_source_id is None
    # 两条都真的回补了库存：期初 100 − 出库 3 + 退货 1 + 取消 3
    assert _stock_qty(db, product) == 101


def test_取消一张单后另一张单退货的反向流水不被静默跳过(client, db):
    """幂等键取值域撞号防线：取消写 source_id=order.id，退货若也用 sale_returns.id
    作幂等键，两者会同键，退货冲红会被静默跳过、库存不回补。"""
    _switch_to_general(client)
    product = api_create_product(client, _headers())[0]
    _seed_stock(product, quantity=100, unit_cost='50.00')

    # 单 A（首张销售单，id=1）整单取消 → 写出 sale_order_reversal + source_id=1
    _, order_a = _make_sale_order(client, product=product)
    cancelled = client.post(f'/api/sales/{order_a}/cancel', headers=_headers())
    assert cancelled.status_code == 200, cancelled.text

    # 单 B 同商品部分退货 → 首张退货单 sale_returns.id 同样是 1
    _, order_b = _make_sale_order(client, product=product)
    _return(client, order_b, product, 1, '撞号防线')

    db.expire_all()
    sale_return = db.query(SaleReturn).filter(
        SaleReturn.original_order_id == order_b).one()
    reversals = _reversals(db, product)
    assert len(reversals) == 2, (
        f"取消与退货应各写一条反向流水，实际 {len(reversals)} 条："
        f"{[(m.source_id, str(m.quantity_l1)) for m in reversals]}")
    returned = [m for m in reversals if m.cause_source_type == 'sale_return']
    assert len(returned) == 1, (
        f"退货的反向流水必须写出来，实际 {len(returned)} 条——"
        f"幂等键撞号会让它被静默跳过")
    assert returned[0].cause_source_id == sale_return.id
    assert int(returned[0].quantity_l1) == 1
    # 期初 100 − 出库 3 + 取消 3 − 出库 3 + 退货 1
    assert _stock_qty(db, product) == 98
