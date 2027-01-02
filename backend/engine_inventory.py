"""库存引擎 — 库存流水的唯一入口

StockMove 是所有库存数据的单一真相源，Inventory 表仅为性能缓存。
一旦写入 StockMove，严禁修改或删除，错误修正必须通过冲红调整单。
符号约定：unit_cost_l2 / total_cost_l2 恒为金额绝对值，方向唯一由
quantity_l1 的符号表达（入库为正、出库为负），红冲不靠成本取负表意。
"""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from sqlalchemy.orm import Session
import models
from models import Inventory, Product, StockMove
from crud.base import require_explicit_operator
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from utils import Q2
from utils.price import MONEY_QUANT, line_amount_from
# price tools moved to command layer — engines read pre-computed amounts
from lineage import writes, derives, reads
from rules import enforce_rules
from cost_engine import stock_reversal_cost, weighted_average
from domain.stock_valuation import stock_move_delta, stock_day_balances, invalid_stock_balance
from policy.business_date import as_business_date


class InventoryEngine:
    def __init__(self, db: Session):
        self.db = db

    def _get_move_date(self, source_type: str, source_id: int) -> datetime:
        """从源单据获取业务日期。

        BR-21: 业务日期必填。源单据日期缺失时抛 BusinessError，禁止回退到 datetime.now()。
        调用方应在 inbound/outbound 时显式传 move_date，此方法仅作为兜底查询。
        """
        if source_type == EntityType.PURCHASE_ORDER:
            po = self.db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == source_id).first()
            if po and po.purchase_date_l1:
                return po.purchase_date_l1
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                
                data={**{"source_type": source_type, "source_id": source_id, "missing_field": "purchase_date_l1"}, "details": f"采购单 #{source_id} 缺少采购日期，无法确定库存移动日期",},
            )
        if source_type == EntityType.SALE_ORDER:
            so = self.db.query(models.SaleOrder).filter(models.SaleOrder.id == source_id).first()
            if so and so.sale_date_l1:
                return so.sale_date_l1
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                
                data={**{"source_type": source_type, "source_id": source_id, "missing_field": "sale_date_l1"}, "details": f"销售单 #{source_id} 缺少销售日期，无法确定库存移动日期",},
            )
        if source_type.endswith("_reversal"):
            base_type = source_type.replace("_reversal", "")
            return self._get_move_date(base_type, source_id)
        if source_type == EntityType.INVENTORY_ADJUSTMENT.value:
            # 盘点调整没有独立单据表，业务日期取原 StockMove（BR-21，禁止 now() 兜底）
            original = self.db.query(models.StockMove).filter(
                models.StockMove.source_type == source_type,
                models.StockMove.source_id == source_id,
            ).order_by(models.StockMove.id.desc()).first()
            if original and original.move_date_l1:
                return original.move_date_l1
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"source_type": source_type, "source_id": source_id,
                      "details": "原盘点调整流水缺少业务日期，无法冲红"},
            )
        # 未知类型：调用方必须显式传 move_date
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            
            data={**{"source_type": source_type, "source_id": source_id}, "details": f"source_type='{source_type}' 需要调用方显式传 move_date，_get_move_date 不再提供 datetime.now() 回退",},
        )

    def _get_product(self, account_id: int, product_id: int):
        """查询并校验产品存在性"""
        product = self.db.query(models.Product).filter(
            models.Product.id == product_id,
            models.Product.account_id == account_id,
        ).first()
        if not product:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": product_id})
        return product

    @reads(Product.track_inventory_l3)
    @writes(StockMove.quantity_l1)
    @writes(StockMove.unit_cost_l2)
    @writes(StockMove.total_cost_l2)
    @writes(StockMove.move_date_l1)
    @derives(Inventory.quantity_l4, from_fields=[StockMove.quantity_l1])
    @derives(Inventory.average_cost_l4, from_fields=[StockMove.unit_cost_l2])
    @derives(Inventory.total_value_l4, from_fields=[StockMove.total_cost_l2])
    def inbound(self, account_id: int, product_id: int, quantity: int,
                unit_price: Decimal, source_type: str, source_id: int,
                operator: str,
                move_date: datetime = None,
                force: bool = False, adjustment_identity=None) -> dict:
        """采购入库/调整入库

        unit_price 由调用方保证已做价税分离（命令层负责）。
        total_cost = qty * unit_price，直接写入 StockMove。

        返回: {"product_id", "quantity", "total_cost", "tax_amount", "total_amount"}
        """
        require_explicit_operator(operator)
        product = self._get_product(account_id, product_id)
        if not product.track_inventory_l3:
            return {"product_id": product_id, "quantity": quantity,
                    "total_cost": Decimal("0"), "tax_amount": Decimal("0"),
                    "total_amount": Decimal("0")}

        import models
        account = self.db.query(models.Account).filter(models.Account.id == account_id).first()
        if not account:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"账本不存在: account_id={account_id}"})

        new_qty = Decimal(str(quantity))
        total_cost = line_amount_from(new_qty, unit_price)
        total_amount = total_cost
        tax_amount = Decimal("0")

        existing = self.db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == source_type,
            models.StockMove.source_id == source_id,
            models.StockMove.product_id == product_id,
        ).first()
        if existing and not force:
            return {"product_id": product_id, "quantity": quantity,
                    "total_cost": total_cost, "tax_amount": tax_amount,
                    "total_amount": total_amount}

        move_date = move_date or self._get_move_date(source_type, source_id)
        inv = self.db.query(models.Inventory).filter(
            models.Inventory.account_id == account_id,
            models.Inventory.product_id == product_id,
        ).with_for_update().first()
        moves = self._stock_moves(account_id, product_id)
        old_qty, old_value, _ = self._current_pool(account_id, product_id, moves)
        dated, has_later = self._require_dated_change(
            product, move_date, moves, new_qty, total_cost, "入库",
        )
        if not inv:
            inv = models.Inventory(account_id=account_id, product_id=product_id, quantity_l4=0)
            self.db.add(inv)
            self.db.flush()

        self._require_absorbable_empty_pool(product, old_qty, old_value, "入库")
        avg_cost = weighted_average(old_qty + new_qty, old_value + total_cost)
        move_average = avg_cost
        if has_later:
            day = as_business_date(move_date)
            dated_qty, dated_value, _ = self._movement_pool(
                [move for move_day, move in dated if move_day <= day], product_id,
            )
            move_average = weighted_average(dated_qty + new_qty, dated_value + total_cost)

        move = models.StockMove(
            product_id=product_id,
            account_id=account_id,
            quantity_l1=new_qty,
            unit_cost_l2=move_average,
            total_cost_l2=total_cost,
            source_type=source_type,
            source_id=source_id,
            move_date_l1=move_date,
            **self._adjustment_identity_fields(source_type,adjustment_identity),
        )
        self.db.add(move)

        inv.quantity_l4 += quantity
        inv.average_cost_l4 = avg_cost
        inv.total_value_l4 = (old_value + total_cost).quantize(Q2, rounding=ROUND_HALF_UP)
        self.db.flush()

        # AS-03 库存账面价值一致性校验(Inventory.total_value == Σ StockMove.total_cost)
        enforce_rules(self.db, ["AS-03"], {"product_id": product_id})

        return {"product_id": product_id, "quantity": quantity,
                "total_cost": total_cost, "tax_amount": tax_amount,
                "total_amount": total_amount}

    @reads(Product.track_inventory_l3)
    @writes(StockMove.quantity_l1)
    @writes(StockMove.unit_cost_l2)
    @writes(StockMove.total_cost_l2)
    @writes(StockMove.move_date_l1)
    @derives(Inventory.average_cost_l4, from_fields=[StockMove.unit_cost_l2, StockMove.total_cost_l2])
    @derives(Inventory.total_value_l4, from_fields=[StockMove.total_cost_l2])
    def adjust_value(self, account_id: int, product_id: int, delta_value: Decimal,
                     source_type: str, source_id: int,
                     operator: str,
                     move_date: datetime = None) -> Decimal:
        """纯价值调整（数量不变），用于补票价税分离等只改存货成本的事件（GT-D07）。

        StockMove 的常规约定是「方向只由 quantity 符号表达、金额取绝对值」；
        本方法是唯一例外：quantity_l1=0，total_cost_l2 带符号（正=增值、负=减值），
        domain.stock_valuation.stock_components 对零数量流水按带符号成本聚合。
        调整后账面价值为负直接拒绝，不让缓存出现负资产。
        """
        require_explicit_operator(operator)
        delta_value = Decimal(str(delta_value)).quantize(Q2, rounding=ROUND_HALF_UP)
        product = self._get_product(account_id, product_id)
        if not product.track_inventory_l3 or delta_value == 0:
            return Decimal("0")

        existing = self.db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == source_type,
            models.StockMove.source_id == source_id,
            models.StockMove.product_id == product_id,
        ).first()
        if existing:
            return Decimal("0")

        inv = self.db.query(models.Inventory).filter(
            models.Inventory.account_id == account_id,
            models.Inventory.product_id == product_id,
        ).with_for_update().first()
        if not inv:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "Inventory", "field_label": "存货余额",
                      "product_id": product_id, "details": "无入库流水，不能做价值调整"},
            )

        if inv.total_value_l4 is None or inv.quantity_l4 is None:
            missing = "Inventory.total_value_l4" if inv.total_value_l4 is None \
                else "Inventory.quantity_l4"
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": missing, "field_label": "存货账面价值/数量",
                      "product_id": product_id},
            )
        move_date = move_date or self._get_move_date(source_type, source_id)
        moves = self._stock_moves(account_id, product_id)
        quantity, old_value, _ = self._current_pool(account_id, product_id, moves)
        dated, has_later = self._require_dated_change(
            product, move_date, moves, Decimal("0"), delta_value, "价值调整",
        )
        new_value = old_value + delta_value
        if invalid_stock_balance(quantity, new_value):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": (
                    f"商品 #{product_id} 存货价值 {old_value} 不足以冲减 { -delta_value }，"
                    "补票成本调整会让存货出现负值；请先核对出库/退货时点"
                )},
            )
        average_cost = weighted_average(quantity, new_value)
        move_average = average_cost
        if has_later:
            day = as_business_date(move_date)
            dated_qty, dated_value, _ = self._movement_pool(
                [move for move_day, move in dated if move_day <= day], product_id,
            )
            move_average = weighted_average(dated_qty, dated_value + delta_value)

        self.db.add(models.StockMove(
            product_id=product_id,
            account_id=account_id,
            quantity_l1=Decimal("0"),
            unit_cost_l2=move_average,
            total_cost_l2=delta_value,
            source_type=source_type,
            source_id=source_id,
            move_date_l1=move_date,
        ))
        inv.average_cost_l4 = average_cost
        inv.total_value_l4 = new_value.quantize(Q2, rounding=ROUND_HALF_UP)
        self.db.flush()

        # AS-03：缓存价值必须等于 Σ 带方向 StockMove（零数量流水按带符号成本参与）
        enforce_rules(self.db, ["AS-03"], {"product_id": product_id})
        return delta_value

    @staticmethod
    def _require_absorbable_empty_pool(product, quantity, value, action):
        residual = value.quantize(Q2, rounding=ROUND_HALF_UP)
        if quantity == 0 and residual:
            raise BusinessError(
                code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                data={
                    "product_id": product.id,
                    "residual_value": residual,
                    "details": f"商品 {product.name} 存在零数量、账面余值 {residual} 的库存成本；"
                               f"本次未{action}，请先核对原单和库存成本，不会转入新库存。",
                },
            )

    @reads(Product.track_inventory_l3)
    def outbound(self, account_id: int, product_id: int, quantity: int,
                 source_type: str, source_id: int,
                 operator: str,
                 move_date: datetime = None, adjustment_identity=None) -> Decimal:
        """销售出库/调整出库

        1. 校验库存充足
        2. 写入 StockMove（真相源）
        3. 更新 Inventory 缓存
        4. 返回 unit_cost（用于 COGS 计算）
        """
        require_explicit_operator(operator)
        product = self._get_product(account_id, product_id)
        if not product.track_inventory_l3:
            return Decimal("0")

        existing = self.db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == source_type,
            models.StockMove.source_id == source_id,
            models.StockMove.product_id == product_id,
        ).first()
        if existing:
            return existing.unit_cost_l2

        return self._record_outbound(account_id, product_id, quantity,
                                      source_type, source_id, operator, move_date, adjustment_identity)

    @writes(StockMove.quantity_l1)
    @writes(StockMove.unit_cost_l2)
    @writes(StockMove.total_cost_l2)
    @writes(StockMove.move_date_l1)
    @derives(Inventory.quantity_l4, from_fields=[StockMove.quantity_l1])
    @derives(Inventory.total_value_l4, from_fields=[StockMove.total_cost_l2])
    @derives(Inventory.average_cost_l4, from_fields=[StockMove.quantity_l1, StockMove.total_cost_l2])
    def _record_outbound(self, account_id: int, product_id: int, quantity: int,
                         source_type: str, source_id: int,
                         operator: str,
                         move_date: datetime = None, adjustment_identity=None) -> Decimal:
        """执行出库写操作（无幂等检查，被 outbound / force_outbound 共用）"""
        require_explicit_operator(operator)
        product = self._get_product(account_id, product_id)
        if not product.track_inventory_l3:
            return Decimal("0")

        move_date = move_date or self._get_move_date(source_type, source_id)
        inv, unit_cost, out_qty, out_cost, book_value, remaining_qty, cost_basis = self.prepare_outbound_cost(
            account_id, product, quantity, move_date=move_date)

        move = models.StockMove(
            product_id=product_id,
            account_id=account_id,
            quantity_l1=-out_qty,
            unit_cost_l2=unit_cost,
            total_cost_l2=out_cost,
            source_type=source_type,
            source_id=source_id,
            move_date_l1=move_date,
            cost_basis_json=cost_basis,
            **self._adjustment_identity_fields(source_type,adjustment_identity),
        )
        self.db.add(move)

        inv.quantity_l4 = remaining_qty
        if remaining_qty == 0:
            inv.total_value_l4 = Decimal("0.00")
            inv.average_cost_l4 = Decimal("0")
        else:
            inv.total_value_l4 = (book_value - out_cost).quantize(Q2, rounding=ROUND_HALF_UP)
            if cost_basis and cost_basis["rule"] == "dated_outbound":
                inv.average_cost_l4 = Decimal(cost_basis["average_cost"])
        self.db.flush()

        # AS-03 库存账面价值一致性校验(Inventory.total_value == Σ StockMove.total_cost)
        enforce_rules(self.db, ["AS-03"], {"product_id": product_id})

        return unit_cost

    @staticmethod
    def _adjustment_identity_fields(source_type,identity):
        if identity is None:
            return {}
        if source_type!=EntityType.INVENTORY_ADJUSTMENT.value:
            raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"盘点原次不能绑定其他库存来源"})
        key,fingerprint,target,approved=identity
        return {"adjustment_request_key":key,"adjustment_request_fingerprint":fingerprint,
                "adjustment_target_quantity":target,"adjustment_approved_requested":approved}

    def _stock_moves(self, account_id, product_id):
        self._get_product(account_id, product_id)
        return self.db.query(StockMove).filter_by(
            account_id=account_id, product_id=product_id).order_by(StockMove.id).all()

    @reads(StockMove.quantity_l1)
    @reads(StockMove.total_cost_l2)
    @reads(StockMove.move_date_l1)
    def _movement_pool(self, moves, product_id):
        """Replay the existing locked moving-average append convention."""
        quantity = value = average = Decimal("0")
        latest_day = None
        for move in moves:
            if move.quantity_l1 is None or move.total_cost_l2 is None or not move.source_type:
                raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                    data={"field_label": f"商品 #{product_id} 原库存流水 {move.id} 数量/成本/来源"})
            delta_qty, delta_value = stock_move_delta(move)
            quantity += delta_qty
            value += delta_value
            if invalid_stock_balance(quantity, value):
                raise BusinessError(code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                    data={"details": f"商品 #{product_id} 原流水 #{move.id} 存在负数或零数量残值，需先核对原库存成本"})
            day = as_business_date(move.move_date_l1) if move.move_date_l1 is not None else None
            inserted_before_existing_day = day is not None and latest_day is not None and day < latest_day
            if quantity == 0:
                average = Decimal("0")
            elif delta_qty >= 0 or move.source_type.endswith("_reversal") or inserted_before_existing_day:
                average = weighted_average(quantity, value)
            if day is not None and (latest_day is None or day > latest_day):
                latest_day = day
        return quantity, value, average

    def _current_pool(self, account_id, product_id, moves):
        from rules.runtime_checks import require_inventory_cache_matches
        quantity, value, average = self._movement_pool(moves, product_id)
        require_inventory_cache_matches(self.db, account_id, product_id,
            quantity=quantity, value=value, average=average, has_history=bool(moves))
        return quantity, value, average

    def current_cost_basis(self, account_id, product_id):
        """Actual movement sequence; current cache is a check, never an input."""
        return self._current_pool(account_id, product_id, self._stock_moves(account_id, product_id))

    @reads(StockMove.move_date_l1)
    def _dated_rows(self, moves, product_id):
        """Actual same-book movement dates, never registration time or today."""
        rows = []
        for move in moves:
            if move.move_date_l1 is None:
                raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                    data={"field_label": f"商品 #{product_id} 原库存流水 #{move.id} 的业务日期"})
            rows.append((as_business_date(move.move_date_l1), move))
        return rows

    def _require_dated_change(self, product, move_date, moves, quantity_delta,
                              value_delta, action, *, dated=None):
        """Permit backdating only when later facts have fixed source amounts.

        Later outflows, reversals and adjustments depend on the old cost pool.
        They must not be silently repriced by inserting an earlier movement.
        """
        day = as_business_date(move_date)
        if dated is None:
            dated = self._dated_rows(moves, product.id)
        later = [move for move_day, move in dated if move_day > day]

        def invalid(details):
            return BusinessError(
                code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                data={"product_id": product.id, "business_date": day.isoformat(), "action": action,
                      "details": details},
                ai_instruction="STOP_RETRYING. 核对实际业务日期及后续已记成本；不修改原日期或自动重算历史。")

        if later and any(move.source_type != EntityType.PURCHASE_ORDER.value
               or move.quantity_l1 is None or move.quantity_l1 <= 0
               or move.total_cost_l2 is None for move in later):
            raise invalid(f"商品 {product.name} 在业务日期 {day} 后已有非单纯采购入库的库存事实，"
                          "无法证明本次操作不改变其已记成本；请先核对并走正式历史更正。")
        deltas = [(move_day, *stock_move_delta(move)) for move_day, move in dated]
        deltas.append((day, quantity_delta, value_delta))
        for balance_day, qty, value in stock_day_balances(deltas):
            if not invalid_stock_balance(qty, value):
                continue
            # Preserve the original precise residual proof when today's
            # operation itself would leave an empty pool with a book value.
            # Earlier bad balances or any later facts still hit the temporal
            # guard; this only makes the existing rejection more informative.
            if not later and balance_day == day:
                self._require_absorbable_empty_pool(product, qty, value, action)
            raise invalid(f"商品 {product.name} 本次回填后的历史库存存在负量、负值或零数量残值，未记账。")
        # Even a current-day change must not leave a negative value with
        # positive quantity. A one-cent tolerance in a higher-level guard is
        # not permission to create an impossible physical inventory balance.
        return dated, bool(later)

    def require_current_stocktake_date(self, account_id, product_id, day):
        """An absolute count cannot silently use stock after its observation day."""
        dated = self._dated_rows(self._stock_moves(account_id, product_id), product_id)
        if any(move_day > day for move_day, _ in dated):
            raise BusinessError(code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                data={"details": f"商品 #{product_id} 盘点日期 {day} 后已有库存流水，"
                                 "不能以今天的库存和成本反推原盘点差额。请核对历史盘点及其后原始业务。"},
                ai_instruction="STOP_RETRYING. 保留实际盘点日期及原流水，不自动修改日期或重算已记成本。")

    @staticmethod
    def _outbound_terms(current_qty, book_value, unit_cost, requested):
        """Same tail/cap convention for the current and dated source pools."""
        computed_cost = line_amount_from(requested, unit_cost)
        book_value = book_value.quantize(Q2, rounding=ROUND_HALF_UP)
        remaining_qty = int(current_qty - requested)
        if remaining_qty == 0:
            out_cost = book_value
            rule = "last_outbound_remaining_value"
        else:
            out_cost = min(computed_cost, book_value)
            rule = "remaining_value_cap"
        cost_basis = None
        if out_cost != computed_cost:
            cost_basis = {
                "rule": rule,
                "quantity": str(requested),
                "average_cost": str(unit_cost),
                "computed_cost": str(computed_cost),
                "remaining_value": str(book_value),
                "booked_cost": str(out_cost),
                "rounding_tail": str((out_cost - computed_cost).quantize(Q2, rounding=ROUND_HALF_UP)),
                "rounding": "ROUND_HALF_UP/0.01",
            }
            if requested > 0:
                unit_cost = (out_cost / requested).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        return unit_cost, out_cost, book_value, remaining_qty, cost_basis

    def _safe_dated_outbound(self, product, requested, move_date, moves, book_value, remaining_qty):
        """Do not borrow later inventory or alter already recorded cost chains.

        Only a provably compatible insertion before subsequent fixed-price
        purchase receipts is admitted; later dependent outflows, returns and
        value adjustments require explicit historical correction, not rewrites.
        """
        day = as_business_date(move_date)
        dated = self._dated_rows(moves, product.id)
        later = [move for move_day, move in dated if move_day > day]
        if not later:
            return None
        earlier = [move for move_day, move in dated if move_day <= day]
        dated_qty, dated_value, dated_average = self._movement_pool(earlier, product.id)

        def invalid(details):
            return BusinessError(code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                data={"product_id": product.id, "business_date": day.isoformat(),
                      "details": details},
                ai_instruction="STOP_RETRYING. 核对实际业务日期、当日库存和后续已记成本；不借用未来库存，不改原日期重试。")

        if dated_qty != dated_qty.to_integral_value():
            raise invalid(f"商品 {product.name} 在业务日期 {day} 的库存数量不是可核实整数。")
        if dated_qty < requested:
            raise invalid(f"商品 {product.name} 在业务日期 {day} 仅有 {dated_qty} 件库存，"
                          f"本次需 {requested} 件；不能借用后来入库。")
        dated_unit, dated_cost, _, _, rounding_basis = self._outbound_terms(
            dated_qty, dated_value, dated_average, requested)
        self._require_dated_change(
            product, move_date, moves, -requested, -dated_cost, "出库", dated=dated,
        )
        # Later purchases have fixed source amounts. They do not need rewriting;
        # the final pool must be recalculated after the historical outbound.
        resulting_average = weighted_average(Decimal(remaining_qty), book_value - dated_cost)
        basis = {
            "rule": "dated_outbound",
            "business_date": day.isoformat(),
            "dated_average_cost": str(dated_average),
            "booked_cost": str(dated_cost),
            "average_cost": str(resulting_average),
        }
        if rounding_basis:
            basis["dated_rounding_basis"] = rounding_basis
        return dated_unit, dated_cost, basis

    def prepare_outbound_cost(self, account_id, product, quantity, *, move_date):
        """Shared actual date and L1/L2 cost source for planning and posting."""
        product_id = product.id
        inv = self.db.query(Inventory).filter_by(
            account_id=account_id, product_id=product_id).with_for_update().one_or_none()
        if inv is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"商品 {product.name} 无库存记录"})
        moves = self._stock_moves(account_id, product_id)
        current_qty, book_value, current_average = self._current_pool(account_id, product_id, moves)
        requested = Decimal(str(quantity))
        if (not requested.is_finite() or requested<=0 or requested!=requested.to_integral_value()
                or not current_qty.is_finite() or current_qty!=current_qty.to_integral_value()):
            raise BusinessError(code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                data={"details": f"商品 {product.name} 实际库存和出库数量必须为可核实整数，不截断数量"})
        if current_qty < requested:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"库存不足: {product.name} 当前库存{current_qty}, 需要出库{quantity}"})
        unit_cost, out_cost, book_value, remaining_qty, cost_basis = self._outbound_terms(
            current_qty, book_value, current_average, requested)
        dated = self._safe_dated_outbound(product, requested, move_date, moves, book_value, remaining_qty)
        if dated is not None:
            unit_cost, out_cost, cost_basis = dated
        return inv, unit_cost, requested, out_cost, book_value, remaining_qty, cost_basis

    def force_outbound(self, account_id: int, product_id: int, quantity: int,
                       source_type: str, source_id: int,
                       operator: str,
                       move_date: datetime = None) -> Decimal:
        """强制出库（跳过幂等检查），用于 RestoreOrderHandler / 明细更新重建等场景。

        注意：此处的 "force" 仅指跳过 (source_type, source_id) 的幂等检查，
        **并非跳过非负校验**。底层 _record_outbound 仍会校验
        inv.quantity < quantity 并在库存不足时抛 BusinessError。
        因此本方法不会产生负库存——与 outbound 的非负约束一致。

        move_date 由调用方传入正确的业务日期（如 order.sale_date_l1）。
        """
        return self._record_outbound(account_id, product_id, quantity,
                                     source_type, source_id, operator, move_date)

    def force_inbound(self, account_id: int, product_id: int, quantity: int,
                      unit_price: Decimal, source_type: str, source_id: int,
                      operator: str,
                      move_date: datetime = None) -> dict:
        """强制入库（跳过幂等检查），用于订单恢复/明细全量替换后重建库存流水

        与 force_outbound 对称：当同一 source_id 已有入库流水（如订单被取消后恢复、
        明细全量替换后重建）时，普通 inbound 会因幂等直接返回而不写新流水，
        导致库存与实际业务脱节。此方法跳过幂等检查，始终写入新的 StockMove。
        """
        return self.inbound(account_id, product_id, quantity, unit_price,
                            source_type, source_id,
                            operator=operator, move_date=move_date, force=True)

    @reads(Product.track_inventory_l3)
    @writes(StockMove.quantity_l1)
    @writes(StockMove.unit_cost_l2)
    @writes(StockMove.total_cost_l2)
    @writes(StockMove.move_date_l1)
    @derives(Inventory.quantity_l4, from_fields=[StockMove.quantity_l1])
    @derives(Inventory.total_value_l4, from_fields=[StockMove.total_cost_l2])
    @reads(StockMove.unit_cost_l2)
    @reads(StockMove.total_cost_l2)
    def reverse(self, account_id: int, product_id: int, quantity: int,
                unit_cost: Decimal, source_type: str, source_id: int,
                operator: str,
                source_id_override: Optional[int] = None,
                force: bool = False,
                move_date: Optional[datetime] = None,
                total_cost_override: Optional[Decimal] = None,
                cause_source_type: Optional[str] = None,
                cause_source_id: Optional[int] = None) -> None:
        """红冲库存移动（用于取消订单 / 部分退货 / 明细更新冲红）

        写一条方向相反的 StockMove，更新缓存。

        - 整单取消：不传 source_id_override，使用 (source_type_reversal, source_id) 做幂等检查
        - 部分退货：传 source_id_override=return_id（退货单或红票主键），
          StockMove.source_id 字段使用 return_id 避免与整单冲销的幂等冲突；
          传入 move_date 时采用退货或红票记账日。
        - 明细更新冲红：传 force=True 跳过幂等检查，并取最近一次正向流水作为冲红基准
          （同一 source_id 经过"冲红+重建"后会有多条正向流水，需冲红最近一条而非最早一条）。

        幂等键 = (source_type_reversal, actual_sid, product_id, cause_source_type, cause_source_id)：
        起因来源不同即为两次独立冲红，互不拦（不同单据表主键取值域重叠，仅靠前三项会撞键）。
        """
        require_explicit_operator(operator)
        if (cause_source_type is None) != (cause_source_id is None):
            provided = "cause_source_type" if cause_source_type is not None else "cause_source_id"
            missing = "cause_source_id" if cause_source_type is not None else "cause_source_type"
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"provided": provided, "missing": missing,
                      "details": f"冲红起因来源必须成对：只传了 {provided}，没传 {missing}；"
                                 "类型与标识要么都传，要么都不传"},
            )

        product = self._get_product(account_id, product_id)
        rev_source_type = f"{source_type}_reversal"
        actual_sid = source_id_override if source_id_override is not None else source_id
        existing = self.db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == rev_source_type,
            models.StockMove.source_id == actual_sid,
            models.StockMove.product_id == product_id,
            models.StockMove.cause_source_type == cause_source_type,
            models.StockMove.cause_source_id == cause_source_id,
        ).first()
        if existing and not force:
            return

        # 自动从原始 StockMove 获取正确成本（处理价税分离后的差异）
        # 同时判断原始方向：正数=入库(采购)，负数=出库(销售)
        # force 模式下取最近一条正向流水（"冲红+重建"后有多条，需冲红最近一条）
        orig_query = self.db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == source_type,
            models.StockMove.source_id == source_id,
            models.StockMove.product_id == product_id,
        )
        if force:
            original = orig_query.order_by(models.StockMove.id.desc()).first()
        else:
            original = orig_query.first()
        # 有原流水就按原流水冲回，不能用今天的商品设置抹掉历史出入库。
        if original is None and not product.track_inventory_l3:
            return
        if original is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"找不到原始库存流水: source_type={source_type}, source_id={source_id}, product_id={product_id}"},
            )
        rev_qty = Decimal(str(quantity))
        effective_unit_cost, rev_cost = stock_reversal_cost(original, rev_qty)
        is_inbound = original.quantity_l1 > 0
        sign = Decimal("-1") if is_inbound else Decimal("1")
        if total_cost_override is not None:
            rev_cost = abs(Decimal(str(total_cost_override))).quantize(Q2, rounding=ROUND_HALF_UP)
            if rev_qty != 0:
                effective_unit_cost = (rev_cost / rev_qty).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        move_date = move_date or self._get_move_date(source_type, source_id)
        if original.move_date_l1 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field_label": f"商品 #{product_id} 原库存流水 #{original.id} 的业务日期"},
            )
        if as_business_date(move_date) < as_business_date(original.move_date_l1):
            raise BusinessError(
                code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                data={"product_id": product_id, "business_date": as_business_date(move_date).isoformat(),
                      "details": "库存冲红日期不能早于原库存流水的业务日期。"},
            )
        move = models.StockMove(
            product_id=product_id,
            account_id=account_id,
            quantity_l1=rev_qty * sign,
            unit_cost_l2=effective_unit_cost,
            total_cost_l2=rev_cost,
            source_type=rev_source_type,
            source_id=actual_sid,
            ref_source_id=source_id if source_id_override is not None else None,
            cause_source_type=cause_source_type,
            cause_source_id=cause_source_id,
            move_date_l1=move_date,
        )

        inv = self.db.query(models.Inventory).filter(
            models.Inventory.account_id == account_id,
            models.Inventory.product_id == product_id,
        ).with_for_update().first()
        if not inv:
            # 追踪商品的正常序列里 reverse 之前必有缓存行（inbound 建行，缺则建）；
            # 缓存行缺失 = 数据不一致：静默 return 会留下已写入的冲红流水、
            # 缓存不更新、AS-03 被跳过（明细与总账从此背离），显式拒绝（R2b/P-8）。
            raise BusinessError(
                code=ErrorCode.INVENTORY_CACHE_ROW_MISSING,
                data={"product_id": product_id},
            )

        moves = self._stock_moves(account_id, product_id)
        old_qty, old_value, _ = self._current_pool(account_id, product_id, moves)
        if is_inbound and old_qty < rev_qty:
            raise BusinessError(
                code=ErrorCode.INVENTORY_INSUFFICIENT,
                message=f"库存不足，无法退货。商品: {product.name}，当前库存: {old_qty}，退货数量: {rev_qty}",
                data={"required": float(rev_qty), "current": float(old_qty)},
            )
        self._require_dated_change(
            product, move_date, moves, rev_qty * sign, rev_cost * sign, "冲红",
        )

        if is_inbound:
            # 采购入库反向 = 采购退货 → 库存减少
            self._require_absorbable_empty_pool(
                product, old_qty - rev_qty, old_value - rev_cost, "冲回采购库存",
            )
            inv.quantity_l4 -= quantity
        else:
            self._require_absorbable_empty_pool(product, old_qty, old_value, "冲回销售出库")
            inv.quantity_l4 += quantity
        self.db.add(move)
        # rev_cost 为金额绝对值，账面价值的增减同样用 sign（与 quantity_l1 同向）表达
        inv.total_value_l4 = (old_value + rev_cost * sign).quantize(Q2, rounding=ROUND_HALF_UP)
        new_qty = Decimal(str(inv.quantity_l4))
        inv.average_cost_l4 = weighted_average(new_qty, Decimal(str(inv.total_value_l4)))
        self.db.flush()

        # AS-03 库存账面价值一致性校验(Inventory.total_value == Σ StockMove.total_cost)
        enforce_rules(self.db, ["AS-03"], {"product_id": product_id})
