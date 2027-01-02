# crud/invoice_linkage.py — 发票关联领域服务(单一真相源)

"""发票与订单/采购/费用的关联查询,作为"是否有发票"的唯一真相源。

方案1:删除 SaleOrder/PurchaseOrder/Expense 的 has_invoice 布尔字段后,
所有"该记录是否有发票"的判断改走本模块派生查询,从 Invoice 表的
related_order_id + related_order_type 推导。

设计参考:crud/inventory_ops.py(领域服务,handler 调用,非纯查询也非独立命令)。
关联的写操作(设置 related_order_id/type)由 CreateInvoiceHandler 在 ORM 上完成,
本模块提供:派生查询 + 防孤儿校验 + 对账查询,以及采购关联门的单一入口(#331):
创建 link_existing 与 update 两条路径复用同一只读 validate_link_target，
包含目标校验、供应商一致、单次补账。差额登记是独立写操作，
只在已授权的实际发票命令影响帧中执行。
"""

from enums import (InvoiceDirection, OrderSourceKind, OrderStatus,
                   PurchaseInvoiceDiscrepancyStatus)
from decimal import Decimal

from typing import Set, List
from sqlalchemy.orm import Session
from sqlalchemy import exists as sa_exists

import models
from enums import INVOICE_LINK_ORDER_TYPE_VALUES
from posted_document_guards import can_edit_invoice
from services.accounting_periods import is_period_closed
from errors import BusinessError, ErrorCode, legal_values_text
from lineage import writes
from operation_result import EntityType
from services.purchase_invoice_supplement import (
    build_second_supplement_error, supplement_voucher_invoice,
)
from utils.price import quantize


def invoice_edit_available(db, invoice):
    """页面入口和写入命令使用相同的原单锁定及期间规则。"""
    return (can_edit_invoice(invoice) and invoice.issue_date_l1 is not None
            and not is_period_closed(db, invoice.account_id, invoice.issue_date_l1))


# 与 schema pattern、422 合法值提示共用同一真相源集合，避免两套清单漂移
VALID_ORDER_TYPES = tuple(EntityType(value) for value in INVOICE_LINK_ORDER_TYPE_VALUES)

_TARGET_MODEL = {
    EntityType.SALE_ORDER: models.SaleOrder,
    EntityType.PURCHASE_ORDER: models.PurchaseOrder,
    EntityType.EXPENSE: models.Expense,
    EntityType.FIXED_ASSET: models.FixedAsset,
}

# 面向用户的错误消息只报中文单据名，内部键留在 data 里给程序判断（#144）
_TARGET_LABEL = {
    EntityType.SALE_ORDER: "销售订单",
    EntityType.PURCHASE_ORDER: "采购订单",
    EntityType.EXPENSE: "费用记录",
    EntityType.FIXED_ASSET: "固定资产",
}


def has_invoice(db: Session, account_id: int, order_type: str, order_id: int) -> bool:
    """派生查询:指定记录是否有发票关联(单一真相源)。

    替代读 SaleOrder/PurchaseOrder/Expense.has_invoice 字段。
    用于:详情页、对账、所得税税务口径筛有票费用等单条查询场景。
    """
    if order_type not in VALID_ORDER_TYPES:
        return False
    return db.query(
        sa_exists().where(
            models.Invoice.account_id == account_id,
            models.Invoice.related_order_type == order_type,
            models.Invoice.related_order_id == order_id,
        )
    ).scalar()


def bulk_has_invoice(db: Session, account_id: int, order_type: str, ids: List[int]) -> Set[int]:
    """批量派生查询:返回这批 id 中有发票关联的 id 集合。

    用于列表页,避免 N+1 查询。一次 SQL 查出该类型下所有关联到 ids 的发票,
    取 related_order_id 的 distinct 集合。
    """
    if not ids or order_type not in VALID_ORDER_TYPES:
        return set()
    rows = db.query(models.Invoice.related_order_id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == order_type,
        models.Invoice.related_order_id.in_(ids),
    ).distinct().all()
    return {r[0] for r in rows}


def list_invoices(db: Session, account_id: int, order_type: str, order_id: int) -> List[models.Invoice]:
    """查指定记录关联的发票列表。

    用于对账:取代 reconciliations.py 的 counterparty_name 字符串模糊匹配,
    改为按 related_order_id 精确查询。
    """
    if order_type not in VALID_ORDER_TYPES:
        return []
    return db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == order_type,
        models.Invoice.related_order_id == order_id,
    ).all()


def invoice_candidate_supplier_ids(db, account_id: int, counterparty_name,
                                   confirmed_business) -> set:
    """发票侧供应商的两条解析并集（#316 判据）：
    counterparty_name ↔ Supplier.name，加 confirmed_business['partner_id'] 指定的供应商。
    auto_create 重复入库拦截与供应商一致门共用同一候选集，两处不各写一份。"""
    ids = set()
    if counterparty_name:
        ids = {row[0] for row in db.query(models.Supplier.id).filter(
            models.Supplier.account_id == account_id,
            models.Supplier.name == counterparty_name,
        ).all()}
    partner_id = (confirmed_business or {}).get('partner_id')
    if partner_id is not None:
        partner = db.query(models.Supplier).filter(
            models.Supplier.account_id == account_id,
            models.Supplier.id == partner_id,
        ).first()
        if partner is not None:
            ids.add(partner.id)
    return ids


def _reject_supplier_mismatched_purchase_link(db, account_id: int, counterparty_name,
                                              confirmed_business, purchase_order) -> None:
    """采购关联前的供应商一致校验（#316 票面：校验同账本、供应商）。

    A 供应商的发票 link 到 B 供应商的无票采购，后续差额登记与补账（source 取
    purchase_order.supplier_id）都建立在错配关系上。判据对齐 P0-1 的名称∪partner_id
    并集：采购单没记供应商（supplier_id 为空）无从比对，放行；记了而发票侧解析不出
    同一供应商，422 拒绝。
    """
    if purchase_order is None or purchase_order.supplier_id is None:
        return
    candidate_supplier_ids = invoice_candidate_supplier_ids(
        db, account_id, counterparty_name, confirmed_business)
    if purchase_order.supplier_id in candidate_supplier_ids:
        return
    supplier = db.query(models.Supplier).filter(
        models.Supplier.id == purchase_order.supplier_id,
        models.Supplier.account_id == account_id,
    ).first()
    raise BusinessError(
        code=ErrorCode.INVOICE_LINK_SUPPLIER_MISMATCH,
        data={
            "invoice_supplier": counterparty_name or "",
            "purchase_supplier": supplier.name if supplier else "",
            "order_no": purchase_order.order_no or f"#{purchase_order.id}",
            "order_id": purchase_order.id,
            "purchase_supplier_id": purchase_order.supplier_id,
        },
    )


def _reject_second_supplement_link(db, account_id: int, purchase_order,
                                   *, exclude_invoice_id) -> None:
    """采购关联前的单次补账校验（#316/F2）。

    补账按采购单维度幂等：该采购单已有任何一张发票的 purchase_invoice_supplement
    凭证时，再关联第二张补票，认证就会做第二笔独立差额调整、两次合计与票面对不上。
    取票面「拒绝」选项。该采购单一经补账（首张票认证），不再接受任何第二张补票的
    关联或认证。
    """
    if purchase_order is None:
        return
    supplemented = supplement_voucher_invoice(
        db, account_id, purchase_order.id, exclude_invoice_id=exclude_invoice_id)
    if supplemented is None:
        return
    raise build_second_supplement_error(purchase_order, supplemented)


# 金额对齐到分的唯一出处是 utils.price.quantize（AP-7.2/§2.5）；本地只留调用别名。
_q2 = quantize


@writes(models.PurchaseInvoiceDiscrepancy.invoice_total_l1)
@writes(models.PurchaseInvoiceDiscrepancy.purchase_total_l1)
@writes(models.PurchaseInvoiceDiscrepancy.difference_l1)
def _register_purchase_invoice_discrepancy(db, account_id: int, invoice, purchase_order_id: int, *, operator):
    """显式差额证据写入，仅实际发票创建/修改命令可以执行（#316）。

    读侧关联校验、预检与影响计划均不能调用此写入口。相等不登记，同一实际发票与
    采购单已登记时沿用原证据；差额及审计与创建/修改发票共用原事务。
    """
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    from domain.invoice_identity import normalize_invoice_no, normalize_invoice_code

    frame = db.info.get(IMPACT_FRAME_KEY)
    name = frame.plan.command_name if frame is not None else None
    if (name not in ("CreateInvoice", "UpdateInvoice")
            or frame.plan.scope.account_id != account_id
            or frame.cmd.account_id != account_id or frame.cmd.operator != operator):
        raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={
            "details": "采购发票差额登记只能由实际发票创建或修改命令在同一授权事务中执行"})
    persisted = db.query(models.Invoice).filter_by(
        account_id=account_id, id=invoice.id).one_or_none()
    purchase_order = db.query(models.PurchaseOrder).filter_by(
        account_id=account_id, id=purchase_order_id).one_or_none()
    if (persisted is None or purchase_order is None
            or persisted.related_order_type != EntityType.PURCHASE_ORDER.value
            or persisted.related_order_id != purchase_order_id):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": "差额登记必须对应实际同账已关联的发票和采购原单"})
    if name == "CreateInvoice":
        expected = (frame.cmd.purchase_order_action == "link_existing"
                    and frame.cmd.related_order_id == purchase_order_id
                    and persisted.invoice_no == normalize_invoice_no(frame.cmd.invoice_no)
                    and (persisted.invoice_code or "") == (normalize_invoice_code(frame.cmd.invoice_code) or ""))
    else:
        expected = frame.cmd.invoice_id == persisted.id
    if not expected:
        raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={
            "details": "采购发票差额来源不属于本次确切授权发票命令"})
    invoice = persisted
    invoice_total = _q2(invoice.amount_with_tax_l1)
    purchase_total = _q2(purchase_order.total_price_l1)
    if invoice_total == purchase_total:
        return None
    existing = db.query(models.PurchaseInvoiceDiscrepancy).filter(
        models.PurchaseInvoiceDiscrepancy.account_id == account_id,
        models.PurchaseInvoiceDiscrepancy.invoice_id == invoice.id,
        models.PurchaseInvoiceDiscrepancy.purchase_order_id == purchase_order.id,
    ).first()
    if existing is not None:
        return existing
    # Require the exact evidence permit of this invoice parent before a new
    # physical difference can be inserted. Amount and receipt also undergo
    # the existing independent actual-impact observation at commit.
    permits = [permit for permit in frame.plan.permits
               if permit.name == "purchase_discrepancy"
               and permit.table == "purchase_invoice_discrepancies"
               and any(ref.table == "purchase_orders" and ref.id == purchase_order_id
                       for ref in permit.relation_refs)]
    if len(permits) != 1:
        raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={
            "details": "本次实际发票命令没有声明该采购原单的差额证据写入许可"})
    if not operator:
        raise BusinessError(ErrorCode.OPERATOR_NOT_IDENTIFIED)
    row = models.PurchaseInvoiceDiscrepancy(
        account_id=account_id,
        invoice_id=invoice.id,
        purchase_order_id=purchase_order.id,
        invoice_total_l1=invoice_total,
        purchase_total_l1=purchase_total,
        difference_l1=invoice_total - purchase_total,
        status=PurchaseInvoiceDiscrepancyStatus.PENDING,
    )
    db.add(row)
    db.flush()
    from crud.base import log_op
    log_op(db, account_id, "create", "purchase_invoice_discrepancy", row.id,
           f"后补发票差额登记: 发票 {invoice.invoice_no} 含税 {invoice_total} 元与"
           f"采购单 #{purchase_order.id}（{purchase_order.order_no}）含税 {purchase_total} 元"
           f"差 {row.difference_l1} 元，待人工处理",operator=operator)
    db.flush()
    return row


def _sale_invoice_amount(value, field, label):
    """票面与原单已有事实必须可核；不把未知金额当零。"""
    if value is None:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": field, "field_label": label})
    return _q2(value)


def _sale_invoice_amounts(invoice):
    gross = _sale_invoice_amount(invoice.amount_with_tax_l1, "Invoice.amount_with_tax_l1", "发票价税合计")
    tax = _sale_invoice_amount(invoice.tax_amount_l1, "Invoice.tax_amount_l1", "发票税额")
    net = _sale_invoice_amount(invoice.amount_without_tax_l1, "Invoice.amount_without_tax_l1", "发票不含税金额")
    if min(gross, tax, net) < 0 or gross != net + tax:
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "关联蓝票的真实价税事实不完整或不平衡"})
    return gross, tax, net


def _validate_sale_invoice_capacity(db, account_id, order, invoice, *, counterparty_name,
                                    confirmed_business, sale_partner_id, exclude_invoice_id):
    """同一真实原销售单的蓝票累计额度，按原单及明确票面关系核对。

    允许真实分票/补票，拒绝不同票号下的超额开票。不假定红票会释放可开额度：
    正式红冲也可能已经减少原销售、收入与税额。尚无真实当前额度的反向链，
    必须先核实原业务而非自动用原金额减红票重新开票。
    """
    if invoice.is_red_invoice:
        return  # 红票继续由专门的原蓝票/原行与累计冲红合同判定。
    if invoice.direction != InvoiceDirection.OUT:
        raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details": "销售原单只能关联实际销项蓝票"})
    buyer = db.query(models.Customer).filter_by(account_id=account_id, id=order.customer_id).one_or_none()
    confirmed_buyer = (confirmed_business or {}).get("partner_id")
    # A confirmation object is not proof that the actual invoice names agree
    # with the selected sale. The ordinary historical invoice format can lack a
    # separate buyer_name; its explicit counterparty remains required.
    face_buyer = (invoice.buyer_name or "").strip()
    if (buyer is None or sale_partner_id not in (None, buyer.id)
            or confirmed_buyer not in (None, buyer.id)
            or (buyer.name or "").strip() != (counterparty_name or "").strip()
            or (face_buyer and (buyer.name or "").strip() != face_buyer)):
        raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details": "关联销项发票必须核实实际原销售客户，不凭相同金额猜"})
    if order.status == OrderStatus.CANCELLED:
        raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details": "已取消原销售不能继续关联蓝票，请核对正确实际销售原单"})
    gross = _sale_invoice_amount(order.total_price_l1, "SaleOrder.total_price_l1", "原销售价税合计")
    tax = _sale_invoice_amount(order.tax_amount_l1, "SaleOrder.tax_amount_l1", "原销售税额")
    if gross < 0 or tax < 0 or tax > gross:
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "销售原单价税真实事实不平衡"})
    if exclude_invoice_id is not None and db.query(models.SaleOrder.id).filter(
        models.SaleOrder.account_id == account_id,
        models.SaleOrder.source_invoice_id == exclude_invoice_id,
        models.SaleOrder.id != order.id,
    ).first():
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "该票仍是另一实际销售原单的来源，不得转挂"})
    rows = list_invoices(db, account_id, EntityType.SALE_ORDER.value, order.id)
    blue = [row for row in rows if row.is_red_invoice is False]
    if (order.source_type not in (OrderSourceKind.INVOICE, OrderSourceKind.NO_INVOICE)
            or (order.source_type == OrderSourceKind.INVOICE
                and order.source_invoice_id not in {row.id for row in blue})):
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "SaleOrder.source_invoice_id", "field_label": "原销售实际发票来源"})
    if any(row.direction != InvoiceDirection.OUT for row in rows):
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "原销售已有票据方向或原票关系待核"})
    from services.return_netting import effective_order_total
    net_order = effective_order_total(db, account_id, order, purchase=False, gross_total=gross)
    blue_ids = [row.id for row in blue]
    has_booked_red = bool(blue_ids and db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_original_invoice_id.in_(blue_ids),
        models.Invoice.booked_date_l1.isnot(None),
    ).first())
    if (net_order["needs_review"] or net_order["returned_amount"] != 0
            or has_booked_red or any(row.is_reversed is not False or row.booked_date_l1 is not None for row in blue)):
        raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details": "原销售已有退货、红冲或反向待核，必须先核实实际剩余可开额度"})
    occupied = [Decimal("0.00"), Decimal("0.00"), Decimal("0.00")]
    for row in blue:
        if row.id == exclude_invoice_id:
            continue
        for index, value in enumerate(_sale_invoice_amounts(row)):
            occupied[index] += value
    requested = _sale_invoice_amounts(invoice)
    capacity = (gross, tax, gross - tax)
    labels = ("价税合计", "税额", "不含税金额")
    for label, maximum, used, new in zip(labels, capacity, occupied, requested):
        if used + new > maximum:
            raise BusinessError(ErrorCode.VALIDATION_ERROR, data={
                "details": f"原销售累计蓝票{label}超出原单可开额度，已开{used}，本次{new}，原单{maximum}；请查原票，勿重复开票",
                "order_id": order.id,
            })


def validate_link_target(db: Session, account_id: int, order_type: str, order_id: int, *,
                         invoice=None, counterparty_name=None, confirmed_business=None,
                         exclude_invoice_id=None, supplier_recheck: bool = False,
                         purchase_gates: bool = False,
                         sale_partner_id: int | None = None) -> None:
    """只读校验关联目标存在及实际业务关联条件，绝不登记差额。

    创建(link_existing)与更新两条关联路径共用：先校验目标存在且属于本账本
    （类型与编号均空时允许无关联发票）。目标为采购单且提供 invoice
    上下文时依次执行——
    - 供应商一致门（supplier_recheck=True）：新建关联，或对方名称/关联目标相对库内
      现值变化时执行，错配 422 拒绝；
    - 单次补账门（purchase_gates=True）：新建关联、更新提供 related_order_id，
      或关联目标变化（type 翻转，round4 发现1）时执行，该采购单一经补账拒绝第二张
      补票关联。差额登记只能经独立的正式写入口执行。
    - 销售蓝票携带实际票面上下文时：同原客户、原销售真实金额与累计已开额度。
    只传位置参数的调用保持原行为：仅目标校验。
    """
    if order_type is None and order_id is None:
        return
    if order_type not in VALID_ORDER_TYPES:
        raise BusinessError(
            code=ErrorCode.INVOICE_LINK_ORDER_TYPE_INVALID,
            action_data={"options": [_TARGET_LABEL[t] for t in VALID_ORDER_TYPES]},
            data={
                "order_type": order_type,
                "order_type_label": _TARGET_LABEL.get(order_type, order_type),
                "valid_values_text": legal_values_text(_TARGET_LABEL[t] for t in VALID_ORDER_TYPES),
            },
        )
    model_cls = _TARGET_MODEL[order_type]
    found = db.query(model_cls.id).filter(
        model_cls.id == order_id,
        model_cls.account_id == account_id,
    ).first()
    if not found or order_id <= 0:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            message=f"关联目标不存在: {_TARGET_LABEL[order_type]} #{order_id}",
            data={"order_type": order_type, "order_id": order_id},
        )

    if invoice is None:
        return
    if order_type == EntityType.SALE_ORDER.value:
        order = db.query(models.SaleOrder).filter_by(account_id=account_id, id=order_id).one()
        _validate_sale_invoice_capacity(db, account_id, order, invoice, counterparty_name=counterparty_name,
                                        confirmed_business=confirmed_business, sale_partner_id=sale_partner_id,
                                        exclude_invoice_id=exclude_invoice_id)
        return
    if order_type != EntityType.PURCHASE_ORDER.value:
        return
    purchase_order = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == order_id,
        models.PurchaseOrder.account_id == account_id,
    ).first()
    if supplier_recheck:
        _reject_supplier_mismatched_purchase_link(
            db, account_id, counterparty_name, confirmed_business, purchase_order)
    if purchase_gates:
        _reject_second_supplement_link(db, account_id, purchase_order,
                                       exclude_invoice_id=exclude_invoice_id)
