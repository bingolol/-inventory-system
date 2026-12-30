"""财务引擎 — 会计凭证生成/冲红的唯一入口

所有业务操作（采购入库、销售出库）通过此引擎生成会计凭证，
业务代码不再手写 JournalEngine source dict。
"""
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy.orm import Session
import models
from models import TaxpayerTypeHistory
from finance_integration import post_journal, reverse_journal
from operation_result import EntityType
from utils import Q2
# BR-27: 税额是实体字段，引擎只读不推导
from domain.line_tax import LineTax, require_balanced, resolve_line_tax, summarize_lines
from errors import BusinessError, ErrorCode
from enums import CertificationStatus
from lineage import reads
from policy.taxpayer_context import context_for_date, context_for_taxpayer_type


def _raise_purchase_line_mismatch(item):
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"商品 {item.product_id} 行不含税+行税额≠行含税"},
    )


def _require_tracked(tracked: dict, product_id) -> bool:
    """商品的「是否追踪库存」必须查到：缺行即拒，不默认 True（§2.9 bool_truth_field）。

    主数据里没有这个商品行时，默认按追踪处理会让凭证走库存科目，而实际商品可能
    是服务类（不结转成本）——缺值与显式 True 必须可区分。
    """
    if product_id not in tracked:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "product.track_inventory_l3", "field_label": "商品是否追踪库存"},
        )
    return tracked[product_id]


class FinanceEngine:
    def __init__(self, db: Session, account_id: int):
        self.db = db
        self.account_id = account_id
        self._account = None

    @property
    def account(self):
        if self._account is None:
            self._account = self.db.get(models.Account, self.account_id)
        return self._account

    @staticmethod
    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    def _vat_rate(taxpayer_type: str) -> Decimal:
        """按业务日期解析出的身份返回默认增值税率

        身份段→税率的对应集中定义在 policy.taxpayer_context，
        本方法不再自带 general/小规模分支（#83）。
        - 一般纳税人：默认 13%，但实际销售时以行项 item.tax_rate_l1 为准（支持 13%/9%/6% 多税率商品）
        - 小规模纳税人：法定征收率 3%（减按 1% 征收的优惠在 AccountingEngine.calculate_vat 中处理）
        """
        return context_for_taxpayer_type(taxpayer_type).default_vat_rate

    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    def _account_config(self, business_date) -> dict:
        """按业务日期解析纳税人身份；无法判定时抛错，调用方不得生成凭证。"""
        context = context_for_date(self.db, self.account, business_date)
        return {
            "enable_vat_deduction": context.enable_vat_deduction,
            "taxpayer_type": context.taxpayer_type,
            "vat_rate": context.default_vat_rate,
        }

    def _purchase_invoice(self, order):
        """查找采购单对应的进项发票（票种与税额的真相源）"""
        from enums import InvoiceDirection
        if order.source_invoice_id is not None:
            invoice=self.db.query(models.Invoice).filter_by(account_id=self.account_id,id=order.source_invoice_id,
                direction=InvoiceDirection.IN,is_red_invoice=False,is_reversed=False).one_or_none()
            if invoice is None or invoice.invoice_no!=order.auto_generated_from or (
                    invoice.related_order_id is not None and (invoice.related_order_type!=EntityType.PURCHASE_ORDER.value or invoice.related_order_id!=order.id)):
                raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"采购实际初始发票与原单关系不一致"})
            return invoice
        # Legacy exact inverse relation may prove the original; same-number rows
        # without this relation cannot establish the original accounting source.
        query=self.db.query(models.Invoice).filter_by(account_id=self.account_id,
                related_order_type=EntityType.PURCHASE_ORDER.value,related_order_id=order.id,
                direction=InvoiceDirection.IN,is_red_invoice=False,is_reversed=False)
        if order.auto_generated_from:
            rows=query.filter_by(invoice_no=order.auto_generated_from).all()
            if len(rows)!=1:raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"source_invoice_id","field_label":"旧采购实际唯一原发票关系"})
            return rows[0]
        # The original no-invoice purchase fact was explicitly without deductible
        # input VAT; later supplementary invoice has its own correction contract.
        if order.source_type=="no_invoice":return None
        rows=query.all()
        if len(rows)>1:raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"旧采购原发票归属不唯一"})
        return rows[0] if rows else None

    def input_vat_deductible(self, order, config=None) -> bool:
        """进项税是否可抵扣（决定借 222102 还是并入存货成本）

        - 一般纳税人 + 已认证专票：可抵扣；未认证专票税额随存货成本入账（GT-D06）。
        - 普通发票、小规模纳税人：一律不可抵扣。
        - 发票缺失时票种未知，不得推断可抵扣；仅用户明确确认已抵扣时按可抵扣处理。
        """
        from enums import InvoiceType
        if config is None:
            config = self._account_config(order.purchase_date_l1)
        if not config["enable_vat_deduction"]:
            return False
        invoice = self._purchase_invoice(order)
        if invoice is None:
            return order.input_tax_deducted_l1 is True
        if invoice.invoice_type == InvoiceType.ORDINARY:
            return False
        # 专票只有已认证才计入可抵扣进项税额（GT-D06）：未认证时税额随成本入账，
        # 认证时由补票价税分离把税额从存货转出到 222102，账面与申报同源。
        return invoice.certification_status_l3 == CertificationStatus.CERTIFIED

    @staticmethod
    @reads(models.PurchaseItem.tax_amount_l1)
    @reads(models.PurchaseItem.amount_with_tax_l1)
    def require_known_line_tax_allocation(order):
        """多行含税采购必须有票面逐行税额，且行/票合计一致。"""
        items = list(order.items)
        if len(items) <= 1:
            return
        header_tax_value = order.tax_amount_l1
        # header_tax_value 为 None 时不能当 0 用：那会让下面的「行合计与整票一致」校验
        # 拿 0 去比行税额，把「整票税额没录」误判成「行合计不平」，也可能反向掩盖真实差异。
        # 缺值统一走 resolve_line_tax 的缺值报错路径（下方 else 分支）。
        header_tax = (Decimal(str(header_tax_value)).quantize(Q2, rounding=ROUND_HALF_UP)
                      if header_tax_value is not None else None)
        has_evidence = all(
            item.tax_amount_l1 is not None and item.amount_with_tax_l1 is not None
            for item in items
        )
        if has_evidence:
            values = []
            for item in items:
                value = LineTax(
                    net=Decimal(str(item.total_price_l1)),
                    tax=Decimal(str(item.tax_amount_l1)),
                    gross=Decimal(str(item.amount_with_tax_l1)),
                )
                require_balanced(
                    value,
                    on_mismatch=lambda line, it=item: _raise_purchase_line_mismatch(it),
                )
                values.append(value)
            line_tax, line_gross = summarize_lines(values)[1:]
            # 整票税额缺失（header_tax is None）时不能宣称「行合计与整票一致」——
            # 没有可比对象。交给 resolve_line_tax 走缺值报错，不静默通过。
            if header_tax is None:
                resolve_line_tax(
                    None,
                    line_count=len(items),
                    header_tax=None,
                    missing_code=ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED,
                    missing_data={},
                )
                return
            if line_tax != header_tax or line_gross != Decimal(str(order.total_price_l1)).quantize(Q2, rounding=ROUND_HALF_UP):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": (
                        f"采购行合计与整票不平：行税额 {line_tax}/{header_tax}，"
                        f"行含税 {line_gross}/{order.total_price_l1}"
                    )},
                )
            return
        resolve_line_tax(
            None,
            line_count=len(items),
            header_tax=header_tax_value,
            missing_code=ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED,
            missing_data={},
        )

    def purchase_cost_basis(self, order, config=None):
        """采购成本前置的唯一入口：行税额证据、抵扣判定与成本口径一次取齐。"""
        self.require_known_line_tax_allocation(order)
        if config is None:
            config = self._account_config(order.purchase_date_l1)
        enable_vat = self.input_vat_deductible(order, config)
        costs = None if enable_vat else self._non_deductible_purchase_costs(order)
        return enable_vat, costs

    def non_deductible_purchase_costs(self, order):
        """按票面行含税额取不可抵扣成本；单行票沿用整票价税合计（口径11），多行缺行含税额直接拒绝。"""
        self.require_known_line_tax_allocation(order)
        return self._non_deductible_purchase_costs(order)

    def _non_deductible_purchase_costs(self, order):
        items = sorted(order.items, key=lambda item: item.id)
        if all(item.amount_with_tax_l1 is not None for item in items):
            costs = [Decimal(str(item.amount_with_tax_l1)).quantize(Q2, rounding=ROUND_HALF_UP) for item in items]
        elif len(items) == 1:
            costs = [Decimal(str(order.total_price_l1)).quantize(Q2, rounding=ROUND_HALF_UP)]
        else:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={
                    "field": "PurchaseItem.amount_with_tax_l1",
                    "field_label": "采购行含税额",
                    "product_ids": [item.product_id for item in items
                                    if item.amount_with_tax_l1 is None],
                },
            )
        total = sum(costs, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
        if total != Decimal(str(order.total_price_l1)).quantize(Q2, rounding=ROUND_HALF_UP):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"采购行含税合计 {total} ≠ 订单价税合计 {order.total_price_l1}"},
            )
        return costs

    def purchase_journal_source(self, order):
        if not order or not order.items:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "采购单无明细，无法生成凭证"}
            )
        config = self._account_config(order.purchase_date_l1)
        enable_vat, gross_costs = self.purchase_cost_basis(order, config)
        config["enable_vat_deduction"] = enable_vat

        if order.total_price_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "采购单总价不可为空"})
        if order.tax_amount_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "采购单税额不可为空"})
        total_with_tax = Decimal(str(order.total_price_l1))
        tax_amount = Decimal(str(order.tax_amount_l1))
        total_without_tax = (total_with_tax - tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)

        items = []
        ordered_items = sorted(order.items, key=lambda item: item.id)
        for index, item in enumerate(ordered_items):
            product = self.db.query(models.Product).filter(
                models.Product.id == item.product_id,
                models.Product.account_id == self.account_id,
            ).first()
            if not product:
                raise BusinessError(
                    code=ErrorCode.ORDER_NOT_FOUND,
                    data={"order_type": "商品", "order_id": item.product_id},
                )
            track_inv = product.track_inventory_l3
            if gross_costs is not None:
                total_with_tax_per_item = gross_costs[index]
            elif item.amount_with_tax_l1 is not None:
                total_with_tax_per_item = Decimal(str(item.amount_with_tax_l1)).quantize(Q2, rounding=ROUND_HALF_UP)
            else:
                total_with_tax_per_item = (item.total_price_l1 / total_without_tax * total_with_tax).quantize(Q2, rounding=ROUND_HALF_UP) if total_without_tax and total_without_tax != 0 else Decimal("0")
            items.append({
                "product_id": item.product_id,
                "total_price": item.total_price_l1,
                "total_with_tax": total_with_tax_per_item,
                "track_inventory": track_inv,
            })

        inventory_account_code = order.inventory_account_code_l3
        if inventory_account_code is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "PurchaseOrder.inventory_account_code_l3",
                      "field_label": "采购订单库存科目",
                      "purchase_order_id": order.id},
                ai_instruction="STOP_RETRYING. 未完成采购单先在采购单更新接口补 inventory_account_code（1403/1405）；"
                               "已完成采购单先冲红/取消，补齐后再恢复。",
            )
        source = {
            "partner_id": order.supplier_id or 0,
            "total_with_tax": total_with_tax,
            "total_without_tax": total_without_tax,
            "tax_amount": tax_amount,
            "items": items,
            "source_model": EntityType.PURCHASE_ORDER,
            "source_id": order.id,
            "date": order.purchase_date_l1,
            "account_config": config,
            # 付款方式是采购单自身的非空列（真相源），缺值由列约束拦住，不在引擎里猜 company
            "payment_method": order.payment_method,
            "inventory_account_code": inventory_account_code,
        }
        return source

    def record_purchase(self, order, *, force=False):
        return post_journal(self.db,self.account_id,EntityType.PURCHASE_ORDER,self.purchase_journal_source(order),force=force)

    def record_sale(self, order, *, force=False):
        if not order or not order.items:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "销售单无明细，无法生成凭证"}
            )

        if order.total_price_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "销售单总价不可为空"})
        if order.tax_amount_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "销售单税额不可为空"})
        total_with_tax = Decimal(str(order.total_price_l1))
        tax_amount = Decimal(str(order.tax_amount_l1))
        total_without_tax = (total_with_tax - tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)
        # 追踪库存标记随 item 进凭证：无流水时只有追踪商品该拒，人力/服务类商品本就没有流水
        product_ids = [item.product_id for item in order.items]
        tracked = {p.id: bool(p.track_inventory_l3) for p in self.db.query(models.Product).filter(
            models.Product.id.in_(product_ids)).all()}
        source = {
            "partner_id": order.customer_id or 0,
            "total_with_tax": total_with_tax,
            "total_without_tax": total_without_tax,
            "tax_amount": tax_amount,
            "items": [
                {
                    "product_id": item.product_id,
                    "quantity": item.quantity_l1,
                    "unit_price": str(item.unit_price_l1),
                    # 布尔真相源：主数据查不到该商品行即拒，不默认按「追踪库存」处理
                    # （缺值与显式 True 不可区分，且它决定进不进 COGS 取数路径）
                    "track_inventory": _require_tracked(tracked, item.product_id),
                }
                for item in order.items
            ],
            "source_model": EntityType.SALE_ORDER,
            "source_id": order.id,
            "date": order.sale_date_l1,
            "account_config": self._account_config(order.sale_date_l1),
        }
        return post_journal(self.db, self.account_id, EntityType.SALE_ORDER, source, force=force)

    def _resolve_order(self, order_id: int, model):
        order = self.db.query(model).filter(
            model.id == order_id,
            model.account_id == self.account_id,
        ).first()
        if not order:
            order_type = "销售单" if model.__name__ == "SaleOrder" else "采购单"
            raise BusinessError(
                code=ErrorCode.ORDER_NOT_FOUND,
                data={"order_type": order_type, "order_id": order_id},
            )
        return order

    def reverse_purchase(self, order_id: int, *, force=False,reversal_date=None):
        self._resolve_order(order_id, models.PurchaseOrder)
        return reverse_journal(self.db, self.account_id, EntityType.PURCHASE_ORDER, order_id, force=force,reversal_date=reversal_date)

    def reverse_sale(self, order_id: int, *, force=False,reversal_date=None):
        self._resolve_order(order_id, models.SaleOrder)
        return reverse_journal(self.db, self.account_id, EntityType.SALE_ORDER, order_id, force=force,reversal_date=reversal_date)
