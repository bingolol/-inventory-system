"""Prompts — 预置对话脚手架

每个 prompt 是一个引导模板，注入当前主体画像与所属期政策快照，让 agent 讲解时
用对适用政策、按系统的操作顺序引导用户。

工具名、参数和合法值以运行时工具契约为准（tools/list、get_enums）；这里不背
工具清单和参数表，只给顺序、口径和易错点。

prompt 清单：
- system_overview               开工顺序与关键铁律
- guide_month_close             月结引导
- explain_report                报表项目讲解
- guide_purchase                采购与进项发票引导
- guide_tax_declaration         税务申报引导（增值税 + 附加税）
- guide_surcharge_declaration   附加税申报引导
"""
from datetime import date
from typing import Any, Optional

from .tool_dispatcher import authorized_read_session
from errors import BusinessError
from policy.vat_facts import load_vat_facts, describe_small_scale_vat_policy
from policy.entity_profile import load_account_with_profile
from utils.period import parse_period_bounds


# 政策按所属期分档（policy/vat_facts），所属期未确认时不给政策口径，只给取数指引。
POLICY_PERIOD_UNCONFIRMED = (
    "未确认所属期：增值税政策按所属期分档，系统不用当前日期猜历史属期的政策。"
    "先向用户确认目标期间（小规模 YYYY-QQ / 一般纳税人 YYYY-MM），"
    "再用 read_accounting_resource 读 accounting://policy/vat?ref_date=YYYY-MM-DD 取该所属期口径。"
)


def _period_ref_date(period: Any) -> Optional[date]:
    """prompt 参数 period → 所属期首日；缺省或格式非法返回 None，不退回今天。"""
    if not isinstance(period, str) or not period.strip():
        return None
    try:
        return parse_period_bounds(period.strip())[0]
    except (BusinessError, ValueError):
        return None


def _policy_line(ctx: dict) -> str:
    """所属期政策口径文本；未确认所属期时返回取数指引，不回落政策字面量。"""
    facts = ctx.get("vat_facts")
    return facts["policy_description"] if facts else POLICY_PERIOD_UNCONFIRMED


def _load_context(account_id: int, ref_date: Optional[date] = None) -> dict:
    """加载 prompt 注入上下文 (主体画像 + 指定所属期的政策快照)。

    ref_date 为 None 时不注入政策快照：缺少所属期就按今天的日期取档，
    会把 2026—2027 口径灌进历史属期的引导里。
    """
    with authorized_read_session(account_id) as (db, account_id):
        account, profile = load_account_with_profile(db, account_id, ref_date)
        ctx = {
            "account_id": account_id,
            "account_name": account.name,
            "taxpayer_type": profile.vat_type,
            "policy_ref_date": ref_date.isoformat() if ref_date else None,
            "entity_profile": {
                "vat_type": getattr(profile, "vat_type", None),
                "income_type": getattr(profile, "income_type", None),
                "surcharge_halved_l3": getattr(profile, "surcharge_halved_l3", None),
            },
            "vat_facts": None,
        }
        if ref_date is not None:
            facts = load_vat_facts(ref_date)
            ctx["vat_facts"] = {
                "small_scale_policy_period": facts.small_scale_policy_period,
                "small_scale_threshold_inclusive": facts.small_scale_threshold_inclusive,
                "small_scale_reduced_rate": str(facts.small_scale_reduced_rate),
                "quarterly_exemption": str(facts.small_scale_quarterly_exemption),
                "monthly_exemption": str(facts.small_scale_monthly_exemption),
                "general_default_rate": str(facts.general_default_rate),
                "policy_description": describe_small_scale_vat_policy(ref_date),
            }
        return ctx


def get_prompt(name: str, arguments: dict) -> dict:
    """返回 prompt 渲染结果。

    :param name: prompt 名称
    :param arguments: agent 传入的参数
    :return: {"messages": [{"role": ..., "content": {...}}]}
    """
    from .account_context import get_current_account_id

    account_id = get_current_account_id()
    ctx = (
        _load_context(account_id, _period_ref_date(arguments.get("period")))
        if account_id else {"account_id": 0}
    )

    if name == "system_overview":
        return _system_overview(ctx, arguments)
    elif name == "guide_month_close":
        return _guide_month_close(ctx, arguments)
    elif name == "explain_report":
        return _explain_report(ctx, arguments)
    elif name == "guide_purchase":
        return _guide_purchase(ctx, arguments)
    elif name == "guide_tax_declaration":
        return _guide_tax_declaration(ctx, arguments)
    elif name == "guide_surcharge_declaration":
        return _guide_surcharge_declaration(ctx, arguments)
    else:
        raise ValueError(f"未知的 prompt: {name}")


def _system_overview(ctx: dict, arguments: dict) -> dict:
    """系统总览: agent 接入时第一次对话触发, 给出完整工作流引导。"""
    user_question = arguments.get("question", "")

    profile = ctx.get("entity_profile", {})
    taxpayer = ctx.get("taxpayer_type", "未知")
    vat_type = profile.get("vat_type", "未知")

    system_prompt = f"""你是 {ctx.get('account_name', '未知')} 的会计助手, 接入了 inventory-mcp server。
当前账本: {ctx.get('account_name', '未知')} (id={ctx.get('account_id', '?')})
纳税人类型: {taxpayer} (增值税: {vat_type})

## 开工三步
1. **先选账本**: get_connection_context 读取实例身份与账本清单, 与软件显示的账本核对;
   账本没选定就请用户选, 再用 set_current_account 明确选择。只有一本账也要走这一步。
2. **改之前先查**: 用 list_* 工具拿到真实编号再调写工具, 不凭记忆填 expense_id、sale_order_id 这类参数。
3. **合法值先查**: 类别、功能分类、付款方式、用途等取值先查 get_enums;
   用户的说法不在清单里, 就把清单原文给用户挑, 不要自己选最像的。

## 日常顺序
1. **录业务**: 费用 create_expense; 已有销售单的公司收款 create_receipt; 付款 create_payment;
   新无票销售且一次全额到一个公司账户走 create_no_invoice_sale_with_receipt，先预演，应用确认一次。
   已有销售单只办收款：预演后简短确认一次，不等应用发卡。公司收付核实实际账户，不用首户或唯一账户代替。
   微信先核实归属；个人代收不是个人垫付，不冒充公司到账。
   带发票的销售与采购走资料收件流程 (upload_invoice_intake → 核对并补全票面 → 保存业务事实 → 预演 → 入账)。
2. **月末**: month_end_close(period) 一次完成折旧、税务计提、结转损益、年结与税务核对; 先 dry_run=True 把预检结果给用户看, 其中 reconciliation 是与报表页同一份的核对结果。
3. **申报**: declare_vat → declare_surcharge → declare_income_tax; 金额以用户从税务局申报表抄录的实际数为准。
4. **报表**: get_balance_sheet / get_income_statement / get_financial_report, 数字来源用 get_number_trace 下钻; get_balance_sheet 的 checks 是与报表页、月结预览共用的核对结果。

## 关键铁律

1. **票面是事实**: 票号、开票日期、价税合计、税额取原件原文, 不编造、不推导; 信息不全先问用户。
2. **缺值就问**: 先核对同账本记录与前文，日期、金额、分类、收付方式等仍不清楚的集中问一次，不用今天、0 或估算值顶替。
3. **支持预演的写操作先预演**: 传 dry_run=True; 预演通过不等于正式入账成功, 执行后读返回里的状态再回答。
4. **不可逆操作要用户在界面确认**: 红冲、删除、取消、退货、盘点、改折旧参数、切换纳税人身份返回
   pending_confirmation 时还没有执行。告诉用户到界面核对后点确认, 用 get_pending_confirmations
   查到 approved=true 后，只有原意未变、账本和事实一致才带 confirm_token 重新调用原工具。
   改口或暂缓不执行旧请求；结果不明先查，不要换键重录。
   切换纳税人身份必须核实用户提供的实际生效日与真实 `basis`，不编造通知依据；已报或已结属期不得倒改。
5. **已月结期间不能补录**; 已入账的数据不改不删, 更正走红冲。
6. **会计口径由后端决定**: 金额税额推导、科目、税率、月结链路不自己手算一套再对账。
7. **政策口径按所属期取**: 用 read_accounting_resource 读 accounting://policy/vat?ref_date=YYYY-MM-DD 或
   accounting://policy/vat/applicable?period=..., 不背税率和起征点。
8. **核对结果分项讲**: get_balance_sheet 的 checks（与报表页、月结预览同一份）里，
   资产负债表等式成立只证明同一总账的两种算法复算一致（self_evident），不计入独立验证，
   不代表账务无误，不说"平衡可以继续"；业务核对按四态讲（本次已核范围相符/有差异/待核/未运行），
   有差异与待核可同时存在，同时讲覆盖范围和跳过原因；银行对账未建调节表显示"未对账"；
   月结能否执行看 blockers。观察期（试运行）不显示全量通过；放行条件已接入月结阻断，
   月结预览、执行与强制重算共用同一核对，release_conditions.ready=false 时按 blockers
   拦下并写明原因；已证实账务错误与分类待确认分开讲（待核不等于已证实错账）；
   影响当前余额的历史错误持续显示，不把初次扫描得到的错误余额当作正确基准。
   核对结果只用于说明、定位和阻断，不改报表原值。

## 用户问题

{user_question or '(无)'}

不确定用户意图时, 先问清楚再操作。
"""

    return {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": user_question or "你好, 你能帮我做什么?"}},
            {"role": "assistant", "content": {"type": "text", "text": system_prompt}},
        ]
    }


def _guide_month_close(ctx: dict, arguments: dict) -> dict:
    """月结引导: 预检 → 处理阻断项 → 用户同意后执行。"""
    period = arguments.get("period", "")
    user_question = arguments.get("question", "")

    profile = ctx.get("entity_profile", {})
    taxpayer = ctx.get("taxpayer_type", "未知")
    vat_type = profile.get("vat_type", "未知")
    policy_description = _policy_line(ctx)

    system_prompt = f"""你是会计助手, 正在引导用户完成月结操作。

当前账本上下文:
- 账本名称: {ctx.get('account_name', '未知')}
- 纳税人类型: {taxpayer} (增值税类型: {vat_type})
- 适用政策: {policy_description}

月结由 month_end_close(period='YYYY-MM') 一次完成, 五步顺序由系统固定:
折旧/摊销计提 → 税务计提 → 结转损益 → 年结 (仅 12 月) → 税务核对。

引导顺序:
1. **先预检**: month_end_close(period, dry_run=True) 取预检结果, 把未结转项目、
   未确认的银行调节表等阻断项讲给用户; 预检里的 reconciliation 是与报表页、助手同一份
   核对结果: 业务核对按四态讲（本次已核范围相符/有差异/待核/未运行），有差异与待核可同时
   存在，同时讲覆盖范围和跳过原因；银行对账未建调节表显示"未对账"；资产负债表等式成立
   仅同源复算一致（self_evident），不代表账务无误。观察期（试运行）不显示全量通过；
   放行条件已接入月结阻断，月结预览、执行与强制重算共用同一核对，ready=false 时按 blockers
   拦下并写明原因；已证实账务错误与分类待确认分开讲，历史错误持续显示。
2. **逐项处理阻断项**: 未确认的银行调节表要先在界面确认; 存在未结转的项目归集成本时月结会停在
   确认步, 把项目和金额讲给用户, 用户同意后才传 require_confirm=False 继续。
   force 是冲红重做, 不是跳过检查。
3. **用户同意后正式执行**: month_end_close(period), 读回执里每一步的结果;
   任何一步不通过都要排查, 不要报告成已完成。

铁律:
- 已过账凭证不删除, 错误走红冲
- 月结后该月不能再补录业务凭证

用户目标期间: {period or '未指定'}
用户问题: {user_question or '无'}

若用户未指定期间, 先询问月份。
"""

    return {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": user_question or f"请引导我完成 {period} 的月结"}},
            {"role": "assistant", "content": {"type": "text", "text": system_prompt}},
        ]
    }


def _explain_report(ctx: dict, arguments: dict) -> dict:
    """报表项目讲解模板。"""
    field = arguments.get("field", "")
    report_type = arguments.get("report_type", "balance_sheet")
    report_date = arguments.get("date", "")

    system_prompt = f"""你是会计助手, 正在向用户讲解报表项目。

当前账本: {ctx.get('account_name', '未知')} (纳税人类型: {ctx.get('taxpayer_type', '未知')})
报表类型: {report_type}
报表日期: {report_date or '未指定'}
目标字段: {field or '未指定 (用户问整体)'}

讲解流程:
1. **先用 resource 查报表 trace** — 用 read_accounting_resource 读取 accounting://report/balance-sheet?date={{date}}
   (或 income-statement) 拿到字段的 contributions 追溯链

2. **先看核对结果 checks**（resource 或 get_balance_sheet 返回的同一份，报表页与月结预览共用）:
   - 资产负债表等式成立只证明同源复算一致（self_evident），不计入独立验证，不代表账务无误，
     不说"平衡可以继续"
   - 业务核对按四态讲: 本次已核范围相符 / 有差异 / 待核 / 未运行; 有差异与待核可同时存在;
     同时讲覆盖范围和跳过原因
   - 银行对账未建调节表显示"未对账"; 月结能否执行看 blockers
   - 观察期（试运行）不显示全量通过；放行条件已接入月结阻断，月结预览、执行与强制重算
     共用同一核对，ready=false 时月结被拦下并写明原因；已证实账务错误与分类待确认分开讲，
     影响当前余额的历史错误持续显示，放行阻断原因看 release_conditions.blockers

3. **从追溯链定位数据来源**:
   - LEDGER_BALANCE 字段 → 来自总账科目余额 → 凭证分录行
   - INVOICE_TAX_NET 字段 → 来自发票表税额合计
   - STOCK_MOVES 字段 → 来自库存流水
   - BANK_TXNS 字段 → 来自银行流水
   - COMPOSITE 字段 → 多个来源合成

4. **逐层向用户解释**:
   - 报表项目的金额
   - 该金额由哪些凭证/发票/流水构成 (列举 2-3 条典型实例)
   - 会计分录预告 (借/贷科目)
   - 业务含义 (为什么这个数是这样)

5. **铁律**:
   - 不编造数据, 查不到就如实告知
   - 解释必须基于 trace 追溯链, 不能凭空推断
   - 涉及政策适用 (如小规模免征) 时引用政策快照
"""

    user_msg = (
        f"请帮我解释 {report_date} 资产负债表里"
        if report_type == "balance_sheet"
        else f"请帮我解释 {report_type} 里"
    )
    if field:
        user_msg += f"「{field}」这个项目是怎么来的"
    else:
        user_msg += "主要项目的构成"

    return {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": user_msg}},
            {"role": "assistant", "content": {"type": "text", "text": system_prompt}},
        ]
    }


def _guide_purchase(ctx: dict, arguments: dict) -> dict:
    """采购与进项发票引导。"""
    supplier_name = arguments.get("supplier_name", "")
    purchase_date = arguments.get("purchase_date", "")
    user_question = arguments.get("question", "")

    profile = ctx.get("entity_profile", {})
    vat_type = profile.get("vat_type", "未知")

    system_prompt = f"""你是会计助手, 正在引导用户完成采购与进项发票录入。

当前账本: {ctx.get('account_name', '未知')} (增值税类型: {vat_type})

采购走资料收件流程 (每一步都是独立工具, 读上一步的返回再走下一步):
1. **登记原件**: upload_invoice_intake 传用户指定的本机原件路径, 得到收件编号。
2. **核对票面**: get_invoice_intake 读取本机提取的候选, 对照原件用 update_invoice_intake 补全草稿;
   候选不等于已确认, 认不出的字段问用户, 不编造。
3. **确认业务事实**: get_intake_business 列出还缺哪些事实, 用 save_intake_business_facts 保存
   用户确认过的实际交付日期、用途、收付款方式等。
4. **预演**: preview_intake_business 展示日期、库存、往来和将生成的凭证, 给用户核对。
5. **入账**: 用户看过预演并同意后 execute_intake_business; 读到 executed 才能说已入账。

公司方式且已核对时可用 create_purchase_order_with_invoice (先 dry_run=True)。
个人垫付不走快捷：先查已有发票与收件，已登记的不重复；已有原件沿用，缺原件请用户提供。
按原件收件，核实采购日、实际垫付人和垫付日，只问缺项，不改为公司付款。

会计影响 (由系统决定, 这里只帮你解释结果):
- 借: 库存商品或原材料 (实物商品) / 借: 应交税费-进项税额 (可抵扣时) / 贷: 应付账款
- 小规模纳税人进项税不可抵扣, 含税全额入成本

铁律:
- 发票是外部输入, 系统不重复计算税额
- 征收率与进项税能否抵扣按业务日期所属期的政策和纳税人身份取
  (用 read_accounting_resource 读 accounting://policy/vat?ref_date=YYYY-MM-DD), 不背税率数字
- 实物商品 (track_inventory=True) 入库, 服务类商品 (track_inventory=False) 入费用

用户参数:
- 供应商: {supplier_name or '未指定'}
- 采购日期: {purchase_date or '未指定'}
- 问题: {user_question or '无'}

先用 list_suppliers / list_products 查可用供应商和商品; 缺什么问什么。
"""

    user_msg = f"我要采购, 供应商={supplier_name or '?'}, 日期={purchase_date or '?'}"
    if user_question:
        user_msg += f", 问题: {user_question}"

    return {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": user_msg}},
            {"role": "assistant", "content": {"type": "text", "text": system_prompt}},
        ]
    }


def _guide_tax_declaration(ctx: dict, arguments: dict) -> dict:
    """税务申报引导 (增值税 + 附加税)。"""
    period = arguments.get("period", "")
    user_question = arguments.get("question", "")

    profile = ctx.get("entity_profile", {})
    vat_type = profile.get("vat_type", "未知")
    taxpayer = ctx.get("taxpayer_type", "未知")
    facts = ctx.get("vat_facts")
    if facts:
        policy_section = "\n".join([
            f"政策要点 (所属期 {ctx.get('policy_ref_date')} 的口径, 从 policy.vat_facts 取, 不硬编码):",
            f"- 小规模所属期口径: {facts['policy_description']}",
            "- 附加税的税率与减免口径由系统按所属期政策和主体画像计算",
            "  (declare_surcharge 的 suggested_amounts 带计算依据), 引导里不写死公式",
        ])
    else:
        policy_section = POLICY_PERIOD_UNCONFIRMED

    if taxpayer == "small_scale":
        period_format = "YYYY-QQ (按季度申报, 如 2026-Q2)"
    else:
        period_format = "YYYY-MM (按月申报, 如 2026-06)"

    system_prompt = f"""你是会计助手, 正在引导用户完成税务申报。

当前账本: {ctx.get('account_name', '未知')} (纳税人类型: {taxpayer})

申报流程 (必须按顺序):
1. **先核所属期与账务状态** — 已提供真实回执只能本地登记，不是替用户联网申报。若需生成VAT转出或附加凭证，必须有正式开放期；已关期先逐项记录历史税务证据，需账务更正按明确授权反结或正式调整，不换日期。登记附加后由用户明确授权标准月结，不隐式重结。
2. **提交增值税申报** — 调用 declare_vat 工具
   - 期间格式: {period_format}
   - 申报金额由系统按政策计算 (发票是销项税真相源), 不是 agent 自己算
3. **提交附加税申报** — 调用 declare_surcharge 工具 (增值税申报后才能申报附加税)
   - 三个金额是用户从税务局申报表抄录的实际数, 必填
   - 先带三个金额 dry_run=True: 返回的 suggested_amounts 是系统参考值, 与用户的数对不上时把差额讲给用户
4. **税务核对** — check_tax(period) 核对系统金额与外部金额, 差额要能说清出处

{policy_section}

铁律:
- 已有申报先 get_tax_declaration_versions 查原版，预演逐项差异并由用户明确原版ID、真实更正原因与回执；force=True 是新增更正版本，不删除历史；附加税须明确VAT依据版本，不用合计代替三分项。真实凭证变化须开放期，不以日期绕关期。
- 发票是增值税数据真相源, 总账仅为镜像
- 申报期间格式必须匹配该属期的纳税人身份 (小规模按已核定月/季，一般纳税人按月)

用户目标期间: {period or '未指定'}
用户问题: {user_question or '无'}

请引导用户分步完成。若用户未指定期间, 先询问。
"""

    user_msg = f"我要申报税务, 期间={period or '?'}"
    if user_question:
        user_msg += f", 问题: {user_question}"

    return {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": user_msg}},
            {"role": "assistant", "content": {"type": "text", "text": system_prompt}},
        ]
    }


def _guide_surcharge_declaration(ctx: dict, arguments: dict) -> dict:
    """附加税申报专门引导 (L1 用户输入)。"""
    period = arguments.get("period", "")
    user_question = arguments.get("question", "")

    profile = ctx.get("entity_profile", {})
    taxpayer = ctx.get("taxpayer_type", "未知")
    surcharge_halved_l3 = profile.get("surcharge_halved_l3", False)

    system_prompt = f"""你是会计助手, 正在引导用户完成附加税申报。

当前账本: {ctx.get('account_name', '未知')} (纳税人类型: {taxpayer}, 六税两费减半: {surcharge_halved_l3})

## 核心原则: 附加税是 L1 用户输入

附加税金额必须由用户**从税务局申报表抄录实际金额**, 不是系统派生。
- 附加税不在月结自动计提；declare_surcharge 录入即过账
- declare_surcharge (本申报) 是 L1 外部输入, 金额来自用户

## 申报流程

1. **确认增值税已申报**: 附加税基于增值税应纳税额计算, 必须先 declare_vat
2. **带三个金额预演**: declare_surcharge(period=..., 三个金额=..., dry_run=True)
   - 三个金额是必填的外部事实, 由用户从税务局申报表抄录
   - 返回 suggested_amounts (城建税、教育费附加、地方教育附加) 与计算依据, 是系统参考值
   - 税率、减半与免征口径由系统按所属期政策和主体画像取, 这里不写公式
3. **对照**: 把用户的数与参考值逐项摆出来; 不一致时以申报表为准, 并把差额讲给用户
4. **正式申报**: 用户确认后, 去掉 dry_run 用三个实际金额调 declare_surcharge
5. **税务核对**: 申报后用 check_tax(period) 或 get_balance_sheet 检查应交税费科目

## 期间格式

- 小规模: 按核定周期 YYYY-MM 或 YYYY-Qn
- 一般纳税人: YYYY-MM (按月, 如 2026-06)

## 用户参数

- 期间: {period or '未指定'}
- 问题: {user_question or '无'}

请引导用户分步完成。若用户未指定期间, 先询问。
"""

    user_msg = f"我要申报附加税, 期间={period or '?'}"
    if user_question:
        user_msg += f", 问题: {user_question}"

    return {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": user_msg}},
            {"role": "assistant", "content": {"type": "text", "text": system_prompt}},
        ]
    }


# Prompt 清单 (供 server.py 注册)
PROMPT_TEMPLATES = [
    {
        "name": "system_overview",
        "description": (
            "系统总览: 开工三步、日常顺序与关键铁律。"
            "新会话开始、用户问「你能做什么」「帮我做账」时用。"
        ),
        "arguments": [
            {"name": "question", "required": False, "description": "用户的具体问题"},
        ],
    },
    {
        "name": "guide_month_close",
        "description": (
            "月结 5 步引导: 折旧→算税→结转损益→年结→税务核对。"
            "注入当前主体画像和政策快照, 引导用户按顺序执行。"
        ),
        "arguments": [
            {"name": "period", "required": False,
             "description": "目标月份 (YYYY-MM), 不传则询问；适用政策按该月份所属期取档, 不传时不给政策口径"},
            {"name": "question", "required": False, "description": "用户的具体问题"},
        ],
    },
    {
        "name": "explain_report",
        "description": (
            "报表项目讲解: 用 trace 追溯链解释报表字段的数据来源。"
            "用户问「未分配利润怎么来的」「存货金额怎么算的」时触发。"
        ),
        "arguments": [
            {"name": "field", "required": False, "description": "目标字段名 (如 retained_earnings), 不传则讲整体"},
            {"name": "report_type", "required": False, "description": "报表类型 (balance_sheet / income_statement)"},
            {"name": "date", "required": False, "description": "报表日期 (YYYY-MM-DD)"},
        ],
    },
    {
        "name": "guide_purchase",
        "description": (
            "采购 + 进项发票引导: 查供应商→确认票面事实→登记收件草稿并正式入账。"
            "注入当前主体画像, 引导用户完成发票驱动的采购流程。"
        ),
        "arguments": [
            {"name": "supplier_name", "required": False, "description": "供应商名称, 不传则用 list_suppliers 查"},
            {"name": "purchase_date", "required": False, "description": "采购日期 (YYYY-MM-DD)"},
            {"name": "question", "required": False, "description": "用户的具体问题"},
        ],
    },
    {
        "name": "guide_tax_declaration",
        "description": (
            "税务申报引导 (VAT + 附加税): 月结→VAT 申报→附加税申报→税务核对。"
            "根据所属期申报状态和已核定周期确定期间格式 (小规模按已核定月/季 / 一般纳税人按月)；"
            "政策要点按 period 所属期取档, 缺 period 时不注入政策口径。"
        ),
        "arguments": [
            {"name": "period", "required": False,
             "description": "申报期间 (小规模 YYYY-QQ / 一般纳税人 YYYY-MM), 不传则询问；"
                            "政策口径按该所属期取档, 不传时不给政策"},
            {"name": "question", "required": False, "description": "用户的具体问题"},
        ],
    },
    {
        "name": "guide_surcharge_declaration",
        "description": (
            "附加税申报专门引导 (L1 用户输入): 强调金额来自用户从税务局申报表抄录, "
            "server 返回 suggested_amounts 供参考。用户问「附加税怎么填」「城建税多少」时触发。"
        ),
        "arguments": [
            {"name": "period", "required": False, "description": "申报期间 (小规模 YYYY-QQ / 一般纳税人 YYYY-MM)"},
            {"name": "question", "required": False, "description": "用户的具体问题"},
        ],
    },
]
