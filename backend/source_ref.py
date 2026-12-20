"""来源引用（#210）：「这一条记录/这一行数字来自哪张单」的唯一形状。

值对象只在实现内部使用，不对外暴露（#203 第 19 条）。写入与序列化都走这里，
报表契约、下钻服务与现金流量表生成器不再各自拼来源字典。

两族类型（命名都在 backend/enums.py，分类枚举唯一入口）：
- 单据族：成员值取自 operation_result.EntityType，标识是那张单的主键；
- 报表族：ReportSourceKind，指向报表系统自身的对象，标识可以是字符串定位符
  （报表来源链接表的 source_id 保留字符串，是复合键例外，见 #203 第 11 条）。

边界（#203 第 12 条）：BusinessFactRecord.source_type（人工记录的录入方式）与
KnowledgeRuleSource.source_type（规则出自哪份官方文件）说的是「证据出自哪份原件」，
不是「来自哪张单」，不受本模块的形状约束，也不得与本词汇表合并。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from enums import REPORT_SOURCE_KIND_VALUES, SOURCE_REF_DOCUMENT_VALUES, SOURCE_REF_TYPE_VALUES
from errors import BusinessError, ErrorCode
from operation_result import EntityType

# 来源标识不可回查时的显式缺口码：值只在这里定义一次，缺口按此码归集。
SOURCE_GAP_CODE = "unresolvable_source"

# 来源在界面上「这张单是哪张」的可读标识字段（#237）：按来源类型取，界面不显示数据库主键。
# 没有编号列的类型（费用、付款、收款、现金流水、期初）不在这里，取不到可读标识即落显式缺口。
SOURCE_DISPLAY_FIELDS = {
    EntityType.INVOICE.value: 'invoice_no',
    EntityType.PURCHASE_RETURN.value: 'return_no',
    EntityType.SALE_RETURN.value: 'return_no',
    EntityType.PERSONAL_ADVANCE.value: 'advance_no',
    EntityType.BANK_ENTRY.value: 'reference_no',
}


@dataclass(frozen=True)
class SourceRef:
    """类型与标识成对出现的来源引用；标识为空即不构成来源。"""

    source_type: str
    source_id: int | str

    def __post_init__(self):
        if self.source_type not in SOURCE_REF_TYPE_VALUES:
            raise BusinessError(
                code=ErrorCode.REPORT_CONTRACT_INVALID,
                data={'details': f'来源类型不在来源引用词汇表内：{self.source_type!r}（定义见 enums.SOURCE_REF_TYPE_VALUES）'},
            )
        normalized = normalize_source_id(self.source_id)
        if normalized is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={'field': 'source_id', 'field_label': f'{self.source_type} 的来源标识'},
            )
        # frozen dataclass：只归一标识类型，不改变语义
        object.__setattr__(self, 'source_id', normalized)

    @classmethod
    def document(cls, entity_type: EntityType, source_id: int | str) -> "SourceRef":
        """单据族：类型必须是 EntityType 成员，标识指向那张单。"""
        if not isinstance(entity_type, EntityType):
            raise BusinessError(
                code=ErrorCode.REPORT_CONTRACT_INVALID,
                data={'details': f'单据来源类型必须是 EntityType 成员，收到 {entity_type!r}'},
            )
        return cls(entity_type.value, source_id)

    @classmethod
    def report(cls, kind: str, source_id: int | str) -> "SourceRef":
        """报表族：类型必须是 ReportSourceKind 成员。"""
        if kind not in REPORT_SOURCE_KIND_VALUES:
            raise BusinessError(
                code=ErrorCode.REPORT_CONTRACT_INVALID,
                data={'details': f'报表来源种类未定义：{kind!r}（定义见 enums.ReportSourceKind）'},
            )
        return cls(kind, source_id)

    @classmethod
    def of(cls, source_type: Any, source_id: Any) -> "SourceRef | None":
        """类型与标识成对才构得出来源引用；构不出即不可回查，由调用方落缺口。"""
        if not isinstance(source_type, str) or source_type not in SOURCE_REF_TYPE_VALUES:
            return None
        if normalize_source_id(source_id) is None:
            return None
        return cls(source_type, source_id)

    @classmethod
    def from_mapping(cls, payload: Any) -> "SourceRef | None":
        """把已有来源字典收进值对象；类型或标识不成对时返回 None，由调用方落缺口。"""
        if isinstance(payload, SourceRef):
            return payload
        if not isinstance(payload, Mapping):
            return None
        return cls.of(payload.get('source_type'), payload.get('source_id'))

    @property
    def is_document(self) -> bool:
        return self.source_type in SOURCE_REF_DOCUMENT_VALUES

    @property
    def normalized_id(self) -> int | None:
        """整数标识（单据主键）；字符串定位符返回 None。"""
        return self.source_id if isinstance(self.source_id, int) else None

    def matches(self, entity_type: EntityType) -> bool:
        """与 EntityType 成员比较，调用点不再手写类型字符串。"""
        return self.source_type == entity_type.value

    def to_dict(self, **fields: Any) -> dict:
        """序列化成来源链接结构；标识统一以文本形态发出。"""
        payload = {'source_type': self.source_type, 'source_id': str(self.source_id)}
        payload.update(fields)
        return payload


def normalize_source_id(value: Any) -> int | str | None:
    """标识同型：整数主键归一为 int，字符串定位符去空格；空标识返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    return int(text) if text.isdigit() else text


def is_resolvable_source(payload: Any) -> bool:
    """这一条来源是否查得回原表：能构出值对象就算，构不出就是假链接。"""
    return SourceRef.from_mapping(payload) is not None


def source_gap(reason: str) -> dict:
    """组成项级缺口：来源不可回查时挂在组成项上，而不是发一条空标识链接。"""
    return {'code': SOURCE_GAP_CODE, 'reason': reason}


def unresolvable_source_unknown(item: str, reason: str, amount: Any = None) -> dict:
    """行级缺口：按 unknowns 既有结构报「本行有来源查不回原表」。"""
    return {'code': SOURCE_GAP_CODE, 'item': item, 'amount': amount, 'message': reason}


def collect_source_gaps(components: list[dict]) -> list[dict]:
    """把组成项上的来源缺口汇总成行级 unknowns 条目，不重复堆同一条原因。"""
    grouped: dict[str, list[str]] = {}
    for component in components:
        gap = component.get('source_gap')
        if not gap:
            continue
        reason = str(gap.get('reason') or '')
        grouped.setdefault(reason, []).append(str(component.get('label') or '组成项'))
    return [
        unresolvable_source_unknown('、'.join(labels), reason)
        for reason, labels in grouped.items()
    ]
