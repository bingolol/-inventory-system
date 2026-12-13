"""命令层确认闸：不可逆写操作在真正执行前，先落一条待确认记录。

为什么在命令层
--------------
系统只接受前端与 MCP 两个操作入口。确认闸原先是 HTTP 中间件按 `X-Operator: ai`
判定的，AI 的 HTTP 写通道关闭后它再也不会被触发；而 MCP 工具直接调命令层，
不经过任何 HTTP 中间件。闸要拦住不可逆操作，就必须挂在两个入口都会经过的地方
——`commands.base.dispatch`。

闸怎么工作
----------
1. 命令在自己的契约里声明 `confirmation=ConfirmationDecl(summary=...)`，表明这是
   不可逆操作。
2. dispatch 走到闸时，若本次调用带了 `confirm_token`：校验令牌与命令、账本、
   参数快照三者一致（换一笔操作/换一个账本就不算同一张确认），且该记录已由
   前端写入批准时间，才放行并消费令牌。
3. 没带令牌或没批准：落一条待确认记录（形状是「命令类名 + 参数」而不是 HTTP
   请求），抛 `ConfirmationRequired`，由调用方（MCP 工具 / 路由）翻译成
   「已提交待确认」。

确认之后谁来执行
----------------
确认端点只把记录标成「已批准」，不执行命令。执行仍由发起方带同一张令牌重试
`dispatch` 完成——工具按自己的入参重建命令，回执就是工具原本的结构。之所以不在
确认端点里按 payload 反推命令：反推要处理嵌套对象、Decimal、缺字段等映射，得到的
是一条「看起来等价」的命令，而工具手上本来就有最原始的入参。

令牌不是放行凭据，`approved_at` 才是：令牌会随工具返回回传给 AI（否则 AI 无法
带令牌重试），手握令牌不等于有人点过确认。
"""

from __future__ import annotations

import contextvars
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

# 令牌有效期（秒）：与既有 HTTP 确认闸保持一致的用户体验
TOKEN_TTL = 300

# 「本轮调用视为用户已确认」的开关，只给测试与内部编排用。
# 系统只有前端与 MCP 两个操作入口，不可逆操作要人确认；测试扮演的正是
# 「用户点了确认」的那个前端，所以它们不该为了过闸把每条用例都改成两步。
# 生产代码不设置它——没有环境变量、没有配置项，只能由代码显式进出作用域。
_auto_confirm: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "confirm_auto_confirm", default=False)


def is_auto_confirmed() -> bool:
    return _auto_confirm.get()


@dataclass(frozen=True)
class ConfirmationDecl:
    """命令的确认声明：这条命令不可逆，执行前必须有人确认。

    `summary` 是给人看的一句话（「红冲销售单 #12」），写进待确认列表；
    `reversible=False` 时前端会额外提示「不可撤销」。
    """

    summary: str
    reversible: bool = False

    def __post_init__(self):
        if not self.summary or not self.summary.strip():
            raise RuntimeError("确认声明必须写清「要对什么做什么」，不能留空")


# 不可逆命令的确认登记表：命令名 → 摘要模板。
# 存量命令大多还没迁到 CommandContract（在 contract_baseline.LEGACY_COMMANDS 里），
# 给它们逐个补完整契约（校验 + 审计 + 幂等）是另一件独立工程；确认闸不该等它。
# 这张表只登记「这条命令不可逆」，摘要里的 {id} 取命令上同名字段。
IRREVERSIBLE_COMMANDS: dict[str, str] = {
    # 红冲类
    "ReverseExpense": "红冲费用 #{expense_id}",
    "ReversePayment": "红冲付款 #{payment_id}",
    "ReverseReceipt": "红冲收款 #{receipt_id}",
    "ReverseInvoice": "红冲发票 #{invoice_id}",
    "ReverseBankTransaction": "红冲银行流水 #{bank_transaction_id}",
    "ReverseCashFlowTransaction": "红冲现金流水 #{transaction_id}",
    "ReverseJournal": "红冲凭证 #{move_id}",
    "ReversePersonalAdvance": "红冲个人垫付 #{advance_id}",
    "ReversePersonalAdvanceRepayment": "红冲垫付偿还 #{repayment_id}",
    "ReverseUnallocatedRepayment": "红冲待分配偿还 #{repayment_id}",
    "ReverseRepaymentAllocation": "撤销偿还分配 #{allocation_id}",
    "ReverseProjectCostTransfer": "红冲项目结转 #{transfer_id}",
    "ReverseInventoryAdjustment": "红冲库存调整 #{adjustment_id}",
    "ReverseDepreciation": "红冲折旧 #{depreciation_id}",
    "ReverseAssetDisposal": "红冲资产处置 #{asset_id}",
    # 取消/退货类
    "CancelOrder": "取消{order_type}单 #{order_id}",
    "ReturnOrder": "退货{order_type}单 #{order_id}",
    "DisposeFixedAsset": "处置固定资产 #{asset_id}",
    # 库存盘点类：盘点既改库存数量又出凭证，且「盘亏转管理费用、盘盈转营业外收入」
    # 会直接改利润总额。纳入确认的理由不是金额大小，而是它常常被当成「补库存」
    # 随手调用——期初建账应走期初余额/商品初始库存，走盘点会把业主自有存货记成
    # 白得的货并冲减管理费用，利润被凭空抬高。审批转销是 1901 → 损益的最终一步，
    # 系统没有对应的撤销命令，必须确认。
    "AdjustInventory": "盘点调整商品 #{product_id} 库存至 {quantity}（原因：{reason}）",
    "ApproveInventoryAdjustment": "盘盈盘亏转销 调整单 #{adj_id}（不可撤销）",
    # 结构性口径变更：改的不是某一笔单据，而是后续所有期间的算法前提。
    # 固定资产改折旧参数只影响后续计提，但会让若干月份的折旧额与之前不同；
    # 纳税人身份切换决定税率与申报周期，改错了整本账口径都歪，且没有撤销命令。
    "UpdateFixedAsset": "修改固定资产 #{asset_id} 的卡片参数（折旧参数只影响后续计提）",
    "SwitchTaxpayerType": "纳税人身份切换为 {taxpayer_type}，自 {effective_date} 起生效",
    # 删除类
    "DeleteExpense": "删除费用 #{expense_id}",
    "DeleteProduct": "删除商品 #{product_id}",
    "DeletePartner": "删除往来单位 #{partner_id}",
    "DeletePersonalTransaction": "删除个人流水 #{tx_id}",
    "DeleteCashFlowTransaction": "删除现金流水 #{transaction_id}",
    "DeleteBankAccount": "删除银行账户 #{bank_account_id}",
    "DeleteInvoiceIntake": "删除收件草稿 #{intake_id}",
}


def declaration_for(cmd: Any) -> Optional[ConfirmationDecl]:
    """取命令的确认声明：先看契约，再看登记表；都没有就是不需要确认。

    两条来源的摘要都走同一套占位符替换：契约里可以写「删除 #{fact_id}」，
    不必因为走哪条路径而决定摘要能不能带 ID。
    """
    contract = getattr(type(cmd), "contract", None)
    declared = getattr(contract, "confirmation", None) if contract is not None else None
    if declared is not None:
        return ConfirmationDecl(
            summary=_render_summary(declared.summary, cmd),
            reversible=declared.reversible)

    template = IRREVERSIBLE_COMMANDS.get(type(cmd).__name__)
    if template is None:
        return None
    return ConfirmationDecl(summary=_render_summary(template, cmd), reversible=False)


def _render_summary(template: str, cmd: Any) -> str:
    """把摘要模板里的 {field} 换成命令上的实际值；取不到就保留占位符。"""

    class _Safe(dict):
        def __missing__(self, key):
            return "?"

    values = _Safe()
    for field_name in ("order_type", "order_id", "expense_id", "payment_id", "receipt_id",
                       "invoice_id", "bank_transaction_id", "transaction_id", "move_id",
                       "advance_id", "repayment_id", "allocation_id", "transfer_id",
                       "adjustment_id", "depreciation_id", "asset_id", "product_id",
                       "partner_id", "tx_id", "bank_account_id", "intake_id",
                       "fact_id", "quantity", "reason", "adj_id", "taxpayer_type",
                       "effective_date"):
        if hasattr(cmd, field_name):
            values[field_name] = getattr(cmd, field_name)
    return template.format_map(values)


class ConfirmationRequired(Exception):
    """命令需要人工确认后才能执行；携带待确认令牌与摘要。"""

    def __init__(self, token: str, summary: str, expires_at: float):
        self.token = token
        self.summary = summary
        self.expires_at = expires_at
        super().__init__(summary)


@dataclass
class PendingCommand:
    """一条待确认的命令记录（内存态，落库由 store 负责）。

    `approved_at` 是闸门的真正判据：令牌只证明「知道这条待确认记录」，不能
    证明「有人点过确认」。令牌会回传给 AI（否则它无法重试），所以放行必须看
    前端写入的批准时间，而不是「调用方手里有没有令牌」。
    """

    token: str
    command_name: str
    summary: str
    payload: dict = field(default_factory=dict)
    created_at: float = 0.0
    account_id: Optional[int] = None
    operator: str = ""
    approved_at: float = 0.0

    @property
    def approved(self) -> bool:
        return self.approved_at > 0


def new_token() -> str:
    return uuid.uuid4().hex


def serialize_command(cmd: Any) -> dict:
    """把命令参数抽成可 JSON 化的快照，随待确认记录一起存下来。

    这份快照只用于让用户看清「被拦下的是哪一笔操作」，不用于重建命令执行：
    执行由发起方带令牌重试完成。参数里出现不能 JSON 化的对象时仍然直接失败，
    不静默丢弃——半份参数会让待确认记录描述的操作与实际不符。
    """
    from dataclasses import fields, is_dataclass

    if not is_dataclass(cmd):
        raise TypeError(f"{type(cmd).__name__} 不是 dataclass，无法抽取待确认参数")

    payload: dict[str, Any] = {}
    for item in fields(cmd):
        # account_id / operator 由入口注入；confirm_token 是「带哪张令牌重试」的
        # 传输字段，不是业务参数——把它算进快照会让「批准后带令牌重试」永远对不上。
        if item.name in ("account_id", "operator", "confirm_token"):
            continue
        value = getattr(cmd, item.name)
        if value is None or isinstance(value, (str, int, float, bool)):
            payload[item.name] = value
            continue
        # 嵌套 dataclass / pydantic 模型：递归取字段，保持可重建
        if is_dataclass(value):
            payload[item.name] = {f.name: _plain(getattr(value, f.name))
                                  for f in fields(value)}
            continue
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            payload[item.name] = model_dump(mode="json")
            continue
        payload[item.name] = _plain(value)
    return payload


def _plain(value: Any) -> Any:
    """尽量转成可 JSON 化的值；转不了就抛错，不静默变成字符串。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    from decimal import Decimal

    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"待确认参数里有无法序列化的值：{type(value).__name__}")


class PendingCommandStore:
    """待确认命令的存储：与 HTTP 确认闸共用同一张表，用 kind 区分形状。

    - kind="http"  ：旧的 HTTP 请求形状（method/path/body），重放走 HTTP
    - kind="command"：命令形状（command_name + payload），重放走 dispatch

    两种形状并存是为了让「前端已弹出的待确认项」在升级后仍然可确认；
    新产生的记录一律是 command 形状。
    """

    TABLE = "pending_command_confirms"

    def __init__(self) -> None:
        # 记录「在哪个库上建过表」而不是布尔值：测试与多工作区会切库，
        # 布尔缓存会让新库里没有表却以为已建好（no such table）。
        self._table_db: Optional[str] = None

    def _ensure_table(self) -> None:
        from middleware.confirm_middleware import _bypass_write_guard
        from sqlalchemy import text

        db_key = self._current_db_key()
        if self._table_db == db_key:
            return
        with _bypass_write_guard(), self._engine_connect() as conn:
            conn.execute(text(
                "CREATE TABLE IF NOT EXISTS " + self.TABLE + " ("
                "  token VARCHAR(32) PRIMARY KEY,"
                "  command_name VARCHAR(120) NOT NULL,"
                "  summary VARCHAR(500) NOT NULL DEFAULT '',"
                "  payload TEXT,"
                "  account_id INTEGER,"
                "  operator VARCHAR(100),"
                "  created_at REAL NOT NULL,"
                "  approved_at REAL NOT NULL DEFAULT 0"
                ")"
            ))
            # 老库已有该表时上面的 IF NOT EXISTS 是空操作，列不会补上；
            # 按列存在性补一次，避免「升级后写 approved_at 报 no such column」。
            columns = {row[1] for row in conn.execute(
                text("PRAGMA table_info(" + self.TABLE + ")")).fetchall()}
            if "approved_at" not in columns:
                conn.execute(text(
                    "ALTER TABLE " + self.TABLE +
                    " ADD COLUMN approved_at REAL NOT NULL DEFAULT 0"))
            conn.commit()
        self._table_db = db_key

    @staticmethod
    def _current_db_key() -> str:
        """当前库的标识：引擎 URL 变化即视为换了库。"""
        from database import _engine
        try:
            return str(_engine.url)
        except Exception:  # pragma: no cover - 引擎未就绪时按「未知库」处理
            return "unknown"

    def _engine_connect(self):
        from database import _engine
        return _engine.connect()

    def put(self, record: PendingCommand) -> None:
        from middleware.confirm_middleware import _bypass_write_guard
        from sqlalchemy import text

        # created_at 缺值（0.0）时补当前时间：0 会被 get() 的过期判定当成早已过期，
        # 记录刚落库就读不回来。补在这里而不是给字段默认 time.time()，
        # 是因为命令 dataclass 的默认值会被 G-46 判成「构造缺值静默顶替」。
        if not record.created_at:
            record.created_at = time.time()

        self._ensure_table()
        with _bypass_write_guard(), self._engine_connect() as conn:
            conn.execute(text("DELETE FROM " + self.TABLE + " WHERE token = :t"),
                         {"t": record.token})
            conn.execute(text(
                "INSERT INTO " + self.TABLE + " "
                "(token, command_name, summary, payload, account_id, operator, "
                " created_at, approved_at) "
                "VALUES (:token, :name, :summary, :payload, :account_id, :operator, "
                "        :ca, :approved_at)"
            ), {
                "token": record.token,
                "name": record.command_name,
                "summary": record.summary,
                "payload": json.dumps(record.payload, ensure_ascii=False),
                "account_id": record.account_id,
                "operator": record.operator,
                "ca": record.created_at,
                "approved_at": record.approved_at,
            })
            conn.commit()

    def approve(self, token: str) -> bool:
        """标记「用户已在前端点过确认」；返回是否命中一条未过期的待确认记录。

        只写批准时间，不执行命令：执行仍由调用方带令牌重试完成，两条入口
        （前端/MCP）共用同一条落地路径，后端不必按 payload 重建命令。
        """
        from middleware.confirm_middleware import _bypass_write_guard
        from sqlalchemy import text

        self._ensure_table()
        with _bypass_write_guard(), self._engine_connect() as conn:
            result = conn.execute(text(
                "UPDATE " + self.TABLE + " SET approved_at = :now "
                "WHERE token = :t AND approved_at <= 0"
            ), {"now": time.time(), "t": token})
            conn.commit()
            return result.rowcount > 0

    def get(self, token: str) -> Optional[PendingCommand]:
        from sqlalchemy import text

        self._ensure_table()
        with self._engine_connect() as conn:
            row = conn.execute(text(
                "SELECT command_name, summary, payload, account_id, operator, "
                "       created_at, approved_at "
                "FROM " + self.TABLE + " WHERE token = :t"
            ), {"t": token}).fetchone()
        if row is None:
            return None
        if time.time() - row[5] > TOKEN_TTL:
            self.remove(token)
            return None
        return PendingCommand(
            token=token,
            command_name=row[0],
            summary=row[1],
            payload=json.loads(row[2]) if row[2] else {},
            created_at=row[5],
            account_id=row[3],
            operator=row[4] or "",
            approved_at=row[6] or 0.0,
        )

    def remove(self, token: str) -> None:
        from middleware.confirm_middleware import _bypass_write_guard
        from sqlalchemy import text

        self._ensure_table()
        with _bypass_write_guard(), self._engine_connect() as conn:
            conn.execute(text("DELETE FROM " + self.TABLE + " WHERE token = :t"),
                         {"t": token})
            conn.commit()

    def list_pending(self) -> list[dict]:
        from sqlalchemy import text

        self._ensure_table()
        now = time.time()
        with self._engine_connect() as conn:
            rows = conn.execute(text(
                "SELECT token, command_name, summary, account_id, operator, "
                "       created_at, approved_at "
                "FROM " + self.TABLE + " ORDER BY created_at DESC"
            )).fetchall()
        return [
            {
                "token": row[0],
                # 与 HTTP 形状的清单字段对齐：前端对话框只认 confirm_token，
                # 两种形状都给出同名字段，前端不必按形状分叉取键。
                "confirm_token": row[0],
                "kind": "command",
                "command_name": row[1],
                "summary": row[2],
                "account_id": row[3],
                "operator": row[4],
                "created_at": row[5],
                "expires_at": row[5] + TOKEN_TTL,
                "approved": bool(row[6]),
            }
            for row in rows
            if now - row[5] <= TOKEN_TTL
        ]


pending_command_store = PendingCommandStore()
