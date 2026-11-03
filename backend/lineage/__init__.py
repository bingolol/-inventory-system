"""数据血缘装饰器框架

基于"数字源原则"（L1外部输入 / L2引擎计算 / L3政策配置 / L4派生汇总），
通过装饰器声明每个函数读/写哪些字段、属于哪个层级。

核心组件：
- TIER_L1~L4: 层级常量
- FieldRef: 字段引用（Model.field → 字符串路径）
- Registry: 全局 writer/reader 注册表
- @writes / @reads / @derives: 函数装饰器（列引用与字符串两种写法并存，#204）
- validate_invariants(): 校验层级单调、writer 唯一、禁止回写/分叉/跳层、
  列元数据与注释的层级真相一致（TS01~TS07）
- load_declarations() / DECLARATION_MODULES: 「谁接入了血缘」的唯一清单与加载器

用法：
    from lineage import writes, reads

    @writes(StockMove.quantity_l1)          # 列引用：层级取后缀，来源取列元数据
    @writes(StockMove.unit_cost_l2)
    def inbound(self, ...): ...

    @reads(StockMove.unit_cost_l2)
    def calc_cogs(...): ...

    # 旧字符串写法本轮仍可用（收缩与删除在 #207），路径同样要对得上真实列
    @writes("StockMove.unit_cost_l2", tier=TIER_L2, source="engine")
    def inbound(self, ...): ...

声明对不上真实列时，装饰器求值即抛 LineageDeclarationError —— 也就是导入该模块
就失败，不是运行到那个函数才发现。代价是桌面打包版也会因此起不来（需求方已确认
接受），换来的是声明表不能凭空指向不存在的模型/字段。
"""
from .registry import (
    TIER_L1, TIER_L2, TIER_L3, TIER_L4,
    TIER_ORDER, SUFFIX_TIER, FieldRef, WriteRecord, ReadRecord,
    LineageDeclarationError,
    writes, reads, derives,
    REGISTRY, validate_invariants, LineageViolation,
    mapped_columns, suffix_tier, validate_column, flush_pending_validations,
)
from .loader import DECLARATION_MODULES, declaration_module_names, load_declarations

__all__ = [
    "TIER_L1", "TIER_L2", "TIER_L3", "TIER_L4", "TIER_ORDER", "SUFFIX_TIER",
    "FieldRef", "WriteRecord", "ReadRecord", "LineageViolation",
    "LineageDeclarationError",
    "writes", "reads", "derives",
    "REGISTRY", "validate_invariants",
    "mapped_columns", "suffix_tier", "validate_column", "flush_pending_validations",
    "DECLARATION_MODULES", "declaration_module_names", "load_declarations",
]
