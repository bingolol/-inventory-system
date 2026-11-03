"""数据血缘装饰器框架

基于"数字源原则"（L1外部输入 / L2引擎计算 / L3政策配置 / L4派生汇总），
通过装饰器声明每个函数读/写哪些字段、属于哪个层级。

核心组件：
- TIER_L1~L4: 层级常量
- FieldRef: 字段引用（Model.field → 字符串路径）
- Registry: 全局 writer/reader 注册表
- @writes / @reads / @derives: 函数装饰器（只接列引用，#207 删掉字符串写法）
- validate_invariants(): 校验层级单调、writer 唯一、禁止回写/分叉/跳层、
  列元数据与注释的层级真相一致（TS01~TS07）
- load_declarations() / DECLARATION_MODULES: 「谁接入了血缘」的唯一清单与加载器
- SCOPES / in_scope / EXPORT_SCOPE: 读方「作域」分层表——L4 展示读取只在出口层放行（#228）

用法：
    from lineage import writes, reads

    @writes(StockMove.quantity_l1)          # 列引用：层级取后缀，来源取列元数据
    @writes(StockMove.unit_cost_l2)
    def inbound(self, ...): ...

    @reads(StockMove.unit_cost_l2)
    def calc_cogs(...): ...

    @derives(Inventory.quantity_l4, from_fields=[StockMove.quantity_l1])
    def _update_cache(...): ...

声明对不上真实列时，装饰器求值即抛 LineageDeclarationError —— 也就是导入该模块
就失败，不是运行到那个函数才发现。代价是桌面打包版也会因此起不来（需求方已确认
接受），换来的是声明表不能凭空指向不存在的模型/字段。旧的字符串路径写法
（@writes("StockMove.unit_cost_l2", tier=..., source=...)）已在 #207 删除，
全仓 AST 结构锁用例守着它不回流。
"""
from .registry import (
    TIER_L1, TIER_L2, TIER_L3, TIER_L4,
    TIER_ORDER, SUFFIX_TIER, FieldRef, WriteRecord, ReadRecord,
    LineageDeclarationError,
    writes, reads, derives,
    REGISTRY, validate_invariants, LineageViolation,
    mapped_columns, suffix_tier, validate_column,
    SCOPES, EXPORT_SCOPE, in_scope,
)
from .loader import DECLARATION_MODULES, declaration_module_names, load_declarations
from .coverage_gaps import (
    CONCLUSIONS, CONCLUSION_PENDING, CONCLUSION_EXIT_NOT_TRUTH, CONCLUSION_EXIT_RETIRE,
    GAP_ROWS, MIN_GAP_ROWS, GapRow, gap_rows, conclusions_by_column, uncovered,
)

__all__ = [
    "TIER_L1", "TIER_L2", "TIER_L3", "TIER_L4", "TIER_ORDER", "SUFFIX_TIER",
    "FieldRef", "WriteRecord", "ReadRecord", "LineageViolation",
    "LineageDeclarationError",
    "writes", "reads", "derives",
    "REGISTRY", "validate_invariants",
    "mapped_columns", "suffix_tier", "validate_column",
    "SCOPES", "EXPORT_SCOPE", "in_scope",
    "DECLARATION_MODULES", "declaration_module_names", "load_declarations",
    "GapRow", "GAP_ROWS", "MIN_GAP_ROWS", "CONCLUSIONS", "CONCLUSION_PENDING",
    "CONCLUSION_EXIT_NOT_TRUTH", "CONCLUSION_EXIT_RETIRE",
    "gap_rows", "conclusions_by_column", "uncovered",
]
