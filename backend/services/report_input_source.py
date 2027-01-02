"""Evidence entered by a person must not impersonate a confirmed same-ledger source."""
from enums import ReportSourceKind, ReportVerification
from errors import BusinessError,ErrorCode
from source_ref import SourceRef


def _bad(detail):
    raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":detail})


def validate_input_source(db,account_id,ref):
    import models
    from models_finance import AccountMove,SaleReturn,PurchaseReturn
    from models_reporting import ReportVersion,ReportEvidence
    from ledger_authority import require_authorized_ledger,require_gl_ledger_owner
    source=SourceRef(ref.source_type,ref.source_id)
    kind,identity=source.source_type,source.source_id
    scope=require_authorized_ledger(db,account_id=account_id,write=False)
    owned={"invoice":models.Invoice,"purchase_order":models.PurchaseOrder,"sale_order":models.SaleOrder,
        "payment":models.Payment,"receipt":models.Receipt,"expense":models.Expense,
        "personal_advance":models.PersonalAdvance,"fixed_asset":models.FixedAsset,
        "project_cost_entry":models.ProjectCostEntry,"project_transfer":models.ProjectCostTransfer,
        "bank_entry":models.BankTransaction,ReportSourceKind.REPORT_VERSION:ReportVersion,
        ReportSourceKind.REPORT_EVIDENCE:ReportEvidence}
    gl={ReportSourceKind.ACCOUNT_MOVE:AccountMove,"sale_return":SaleReturn,"purchase_return":PurchaseReturn}
    if kind in owned:
        if type(identity) is not int or identity<=0:_bad("内部来源必须引用实际正整数主键")
        row=db.query(owned[kind]).filter_by(account_id=scope.account_id,id=identity).first()
        if row is None:_bad("来源不能在当前授权账套核实")
        if kind==ReportSourceKind.REPORT_EVIDENCE:
            if db.query(ReportVersion).filter_by(account_id=scope.account_id,id=row.version_id).first() is None:
                _bad("报表资料原版本归属不明")
    elif kind in gl:
        if type(identity) is not int or identity<=0 or scope.gl_ledger_id is None:_bad("总账来源尚无可核实真实身份")
        require_gl_ledger_owner(db,scope,scope.gl_ledger_id)
        if db.query(gl[kind]).filter_by(ledger_id=scope.gl_ledger_id,id=identity).first() is None:
            _bad("来源不能在当前授权总账核实")
    elif kind==ReportSourceKind.USER_STATEMENT:
        if ref.verification not in (ReportVerification.USER_STATED,ReportVerification.UNVERIFIED) or ref.role!="evidence":
            _bad("用户口述只能作为显式口述/未核实的证据，不能冒充内部已核实金额")
    elif kind==ReportSourceKind.RULE:
        from models_knowledge import KnowledgeRule
        from sqlalchemy import or_,and_
        row=db.query(KnowledgeRule.id).filter(KnowledgeRule.rule_id==str(identity),
            or_(KnowledgeRule.scope=="global",and_(KnowledgeRule.scope=="ledger",KnowledgeRule.account_id==account_id))).first()
        if row is None and ref.verification not in (ReportVerification.UNVERIFIED,ReportVerification.USER_STATED):
            _bad("规则来源没有可核实已引用的版本")
        if ref.role not in ("evidence","rule"):_bad("规则不能冒充内部金额证据")
    else:
        # Bare tax_declaration IDs can collide across VAT/CIT/surcharge tables;
        # unknown/legacy types must be explicitly left pending, not confirmed.
        if ref.verification!=ReportVerification.UNVERIFIED or ref.role not in ("evidence","rule") or not (ref.note or "").strip():
            _bad("来源类型/定位尚无唯一可核实记录，必须保留未核实及说明，不能冒充已核实金额")
    return source
