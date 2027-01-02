"""OrderIntake — 销售/采购订单共享的 intake seam

负责校验、单号、items 创建、总额计算等共性逻辑。
类型专有差异通过 OrderIntakeAdapter 注入，避免 create_sale_order /
create_purchase_order 之间大量代码重复。
"""

from abc import ABC, abstractmethod
from calendar import monthrange
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import models
from domain.invoice_lines import reject_duplicate_products
from utils.sequencer import next_order_no as gen_order_no
from crud.products import get_product
from domain.line_tax import LineTax, require_balanced
from domain.sale_order import SaleOrderDomain
from enums import OrderStatus, OrderType, PAYMENT_METHOD_VALUES, PAYMENT_STATUS_VALUES, OrderSourceKind
from errors import BusinessError, ErrorCode
from events import emit
from lineage import writes
from policy.business_date import is_future_business_date
from policy.entity_profile import vat_deduction_enabled
from rules import enforce_rules
from utils import _d, Q2
from utils.price import tax_from_rate, line_amount_from, ROUND_HALF_UP
from account_codes import INVENTORY_GOODS, INVENTORY_ACCOUNT_CODES


def _require_bool(kwargs: dict, key: str, label: str) -> bool:
    """布尔真相源取值：缺值与显式 False 不可区分，缺值一律拒（§2.9 bool_truth_field）。

    kwargs.get(key, True) 这类写法会让「没问过」和「问过且为真」长得一模一样，
    进而决定进不进 COGS/取数路径——所以缺值必须抛 TRUTH_SOURCE_FIELD_MISSING，
    由调用方向用户追问后显式传 True/False。
    """
    if key not in kwargs or kwargs[key] is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": key, "field_label": label},
        )
    return bool(kwargs[key])


def _require_choice(kwargs, key, label, choices):
    """正式来源已明确的值才可持久化；缺值不转为公司或未付款。"""
    value = kwargs.get(key)
    if value is None:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": key, "field_label": label})
    if not isinstance(value, str) or value not in choices:
        raise BusinessError(ErrorCode.VALIDATION_ERROR,
                            data={"details": f"{label}不合法", "field": key})
    return value


def _raise_order_line_mismatch(product_id, line):
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": (
            f"商品 {product_id} 行不含税 {line.net} + 行税额 "
            f"{line.tax} ≠ 行含税 {line.gross}"
        )},
    )


# ═══════════════════════════════════════════════════════════
# Adapter 接口
# ═══════════════════════════════════════════════════════════

class OrderIntakeAdapter(ABC):
    """销售/采购 intake 适配器接口。"""

    line_tax_fields = False
    # 是否支持「无票」入口：基类默认关闭；销售/采购 adapter 各自显式打开
    # （#314 无票采购、#328 无票销售），避免这条参数变成通用后门。
    supports_no_invoice = False

    @property
    @abstractmethod
    def order_type_label(self) -> str: ...

    @property
    @abstractmethod
    def order_prefix(self) -> str: ...

    @property
    @abstractmethod
    def order_model(self) -> type: ...

    @property
    @abstractmethod
    def item_model(self) -> type: ...

    @property
    @abstractmethod
    def date_field(self) -> str: ...

    @property
    @abstractmethod
    def initial_status(self) -> str: ...

    @abstractmethod
    def build_order_kwargs(self, *, partner_id: Optional[int], date_value: datetime,
                           notes: str, image_url: str, **kwargs) -> Dict[str, Any]: ...

    @abstractmethod
    def apply_status_transition(self, order: Any) -> None: ...

    @abstractmethod
    def emit_created_event(self, *, db: Any, account_id: int, order: Any,
                           operator: str, deduct_inventory: bool, log_action: str,
                           log_detail: str) -> None: ...

    @abstractmethod
    def post_create_checks(self, *, db: Any, account_id: int, order: Any,
                           date_value: datetime) -> None: ...


class SaleIntakeAdapter(OrderIntakeAdapter):
    """销售单 intake 适配器。"""

    # 无票销售与无票采购是两条独立通道：销售侧由专门的命令显式声明来源形态，
    # 通用 CreateOrder 仍只接受发票驱动（见 _order.py 的架构门禁）。
    supports_no_invoice = True
    order_type_label = "销售单"
    order_prefix = "SO"
    order_model = models.SaleOrder
    item_model = models.SaleItem
    date_field = "sale_date_l1"
    initial_status = OrderStatus.PENDING

    def build_order_kwargs(self, *, partner_id, date_value, notes, image_url, **kwargs):
        source_type = kwargs.get("source_type")
        if source_type is None and kwargs.get("auto_generated_from"):
            # 有发票号即发票驱动，是事实不是猜测；无票销售的来源形态由调用方显式声明。
            source_type = OrderSourceKind.INVOICE
        return {
            "customer_id": partner_id,
            "order_type": OrderType.RETAIL,
            "payment_status": _require_choice(kwargs, "payment_status", "收款状态", PAYMENT_STATUS_VALUES),
            # 布尔真相源：缺值与显式 False 不可区分，缺值一律拒（§2.9 bool_truth_field）
            "has_invoice_l1": _require_bool(kwargs, "has_invoice", "是否有发票"),
            "status": kwargs.get("initial_status", self.initial_status),
            "notes": notes,
            "image_url": image_url,
            "auto_generated_from": kwargs.get("auto_generated_from"),
            "source_type": source_type,
            "idempotency_key": kwargs.get("idempotency_key"),
            "evidence": kwargs.get("evidence"),
            "total_price_l1": Decimal("0"),
            "tax_amount_l1": _d(kwargs.get("tax_amount")),
            self.date_field: date_value,
        }

    def apply_status_transition(self, order):
        domain = SaleOrderDomain.from_orm(order)
        violations = domain.validate()
        if violations:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"销售单校验失败: {'; '.join(violations)}"})
        domain.transition_to(OrderStatus.COMPLETED)
        order.status = domain.status

    def emit_created_event(self, *, db, account_id, order, operator, deduct_inventory,
                           log_action, log_detail):
        emit("sale_order.created", db=db, account_id=account_id, order=order,
             operator=operator, deduct_inventory=deduct_inventory,
             log_action=log_action, log_detail=log_detail)

    def post_create_checks(self, *, db, account_id, order, date_value):
        # AS-04 权责发生制校验：期间有销售订单时总账 6001 应有贷方发生额
        # 必须在财务 handler 生成凭证后执行，因此放在 emit 之后
        s_date = date_value.date() if isinstance(date_value, datetime) else date_value
        enforce_rules(db, ["AS-04"], {
            "account_id": account_id,
            "start_date": s_date.replace(day=1),
            "end_date": s_date.replace(day=monthrange(s_date.year, s_date.month)[1]),
        })


class PurchaseIntakeAdapter(OrderIntakeAdapter):
    """采购单 intake 适配器。"""

    line_tax_fields = True
    supports_no_invoice = True
    order_type_label = "采购单"
    order_prefix = "PO"
    order_model = models.PurchaseOrder
    item_model = models.PurchaseItem
    date_field = "purchase_date_l1"
    initial_status = OrderStatus.PENDING

    def build_order_kwargs(self, *, partner_id, date_value, notes, image_url, **kwargs):
        source_type = kwargs.get("source_type")
        if source_type is None and kwargs.get("auto_generated_from"):
            # 有发票号即发票驱动，是事实不是猜测；无发票号的来源形态由调用方显式声明。
            source_type = OrderSourceKind.INVOICE
        return {
            "supplier_id": partner_id,
            "inventory_account_code_l3": kwargs.get('inventory_account_code'),
            "input_tax_deducted_l1": kwargs.get('input_tax_deducted'),
            "order_type": OrderType.RETAIL,
            "payment_method": _require_choice(kwargs, "payment_method", "付款方式", PAYMENT_METHOD_VALUES),
            "payment_status": _require_choice(kwargs, "payment_status", "付款状态", PAYMENT_STATUS_VALUES),
            "status": kwargs.get("initial_status", self.initial_status),
            "notes": notes,
            "image_url": image_url,
            "auto_generated_from": kwargs.get("auto_generated_from"),
            "source_type": source_type,
            "evidence": kwargs.get("evidence"),
            "idempotency_key": kwargs.get("idempotency_key"),
            "total_price_l1": Decimal("0"),
            "tax_amount_l1": _d(kwargs.get("tax_amount")),
            self.date_field: date_value,
        }

    def apply_status_transition(self, order):
        order.status = OrderStatus.COMPLETED

    def emit_created_event(self, *, db, account_id, order, operator, deduct_inventory,
                           log_action, log_detail):
        emit("purchase_order.created", db=db, account_id=account_id, order=order,
             operator=operator, log_action=log_action, log_detail=log_detail)

    def post_create_checks(self, *, db, account_id, order, date_value):
        # 采购单暂无销售类权责发生制校验
        pass


# ═══════════════════════════════════════════════════════════
# 共享 intake 逻辑
# ═══════════════════════════════════════════════════════════

class OrderIntake:
    """订单创建 intake seam。

    通过 adapter 区分销售/采购，统一处理：
    - 商品明细校验（非空、无重复、必填字段）
    - 业务日期解析
    - 单号生成
    - 订单对象创建
    - 明细金额计算
    - 总额/税额回写
    - 状态转换
    - 领域事件触发
    - 后置准则校验
    """

    def __init__(self, adapter: OrderIntakeAdapter):
        self.adapter = adapter

    # 发票导入建采购单：行税额/行含税只在采购 adapter（line_tax_fields=True）落列，
    # 是进项抵扣与成本拆分的输入真相源
    @writes(models.PurchaseItem.tax_amount_l1)
    @writes(models.PurchaseItem.amount_with_tax_l1)
    def create_order(
        self,
        db: Any,
        account_id: int,
        operator: str,
        items: List[dict],
        business_date: Any,
        partner_id: Optional[int] = None,
        total_price: Optional[Any] = None,
        tax_amount: Optional[Any] = None,
        notes: str = "",
        image_url: str = "",
        order_no: Optional[str] = None,
        auto_generated_from: Optional[str] = None,
        source_invoice_id: Optional[int] = None,
        allow_no_invoice: bool = False,
        source_type: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        evidence: Optional[str] = None,
        **type_kwargs,
    ) -> Any:
        # 深度防御（project_memory「禁止直接使用 CreateOrder」）：
        # OrderIntake 是订单创建的最终汇聚点，防御任何绕过 CreateOrderHandler 的直接调用。
        # 只放行两种来源事实：发票驱动（auto_generated_from 非空）与显式声明的无票采购
        # （allow_no_invoice=True 且 adapter 支持）。两者互斥，不许同时声称。
        if auto_generated_from:
            inv=db.query(models.Invoice).filter_by(account_id=account_id,id=source_invoice_id,invoice_no=auto_generated_from,
                direction="out" if isinstance(self.adapter,SaleIntakeAdapter) else "in",is_red_invoice=False,is_reversed=False).one_or_none()
            if inv is None or inv.related_order_id is not None:
                raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"发票驱动必须来自同账实际未关联原蓝票ID，不接受票号字符串代替业务原次"})
        elif source_invoice_id is not None:
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"非发票驱动订单不能伪挂原发票"})
        if auto_generated_from and allow_no_invoice:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{self.adapter.order_type_label}不能同时声称发票驱动与无票采购"},
            )
        if allow_no_invoice and not self.adapter.supports_no_invoice:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{self.adapter.order_type_label}不支持无票录入"},
            )
        if not auto_generated_from and not allow_no_invoice:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{self.adapter.order_type_label}必须由发票驱动创建，禁止无发票订单录入。"
                    f"请通过 CreateInvoice(direction={'out' if isinstance(self.adapter, SaleIntakeAdapter) else 'in'}, "
                    f"{'sale_order_action' if isinstance(self.adapter, SaleIntakeAdapter) else 'purchase_order_action'}='auto_create') 创建。"},
                ai_instruction="STOP_RETRYING. OrderIntake 拒绝无 auto_generated_from 的直接调用。",
            )
        self.validate_lines(db, account_id, items, type_kwargs.get("inventory_account_code"))
        date_value = self._parse_date(business_date)
        # #83：未来业务日期允许录入，但单据挂起；不得静默把日期改成今天。
        suspended = is_future_business_date(date_value)
        # 所有必需事实在生成单号/写入订单前验证。
        order_values = self.adapter.build_order_kwargs(
            partner_id=partner_id,
            date_value=date_value,
            notes=notes,
            image_url=image_url,
            tax_amount=tax_amount,
            auto_generated_from=auto_generated_from,
            source_type=source_type,
            idempotency_key=idempotency_key,
            evidence=evidence,
            initial_status=self.adapter.initial_status,
            **type_kwargs,
        )
        if order_no is None:
            order_no = gen_order_no(db, account_id, self.adapter.order_prefix, date_value)
        order = self.adapter.order_model(
            account_id=account_id,
            order_no=order_no,
            **order_values,
        )
        # 来源票号与确认状态一起写入。持久化来源后，原单和明细不能继续变动。
        order.auto_generated_from = None
        db.add(order)
        db.flush()

        self.save_lines(db, account_id, order, items, tax_amount, total_price)

        if suspended:
            order.status = OrderStatus.SUSPENDED
            order.auto_generated_from = auto_generated_from
            order.source_invoice_id = source_invoice_id
            db.flush()
            # 挂起单据不转完成态：库存/凭证 handler 会据 status 早退，
            # 后置准则校验也不执行（本期没有该单据的凭证，执行会误报）。
            origin_label = (f"无票{self.adapter.order_type_label}" if allow_no_invoice
                            else f"发票 {auto_generated_from} 自动生成{self.adapter.order_type_label}")
            log_detail = (
                f"{origin_label} {order_no}: "
                f"业务日期 {date_value.date()} 为未来日期，单据挂起，不参与本期出数，"
                f"到期后需人工确认"
            )
        else:
            self.adapter.apply_status_transition(order)
            # 销售状态校验会读取明细，启用自动刷新的会话可能在查询前写库。
            order.auto_generated_from = auto_generated_from
            order.source_invoice_id = source_invoice_id
            db.flush()
            order_label = (f"无票{self.adapter.order_type_label}" if allow_no_invoice
                           else self.adapter.order_type_label)
            log_detail = (
                f"创建{order_label} {order_no}: {len(items)}项商品, 总价={order.total_price_l1}"
                if not auto_generated_from
                else f"发票 {auto_generated_from} 自动生成{self.adapter.order_type_label} {order_no}: 价税合计={order.total_price_l1}, 税额={order.tax_amount_l1}"
            )

        # adapter 决定是否扣减库存（销售单专用）
        deduct_inventory = type_kwargs.get("deduct_inventory", True)
        self.adapter.emit_created_event(
            db=db, account_id=account_id, order=order, operator=operator,
            deduct_inventory=deduct_inventory,
            log_action="create", log_detail=log_detail,
        )

        if not suspended:
            self.adapter.post_create_checks(db=db, account_id=account_id, order=order, date_value=date_value)

        db.flush()
        return order

    def _inventory_classification_code(self, inventory_account_code):
        if isinstance(self.adapter, SaleIntakeAdapter):
            # 销售按既定商品出库政策，并非用商品科目替代未核实的采购用途。
            if inventory_account_code not in (None, INVENTORY_GOODS):
                raise BusinessError(ErrorCode.VALIDATION_ERROR,
                                    data={"details": "销售出库须使用已分类的库存商品"})
            inventory_account_code = INVENTORY_GOODS
        else:
            inventory_account_code = _require_choice(
                {"inventory_account_code": inventory_account_code},
                "inventory_account_code", "采购库存科目", INVENTORY_ACCOUNT_CODES,
            )
        return inventory_account_code

    @staticmethod
    def _validate_product_classification(db, account_id, product_ids, inventory_account_code):
        from crud.inventory_classification import inventory_classification_state
        from domain.inventory_classification import require_inventory_classification
        codes, quantities = inventory_classification_state(db, account_id, product_ids)
        # 采购按订单库存科目校验；销售出库没有库存科目，按库存商品口径校验——
        # 材料必须先重分类为库存商品才能销售，不能用销售绕过分类护栏。
        require_inventory_classification(codes, quantities, inventory_account_code)

    def validate_lines(self, db, account_id, items, inventory_account_code=None):
        inventory_account_code = self._inventory_classification_code(inventory_account_code)
        self._validate_items(items)
        self._validate_product_classification(db, account_id, [item['product_id'] for item in items],
                                              inventory_account_code)

    def validate_saved_classification(self, db, account_id, order):
        """Recheck the original persisted product and usage facts before posting.

        A staged order is not a completed inventory classification. Between
        staging and posting, another completed purchase may have established a
        different classification. Never rely on the earlier successful check.
        """
        if order.account_id != account_id:
            raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "待入账原单归属与当前账本不一致"})
        if not order.items:
            raise BusinessError(ErrorCode.ORDER_EMPTY_ITEMS, data={"order_type": self.adapter.order_type_label})
        saved_code = None if isinstance(self.adapter, SaleIntakeAdapter) else order.inventory_account_code_l3
        inventory_account_code = self._inventory_classification_code(saved_code)
        self._validate_product_classification(db, account_id, [item.product_id for item in order.items],
                                              inventory_account_code)

    def save_lines(self, db, account_id, order, items, tax_amount, total_price=None):
        """建单和替换明细共用行金额、税额与单头合计。"""
        account = db.get(models.Account, account_id)
        enable_vat = vat_deduction_enabled(account)
        items_data, total_tax = self._calculate_items(db, account_id, items, enable_vat)

        applied_gross_tax = None
        if total_price is not None:
            if any(it.get("tax_amount_l1") is not None or it.get("amount_with_tax_l1") is not None
                   for it in items_data):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "已有票面行税额的订单不能同时指定整单总价"},
                )
            if isinstance(self.adapter, SaleIntakeAdapter):
                # 口径 A：销售单的锁定值 = 含税总额，分摊后改写单价并反算行税额
                from crud.orders import apply_gross_total
                applied_gross_tax = apply_gross_total(items_data, total_price)
            else:
                from crud.orders import _distribute_total_price
                _distribute_total_price(items_data, total_price)

        for it in items_data:
            item_kwargs = {
                "order_id": order.id,
                "product_id": it["product_id"],
                "quantity_l1": it["quantity_l1"],
                "unit_price_l1": it["unit_price_l1"],
                "tax_rate_l1": it["tax_rate_l1"],
                "total_price_l1": it["total_price_l1"],
            }
            if isinstance(self.adapter, SaleIntakeAdapter):
                item_kwargs["gross_unit_price_l1"] = it["gross_unit_price_l1"]
            if self.adapter.line_tax_fields:
                item_kwargs["tax_amount_l1"] = it["tax_amount_l1"]
                item_kwargs["amount_with_tax_l1"] = it["amount_with_tax_l1"]
            item = self.adapter.item_model(**item_kwargs)
            db.add(item)

        final_total = sum(_d(it["total_price_l1"]) for it in items_data)
        line_taxes = [it.get("tax_amount_l1") for it in items_data]
        line_grosses = [it.get("amount_with_tax_l1") for it in items_data]
        all_line_tax = bool(items_data) and all(value is not None for value in line_taxes)
        all_line_gross = bool(items_data) and all(value is not None for value in line_grosses)
        # 行税额齐备时以行为准；否则沿用整票税额，避免新旧口径混用。
        if applied_gross_tax is not None:
            resolved_tax = applied_gross_tax
        elif all_line_tax:
            resolved_tax = sum(line_taxes, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
        else:
            resolved_tax = _d(tax_amount).quantize(Q2, rounding=ROUND_HALF_UP) if tax_amount is not None else total_tax.quantize(Q2, rounding=ROUND_HALF_UP)
        if total_price is not None:
            order.total_price_l1 = _d(total_price).quantize(Q2, rounding=ROUND_HALF_UP)
        elif all_line_gross:
            order.total_price_l1 = sum(line_grosses, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
        else:
            order.total_price_l1 = (final_total + resolved_tax).quantize(Q2, rounding=ROUND_HALF_UP)
        order.tax_amount_l1 = resolved_tax
        db.flush()

    # ── 私有工具方法 ──

    def _validate_items(self, items: List[dict]) -> None:
        if not items:
            raise BusinessError(code=ErrorCode.ORDER_EMPTY_ITEMS,
                                data={"order_type": self.adapter.order_type_label})

        reject_duplicate_products(items)

        for it in items:
            for key in ("quantity_l1", "unit_price_l1", "tax_rate_l1"):
                if key not in it:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"商品明细缺少字段 {key}，请通过 Schema.to_orm_kwargs() 生成"},
                    )
            if it.get("tax_amount_l1") is not None and it.get("amount_with_tax_l1") is None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "行税额必须同时提供行含税金额"},
                )

    def _parse_date(self, business_date: Any) -> datetime:
        if not business_date:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{self.adapter.order_type_label}日期不能为空，请提供业务发生日期"},
                ai_instruction=f"STOP_RETRYING. {self.adapter.date_field} 字段必填，请补充业务日期。",
            )

        if isinstance(business_date, str):
            return datetime.fromisoformat(business_date)
        elif isinstance(business_date, datetime):
            return business_date
        elif hasattr(business_date, "year"):
            return datetime(business_date.year, business_date.month, business_date.day)
        return business_date

    def _calculate_items(self, db: Any, account_id: int, items: List[dict],
                         enable_vat: bool) -> Tuple[List[dict], Decimal]:
        items_data = []
        total_tax = Decimal("0")
        for it in items:
            product = get_product(db, account_id, it["product_id"])
            if not product:
                raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND,
                                    data={"product_id": it["product_id"]})
            if it.get("gross_unit_price_l1") is not None:
                line_total = it["net_amount"]
            else:
                line_total = line_amount_from(it["quantity_l1"], it["unit_price_l1"])
            tax_rate = it["tax_rate_l1"]
            item_tax = tax_from_rate(line_total, tax_rate) if enable_vat else Decimal("0")
            line_tax = it.get("tax_amount_l1")
            line_gross = it.get("amount_with_tax_l1")
            if line_tax is not None:
                value = LineTax(
                    net=line_total,
                    tax=_d(line_tax).quantize(Q2, rounding=ROUND_HALF_UP),
                    gross=_d(line_gross).quantize(Q2, rounding=ROUND_HALF_UP),
                )
                require_balanced(
                    value,
                    on_mismatch=lambda line, pid=it['product_id']: _raise_order_line_mismatch(pid, line),
                )
                line_tax = value.tax
                line_gross = value.gross
            items_data.append({
                "product_id": it["product_id"],
                "quantity_l1": it["quantity_l1"],
                "unit_price_l1": it["unit_price_l1"],
                "gross_unit_price_l1": it.get("gross_unit_price_l1"),
                "tax_rate_l1": tax_rate,
                "total_price_l1": line_total,
                "tax_amount_l1": line_tax,
                "amount_with_tax_l1": line_gross,
            })
            total_tax += line_tax if line_tax is not None else item_tax
        return items_data, total_tax


SALE_INTAKE = OrderIntake(SaleIntakeAdapter())
PURCHASE_INTAKE = OrderIntake(PurchaseIntakeAdapter())
