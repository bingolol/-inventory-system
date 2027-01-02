"""项目领用与成本归集 — Pydantic 模式（#165 / ADR-0007）"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enums import (
    LABOR_ENGAGEMENT_CONFIRMED_VALUES,
    LABOR_ENGAGEMENT_VALUES,
    PROJECT_COST_CHANNEL_VALUES,
    PROJECT_COST_ENTRY_TYPE_VALUES,
    PROJECT_COST_SELF_POSTED_SOURCES,
    PROJECT_STATUS_VALUES,
    LaborEngagement,
    ProjectCostEntryType,
)
from errors import BusinessError, ErrorCode, legal_values_text


class ProjectCreate(BaseModel):
    """项目主档创建（#183）：同账套内 name 唯一，重名明确拒绝，不自动改名/加后缀。"""

    name: str = Field(..., min_length=1, max_length=100, description="项目名称（同账套唯一）")
    status: str = Field(

        description="项目状态（真相源 enums.ProjectStatus）：active 进行中 / closed 已关闭")

    @model_validator(mode="after")
    def _validate_values(self):
        self.name = self.name.strip()
        if not self.name:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "项目名称不能为空"},
            )
        if self.status not in PROJECT_STATUS_VALUES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "项目状态只能是：" + legal_values_text(PROJECT_STATUS_VALUES)},
            )
        return self


class ProjectUpdate(BaseModel):
    """项目主档更新（改名 / 改状态）。

    只收这两个字段：其余列由系统维护。改名仍受「同账套唯一」约束，撞名明确拒绝。
    """

    name: Optional[str] = Field(None, min_length=1, max_length=100,
                                description="项目名称（同账套唯一）；不传沿用原名")
    status: Optional[str] = Field(None, description="项目状态：active 进行中 / closed 已关闭")

    @model_validator(mode="after")
    def _validate_values(self):
        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "项目名称不能为空"},
                )
        if self.status is not None and self.status not in PROJECT_STATUS_VALUES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "项目状态只能是：" + legal_values_text(PROJECT_STATUS_VALUES)},
            )
        if self.name is None and self.status is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "至少需要修改 name 或 status 其中一项"},
            )
        return self


class ProjectIssueCreate(BaseModel):
    """硬件领用出库：存货 → 4001 生产成本。"""

    project_id: int = Field(..., gt=0, description="项目 ID")
    product_id: int = Field(..., gt=0, description="领用商品 ID")
    quantity: int = Field(..., gt=0, description="领用数量（整数，库存数量账口径）")
    issue_date: date = Field(..., description="领用日期 YYYY-MM-DD")
    idempotency_key: Optional[str] = Field(
        None, max_length=120,
        description="业务幂等键（#165）；同账本同键同事实重试返回原记录；更正须核对原领用，不另记")
    notes: str = Field(default="", max_length=500)


class ProjectCostEntryCreate(BaseModel):
    """归集行：外包/人工付款即挂行，或关联已有的无票硬件垫付单。

    两种付款形态（贷方科目只有一个真相源，调用方不能同时指定）：
    - channel：本命令自己过账 借 4001 / 贷通道科目；amount 必填。
    - personal_advance_id：引用已存在的个人垫付单（那条线已过 借 4001/贷 2241），
      归集行只挂引用不再次过账；amount 可省略，省略时取该垫付单的垫付金额。

    无票硬件（entry_type=hardware_no_invoice）只允许第二种形态：这笔支出已经由个人垫付
    过账，项目成本里要做的是建立关联，不是再记一遍账。notes 必须写明明细与票据待核。
    """

    project_id: int = Field(..., gt=0, description="项目 ID")
    entry_type: str = Field(
        ..., description="归集行类型：outsource_services / labor / hardware_no_invoice（无票硬件，明细待核）")
    amount: Optional[Decimal] = Field(
        None, gt=0, max_digits=12, decimal_places=2,
        description="归集金额（L1 外部值）；引用垫付单时可省略，金额取该垫付单")
    entry_date: date = Field(..., description="业务日期 YYYY-MM-DD")
    channel: Optional[str] = Field(
        None, description="贷方付款通道：payable/cash/bank/payroll；引用垫付单时不填")
    personal_advance_id: Optional[int] = Field(
        None, gt=0,
        description="引用已存在的个人垫付单（借方须为 4001 生产成本）；归集行沿用其凭证，不重复过账")
    withholding_tax_amount: Decimal = Field(
        ge=0, max_digits=12, decimal_places=2,
        description="代扣个人所得税（用户按主管税务机关口径给出，系统不判定起征点）")
    bank_account_id: Optional[int] = Field(None, gt=0, description="bank 通道必填")
    partner_id: Optional[int] = Field(None, gt=0, description="对手方 ID（挂账/付款对象）")
    partner_type: Optional[str] = Field(None, max_length=50, description="对手方类型：supplier/advancer 等")
    labor_engagement: Optional[str] = Field(
        None, description="用工性质（labor 行必填）：一次性劳务 / 长期雇佣 / 用工性质待核"
                          "（待核只许关联已有垫付单，确认前禁结转）")
    labor_evidence_source: str = Field(
        default="", max_length=50,
        description="用工性质判定依据来源：user_statement/screenshot/system_query/file_recognition")
    labor_evidence_detail: str = Field(
        default="", max_length=2000, description="用工性质判定依据（labor 行必填，写明谁、何时、如何确认）")
    source_type: Optional[str] = Field(None, max_length=50, description="来源实体类型（与 source_id 成对）")
    source_id: Optional[int] = Field(None, gt=0, description="来源单据 ID（与 source_type 成对）")
    idempotency_key: Optional[str] = Field(
        None, max_length=120,
        description="业务幂等键（#165）；同一账本内重发同一 key 返回首次结果，不产生第二张归集行与第二次过账")
    notes: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_values(self):
        if self.idempotency_key is not None:
            self.idempotency_key = self.idempotency_key.strip() or None
        if self.entry_type not in PROJECT_COST_ENTRY_TYPE_VALUES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "归集行类型只能是："
                      + legal_values_text(PROJECT_COST_ENTRY_TYPE_VALUES)},
            )
        if self.entry_type == ProjectCostEntryType.HARDWARE_NO_INVOICE:
            # 无票硬件是「只建立关联」的入口：凭证归那张垫付单，本命令不能再有第二套过账口径。
            # 先于通用垫付分支判，否则 channel 会先被通用措辞拒掉，提示指向错误的入口。
            # 说明文字不在这里逐字校验：空白说明由命令层拒绝，写了一半由命令层补齐。
            if self.personal_advance_id is None:
                raise BusinessError(
                    code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
                    data={"field_label": "缺少 personal_advance_id（必须选已有垫付单）"},
                )
            if self.channel is not None:
                raise BusinessError(
                    code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
                    data={"field_label": f"channel={self.channel}（该入口不能自己过账）"},
                )
            if self.partner_id is not None or self.partner_type is not None:
                raise BusinessError(
                    code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
                    data={"field_label": "partner_id/partner_type（不得虚构供应商）"},
                )
            if self.withholding_tax_amount > 0:
                raise BusinessError(
                    code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
                    data={"field_label": "withholding_tax_amount（无票硬件没有代扣个税）"},
                )
            if self.labor_engagement is not None:
                raise BusinessError(
                    code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
                    data={"field_label": "labor_engagement（无票硬件不是人工）"},
                )
        if self.personal_advance_id is not None:
            # 垫付线：贷方科目与金额都由那张垫付单决定，这里不再接受第二套说法
            if self.channel is not None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "引用个人垫付单时不能同时指定贷方付款通道："
                                     "垫付单已过 借 4001 生产成本/贷 2241 其他应付款，归集行只沿用它的凭证"},
                )
            if self.withholding_tax_amount > 0:
                raise BusinessError(
                    code=ErrorCode.PROJECT_LABOR_WITHHOLDING_INVALID,
                    data={"withholding_tax_amount": self.withholding_tax_amount,
                          "amount": self.amount if self.amount is not None else "垫付单金额"},
                )
            if self.source_type is not None or self.source_id is not None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "引用个人垫付单时不要再传 source_type/source_id："
                                     "来源由 personal_advance_id 决定"},
                )
        else:
            if self.amount is None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "归集金额必填；只有引用个人垫付单（personal_advance_id）时才可省略，"
                                     "由系统取该垫付单的垫付金额"},
                )
            if self.channel not in PROJECT_COST_CHANNEL_VALUES:
                raise BusinessError(
                    code=ErrorCode.PROJECT_COST_CHANNEL_INVALID,
                    data={"credit_account_code": self.channel or "未提供",
                          "valid_values_text": legal_values_text(PROJECT_COST_CHANNEL_VALUES)},
                )
            # 已自过账的来源只能走各自专用入口：通用通道会另建一张 借 4001 的凭证，
            # 同一笔支出计两遍（#252）。这里拦住，不给命令层兜。
            if self.source_type in PROJECT_COST_SELF_POSTED_SOURCES:
                raise BusinessError(
                    code=ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY,
                    data={"source_type": self.source_type,
                          "entry_hint": PROJECT_COST_SELF_POSTED_SOURCES[self.source_type]},
                )
        if self.labor_engagement is not None and self.labor_engagement not in LABOR_ENGAGEMENT_VALUES:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID,
                data={"labor_engagement": self.labor_engagement,
                      "credit_account_code": self.channel,
                      "valid_values_text": legal_values_text(LABOR_ENGAGEMENT_VALUES)},
            )
        if self.labor_engagement == LaborEngagement.PENDING and self.personal_advance_id is None:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
                data={"field_label": "缺少 personal_advance_id（待核只许关联已有垫付单，不能新开付款）"},
            )
        if (self.source_type is None) != (self.source_id is None):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "source_type 与 source_id 必须成对提供"},
            )
        return self


class ProjectCostTransferCreate(BaseModel):
    """项目完工结转（#166）：借 6401 主营业务成本 / 贷 4001 生产成本。

    - 整项目完工一次结转：不传 entry_ids，结转该项目全部未结转归集行。
    - 按批次勾选部分结转：传 entry_ids（必须都属于本项目的未结转行）；
      传空列表会被拒绝——空列表没有“结转全部”的含义，防止前端漏勾
      静默升级成整项目结转。
    - expected_amount 可选：调用方主张的结转总额，命令层在写库前逐分与
      本批次关联归集行合计勾稽，不一致拒绝（不事后对账）。缺省按台账合计自动结转。
    """

    project_id: int = Field(..., gt=0, description="结转的项目 ID")
    transfer_date: date = Field(..., description="结转业务日期 YYYY-MM-DD（凭证日）")
    entry_ids: Optional[list[int]] = Field(
        None, description="勾选结转的归集行 ID 列表；缺省表示整项目全部未结转行，"
        "传空列表会被拒绝（部分结转至少选一行）")
    expected_amount: Optional[Decimal] = Field(
        None, ge=0, max_digits=12, decimal_places=2,
        description="调用方主张的结转金额；提供时命令层写库前逐分勾稽，不一致拒绝")
    notes: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_values(self):
        if self.entry_ids is not None:
            cleaned: list[int] = []
            for entry_id in self.entry_ids:
                if not isinstance(entry_id, int) or entry_id <= 0:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": "entry_ids 必须是正整数 ID 列表"},
                    )
                if entry_id not in cleaned:
                    cleaned.append(entry_id)
            if not cleaned:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "entry_ids 不能是空列表：结转全部请不传 entry_ids，"
                                     "部分结转至少选择一行"},
                )
            self.entry_ids = cleaned
        return self


class ProjectCostTransferReverse(BaseModel):
    """红冲一次完工结转（#166）：批次置 reversed，归集行重新未结转，不删凭证/明细。"""

    transfer_id: int = Field(..., gt=0, description="要红冲的结转批次 ID")
    expected_project_id: Optional[int] = Field(
        None, gt=0, description="当前已核对项目；提供时必须与真实结转批次项目一致")
    reversal_date: Optional[date] = Field(
        None, description="红冲凭证业务日期；缺省沿用原结转日期（与既有冲红口径一致）")
    notes: str = Field(default="", max_length=500)


class ProjectLaborConfirm(BaseModel):
    """确认待核人工行的最终用工性质：只收正式值，判定依据必填。

    extra=forbid：金额/通道/凭证不在确认范围——确认只写业务事实与解锁结转，
    不改任何凭证；重分类或税务处理另走正式通道。
    """
    model_config = ConfigDict(extra="forbid")

    labor_engagement: str = Field(
        ..., description="最终用工性质：一次性劳务 / 长期雇佣（待核是被确认对象，不能作为目标）")
    labor_evidence_source: str = Field(
        ..., max_length=50,
        description="判定依据来源：user_statement/screenshot/system_query/file_recognition")
    labor_evidence_detail: str = Field(
        ..., max_length=2000, description="判定依据（必填，写明谁、何时、如何确认）")

    @model_validator(mode="after")
    def _validate_values(self):
        if self.labor_engagement not in LABOR_ENGAGEMENT_CONFIRMED_VALUES:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_CONFIRM_INVALID,
                data={"details": "确认目标只能是正式用工性质："
                      + legal_values_text(LABOR_ENGAGEMENT_CONFIRMED_VALUES)},
            )
        if not self.labor_evidence_detail.strip():
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_CONFIRM_INVALID,
                data={"details": "判定依据必填，写明谁、何时、如何确认"},
            )
        return self


class CollectableAdvanceCandidate(BaseModel):
    """Existing original-account advance read fields; null means unavailable."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: int
    advance_no: str | None
    advancer_name: str
    amount: float
    advance_date: str | None
    description: str
    voucher_ref: int | None
    collected_entry_id: int | None
    collectable: bool


class CollectableAdvancesOut(BaseModel):
    """Preserve the distinction between a verified empty list and no GL."""

    model_config = ConfigDict(extra="forbid", strict=True)

    total: int
    items: list[CollectableAdvanceCandidate]
    ledger_state: Literal["ready", "not_initialized"]
    note: str
