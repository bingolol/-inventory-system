"""财务引擎 — 会计凭证生成/冲红的唯一入口

所有业务操作（采购入库、销售出库）通过此引擎生成会计凭证，
业务代码不再手写 JournalEngine source dict。
"""
from decimal import Decimal
from typing import Optional, List
from sqlalchemy.orm import Session
import models
from finance_integration import post_journal, reverse_journal
from operation_result import EntityType
from utils import Q2
# BR-27: 税额是实体字段，引擎只读不推导
from errors import BusinessError, ErrorCode
from enums import OrderStatus
from lineage import reads, TIER_L3
from policy.vat_facts import VAT_GENERAL_DEFAULT_RATE, VAT_SMALL_SCALE_SYNDICATED_RATE
from services.taxpayer_history import resolve_identity_record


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
    @reads("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
    def _vat_deduction(account) -> bool:
        if account is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "账户信息缺失，无法判断进项税抵扣资格"})
        return account.taxpayer_type_l3 == "general"

    @staticmethod
    @reads("TaxpayerTypeHistory.taxpayer_type_l3", tier=TIER_L3, source="policy")
    def _vat_rate(taxpayer_type: str) -> Decimal:
        """按业务日期解析出的身份返回默认增值税率

        注意：此方法仅提供默认税率，用于小规模纳税人销售价税分离的兜底场景。
        - 一般纳税人：默认 13%，但实际销售时以行项 item.tax_rate_l1 为准（支持 13%/9%/6% 多税率商品）
        - 小规模纳税人：法定征收率 3%（减按 1% 征收的优惠在 AccountingEngine.calculate_vat 中处理）
        """
        return (VAT_GENERAL_DEFAULT_RATE.value if taxpayer_type == "general"
                else VAT_SMALL_SCALE_SYNDICATED_RATE.value)

    @reads("TaxpayerTypeHistory.taxpayer_type_l3", tier=TIER_L3, source="policy")
    def _account_config(self, business_date) -> dict:
        """按业务日期解析纳税人身份；无法判定时抛错，调用方不得生成凭证。"""
        identity = resolve_identity_record(self.db, self.account, business_date)
        taxpayer_type = identity["taxpayer_type_l3"]
        return {
            "enable_vat_deduction": taxpayer_type == "general",
            "taxpayer_type": taxpayer_type,
            "vat_rate": self._vat_rate(taxpayer_type),
        }

    def record_purchase(self, order, *, force=False):
        if not order or not order.items:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "采购单无明细，无法生成凭证"}
            )

        config = self._account_config(order.purchase_date_l1)

        # 进项税可抵扣 = 一般纳税人 + 专票（普票不可抵扣，即使一般纳税人）
        from enums import InvoiceDirection, InvoiceType
        purchase_invoice = None
        if order.auto_generated_from:
            purchase_invoice = self.db.query(models.Invoice).filter(
                models.Invoice.account_id == self.account_id,
                models.Invoice.invoice_no == order.auto_generated_from,
                models.Invoice.is_reversed == False,
            ).first()
        if not purchase_invoice:
            purchase_invoice = self.db.query(models.Invoice).filter(
                models.Invoice.account_id == self.account_id,
                models.Invoice.related_order_type == "purchase_order",
                models.Invoice.related_order_id == order.id,
                models.Invoice.direction == InvoiceDirection.IN,
                models.Invoice.is_reversed == False,
            ).first()
        if purchase_invoice and purchase_invoice.invoice_type == InvoiceType.ORDINARY:
            config["enable_vat_deduction"] = False
        if order.input_tax_deducted_l1 is not None:
            config['enable_vat_deduction'] = config['enable_vat_deduction'] and order.input_tax_deducted_l1

        enable_vat = config["enable_vat_deduction"]

        if order.total_price_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "采购单总价不可为空"})
        if order.tax_amount_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "采购单税额不可为空"})
        total_with_tax = Decimal(str(order.total_price_l1))
        tax_amount = Decimal(str(order.tax_amount_l1))
        total_without_tax = (total_with_tax - tax_amount).quantize(Q2)

        items = []
        from utils.price import allocate_amount
        ordered_items = sorted(order.items, key=lambda item: item.id)
        gross_costs = (allocate_amount([item.total_price_l1 for item in ordered_items], total_with_tax)
                       if order.input_tax_deducted_l1 is False else None)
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
            total_with_tax_per_item = (item.total_price_l1 / total_without_tax * total_with_tax).quantize(Q2) if total_without_tax and total_without_tax != 0 else Decimal("0")
            if gross_costs is not None:
                total_with_tax_per_item = gross_costs[index]
            items.append({
                "product_id": item.product_id,
                "total_price": item.total_price_l1,
                "total_with_tax": total_with_tax_per_item,
                "track_inventory": track_inv,
            })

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
            "payment_method": getattr(order, "payment_method", "company"),
            "inventory_account_code": order.inventory_account_code_l3 or '1405',
        }
        return post_journal(self.db, self.account_id, EntityType.PURCHASE_ORDER, source, force=force)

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
        total_without_tax = (total_with_tax - tax_amount).quantize(Q2)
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
                    "unit_cost": str(item.unit_cost_l2) if item.unit_cost_l2 else "0",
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

    def reverse_purchase(self, order_id: int, *, force=False):
        self._resolve_order(order_id, models.PurchaseOrder)
        return reverse_journal(self.db, self.account_id, EntityType.PURCHASE_ORDER, order_id, force=force)

    def reverse_sale(self, order_id: int, *, force=False):
        self._resolve_order(order_id, models.SaleOrder)
        return reverse_journal(self.db, self.account_id, EntityType.SALE_ORDER, order_id, force=force)
