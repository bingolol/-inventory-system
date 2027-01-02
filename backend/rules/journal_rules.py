"""JournalRuleRegistry — 凭证结构声明式校验

为每种 move_type 声明预期的科目结构（借方/贷方必须出现的科目前缀），
凭证 post 后自动比对实际凭证 vs 声明规则，发现科目错配。

设计原则：
- 规则只校验"科目结构"（哪些科目前缀应出现），不校验金额（金额由业务逻辑决定）
- 支持条件分支：同一 move_type 可能有多种合法结构（如小规模/一般纳税人）
- 规则与 builder 方法分离，避免循环依赖
- 集成到 engine_journal.post()，违规抛 BusinessError 拦截

与 AS-01（借贷平衡）的关系：
- AS-01 只校验 Σ(debit)==Σ(credit)，不校验科目是否正确
- JournalRule 校验科目结构，补充 AS-01 的盲区
- 例：销售凭证必须用 6001（营业收入），如果误用 6051（其他业务收入），AS-01 不报错，但 JournalRule 会报错
"""
from operation_result import EntityType
from dataclasses import dataclass
from typing import Dict, List, Optional

from .dsl import RuleViolation
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ACCUMULATED_AMORTIZATION, ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, BANK_DEPOSITS, CASH_ON_HAND, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, FINANCIAL_EXPENSES, FIXED_ASSETS, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, INTANGIBLE_ASSETS, INVENTORY_GOODS, LOCAL_EDUCATION_SURCHARGE_PAYABLE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, OTHER_PAYABLES, OTHER_RECEIVABLES, PAYROLL_PAYABLE, PENDING_PROPERTY_GAINS_LOSSES, PRIOR_YEAR_INCOME_TAX_ADJUSTMENT, PRODUCTION_COST, RAW_MATERIALS, RETAINED_EARNINGS, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER


# ═══════════════════════════════════════════════════════════════
# 数据结构
# ═══════════════════════════════════════════════════════════════

@dataclass
class AccountPattern:
    """科目模式：描述凭证中应出现的科目前缀

    匹配规则：科目前缀匹配（如 "6001" 匹配 "6001"/"600101"/"60010101"）
    must_have_debit: 借方必须出现的科目前缀（至少一个匹配）
    must_have_credit: 贷方必须出现的科目前缀
    must_not_have: 必须不出现的科目前缀（任何方向都不行）
    condition: 可选，描述此模式的触发条件（仅文档用途，不参与匹配）
    """
    must_have_debit: List[str]
    must_have_credit: List[str]
    must_not_have: List[str]
    condition: str = ""


@dataclass
class JournalRule:
    """凭证规则：声明某种 move_type 的预期结构

    patterns 中的多个模式是 OR 关系：实际凭证匹配任意一个即合规。
    用于支持条件分支（如小规模/一般纳税人不同税金科目）。
    """
    move_type: str
    name: str
    patterns: List[AccountPattern]
    description: str = ""


# ═══════════════════════════════════════════════════════════════
# 注册表
# ═══════════════════════════════════════════════════════════════

_JOURNAL_RULES: Dict[str, JournalRule] = {}


def register_journal_rule(rule: JournalRule) -> JournalRule:
    """注册凭证规则"""
    _JOURNAL_RULES[rule.move_type] = rule
    return rule


def get_journal_rule(move_type: str) -> Optional[JournalRule]:
    """获取 move_type 的规则"""
    return _JOURNAL_RULES.get(move_type)


def all_journal_rules() -> Dict[str, JournalRule]:
    """获取所有规则"""
    return dict(_JOURNAL_RULES)


# ═══════════════════════════════════════════════════════════════
# 校验引擎
# ═══════════════════════════════════════════════════════════════

def _code_matches_prefix(code: str, prefixes: List[str]) -> bool:
    """检查 code 是否匹配任一前缀"""
    return any(code.startswith(p) for p in prefixes)


def check_journal_rule(db, move_id: int) -> List[RuleViolation]:
    """校验单张凭证是否符合其 move_type 的科目结构规则

    Args:
        db: 数据库 session
        move_id: 凭证ID

    Returns:
        RuleViolation 列表（空表示合规）
    """
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount

    move = db.query(AccountMove).filter(AccountMove.id == move_id).first()
    if not move:
        return []

    rule = get_journal_rule(move.move_type)
    if not rule:
        return []  # 无规则，跳过

    # 加载凭证行 + 科目代码
    lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == move_id).all()
    if not lines:
        return []

    # 获取每行对应的科目代码
    code_map = {}
    la_ids = {l.ledger_account_id for l in lines}
    if la_ids:
        las = db.query(LedgerAccount).filter(LedgerAccount.id.in_(la_ids)).all()
        code_map = {la.id: la.code for la in las}

    debit_codes = [code_map.get(l.ledger_account_id, "") for l in lines if (l.debit_l2 or 0) > 0]
    credit_codes = [code_map.get(l.ledger_account_id, "") for l in lines if (l.credit_l2 or 0) > 0]
    all_codes = debit_codes + credit_codes

    violations = []

    # 尝试匹配任一 pattern
    matched_pattern = None
    pattern_failures = []  # 记录每个 pattern 的失败原因

    for idx, pattern in enumerate(rule.patterns):
        failure = _match_pattern(pattern, debit_codes, credit_codes, all_codes, idx)
        if failure is None:
            matched_pattern = pattern
            break
        pattern_failures.append(failure)

    if matched_pattern is None:
        # 所有 pattern 都不匹配，报告违规
        detail = {
            "move_type": move.move_type,
            "move_id": move_id,
            "debit_codes": debit_codes,
            "credit_codes": credit_codes,
            "pattern_failures": pattern_failures,
        }
        violations.append(RuleViolation(
            rule_id="JR-01",
            rule_name=f"凭证结构校验:{rule.name}",
            severity="ERROR",
            message=f"凭证 {move_id} (type={move.move_type}) 科目结构不符合规则。"
                    f"借方:{debit_codes} 贷方:{credit_codes}。"
                    f"预期:{[p.condition or f'pattern#{i}' for i, p in enumerate(rule.patterns)]}",
            fix_hint=f"检查 _build_{move.move_type} builder 方法的科目代码",
            field="AccountMoveLine.ledger_account_id",
            detail=detail,
        ))

    return violations


def _match_pattern(pattern: AccountPattern, debit_codes: List[str],
                   credit_codes: List[str], all_codes: List[str],
                   pattern_idx: int) -> Optional[str]:
    """尝试匹配单个 pattern。返回 None 表示匹配成功，返回字符串表示失败原因

    语义（与 AccountPattern docstring 一致）：
    - must_have_debit: 列表中任一前缀在借方匹配即可（OR 语义）
    - must_have_credit: 列表中任一前缀在贷方匹配即可（OR 语义）
    - must_not_have: 列表中任一前缀在任何方向匹配都算违规
    """
    # 检查 must_have_debit：借方至少有一个科目匹配列表中任一前缀
    if pattern.must_have_debit:
        if not any(any(c.startswith(p) for p in pattern.must_have_debit) for c in debit_codes):
            return f"pattern#{pattern_idx}: 借方缺少科目前缀 {pattern.must_have_debit}（任一即可）"

    # 检查 must_have_credit：贷方至少有一个科目匹配列表中任一前缀
    if pattern.must_have_credit:
        if not any(any(c.startswith(p) for p in pattern.must_have_credit) for c in credit_codes):
            return f"pattern#{pattern_idx}: 贷方缺少科目前缀 {pattern.must_have_credit}（任一即可）"

    # 检查 must_not_have：任何方向都不应出现（任一前缀匹配即违规）
    for prefix in pattern.must_not_have:
        if any(c.startswith(prefix) for c in all_codes):
            return f"pattern#{pattern_idx}: 不应出现科目前缀 {prefix}"

    return None  # 匹配成功


def enforce_journal_rules(db, move_id: int) -> None:
    """在凭证 post 后运行时校验科目结构，违规抛 BusinessError 拦截

    集成点：engine_journal.post() 在 enforce_rules(["AS-01"]) 之后调用

    Args:
        db: 数据库 session
        move_id: 凭证ID

    Raises:
        BusinessError(ErrorCode.RULE_VIOLATION): 当科目结构违规时
    """
    from errors import BusinessError, ErrorCode

    from models_finance import AccountMove
    move = db.get(AccountMove, move_id)
    if move is not None and move.move_type == EntityType.PURCHASE_RETURN.value:
        # Unlike the generic prefix-pattern check, this binds the actual
        # posted lines to the exact original order/voucher and return allocation.
        from services.purchase_return_source import verify_posted_purchase_return_layout
        verify_posted_purchase_return_layout(db, move)
    if move is not None and move.move_type in (EntityType.INVENTORY_GAIN.value, EntityType.INVENTORY_LOSS.value):
        from services.inventory_adjustment_source import verify_posted_adjustment_account
        verify_posted_adjustment_account(db, move)
    violations = check_journal_rule(db, move_id)
    if violations:
        summary = "; ".join(f"[{v.rule_id}] {v.message}" for v in violations)
        raise BusinessError(
            ErrorCode.RULE_VIOLATION,
            
            data={
                "details": summary,
                "violations": [
                    {
                        "rule_id": v.rule_id,
                        "rule_name": v.rule_name,
                        "severity": v.severity,
                        "message": v.message,
                        "fix_hint": v.fix_hint,
                        "field": v.field,
                    }
                    for v in violations
                ],
            },
        )


# ═══════════════════════════════════════════════════════════════
# 规则定义：为核心 move_type 注册科目结构
# ═══════════════════════════════════════════════════════════════

def _register_default_rules():
    """注册默认凭证规则

    覆盖核心业务凭证：销售/采购/收款/付款/费用/折旧/税金结转
    不覆盖：opening_balance/cash_flow/reverse_entry/period_close/year_close
    （这些是基础设施凭证，结构灵活，不适合固定规则）
    """
    from operation_result import EntityType as ET

    # 销售订单：借应收 贷收入+销项税 (+借成本 贷库存)
    register_journal_rule(JournalRule(
        move_type=ET.SALE_ORDER, name="销售订单",
        patterns=[
            AccountPattern(
                must_have_debit=[ACCOUNTS_RECEIVABLE],  # 应收账款
                must_have_credit=[MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME],  # 营业收入
                condition="一般纳税人/小规模销售",
            must_not_have=[]),
        ],
        description="销售凭证必须借应收(1122)、贷收入(6001/6051)，可选贷销项税(222101/222103)",
    ))

    # 采购订单：借库存+进项税 贷应付；或借费用（服务类商品）+进项税 贷应付
    register_journal_rule(JournalRule(
        move_type=ET.PURCHASE_ORDER, name="采购订单",
        patterns=[
            AccountPattern(
                must_have_debit=[RAW_MATERIALS, INVENTORY_GOODS],  # 原材料或库存商品
                must_have_credit=[ACCOUNTS_PAYABLE, OTHER_PAYABLES],  # 应付账款 或 其他应付款（个人垫付）
                condition="采购入库",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[ADMINISTRATIVE_EXPENSES],  # 主体费用（服务类商品直接费用化）
                must_have_credit=[ACCOUNTS_PAYABLE, OTHER_PAYABLES],
                condition="采购服务",
            must_not_have=[]),
        ],
        description="采购凭证必须借库存(1405)或费用(6601)、贷应付(2202)或其他应付款(2241)；仅已认证专票可借进项税(222102)",
    ))

    # 销售退货：反向销售
    register_journal_rule(JournalRule(
        move_type=ET.SALE_RETURN, name="销售退货",
        patterns=[
            AccountPattern(
                must_have_debit=[MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME],  # 红字收入
                must_have_credit=[ACCOUNTS_RECEIVABLE],  # 红字应收
                condition="销售退货",
            must_not_have=[]),
        ],
        description="销售退货必须借收入(6001/6051)、贷应收(1122)",
    ))

    # 采购退货：反向采购
    register_journal_rule(JournalRule(
        move_type=ET.PURCHASE_RETURN, name="采购退货",
        patterns=[
            AccountPattern(
                must_have_debit=[ACCOUNTS_PAYABLE, OTHER_PAYABLES],
                must_have_credit=[RAW_MATERIALS, INVENTORY_GOODS, ADMINISTRATIVE_EXPENSES, VAT_INPUT],
                condition="采购退货：模板已核验实际原凭证及分摊",
            must_not_have=[]),
        ],
        description="采购退货借实际原应付责任，贷实际原成本或进项税科目",
    ))

    # 收款：借银行/现金 贷应收
    register_journal_rule(JournalRule(
        move_type=ET.RECEIPT, name="收款",
        patterns=[
            AccountPattern(
                must_have_debit=[CASH_ON_HAND, BANK_DEPOSITS],  # 库存现金/银行存款
                must_have_credit=[ACCOUNTS_RECEIVABLE],  # 应收账款
                condition="客户收款",
            must_not_have=[]),
        ],
        description="收款凭证必须借现金/银行(1001/1002)、贷应收(1122)",
    ))

    # 付款：借应付/应交税费/其他应付款 贷银行/现金（个人垫付时贷其他应付款）
    register_journal_rule(JournalRule(
        move_type=ET.PAYMENT, name="付款",
        patterns=[
            AccountPattern(
                must_have_debit=[ACCOUNTS_PAYABLE, PAYROLL_PAYABLE, "222", OTHER_PAYABLES],  # 应付账款/应付职工薪酬/应交税费/其他应付款
                must_have_credit=[CASH_ON_HAND, BANK_DEPOSITS],  # 库存现金/银行存款
                condition="公司账户付款/工资发放/缴税/偿还个人垫付",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[ACCOUNTS_PAYABLE, PAYROLL_PAYABLE, "222"],  # 个人垫付不偿还 2241 自身
                must_have_credit=[OTHER_PAYABLES],  # 其他应付款（个人垫付）
                condition="个人垫付付款",
            must_not_have=[]),
        ],
        description="付款凭证必须借应付(2202)、应付职工薪酬(2211)、应交税费(222)或其他应付款(2241)；公司付款贷现金/银行(1001/1002)，个人垫付贷其他应付款(2241)",
    ))

    # 费用：借费用科目 贷银行/应付/应付职工薪酬/其他应付款
    # _build_expense 贷方按场景：1001/1002(现金/银行)、2202(供应商)、2211(工资)、2241(个人垫付)
    register_journal_rule(JournalRule(
        move_type=ET.EXPENSE, name="费用报销",
        patterns=[
            AccountPattern(
                must_have_debit=[ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, INCOME_TAX_EXPENSE],  # 管理/销售/财务/税金及附加/所得税
                must_have_credit=[CASH_ON_HAND, BANK_DEPOSITS, ACCOUNTS_PAYABLE, PAYROLL_PAYABLE, OTHER_PAYABLES],
                condition="费用报销",
            must_not_have=[]),
        ],
        description="费用凭证必须借费用类(6601/6602/6603/6403/6801)、贷现金/银行/应付/应付职工薪酬/其他应付款",
    ))

    # 折旧：借管理费用 贷累计折旧/累计摊销
    register_journal_rule(JournalRule(
        move_type=ET.DEPRECIATION, name="折旧摊销",
        patterns=[
            AccountPattern(
                must_have_debit=[ADMINISTRATIVE_EXPENSES],  # 管理费用
                must_have_credit=[ACCUMULATED_DEPRECIATION, ACCUMULATED_AMORTIZATION],  # 累计折旧/累计摊销
                condition="月度折旧摊销",
            must_not_have=[]),
        ],
        description="折旧凭证必须借管理费用(6601)、贷累计折旧/摊销(1602/1702)",
    ))

    # 固定资产采购：借固定资产 贷银行/应付/其他应付款(个人垫付)
    register_journal_rule(JournalRule(
        move_type=ET.FIXED_ASSET_PURCHASE, name="固定资产采购",
        patterns=[
            AccountPattern(
                must_have_debit=[FIXED_ASSETS],  # 固定资产
                must_have_credit=[CASH_ON_HAND, BANK_DEPOSITS, ACCOUNTS_PAYABLE],  # 现金/银行/应付（公司采购）
                condition="固定资产采购-公司付款",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[FIXED_ASSETS],  # 固定资产
                must_have_credit=[OTHER_PAYABLES],  # 其他应付款（个人垫付）
                condition="固定资产采购-个人垫付",
            must_not_have=[]),
        ],
        description="固定资产采购必须借固定资产(1601)、贷现金/银行/应付(2202)/其他应付款(2241个人垫付)",
    ))

    # 无形资产采购：借无形资产 贷银行/应付/其他应付款(个人垫付)
    register_journal_rule(JournalRule(
        move_type=ET.INTANGIBLE_ASSET_PURCHASE, name="无形资产采购",
        patterns=[
            AccountPattern(
                must_have_debit=[INTANGIBLE_ASSETS],  # 无形资产
                must_have_credit=[CASH_ON_HAND, BANK_DEPOSITS, ACCOUNTS_PAYABLE],  # 现金/银行/应付（公司采购）
                condition="无形资产采购-公司付款",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[INTANGIBLE_ASSETS],  # 无形资产
                must_have_credit=[OTHER_PAYABLES],  # 其他应付款（个人垫付）
                condition="无形资产采购-个人垫付",
            must_not_have=[]),
        ],
        description="无形资产采购必须借无形资产(1701)、贷现金/银行/应付(2202)/其他应付款(2241个人垫付)",
    ))

    # 附加税计提：借税金及附加 贷应交税费
    register_journal_rule(JournalRule(
        move_type=ET.TAX_SURCHARGE, name="附加税计提",
        patterns=[
            AccountPattern(
                must_have_debit=[TAXES_AND_SURCHARGES_EXPENSE],  # 税金及附加
                must_have_credit=["222"],  # 应交税费（222110/222111/222112等）
                condition="月度附加税计提",
            must_not_have=[]),
        ],
        description="附加税计提必须借税金及附加(6403)、贷应交税费(222xxx)",
    ))

    # 所得税计提：借所得税费用 贷应交所得税
    register_journal_rule(JournalRule(
        move_type=ET.TAX_INCOME, name="所得税计提",
        patterns=[
            AccountPattern(
                must_have_debit=[INCOME_TAX_EXPENSE],  # 所得税费用
                must_have_credit=[INCOME_TAX_PAYABLE],  # 应交所得税
                condition="所得税计提",
            must_not_have=[]),
        ],
        description="所得税计提必须借所得税费用(6801)、贷应交所得税(222105)",
    ))

    # 所得税冲回：反向所得税计提
    register_journal_rule(JournalRule(
        move_type=ET.TAX_INCOME_REVERSAL, name="所得税冲回",
        patterns=[
            AccountPattern(
                must_have_debit=[INCOME_TAX_PAYABLE],  # 应交所得税
                must_have_credit=[INCOME_TAX_EXPENSE],  # 所得税费用
                condition="所得税冲回",
            must_not_have=[]),
        ],
        description="所得税冲回必须借应交所得税(222105)、贷所得税费用(6801)",
    ))

    # 以前年度补提所得税：借 6901 贷 222105；冲回反向
    register_journal_rule(JournalRule(
        move_type=ET.TAX_INCOME_PRIOR_YEAR, name="以前年度所得税补提",
        patterns=[
            AccountPattern(must_have_debit=[PRIOR_YEAR_INCOME_TAX_ADJUSTMENT], must_have_credit=[INCOME_TAX_PAYABLE],
                           condition="以前年度补提", must_not_have=[]),
        ],
        description="以前年度补提所得税必须借以前年度损益调整(6901)、贷应交所得税(222105)",
    ))
    register_journal_rule(JournalRule(
        move_type=ET.TAX_INCOME_PRIOR_YEAR_REVERSAL, name="以前年度所得税冲回",
        patterns=[
            AccountPattern(must_have_debit=[INCOME_TAX_PAYABLE], must_have_credit=[PRIOR_YEAR_INCOME_TAX_ADJUSTMENT],
                           condition="以前年度冲回", must_not_have=[]),
        ],
        description="以前年度冲回所得税必须借应交所得税(222105)、贷以前年度损益调整(6901)",
    ))
    register_journal_rule(JournalRule(
        move_type=ET.TAX_INCOME_PRIOR_YEAR_CLOSE, name="以前年度损益结转",
        patterns=[
            AccountPattern(must_have_debit=[RETAINED_EARNINGS], must_have_credit=[PRIOR_YEAR_INCOME_TAX_ADJUSTMENT],
                           condition="以前年度损益调整结转未分配利润", must_not_have=[]),
        ],
        description="以前年度损益调整结转必须借未分配利润(3004)、贷以前年度损益调整(6901)",
    ))
    register_journal_rule(JournalRule(
        move_type=ET.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL, name="以前年度损益结转冲回",
        patterns=[
            AccountPattern(must_have_debit=[PRIOR_YEAR_INCOME_TAX_ADJUSTMENT], must_have_credit=[RETAINED_EARNINGS],
                           condition="以前年度冲回后结转", must_not_have=[]),
        ],
        description="以前年度冲回后结转必须借以前年度损益调整(6901)、贷未分配利润(3004)",
    ))

    # 库存盘亏/盘盈过渡：1901 与实际存货科目之间的两行镜像（运行时核真实来源）
    register_journal_rule(JournalRule(
        move_type=ET.INVENTORY_LOSS, name="库存盘亏过渡",
        patterns=[
            AccountPattern(must_have_debit=[PENDING_PROPERTY_GAINS_LOSSES], must_have_credit=[INVENTORY_GOODS, RAW_MATERIALS],
                           condition="盘亏待审批", must_not_have=[]),
        ],
        description="盘亏过渡必须借待处理财产损溢(1901)、贷原存货科目(1403/1405)",
    ))
    register_journal_rule(JournalRule(
        move_type=ET.INVENTORY_GAIN, name="库存盘盈过渡",
        patterns=[
            AccountPattern(must_have_debit=[INVENTORY_GOODS, RAW_MATERIALS], must_have_credit=[PENDING_PROPERTY_GAINS_LOSSES],
                           condition="盘盈待审批", must_not_have=[]),
        ],
        description="盘盈过渡必须借原存货科目(1403/1405)、贷待处理财产损溢(1901)",
    ))
    register_journal_rule(JournalRule(
        move_type=ET.INVENTORY_LOSS_APPROVED, name="库存盘亏审批转销",
        patterns=[
            AccountPattern(must_have_debit=[ADMINISTRATIVE_EXPENSES, OTHER_RECEIVABLES, NON_OPERATING_EXPENSES], must_have_credit=[PENDING_PROPERTY_GAINS_LOSSES],
                           condition="管理责任/赔偿/非常损失", must_not_have=[]),
        ],
        description="盘亏审批转销必须借费用(6601)/其他应收款(1221)/营业外支出(6701)、贷待处理财产损溢(1901)",
    ))
    register_journal_rule(JournalRule(
        move_type=ET.INVENTORY_GAIN_APPROVED, name="库存盘盈审批转销",
        patterns=[
            AccountPattern(must_have_debit=[PENDING_PROPERTY_GAINS_LOSSES], must_have_credit=[ADMINISTRATIVE_EXPENSES, NON_OPERATING_INCOME],
                           condition="盘盈转销", must_not_have=[]),
        ],
        description="盘盈审批转销必须借待处理财产损溢(1901)、贷管理费用(6601)/营业外收入(6301)",
    ))

    # VAT 转出：借转出未交增值税 贷未交增值税（§12.3）
    register_journal_rule(JournalRule(
        move_type=ET.VAT_TRANSFER_OUT, name="VAT转出",
        patterns=[
            AccountPattern(
                must_have_debit=[VAT_UNPAID_TRANSFER],  # 转出未交增值税
                must_have_credit=[VAT_UNPAID],  # 未交增值税
                condition="月末VAT转出",
            must_not_have=[]),
        ],
        description="VAT转出必须借转出未交增值税(222106)、贷未交增值税(222107)",
    ))

    # VAT 免税：借应交增值税 费营业收入（免税转收入）
    register_journal_rule(JournalRule(
        move_type=ET.VAT_EXEMPTION, name="VAT免税",
        patterns=[
            AccountPattern(
                must_have_debit=[VAT_OUTPUT, VAT_SMALL_SCALE],  # 应交增值税
                must_have_credit=[OTHER_BUSINESS_INCOME, MAIN_BUSINESS_INCOME, NON_OPERATING_INCOME],  # 其他业务收入/营业收入/税收减免
                condition="小规模免税",
            must_not_have=[]),
        ],
        description="VAT免税必须借应交增值税(222101/222103)、贷收入类(6051/6001/6301)",
    ))

    # 资产处置：贷资产原值 + 借方按场景（折旧/收款/损益）
    # _build_asset_disposal 在 accumulated=0 时 1602 debit=0 不进入借方列表，
    # 因此不能用单一 pattern 强制借方必须有 1602/1702
    register_journal_rule(JournalRule(
        move_type=ET.ASSET_DISPOSAL, name="资产处置",
        patterns=[
            # 完整处置（有折旧）：借累计折旧/摊销
            AccountPattern(
                must_have_debit=[ACCUMULATED_DEPRECIATION, ACCUMULATED_AMORTIZATION],
                must_have_credit=[FIXED_ASSETS, INTANGIBLE_ASSETS],
                condition="有折旧处置",
            must_not_have=[]),
            # 无折旧亏损（disposal_price=0, diff<0）：借营业外支出
            AccountPattern(
                must_have_debit=[NON_OPERATING_EXPENSES],
                must_have_credit=[FIXED_ASSETS, INTANGIBLE_ASSETS],
                condition="无折旧亏损处置",
            must_not_have=[]),
            # 无折旧有收款（disposal_price>0）：借银行存款
            AccountPattern(
                must_have_debit=[BANK_DEPOSITS],
                must_have_credit=[FIXED_ASSETS, INTANGIBLE_ASSETS],
                condition="无折旧有收款处置",
            must_not_have=[]),
        ],
        description="资产处置贷方必须有资产原值(1601/1701)；借方按场景：折旧(1602/1702)/收款(1002)/损益(6701)",
    ))

    # 银行手续费/利息：两种结构（手续费借费用贷银行；利息收入借银行贷费用）
    register_journal_rule(JournalRule(
        move_type=ET.BANK_FEE_ENTRY, name="银行手续费/利息",
        patterns=[
            AccountPattern(
                must_have_debit=[FINANCIAL_EXPENSES, ADMINISTRATIVE_EXPENSES],  # 财务费用/管理费用
                must_have_credit=[BANK_DEPOSITS],  # 银行存款
                condition="银行手续费",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[BANK_DEPOSITS],  # 银行存款
                must_have_credit=[FINANCIAL_EXPENSES, ADMINISTRATIVE_EXPENSES],  # 财务费用/管理费用（红字或冲减）
                condition="银行利息收入",
            must_not_have=[]),
        ],
        description="银行手续费借费用(6603/6601)贷银行(1002)；利息收入借银行(1002)贷费用(6603/6601)",
    ))

    # 个人垫付：借费用/资产/应交税费 贷其他应付款
    # 借方由 debit_account_code 决定用途（与 PERSONAL_ADVANCE_DEBIT_ACCOUNTS 白名单一致）
    register_journal_rule(JournalRule(
        move_type=ET.PERSONAL_ADVANCE, name="个人垫付",
        patterns=[
            AccountPattern(
                must_have_debit=[ACCOUNTS_PAYABLE], must_have_credit=[OTHER_PAYABLES],
                condition='个人代付已确认应付账款',
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE],  # 费用类
                must_have_credit=[OTHER_PAYABLES],  # 其他应付款
                condition="个人垫付费用",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[INVENTORY_GOODS, FIXED_ASSETS, INTANGIBLE_ASSETS],  # 资产类（垫付采购货款/固定资产/无形资产）
                must_have_credit=[OTHER_PAYABLES],
                condition="个人垫付资产",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[PAYROLL_PAYABLE],  # 应付职工薪酬（个人垫付代发工资）
                must_have_credit=[OTHER_PAYABLES],
                condition="个人垫付代发工资",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[VAT_SMALL_SCALE, INCOME_TAX_PAYABLE, VAT_UNPAID, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE],  # 应交税费（个人垫付代缴税: 小规模增值税/所得税/未交增值税/城建税/教育费附加/地方教育附加）
                must_have_credit=[OTHER_PAYABLES],
                condition="个人垫付代缴税",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[OTHER_RECEIVABLES],  # 其他应收款（多缴所得税挂账）
                must_have_credit=[OTHER_PAYABLES],
                condition="个人垫付-多缴所得税挂账",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[TAX_LATE_FEE_EXPENSE],  # 营业外支出-税收滞纳金
                must_have_credit=[OTHER_PAYABLES],
                condition="个人垫付-税收滞纳金",
            must_not_have=[]),
            AccountPattern(
                must_have_debit=[PRODUCTION_COST],  # 生产成本（项目归集：外包/人工挂行，不进存货）
                must_have_credit=[OTHER_PAYABLES],
                condition="个人垫付项目成本归集",
            must_not_have=[]),
        ],
        description="个人垫付必须贷其他应付款(2241)；借方按用途：费用(6601/6602/6603/6403/6711)/资产(1405/1601/1701/1221)/应交税费(222103/222105/222110)/生产成本(4001项目归集)",
    ))

    # 项目领用出库（#165，ADR-0007 主链路时点 2a）：借生产成本 4001，
    # 贷方必须是出库流水所在存货科目（1403 原材料 / 1405 库存商品），
    # 贷 6401 或贷费用科目都由 must_not_have 拦掉——销售线与项目线不能混在一张凭证上。
    register_journal_rule(JournalRule(
        move_type=ET.PROJECT_ISSUE, name="项目领用出库",
        patterns=[
            AccountPattern(
                must_have_debit=[PRODUCTION_COST],  # 生产成本
                must_have_credit=[RAW_MATERIALS, INVENTORY_GOODS],  # 原材料/库存商品
                must_not_have=[MAIN_BUSINESS_COST, ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES],
                condition="项目领用（成本取移动加权）",
            ),
        ],
        description="项目领用必须借生产成本(4001)、贷原材料(1403)或库存商品(1405)，不得出现主营业务成本或期间费用科目",
    ))

    # 外包/人工归集行（#165，时点 2b/2c）：借 4001，贷既有付款通道科目；
    # 超起征点代扣时另起一行贷 222108（起征点判定归主管税务机关口径，系统只记录）。
    register_journal_rule(JournalRule(
        move_type=ET.PROJECT_COST_ENTRY, name="项目外包/人工归集",
        patterns=[
            AccountPattern(
                must_have_debit=[PRODUCTION_COST],  # 生产成本
                must_have_credit=[ACCOUNTS_PAYABLE, BANK_DEPOSITS, CASH_ON_HAND, PAYROLL_PAYABLE],
                must_not_have=[MAIN_BUSINESS_COST, ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, OTHER_PAYABLES],
                condition="外包安装费/临时工人工直接归集",
            ),
        ],
        description="外包/人工归集必须借生产成本(4001)、贷应付账款(2202)/银行存款(1002)/库存现金(1001)/应付职工薪酬(2211)；"
                    "个人垫付走垫付单通道(2241)由垫付凭证承载，代扣走应交个人所得税(222108)不加进本凭证贷方主行",
    ))

    # 项目完工结转（#166，ADR-0007 时点 3）：借 6401 主营业务成本，贷 4001 生产成本。
    # 结转线只能出现在这两科之间，出现期间费用/存货/应付科目即结构错配（与销售出库结转、
    # 领用出库各走各的线，防双重结转）。红冲走 reverse_entry，不落在本规则内。
    register_journal_rule(JournalRule(
        move_type=ET.PROJECT_TRANSFER, name="项目完工结转",
        patterns=[
            AccountPattern(
                must_have_debit=[MAIN_BUSINESS_COST],  # 主营业务成本
                must_have_credit=[PRODUCTION_COST],    # 生产成本
                must_not_have=[ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, RAW_MATERIALS,
                               INVENTORY_GOODS, ACCOUNTS_PAYABLE],
                condition="完工结转（借 6401/贷 4001）",
            ),
        ],
        description="项目完工结转必须借主营业务成本(6401)、贷生产成本(4001)，不得出现期间费用/存货/应付科目",
    ))

    # 个人垫付还款：借其他应付款 贷银行/现金
    register_journal_rule(JournalRule(
        move_type=ET.PERSONAL_ADVANCE_REPAYMENT, name="个人垫付还款",
        patterns=[
            AccountPattern(
                must_have_debit=[OTHER_PAYABLES],  # 其他应付款
                must_have_credit=[CASH_ON_HAND, BANK_DEPOSITS],  # 现金/银行
                condition="个人垫付还款",
            must_not_have=[]),
        ],
        description="个人垫付还款必须借其他应付款(2241)、贷现金/银行(1001/1002)",
    ))


# 模块加载时自动注册默认规则
_register_default_rules()
