"""元测试护栏规则定义与扫描器（#47）。

规则来源：#46 元测试围栏深化方案「规则目录」（G-01～G-25）。
已落地 error 级规则：
    G-01 测试内 print          （tests，含 e2e；#49）
    G-02 time.sleep            （tests）
    G-03 assert True / 空测试 / 断言位于 If 分支内可能空转（#120 H-5）（tests）
    G-04 try/except: pass / suppress(Exception|BaseException)（tests）
    G-05 skip 无 reason / xfail（tests Python 部分 + e2e JS 部分）
    G-06 非单元测试无显式断言  （tests，排除 tests/unit；#50）
    G-08 e2e waitForTimeout / 裸 setTimeout / 直接赋值别名（frontend/tests/e2e；
         test.setTimeout 除外）
    G-09 console.log/debugger  （frontend/tests，console 捕获器白名单）
    G-21 console.log/debug/info/warn/error/trace/assert/table（frontend/tests，
         console 捕获器白名单）
    G-10 == None / != None     （backend 生产，排除 migrations/scripts/ARCHIVE；#51）
    G-11 裸 except:            （backend 生产，排除 migrations/scripts）
    G-12 eval/exec/os.system/shell=True（backend）
    G-13 SQL f-string          （backend 生产，排除 migrations/scripts）
    G-14 请求处理模块内 print  （routers/commands/crud/engine_*/services）
    G-15 业务日期取当前时间    （backend 生产，排除 policy；赋值/关键字/字典字段；#51）
    G-16 金额运算用 float      （crud/finance、reports、accounting_engine、cost_engine；#51）
    G-18 console.log/debugger  （frontend/src）
    G-19 innerHTML/v-html      （frontend/src）
    G-20 debug-*.spec.js       （frontend/tests/e2e，按路径）
    G-26 引擎直读当前纳税人类型（engine_finance/engine_tax_check；#80）
    G-27 跨文件测试正文完全相同（tests/**/*.py；#99 测试去重）
    G-29 金额/税额推导唯一入口（backend 生产 + mcp_server + frontend/src；
         手写 /(1+税率) 分离公式、乘除结果 quantize 无 rounding（#118 扩展到
         任意乘除）、前端推导公式一律拦截，只准走 utils/price.py 与
         derive-amounts；#117/#118）
    G-30 跨文件同名模块级测试（review 级，#120；须登记 allowlist.REVIEW_ACKNOWLEDGED）
    G-31 散写科目字面量（backend 生产，排除 account_codes.py 本体；编码集合从
         account_codes.py 的 CHART_OF_ACCOUNTS 解析；pattern="^(6601|6301)$"
         形态的科目候选集同样拦截，#128）
    G-32 散写实体类型字符串（值集合从 operation_result.py 的 EntityType 全成员派生，口径 A；
          实体字段清单见 _G32_ENTITY_FIELDS；pattern 候选集同样拦截；
          Literal/f-string/文档字符串豁免，#129；#164 纳入 project_cost_entry——
          C2/C3 归集命令引用归集行的高频消费键；related_entity_type 同属实体字段；
          #210 判据从管值扩到管形状：来源引用载荷的类型与标识必须成对、标识不得为空、
          类型不得写字面量；实体/来源字段的 Literal 标注不再豁免）
    G-33 散写枚举集合抄本（backend 生产 + mcp_server + frontend/src；判据固定在
         「≥2 项且全部来自 backend/enums.py 同一集合」的抄本上——list/tuple/set
         字面量、^(a|b|c)$ 校验正则候选集、前端下拉选项数组与 <el-option> 字面量组。
         散值不判：in/out、pending、company 在多个命名空间同名，逐值拦必误报，#139）
    G-34 合法值提示渲染（backend 生产 + mcp_server，排除 errors.py 模板注册处）：
         BusinessError 的 details 里出现「合法值」= 手拼，必须改注册模板配
         errors.legal_values_text()；消息句子里写死「合法值：甲、乙、丙」= 真相源
         抄本，G-33 只看集合字面量拦不到句子内副本；消息 f-string 内插集合常量或
         list(...)/sorted(...) = 把 Python 字面量吐给界面和助手，#144）
    G-40 兜底分支（backend 生产 + mcp_server，排除 utils/price.py 本体；#173/#267/#268）：
         缺值时用「另一个金额真相源字段」「另一对象/推算值」「硬编码业务值」或读侧
         「报表金额键折 0」顶替真相源一律拦截，缺值请抛 TRUTH_SOURCE_FIELD_MISSING。
          真·空值默认（set()、[]、""、None）不判——保持「没有值」本身不宣称数值；
          **金额键的 0/Decimal("0") 不算空值**（§2.9「空不是 0」），由 G-54 的五种落点档拦；
         读侧装配档（backend/services + backend/routers）例外——报表 DSL Field.key
         登记内的金额键折 0 判红（#268 形状/键集/作用域三层补漏）。
         更新沿用 cmd.x or record.x_l1、业务日期从原单据确定性继承、同一凭证内的
         恒等式正算、同值自默认均豁免。缺值猜科目
         （`order.inventory_account_code_l3 or INVENTORY_GOODS`）按兜底拦截。
         特许两处见 docs/架构/单一真相源原则.md §2.9（口径11 行税额、盘盈估价）。
         报表生产路径不得有回退分支。

    G-49 借贷定号散写（Python 与 SQL 两面，含金额转换 helper 包裹的借贷字段；
         符号池 domain/ledger_sign 唯一实现）
    G-50 展示层跨字段金额运算（backend/routers 装配层零容忍；两操作数都顶金额身份的
         乘除/减法即拦，派生归引擎/服务/取数层与 utils/price.py，校验式 `# @verifies:`
         只豁免减法；借贷成对相减属 G-49 不重复判）

清理期豁免登记入口见 allowlist.py 的 CLEANUP_ENTRIES（当前为空；条目带票号+原因，
规则 ID 必须是本文件 RULE_META 中已定义的规则）。
每条规则的坏/好合成样例集中在 test_guard.py 的 SAMPLES，并有测试强制每条
规则必须登记样例。
"""
from __future__ import annotations

import ast
import copy
import hashlib
import itertools
import re
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

# ---------- 数据结构 ----------


@dataclass(frozen=True)
class Violation:
    rule: str  # 规则 ID，如 "G-02"
    path: str  # 相对仓库根，POSIX 斜杠
    line: int  # 1 起行号；路径级规则（G-20）为 0
    message: str
    reason: str = ""  # 命中分支标识；多分支判据必须逐档不同（#193 一条文案担两种语义的教训）

    def render(self) -> str:
        return f"[{self.rule}] {self.path}:{self.line} {self.message}"


# ---------- 通用工具 ----------


def _attr_chain(node: ast.AST) -> str:
    """把 a.b.c(...) 的调用目标还原成 "a.b.c"；裸名字还原成 "name"。"""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _marker_has_reason(chain: str, dec: ast.AST) -> bool:
    """判断 skip/xfail 装饰器是否写了 reason（skip 允许首个位置参数）。"""
    if not isinstance(dec, ast.Call):
        return False
    if any(kw.arg == "reason" for kw in dec.keywords):
        return True
    # pytest.mark.skip 的首个位置参数就是 reason；skipif/xfail 的首参是条件
    return chain == "pytest.mark.skip" and bool(dec.args)


# ---------- Python 检测器（签名：rel_path, tree -> Iterable[Violation]） ----------


def _detect_g01(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            yield Violation("G-01", rel, node.lineno, "测试内禁止 print，改用断言/日志/capsys 捕获")


def _detect_g02(rel: str, tree: ast.Module):
    imported_sleep = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "time":
            imported_sleep.update(alias.asname or alias.name for alias in node.names if alias.name == "sleep")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            if chain == "time.sleep" or (chain == "sleep" and "sleep" in imported_sleep):
                yield Violation("G-02", rel, node.lineno, "tests 内禁止 time.sleep，改用 fixture/mock 控制时间")


def _has_direct_assert(stmts):
    """分支内是否直接（不穿 If 链与嵌套函数）包含 Assert。"""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Assert):
            return True
        if isinstance(stmt, ast.With):
            if _has_direct_assert(stmt.body):
                return True
    return False


def _if_chain_branches(stmts):
    """收集语句块中的 If/elif/else 链。返回 [(行号, 分支列表)]，末元素为缺省分支（可能空）。"""
    chains = []
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            branches = [stmt.body]
            tail = stmt.orelse
            node = stmt
            while len(tail) == 1 and isinstance(tail[0], ast.If):
                node = tail[0]
                branches.append(node.body)
                tail = node.orelse
            branches.append(tail)
            chains.append((node.lineno, branches))
    return chains


def _conditional_assert_violations(func_name: str, rel: str, body, problems):
    """报告 If 分支链上"有断言的分支可能不执行"的空转形态（#120 H-5）。

    豁免：链上每个分支（含缺省分支）都直接含 Assert——双分支断言的
    参数化辅助是合法形态（如 if general/else 两支皆断言）。
    For/While 体不进入（循环 assert 是合法参数化写法）。
    分支体内的嵌套 If 链递归独立分析（TestFix4 的两层 if 形态靠内层链抓出）。
    """
    for lineno, branches in _if_chain_branches(body):
        has_assert = [bool(branch) and _has_direct_assert(branch) for branch in branches]
        if any(has_assert) and not all(has_assert):
            problems.append(
                Violation(
                    "G-03", rel, lineno,
                    f"{func_name} 的 If 分支链存在无断言分支，走该分支时测试空转通过、"
                    "零校验（#120 H-5）：分支前提改成显式 assert/pytest.fail，"
                    "或双分支都断言；环境门控改 pytest.mark.skipif",
                )
            )
        for branch in branches:
            if branch:
                _conditional_assert_violations(func_name, rel, branch, problems)


def _detect_g03(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Constant) and node.test.value is True:
            yield Violation("G-03", rel, node.lineno, "禁止 assert True，断言必须有实际内容")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            if _skip_markers(node):
                continue
            body = list(node.body)
            # 文档字符串不算实质内容
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                body = body[1:]
            if not body or all(
                isinstance(stmt, ast.Pass)
                or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
                for stmt in body
            ):
                yield Violation("G-03", rel, node.lineno, f"空测试：{node.name}（只有 pass/常量/文档字符串，没有行为）")
                continue
            problems: list[Violation] = []
            _conditional_assert_violations(node.name, rel, body, problems)
            yield from problems


def _is_broad_exception(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id in {"Exception", "BaseException"}:
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        return any(_is_broad_exception(element) for element in node.elts)
    return False


def _detect_g04(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                if len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass):
                    yield Violation("G-04", rel, handler.lineno, "禁止 try/except: pass，至少记录或断言异常")
        if isinstance(node, ast.Call) and _attr_chain(node.func) in {
            "contextlib.suppress", "suppress"
        }:
            if any(_is_broad_exception(arg) for arg in node.args):
                yield Violation("G-04", rel, node.lineno,
                                "禁止 suppress(Exception/BaseException)，窄化异常类型或显式处理")


def _detect_g05_python(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                chain = _attr_chain(target)
                if chain in {"pytest.mark.skip", "pytest.mark.xfail", "pytest.mark.skipif"} and not _marker_has_reason(chain, dec):
                    yield Violation("G-05", rel, dec.lineno, f"{chain} 缺 reason，写明跳过原因")
        if isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            if chain == "pytest.skip" and not node.args and not any(
                kw.arg == "reason" for kw in node.keywords
            ):
                yield Violation("G-05", rel, node.lineno, "pytest.skip() 缺 reason，写明跳过原因")


def _skip_markers(node: ast.AST) -> bool:
    """测试函数是否显式标记跳过（跳过用例不要求断言）。"""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if _attr_chain(target) in {
            "pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail",
            "unittest.skip", "unittest.skipIf", "unittest.skipUnless",
        }:
            return True
    return False


def _has_explicit_assertion(fn: ast.AST) -> bool:
    """显式断言：assert 语句、pytest.raises/warns/fail、unittest self.assert*/self.fail。"""
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            return True
        if isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            if chain in {"pytest.raises", "pytest.warns", "pytest.fail", "self.fail"}:
                return True
            if chain.startswith("self.assert"):
                return True
    return False


def _detect_g06(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test"):
            continue
        if _skip_markers(node):
            continue
        if not _has_explicit_assertion(node):
            yield Violation(
                "G-06", rel, node.lineno,
                f"测试缺少显式断言：{node.name}（断言返回值/持久化结果/异常类型）",
            )


def _detect_g10(rel: str, tree: ast.Module):
    """== None / != None：SQLAlchemy 需 is_(None)，Python 需 is None。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        for index, op in enumerate(node.ops):
            if not isinstance(op, (ast.Eq, ast.NotEq)):
                continue
            if any(
                isinstance(operand, ast.Constant) and operand.value is None
                for operand in (operands[index], operands[index + 1])
            ):
                yield Violation(
                    "G-10", rel, node.lineno,
                    "禁止 == None / != None：SQLAlchemy 用 is_(None)/is_not(None)，Python 用 is None/is not None",
                )
                break


def _detect_g11(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            yield Violation("G-11", rel, node.lineno, "禁止裸 except:，指明异常类型（如 except Exception）")


def _detect_g12(rel: str, tree: ast.Module):
    imported_os_system = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            imported_os_system.update(alias.asname or alias.name for alias in node.names if alias.name == "system")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            if chain in {"eval", "exec", "os.system"} or (chain == "system" and "system" in imported_os_system):
                yield Violation("G-12", rel, node.lineno, f"禁止 {chain}（动态执行/系统命令）")
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    yield Violation("G-12", rel, node.lineno, "禁止 shell=True，改用列表参数")


def _detect_g13(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            tail = _attr_chain(node.func).split(".")[-1]
            if tail in {"text", "execute"}:
                args = list(node.args) + [kw.value for kw in node.keywords]
                if any(isinstance(arg, ast.JoinedStr) for arg in args):
                    yield Violation("G-13", rel, node.lineno, f"SQL 禁止 f-string 拼接（{tail}(f\"...\")），改用绑定参数")


def _detect_g14(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            yield Violation("G-14", rel, node.lineno, "请求处理模块禁止 print，改用 logging")


# 业务日期字段名：精确名单 + 任意 *_date 后缀；审计时间（created_at 等）不在此列。
_NOW_CALLS = frozenset({"datetime.now", "datetime.today", "datetime.utcnow", "date.today"})
_BUSINESS_DATE_NAMES = frozenset({"date", "move_date", "business_date", "effective_date", "ref_date"})


def _is_business_date_name(name: str) -> bool:
    return name in _BUSINESS_DATE_NAMES or name.endswith("_date")


def _contains_now_call(node: ast.AST) -> bool:
    """表达式里是否含 datetime.now()/date.today() 等取当前时间的调用。"""
    return any(
        isinstance(sub, ast.Call) and _attr_chain(sub.func) in _NOW_CALLS
        for sub in ast.walk(node)
    )


def _target_name(target: ast.AST) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _detect_g15(rel: str, tree: ast.Module):
    """业务日期禁止取当前时间（BR-21）：赋值、关键字参数与字典字段三条入口。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                name = _target_name(target)
                if name and _is_business_date_name(name) and _contains_now_call(node.value):
                    yield Violation(
                        "G-15", rel, node.value.lineno,
                        f"业务日期 {name} 禁止取当前时间（datetime.now/date.today），由调用方显式传入",
                    )
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            name = _target_name(node.target)
            if name and _is_business_date_name(name) and _contains_now_call(node.value):
                yield Violation(
                    "G-15", rel, node.value.lineno,
                    f"业务日期 {name} 禁止取当前时间（datetime.now/date.today），由调用方显式传入",
                )
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg and _is_business_date_name(keyword.arg) and _contains_now_call(keyword.value):
                    yield Violation(
                        "G-15", rel, keyword.value.lineno,
                        f"业务日期参数 {keyword.arg} 禁止取当前时间（datetime.now/date.today），由调用方显式传入",
                    )
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (isinstance(key, ast.Constant) and isinstance(key.value, str)
                        and _is_business_date_name(key.value) and _contains_now_call(value)):
                    yield Violation(
                        "G-15", rel, value.lineno,
                        f"业务日期字段 {key.value} 禁止取当前时间（datetime.now/date.today），由调用方显式传入",
                    )


_MONEY_BIN_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)


def _is_float_source(node: ast.AST) -> bool:
    """浮点字面量或 float(...) 转换——金额运算里都不允许。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, float):
        return True
    return isinstance(node, ast.Call) and _attr_chain(node.func) == "float"


def _detect_g16(rel: str, tree: ast.Module):
    """金额运算禁止用 float：Decimal(float/浮点字面量) 与财报代码里的浮点算术。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _attr_chain(node.func) == "Decimal":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, float):
                    yield Violation(
                        "G-16", rel, node.lineno,
                        "金额禁止用浮点字面量构造 Decimal，改用 Decimal('0.1')",
                    )
                    break
                if isinstance(arg, ast.Call) and _attr_chain(arg.func) == "float":
                    yield Violation(
                        "G-16", rel, node.lineno,
                        "金额禁止 Decimal(float(...))，改用 Decimal(str(...))",
                    )
                    break
        elif isinstance(node, ast.BinOp) and isinstance(node.op, _MONEY_BIN_OPS):
            if _is_float_source(node.left) or _is_float_source(node.right):
                yield Violation(
                    "G-16", rel, node.lineno,
                    "金额运算禁止混用 float（字面量或 float()），改用 Decimal；JSON 输出层 float() 序列化不在此列",
                )
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, _MONEY_BIN_OPS):
            if _is_float_source(node.value):
                yield Violation(
                    "G-16", rel, node.lineno,
                    "金额累加禁止用 float（字面量或 float()），改用 Decimal",
                )


_IDENTITY_ENGINE_PATHS = frozenset({"backend/engine_finance.py", "backend/engine_tax_check.py"})


def _detect_g26(rel: str, tree: ast.Module):
    """引擎禁止绕过解析器直读账本当前身份；允许解析器与 policy/entity_profile。"""
    if rel not in _IDENTITY_ENGINE_PATHS:
        return
    skip = _lineage_decorator_node_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "taxpayer_type_l3" \
                and id(node) not in skip:
            yield Violation(
                "G-26", rel, node.lineno,
                "引擎禁止直接读账本当前纳税人类型，改用 services.taxpayer_history.resolve_identity_record 按业务日期解析",
            )
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "getattr" and len(node.args) >= 2
              and isinstance(node.args[1], ast.Constant)
              and node.args[1].value == "taxpayer_type_l3"):
            yield Violation(
                "G-26", rel, node.lineno,
                "引擎禁止用 getattr 绕过身份解析器读取当前纳税人类型，改用 resolve_identity_record",
            )


# ---------- 散写科目字面量（G-31） ----------

_ACCOUNT_CODE_SHAPE = re.compile(r"[0-9]{4,6}")


@lru_cache(maxsize=None)
def _account_chart_codes() -> frozenset[str]:
    """从科目真相源 backend/account_codes.py 解析 CHART_OF_ACCOUNTS 编码集合。

    不复制副本、不导入后端模块（tests.guard 需在无 backend sys.path 的场景运行），
    直接 AST 解析真相源清单，保证护栏与真相源零漂移。
    """
    truth_source = Path(__file__).resolve().parents[2] / "backend" / "account_codes.py"
    tree = ast.parse(truth_source.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "CHART_OF_ACCOUNTS"
                for target in node.targets):
            return frozenset(
                element.elts[0].value for element in node.value.elts
                if isinstance(element, ast.Tuple) and element.elts
                and isinstance(element.elts[0], ast.Constant))
    raise RuntimeError("backend/account_codes.py 未找到 CHART_OF_ACCOUNTS，科目真相源被破坏")


@lru_cache(maxsize=None)
def _account_registry_codes() -> frozenset[str]:
    """CHART_OF_ACCOUNTS 之外、account_codes.py 自己登记的那些科目号。

    未建账的附录科目（1411 周转材料）、历史口径编号（1402 旧账套在产品）、退役编号
    （4101）都按设计不进 CHART_OF_ACCOUNTS，也不立标量常量（标量常量会被科目一致性
    测试要求「能在账套清单里查到」，而它们本账套没有）。G-31 原先只从 CHART_OF_ACCOUNTS
    派生期望集，因此**结构性看不见**这几号的散写：业务文件把它们写歪不会有任何护栏红。

    判据不认名字、只认位置：真相源文件里凡是模块级赋值里出现的 4–6 位数字串都算已登记
    编号，新增登记表不必再改判据。
    """
    truth_source = Path(__file__).resolve().parents[2] / "backend" / "account_codes.py"
    tree = ast.parse(truth_source.read_text(encoding="utf-8"))
    codes: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        for sub in ast.walk(node.value):
            if (isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    and _ACCOUNT_CODE_SHAPE.fullmatch(sub.value)):
                codes.add(sub.value)
    missing = _account_chart_codes() - codes
    if missing:
        raise RuntimeError(f"account_codes.py 的账套清单未被判据取到，科目真相源被破坏：{sorted(missing)}")
    return frozenset(codes)


def _docstring_node_ids(tree: ast.Module) -> set[int]:
    """模块/类/函数的首个字符串表达式（文档字符串）节点 id，G-31 不拦文档。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                ids.add(id(body[0].value))
    return ids


def _fstring_part_node_ids(tree: ast.Module) -> set[int]:
    """f-string 内的静态片段节点 id（替换会破坏语法，G-31 不拦）。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    ids.add(id(sub))
    return ids


def _detect_g31(rel: str, tree: ast.Module):
    """业务代码禁止散写科目字面量，改用 account_codes 的命名常量或登记表（#128/#230）。"""
    if rel == "backend/account_codes.py":
        return
    chart = _account_chart_codes()
    codes = _account_registry_codes()
    skip = _docstring_node_ids(tree) | _fstring_part_node_ids(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in skip:
            continue
        if node.value in codes:
            # 未建账附录科目与历史/退役编号不在 CHART_OF_ACCOUNTS 里，指不到命名常量，
            # 报错要按实际登记处给去处，否则用户会去账套清单里找一个本就不存在的号
            if node.value in chart:
                hint = "改用 account_codes 命名常量（真相源唯一）"
                reason = "chart_code_literal"
            else:
                hint = ("改用 account_codes 的 APPENDIX_UNSEEDED_CODES / "
                        "LEGACY_ACCOUNT_CODES / RETIRED_ACCOUNT_CODES 登记表取值")
                reason = "unseeded_or_retired_code_literal"
            yield Violation(
                "G-31", rel, node.lineno,
                f'科目字面量 "{node.value}" 散写，{hint}',
                reason=reason,
            )
            continue
        # 校验正则抄写科目候选集（pattern="^(6601|6301)$"）同样是散写
        alternatives = _regex_alternatives(node.value)
        if len(alternatives) >= 2 and set(alternatives) <= codes:
            yield Violation(
                "G-31", rel, node.lineno,
                f'校验正则抄写科目候选集 {node.value}，pattern 改由 account_codes 派生常量',
                reason="regex_account_alternatives",
            )


# ---------- 散写实体类型字符串（G-32） ----------

# 口径 A（#149）：值集合从 EntityType 全成员 AST 派生，不再维护手写业务键子集。
# 全量派生会包含 product/supplier/customer 等常见词，所以判据必须带上下文：
# 下标（posted["invoice"]）、非实体字段的关键字参数、目标不含实体字段的
# 赋值都不算实体类型散写；比较、实体字段关键字参数、字典里实体字段的值、
# 集合/列表、聚合调用里的字符串才按实体键拦。
#
# related_entity_type 与 source_type 同属 EntityType 的消费字段（models 里
# Receipt/Payment/BankTransaction 都用它挂实体），bank 引擎、冲红、项目归集与
# 垫付命令都以关键字参数传它；漏登记时该形态零命中（OCR 审查 M2，2026-11-02）。
# move_type（凭证类型，models_finance.AccountMove 列）与 subject_type（业务事实
# 挂载对象）同理，是 EntityType 值的另一处消费字段（OCR 审查同族，2026-11-03）。
_G32_ENTITY_FIELDS = frozenset({
    "source_model", "source_type", "business_kind", "entity_type", "entity", "source",
    "related_entity_type", "move_type", "subject_type",
})

# 字典键：实体字段本身，以及 OperationLog.business_source 约定的 'model' 键
# （product_commands 用它记来源实体，值是 EntityType 成员值）。
_G32_ENTITY_DICT_KEYS = _G32_ENTITY_FIELDS | {"model"}


@lru_cache(maxsize=None)
def _entity_key_values() -> frozenset[str]:
    """从实体类型真相源 backend/operation_result.py 的 EntityType 全成员解析值集合。"""
    truth_source = Path(__file__).resolve().parents[2] / "backend" / "operation_result.py"
    tree = ast.parse(truth_source.read_text(encoding="utf-8"))
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "EntityType":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name) \
                        and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                    values.add(stmt.value.value)
            break
    if not values:
        raise RuntimeError("operation_result.py EntityType 未解析到任何成员，实体类型真相源被破坏")
    return frozenset(values)


def _g32_context_exempt(node: ast.Constant, holder: ast.AST | None) -> bool:
    """下标、非实体字段关键字、非实体字段的字典值、目标不含实体字段的赋值不是散写。

    字典只豁免**键**：`{"entity_type": "invoice"}` 的键是 API/存储表面，
    值是实体类型散写（OCR 审查 M3，2026-11-02）。
    """
    if isinstance(holder, ast.Subscript) and holder.slice is node:
        return True
    if isinstance(holder, ast.Dict):
        if node in holder.keys:
            return True
        key = next((key for key, value in zip(holder.keys, holder.values) if value is node), None)
        return not (isinstance(key, ast.Constant) and isinstance(key.value, str)
                    and key.value in _G32_ENTITY_DICT_KEYS)
    if isinstance(holder, ast.keyword) and holder.arg not in _G32_ENTITY_FIELDS:
        return True
    if isinstance(holder, ast.Assign):
        targets = [ast.unparse(target) for target in holder.targets]
        return not any(field in target for target in targets for field in _G32_ENTITY_FIELDS)
    if isinstance(holder, ast.Compare):
        return not any(field in ast.unparse(holder) for field in _G32_ENTITY_FIELDS)
    # source.get("partner_type", "supplier") 的缺省值是合作伙伴类型，不是实体类型。
    if isinstance(holder, ast.Call) and len(holder.args) >= 2 and holder.args[1] is node:
        key = holder.args[0]
        if isinstance(key, ast.Constant) and isinstance(key.value, str) \
                and key.value not in _G32_ENTITY_FIELDS:
            return True
    return False


def _literal_element_node_ids(tree: ast.Module) -> set[int]:
    """Literal[...] 下标里的字符串节点 id：类型系统表面，G-32 不拦（替换会破坏类型标注）。

    收紧（#210）：实体/来源字段的**标注**不在豁免范围内。`subject_type: Literal['product',
    'personal_advance']` 就是把 EntityType 成员抄一份到接口上，真相源加值时接口不会跟着走；
    这类写法必须改引用 enums 派生的校验 pattern（`Field(pattern=XXX_PATTERN)`——打包目标
    Python 3.10+，不用 3.11 才合法的 `Literal[*元组]`）。
    与实体字段无关的 Literal（报表类型、单位、警告来源等）继续豁免。
    """
    entity_field_ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        if node.target.id not in _G32_ENTITY_FIELDS or node.annotation is None:
            continue
        for sub in ast.walk(node.annotation):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                entity_field_ids.add(id(sub))
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "Literal":
            for sub in ast.walk(node.slice):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) \
                        and id(sub) not in entity_field_ids:
                    ids.add(id(sub))
    return ids


# 来源引用的形状判据（#210）：带链接载荷键的字典才是「来源引用」。
# 只写 source_type 的模型列写入（StockMove/ProjectCostEntry 的 source_type 列）属列形状，
# 归票 #211；BusinessFactRecord/KnowledgeRuleSource 的 source_type 是「证据出自哪份原件」，
# 按 #203 第 12 条排除，两者都靠本判据的正向定义（必须成对出现链接载荷键）自然避开。
_G32_SOURCE_TYPE_KEY = "source_type"
_G32_SOURCE_ID_KEY = "source_id"
_G32_LINK_PAYLOAD_KEYS = frozenset({"source_id", "role", "verification", "as_of"})


def _source_ref_payloads(tree: ast.Module):
    """产出来源引用载荷字典节点及其字符串键序列。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        names = [key.value for key in node.keys
                 if isinstance(key, ast.Constant) and isinstance(key.value, str)]
        if _G32_SOURCE_TYPE_KEY not in names or not set(names) & _G32_LINK_PAYLOAD_KEYS:
            continue
        yield node, names


def _detect_g32_source_shape(rel: str, tree: ast.Module):
    """来源引用必须类型与标识成对、标识非空、类型不写字面量（判据从管值扩到管形状）。"""
    for node, names in _source_ref_payloads(tree):
        type_value = node.values[names.index(_G32_SOURCE_TYPE_KEY)]
        if isinstance(type_value, ast.Constant) and isinstance(type_value.value, str):
            yield Violation(
                "G-32", rel, node.lineno,
                f'来源引用类型写死 "{type_value.value}"，改用 source_ref.SourceRef（类型取 EntityType/ReportSourceKind 成员）',
            )
        if _G32_SOURCE_ID_KEY not in names:
            yield Violation(
                "G-32", rel, node.lineno,
                "来源引用只有类型没有 source_id：类型与标识必须成对，否则发的是查不回原表的假链接",
            )
            continue
        id_value = node.values[names.index(_G32_SOURCE_ID_KEY)]
        if isinstance(id_value, ast.Constant) and (
                id_value.value is None
                or (isinstance(id_value.value, str) and not id_value.value.strip())):
            yield Violation(
                "G-32", rel, node.lineno,
                "来源引用标识为空：空标识要落显式缺口（source_gap），不得发出查不回原表的链接",
            )


_ACCOUNT_TYPE_NAMES = frozenset({"account_type", "atype"})


def _is_account_type_expr(node: ast.AST) -> bool:
    """表达式是否指向账户类型（account_type 列/参数、种子循环的 atype）。

    账户类型分类（asset/expense/income…）与实体键在 "expense" 上同名，
    属另一命名空间，G-32 不拦。
    """
    if isinstance(node, ast.Attribute) and node.attr in _ACCOUNT_TYPE_NAMES:
        return True
    return isinstance(node, ast.Name) and node.id in _ACCOUNT_TYPE_NAMES


def _account_type_context_node_ids(tree: ast.Module) -> set[int]:
    """与 account_type 比较或对其调用 startswith 的字符串节点 id。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left] + list(node.comparators)
            if any(_is_account_type_expr(op) for op in operands):
                for cmp in node.comparators:
                    for sub in ast.walk(cmp):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            ids.add(id(sub))
                for sub in ast.walk(node.left):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        ids.add(id(sub))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "startswith" and _is_account_type_expr(node.func.value):
            for arg in node.args:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        ids.add(id(sub))
    return ids


def _detect_g32(rel: str, tree: ast.Module):
    """业务代码禁止散写实体类型字符串，改用 EntityType.X.value（#129/#149）。"""
    # account_codes 是账户类型词汇的权威；ledger_sign 是科目类型→正常余额方向的
    # 唯一声明表——两处类型词与实体键在 "expense"/"income" 上同名，属另一命名
    # 空间（_is_account_type_expr 同口径），不在 G-32 射程。
    if rel in ("backend/operation_result.py", "backend/account_codes.py",
               "backend/domain/ledger_sign.py"):
        return
    keys = _entity_key_values()
    skip = (_docstring_node_ids(tree) | _fstring_part_node_ids(tree)
            | _literal_element_node_ids(tree) | _account_type_context_node_ids(tree)
            | _lineage_decorator_node_ids(tree))
    parent: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in skip:
            continue
        if node.value in keys:
            if _g32_context_exempt(node, parent.get(node)):
                continue
            yield Violation(
                "G-32", rel, node.lineno,
                f'实体类型 "{node.value}" 散写，改用 EntityType 对应成员 .value（真相源唯一）',
            )
            continue
        # 校验正则抄写实体候选集（pattern="^(sale_order|purchase_order)$"）同样是散写；
        # 合作伙伴类型（customer/supplier）是另一命名空间，不属实体类型候选集。
        alternatives = _regex_alternatives(node.value)
        if len(alternatives) >= 2 and set(alternatives) <= keys \
                and not set(alternatives) <= {"customer", "supplier"}:
            yield Violation(
                "G-32", rel, node.lineno,
                f'校验正则抄写实体候选集 {node.value}，pattern 改由 EntityType 派生常量',
            )

    yield from _detect_g32_source_shape(rel, tree)


# ---------- 散写枚举集合抄本（G-33） ----------

# enums.py 里的集合偶尔由别的真相源模块的成员引用拼出（如
# `PERSONAL_TRANSACTION_TYPES = ["income", EntityType.EXPENSE.value]`），
# 只看字符串字面量会把这类集合解析成残缺集合，抄本因此逃过判定（#144 补）。
_REFERENCE_ENUM_HOSTS = ("backend/operation_result.py",)


def _string_enum_classes(relative_path: str) -> dict[str, dict[str, str]]:
    """解析某模块里「类名 -> {成员名: 字符串值}」。"""
    path = Path(__file__).resolve().parents[2] / relative_path
    if not path.is_file():
        return {}
    classes: dict[str, dict[str, str]] = {}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.ClassDef):
            continue
        members = {stmt.targets[0].id: stmt.value.value for stmt in node.body
                   if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
                   and isinstance(stmt.value.value, str) and isinstance(stmt.targets[0], ast.Name)}
        if len(members) >= 2:
            classes[node.name] = members
    return classes


def _element_enum_value(element, external: dict[str, dict[str, str]]) -> str | None:
    """取集合元素代表的字符串：字面量，或 `<类>.<成员>.value` 引用。"""
    if isinstance(element, ast.Constant) and isinstance(element.value, str):
        return element.value
    if (isinstance(element, ast.Attribute) and element.attr == "value"
            and isinstance(element.value, ast.Attribute)
            and isinstance(element.value.value, ast.Name)):
        return external.get(element.value.value.id, {}).get(element.value.attr)
    return None


@lru_cache(maxsize=None)
def _enum_truth_sets() -> dict[str, frozenset[str]]:
    """从分类真相源 backend/enums.py 解析「名字 -> 值集合」。

    模块级 list/tuple/set 常量与 Enum 类的字符串成员都算真相源；由外部枚举成员引用
    拼出的元素按引用解析。不导入后端模块（tests.guard 要在没有 backend sys.path 的
    环境里运行），直接 AST 解析，保证护栏与真相源零漂移（#139、#144）。
    """
    truth_source = Path(__file__).resolve().parents[2] / "backend" / "enums.py"
    tree = ast.parse(truth_source.read_text(encoding="utf-8"))
    external: dict[str, dict[str, str]] = {}
    for host in _REFERENCE_ENUM_HOSTS:
        for class_name, members in _string_enum_classes(host).items():
            external.setdefault(class_name, members)
    sets: dict[str, frozenset[str]] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, (ast.List, ast.Tuple, ast.Set))):
            values = [resolved for element in node.value.elts
                      if (resolved := _element_enum_value(element, external)) is not None]
            if len(values) >= 2:
                sets[node.targets[0].id] = frozenset(values)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            values = [stmt.value.value for stmt in node.body
                      if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
                      and isinstance(stmt.value.value, str)]
            if len(values) >= 2:
                sets[node.name] = frozenset(values)
    if not sets:
        raise RuntimeError("backend/enums.py 未解析出任何枚举集合，分类真相源被破坏")
    return sets


def _copies_of_truth_set(values) -> tuple[str, ...]:
    """≥2 个成员且全部落在同一真相源集合内时返回候选集合名（按集合大小升序），否则空元组。

    多个集合同时容纳这组值时全部列出：{"paid","partial"} 既是 PaymentStatus 也是
    PersonalAdvanceStatus 的子集，只报一个名字会把修复方向带偏。
    """
    distinct = frozenset(values)
    if len(distinct) < 2:
        return ()
    truth_sets = _enum_truth_sets()
    candidates = [name for name, truth in truth_sets.items() if distinct <= truth]
    return tuple(sorted(candidates, key=lambda name: (len(truth_sets[name]), name)))


def _g33_hint(names: tuple[str, ...], count: int) -> str:
    return f"枚举集合抄本（{count} 值，属 {'/'.join(names)}），改引用 enums.{names[0]} 或在 enums.py 命名子集后引用"


_G33_ALTERNATIVES = re.compile(r"^\^?\((?:\?:)?([^|()]+(?:\|[^|()]+)+)\)\$?$")


def _regex_alternatives(text: str) -> list[str]:
    """取 ^(a|b|c)$ 形态校验正则里的候选值；不是这个形态返回空列表。"""
    match = _G33_ALTERNATIVES.match(text)
    return [part for part in match.group(1).split("|") if part] if match else []


def _detect_g33(rel: str, tree: ast.Module):
    """业务代码禁止抄写枚举集合（列表/元组/集合字面量、校验正则候选集与 Literal 值集），改引用 enums 常量（#139）。

    判据固定在「≥2 成员且全部来自同一真相源集合」的抄本上：单个值在 in/out、
    pending、company 这类跨命名空间同名词上必然误报，散值不在本规则射程内
    （G-31 科目码、G-32 实体键没有同名词，才做得成逐值拦截）。

    Literal[...] 值集与列表字面量同罪：schema 字段把合法值抄进类型标注，enums 改值时
    它不会跟着长（#331）。`Literal[*命名元组]` 的解包引用不是抄本（元素是 Starred/名字，
    不是字符串常量，判据天然看不见）；打包目标 Python 3.10+ 时按仓库惯例走 pattern 或
    validator 引用命名子集。

    **① 手抄并集的处置（round3 核实版）**：`schemas/intake_business` 的五值 Literal
    横跨四个分支子集（PurchasePurpose / INTAKE_SALE / INTAKE_FIXED_ASSET /
    INTAKE_EXPENSE），任何单一子集都装不下它——存量已收编：enums.IntakeBusinessPurpose
    真值类把并集本身命名成真相源集合，schema 校验走 validator 派生；判据据此能识别
    「并集形状」的回流，手抄同值域 Literal 即红（正反样例见 SAMPLES["G-33"]，
    变异自证：收编抄本改回 Literal 看红）。svc 层 expense 分支的标量比较经 round3
    核实为明确安全区域（值源同源、单值集合语义等价），不在本判据射程。
    """
    if rel == "backend/enums.py":
        return
    skip = _docstring_node_ids(tree) | _fstring_part_node_ids(tree)
    # Literal[...] 的 slice 也是 ast.Tuple：集合分支跳过它，同一条抄本只报一次
    literal_slice_ids = {id(node.slice) for node in ast.walk(tree)
                         if isinstance(node, ast.Subscript)
                         and isinstance(node.value, ast.Name)
                         and node.value.id == "Literal"
                         and isinstance(node.slice, ast.Tuple)}
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)) and id(node) not in literal_slice_ids:
            values = [element.value for element in node.elts
                      if isinstance(element, ast.Constant) and isinstance(element.value, str)]
            if len(values) < 2 or len(values) != len(node.elts):
                continue
            names = _copies_of_truth_set(values)
            if names:
                yield Violation(
                    "G-33", rel, node.lineno,
                    _g33_hint(names, len(set(values))),
                )
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
                and node.value.id == "Literal":
            slice_node = node.slice
            elements = slice_node.elts if isinstance(slice_node, ast.Tuple) else [slice_node]
            values = [element.value for element in elements
                      if isinstance(element, ast.Constant) and isinstance(element.value, str)]
            if len(values) < 2 or len(values) != len(elements):
                continue
            names = _copies_of_truth_set(values)
            if names:
                yield Violation(
                    "G-33", rel, node.lineno,
                    f"校验 Literal 抄写枚举值集（{len(set(values))} 值，属 {'/'.join(names)}），"
                    f"改由 enums.py 命名子集派生（pattern 或 validator 引用）",
                )
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in skip):
            alternatives = _regex_alternatives(node.value)
            if len(alternatives) < 2:
                continue
            names = _copies_of_truth_set(alternatives)
            if names:
                yield Violation(
                    "G-33", rel, node.lineno,
                    f"校验正则抄写枚举候选集（{'/'.join(names)}），pattern 改由 enums.py 派生常量",
                )


# ---------- 合法值提示的渲染（G-34） ----------

_G34_LEGAL_HINT = "合法值"
_G34_MESSAGE_HINTS = ("合法值", "必须是")
_G34_COLLECTION_FUNCS = {"list", "sorted", "set", "tuple", "frozenset"}
_G34_CONST_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
# 「合法值：甲、乙、丙」：冒号后不接占位符，直接写死顿号清单（≥2 项，看第二个顿号）
_G34_INLINE_LIST = re.compile(r"合法值[:：][^{}\[]*、[^{}\[]*、")


def _message_shape(node: ast.AST) -> str:
    """取消息节点的可见文本：f-string 保留字面部分、内插换成占位符，普通字符串原样。"""
    if isinstance(node, ast.JoinedStr):
        return "".join(value.value if isinstance(value, ast.Constant) and isinstance(value.value, str)
                       else "{}" for value in node.values)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _interpolated_collection(node: ast.JoinedStr) -> str | None:
    """消息 f-string 里直接内插集合常量或 list(...)/sorted(...) 时，返回该表达式写法。"""
    for value in node.values:
        if not isinstance(value, ast.FormattedValue):
            continue
        expr = value.value
        if isinstance(expr, ast.Name) and _G34_CONST_NAME.match(expr.id):
            return expr.id
        if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
                and expr.func.id in _G34_COLLECTION_FUNCS):
            return f"{expr.func.id}(...)"
    return None


def _uses_sanctioned_render(node: ast.AST) -> bool:
    """消息里的合法值槽位若由 legal_values_text() 或 *_TEXT 常量渲染，视为已接真相源。"""
    if not isinstance(node, ast.JoinedStr):
        return False
    for value in node.values:
        if not isinstance(value, ast.FormattedValue):
            continue
        expr = value.value
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "legal_values_text":
            return True
        if isinstance(expr, ast.Name) and expr.id.endswith("_TEXT"):
            return True
    return False


def _detect_g34(rel: str, tree: ast.Module):
    """合法值提示统一走注册模板与 legal_values_text()，不拼集合也不抄清单（#144）。

    三条判据：BusinessError 的 details 里出现「合法值」且没用 sanctioned 渲染器 = 手拼，
    注册模板才是首选写法（一条错误码只服务一种校验时用 `{valid_values_text}`，多用途错误码
    在 details 里也必须走 `errors.legal_values_text()`）；消息文本里「合法值：」后直接写死
    顿号清单 = 真相源的句子内抄本（G-33 只看集合字面量拦不到，实测 accounting_check 的折旧
    方法抄本已和 enums 漂移成「直线法」）；消息 f-string 内插集合常量或 list(...)/sorted(...)
    = 把 Python 字面量吐给界面和助手（pydantic 校验器里的 ValueError 同样会被包进 422 消息）。
    """
    skip = _docstring_node_ids(tree)
    # f-string 的内插与字面片段会被 ast.walk 再走一遍，只按整条消息判一次，避免同一行报两条
    fragment_ids = {id(value) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)
                    for value in node.values}
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (isinstance(key, ast.Constant) and key.value == "details"
                        and _G34_LEGAL_HINT in _message_shape(value)
                        and not _uses_sanctioned_render(value)):
                    yield Violation(
                        "G-34", rel, getattr(value, "lineno", node.lineno),
                        "details 里手拼合法值提示，改用 ERROR_REGISTRY 模板 + errors.legal_values_text()",
                    )
                    fragment_ids.add(id(value))
        elif id(node) not in skip and id(node) not in fragment_ids:
            text = _message_shape(node)
            if not text:
                continue
            if _G34_INLINE_LIST.search(text):
                yield Violation(
                    "G-34", rel, node.lineno,
                    "合法值清单抄在消息句子里，改由 enums 真相源派生后拼入",
                )
            elif isinstance(node, ast.JoinedStr) and any(hint in text for hint in _G34_MESSAGE_HINTS):
                leaked = _interpolated_collection(node)
                if leaked:
                    yield Violation(
                        "G-34", rel, node.lineno,
                        f"把集合 {leaked} 直接格式化进用户可见消息，改用 errors.legal_values_text() 渲染",
                    )


# ---------- 兜底分支（G-40，#173）----------
# 判据：缺值时用「另一个金额真相源字段」或「另一来源/推算值」顶替才违规。
# 命中分支各自带独立 reason（#193 教训：一条文案担两种语义会报出自相矛盾提示）。
# 不判的形态（口径见 docs/架构/单一真相源原则.md §2.9）：
#   - 真·空值默认（set()/[]/""/None）——保持「没有值」本身，不宣称任何数值；
#   - **金额键的 0/Decimal("0") 默认不在此列**：0 是金额值不是空值（§2.9「空不是 0」），
#     由 G-54 的五种落点档拦（`.get(金额键,0)`/`字段 or 0`/三元 else 0/默认参数/列默认）。
#     本判据的 `_G40_EMPTY_DEFAULTS` 里仍保留 0 是为了不改变 G-40 的既有判定面（改它会
#     把一批本来由 G-54 收口的形状变成 G-40 也红，两档叠红没有增量信息）；
#   - 读侧装配层（services/routers）的报表金额键折 0 走 dict_default_report_key_zero
#     档（#267/#268：`0` 是金额值不是空值）；
#   - 更新沿用（cmd.x or record.x_l1，PATCH 语义）——两侧不同为 `_lN` 金额字段，判据碰不到；
#   - 入参缺省回退到真相源字段（date or tx.transaction_date_l1）——落向真相源，方向相反，合法；
#   - 业务日期从原单据确定性继承（冲红同期规则，取不到即抛）——非金额域；
#   - 恒等式正算（同一凭证内必填字段推出的派生量）——属计算规则归属，由 G-29 管。
# 判据射程（#173/#177/#217/#234/#267）：
#   dict_default_other_source / dict_default_business_value
#       .get(key, 另一来源/硬编码业务值)
#   dict_default_report_key_zero
#       .get(报表金额键, 0/0.0/Decimal("0"))，读侧装配层（#267/#268，见下）
#   cross_money_truth_field_or / guess_account_constant  两侧互顶或猜科目
#   truth_field_or_business_literal  真相源字段 or 业务词表字面量
#   truth_field_ternary_business_literal  同一语义的三元写法
#   business_literal_keyword_argument / business_literal_default_parameter
#       关键字实参、函数默认参数给业务词表字面量
#   bool_truth_field_falsy_branch  布尔真相源 .get() 后直接当分支条件（缺值与 False 不分）
_G40_MONEY_STEM = re.compile(
    r"amount|tax|price|cost|value|balance|total|paid|qty|quantity|gross|net|diff|rate",
    re.IGNORECASE,
)
_G40_TRUTH_SUFFIX = re.compile(r"_l[1-4]$", re.IGNORECASE)
# 空值默认形态。**金额键的 0/0.0/Decimal("0") 不属「空值」**（§2.9「空不是 0」）：本集合里
# 保留它们只是为了不改变 G-40 既有判定面，金额零默认由 G-54 的五种落点档单独拦
# （两档叠红没有增量信息，且 G-54 的 reason 能说清是哪一种形状）。
_G40_EMPTY_DEFAULTS = re.compile(
    r'^(?:Decimal\(\s*["\']0(?:\.0+)?["\']\s*\)|set\(\)|\[\]|\{\}|list\(\)|dict\(\)'
    r'|tuple\(\)|frozenset\(\)|0|0\.0|""|None)$'
)


def _g40_money_truth_field(node: ast.AST) -> str | None:
    """`obj.<金额字段>_lN` 形态返回字段名，其他一律 None（更新沿用与日期字段落到这里）。"""
    if isinstance(node, ast.Attribute) and _G40_TRUTH_SUFFIX.search(node.attr) \
            and _G40_MONEY_STEM.search(node.attr):
        return node.attr
    return None


# G-40 业务默认值档（#177）：缺值时猜一个硬编码业务值。业务键集从 models 字段派生。
#
# 豁免登记（#244）：每条带「形状 + 理由 + 判据来源 + 票号 + 到期日」，缺一项即红
# （g40_sanction_problems）；条目数受 _G40_SANCTION_RATCHET_MAX 钉死只能减不能增；
# 源文件里查不回同形状的调用点即红（自过期，防退化成第二张 allowlist）。
# 形状必须写清：同一个键在 `.get` 与默认参数两条分支上的判定是分开的，
# 只登记 `.get` 形态而实际长在函数签名里，等于什么都没登记。
#
# 键集口径（本票只登记差异，不统一）：`.get` 分支用 _g40_business_keys()（392 键），
# 关键字实参/函数默认参数两条分支用 _g40_model_truth_roots()（111 个 `_lN` 词根）。
# 不统一的理由：统一后关键字实参/默认参数两档会新增 44 处命中（payment_method/
# payment_status/transaction_type/scope 一族），属业务修复（#241/#242 的修复面），
# 超出本票「不改业务代码」的边界；差异本身登记在 _G40_KEY_SET_GAP 里，由
# scripts/audit_business_value_defaults.py 逐条枚举，两套键集一旦统一该登记自动变红。
@dataclass(frozen=True)
class SanctionEntry:
    """G-40 判据豁免登记：形状 + 理由 + 判据来源 + 票号 + 到期日，五样缺一即红。"""

    path: str  # 相对仓库根，POSIX 斜杠
    key: str  # 业务键（模型列名或 _lN 词根）
    shape: str  # dict_default / default_parameter / keyword_argument / bool_branch
    ticket: str  # 承接修复的票号，形如 "#241"
    reason: str  # 一句中文理由：为什么这不是「猜」，或属 §2.9 哪一档
    doc_ref: str  # 判据来源（§2.9 条款 / 票面位置）
    expires: str  # 到期日 YYYY-MM-DD；到期后必须复核：延长或删除

    def __post_init__(self):
        # 形状集合按规则族并集：G-40 用五种业务默认值形状，G-54 用五种金额零落点。
        # 两族共用本结构是为了复用「理由+来源+票号+到期日」这套自证纪律。
        if self.shape not in _G40_SANCTION_SHAPES | _G54_SANCTION_SHAPES:
            raise ValueError(
                f"豁免登记形状非法：{self.shape!r}"
                f"（需属 {sorted(_G40_SANCTION_SHAPES | _G54_SANCTION_SHAPES)}）")
        if "\\" in self.path or self.path.startswith("/"):
            raise ValueError(f"G-40 豁免登记 path 必须是相对仓库根的 POSIX 路径：{self.path!r}")
        if not _G40_SANCTION_TICKET.match(self.ticket):
            raise ValueError(f"G-40 豁免登记票号非法：{self.ticket!r}（需形如 '#241'）")
        if not self.reason.strip():
            raise ValueError(f"G-40 豁免登记缺理由：{self.path}:{self.key}")
        if not self.doc_ref.strip():
            raise ValueError(f"G-40 豁免登记缺判据来源：{self.path}:{self.key}")
        if not _G40_SANCTION_EXPIRES.match(self.expires):
            raise ValueError(f"G-40 豁免登记到期日非法：{self.expires!r}（需形如 2026-12-31）")


# key_set_divergence 只用于 _G40_KEY_SET_GAP（口径差异登记，不是某个文件的具体落点）；
# 落到 _G40_DEFAULT_SANCTIONS 里的条目必须用前四种真实形状，否则「查得回」判据恒红。
_G40_SANCTION_SHAPES = frozenset({
    "dict_default", "default_parameter", "keyword_argument", "bool_branch", "key_set_divergence",
})
_G40_SANCTION_TICKET = re.compile(r"^#\d+$")

_G54_SANCTION_SHAPES = frozenset({
    "money_ternary_else_zero", "money_default_parameter",
    "money_field_or_zero", "money_key_zero_default", "column_default_zero",
})
_G40_SANCTION_EXPIRES = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 条目数上限：棘轮。存量真实减少时同轮下调；新增豁免必须先把上限抬高——那一步会被
# 评审看见（"先扩再挂"在本仓被票面禁止）。当前 1 条：建账初始纳税人身份
# （crud/base.py 的默认参数，无专票承接，键集统一后并入 #241/#242 的修复面）。
_G40_SANCTION_RATCHET_MAX = 1

_S2_9 = "docs/架构/单一真相源原则.md §2.9「业务默认值特许位」"

_G40_DEFAULT_SANCTIONS: tuple[SanctionEntry, ...] = (
    SanctionEntry(
        "backend/crud/base.py", "taxpayer_type", "default_parameter", "#244",
        "新建账套的初始纳税人身份：建账时还没有身份记录，小规模是准则默认档，"
        "main.py 建账端点显式传 body.taxpayer_type 覆盖。无专票承接，键集统一后并入 "
        "#241/#242 的修复面——本票只登记形状（它是默认参数形态，不是 .get 形态）",
        _S2_9, "2026-12-31"),
)

# 键集口径差异登记（#244）：两套「什么算业务字段」的判定今天不统一，本票不统一它，
# 但要求这个差异可枚举、会过期、统一后自动变红。
# 查得回 = 两套键集仍然不同；哪天 _g40_business_keys() == _g40_model_truth_roots()[0]，
# 这条登记就失去意义，g40_sanction_problems 要求删除它。
_G40_KEY_SET_GAP: tuple[SanctionEntry, ...] = (
    SanctionEntry(
        "*", "*", "key_set_divergence", "#244",
        "键集统一属业务修复票（#241/#242 落地后另评）：统一后关键字实参/默认参数两档新增 "
        "44 处命中，本票只保证差异可枚举、可计数、会过期",
        "docs/架构/单一真相源原则.md §2.9；scripts/audit_business_value_defaults.py --stats",
        "2026-12-31"),
)
_G40_ACCOUNT_KEY_SUFFIX = "_account_code"
# F3 只看写入链路；展示/提示词/中间件/路由参数解析不扫（位置判据，见 §2.9）
_G40_WRITE_PATH_PREFIXES = (
    "backend/engine_", "backend/commands/", "backend/crud/", "backend/services/",
    "mcp_server/tools.py",
)


def _g40_in_write_path(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in _G40_WRITE_PATH_PREFIXES)


# ---------- G-40 读侧档（#267/#268）：报表金额键缺键折 0 ----------
# 三层同漏的补法，一档一个判据条件，缺一档就复现 #268 的漏拦：
#   形状：默认值 0/0.0/Decimal("0") 是金额值不是空值，不享受 #153 的幂等空值豁免
#         （None/""/set()/[] 等真·空值默认照旧放行；既有写路径档一字未动）；
#   键集：报表 DSL 的 Field.key 登记（backend/reports/definitions/*.py 派生，不手抄）。
#         报表输出键不是 ORM 列名、`revenue` 一类还过不了 _G40_MONEY_STEM，
#         结构上进不了 _g40_business_keys——只有这份登记拦得住；
#   作用域：读侧装配层 = backend/services + backend/routers。`backend/routers/`
#         不并入 _G40_WRITE_PATH_PREFIXES（写路径四档会命中 #267 票面外的存量，
#         「先扩再挂基线吞红」被票面禁止；判据决定与理由登记
#         docs/架构/单一真相源原则.md §2.9），本档自带独立作用域门。
_G40_REPORT_READ_PREFIXES = ("backend/routers/", "backend/services/")


def _g40_in_report_read_scope(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in _G40_REPORT_READ_PREFIXES)


@lru_cache(maxsize=None)
def _g40_report_money_keys() -> frozenset[str]:
    """报表金额键登记：backend/reports/definitions/*.py 的 Field("<key>", …) 首参。

    键集不手抄——报表新增行/字段自动进入判据。读侧消费方
    （services/report_reads.py 的键表）与本判据同源这份 DSL 登记，
    归属见 docs/架构/单一真相源原则.md §2.9「报表金额键集」。
    """
    defs_dir = Path(__file__).resolve().parents[2] / "backend" / "reports" / "definitions"
    keys: set[str] = set()
    for def_file in sorted(defs_dir.glob("*.py")):
        tree = ast.parse(def_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "Field" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                keys.add(node.args[0].value)
    if not keys:
        raise RuntimeError("backend/reports/definitions/ 未解析出 Field.key，报表键真相源被破坏")
    return frozenset(keys)


def _g40_zero_amount_default(node: ast.AST) -> bool:
    """折 0 形状：整数字面量 0 / 浮点 0.0 / Decimal("0")；真·空值不在此形。"""
    if (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool) and node.value == 0):
        return True
    return (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Decimal"
            and len(node.args) == 1 and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value in ("0", "0.0"))


@lru_cache(maxsize=None)
def _g40_business_keys() -> frozenset[str]:
    """从 backend/models*.py 的列名派生「业务字段键」集合（去掉 _l1–_l4 后缀）。

    键集不手抄：新增业务字段自动进入判据；`*_account_code` 视作业务键
    （科目是业务语义值，模型里可能只在分录行出现）。
    """
    backend = Path(__file__).resolve().parents[2] / "backend"
    keys: set[str] = set()
    for model_file in sorted(backend.glob("models*.py")):
        tree = ast.parse(model_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not isinstance(target, ast.Name) or node.value is None:
                    continue
                calls = [n for n in ast.walk(node.value) if isinstance(n, ast.Call)]
                if not any(getattr(c.func, "attr", None) in ("Column", "mapped_column")
                           or getattr(c.func, "id", None) in ("Column", "mapped_column")
                           for c in calls):
                    continue
                name = _G40_TRUTH_SUFFIX.sub("", target.id)
                keys.add(name)
    keys.add("account_code")
    return frozenset(keys)


@lru_cache(maxsize=None)
def _account_code_constants() -> dict[str, str]:
    """从 backend/account_codes.py 解析「常量名 -> 科目码」，用于识别 `x or 科目常量`。"""
    truth = Path(__file__).resolve().parents[2] / "backend" / "account_codes.py"
    tree = ast.parse(truth.read_text(encoding="utf-8"))
    constants: dict[str, str] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            constants[node.targets[0].id] = node.value.value
    if not constants:
        raise RuntimeError("backend/account_codes.py 未解析出命名常量，科目真相源被破坏")
    return constants


def _g40_account_default(node: ast.AST, constants: dict[str, str],
                         locals_: frozenset[str]) -> str | None:
    """`x or 科目常量` 的右侧：科目字面量、命名常量或模块限定常量时返回其写法。"""
    if (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and node.value in constants.values()):
        return ast.unparse(node)
    if isinstance(node, ast.Name) and node.id in constants and node.id not in locals_:
        return node.id
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "account_codes" and node.attr in constants):
        return ast.unparse(node)
    return None


def _g40_local_names(tree: ast.Module) -> frozenset[str]:
    """文件内被赋值过的名字：默认值是这些名字时属于「同值自默认」，不是业务猜测。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
    return frozenset(names)


def _g40_business_default(node: ast.AST, locals_: frozenset[str]) -> str | None:
    """缺省值是否是硬编码业务值：非空常量，或引用模块级命名常量（非本文件局部名）。"""
    if isinstance(node, ast.Constant):
        if node.value in (None, "", 0, 0.0, False):
            return None
        return ast.unparse(node)
    if isinstance(node, ast.Name) and node.id not in locals_:
        return node.id
    return None


@lru_cache(maxsize=None)
def _g40_business_vocab() -> frozenset[str]:
    """封闭业务词表：`backend/enums.py` 各类的字符串成员值 ∪ `account_codes` 科目值。

    词表不手抄，从两份真相源派生。判据只认词表内的值作「猜业务值」：自由文案
    （错误消息里的「待人工确认」、展示用的「-」）不在词表里，天然不落射程，
    因此不必为它们开豁免——豁免越少，判据越管得住新写法。
    """
    enums = Path(__file__).resolve().parents[2] / "backend" / "enums.py"
    tree = ast.parse(enums.read_text(encoding="utf-8"))
    values: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)):
                values.add(stmt.value.value)
    if not values:
        raise RuntimeError("backend/enums.py 未解析出枚举字符串成员，业务词表真相源被破坏")
    return frozenset(values | set(_account_code_constants().values()))


@lru_cache(maxsize=None)
def _g40_model_truth_roots() -> tuple[frozenset[str], frozenset[str]]:
    """从 models*.py 的列定义派生 (带 `_lN` 后缀的真相源字段词根, 其中布尔字段的词根)。

    `_lN` 后缀是层级真相的标记；无后缀的普通列（operator/status/unit 等）是调用参数或
    主数据，不在「真相源缺值顶替」的语义内，因此判据按后缀取字段，而不是按字段名猜类别。
    """
    backend = Path(__file__).resolve().parents[2] / "backend"
    roots: set[str] = set()
    boolean_roots: set[str] = set()
    for model_file in sorted(backend.glob("models*.py")):
        tree = ast.parse(model_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not isinstance(target, ast.Name) or node.value is None:
                    continue
                calls = [n for n in ast.walk(node.value) if isinstance(n, ast.Call)]
                if not any(getattr(c.func, "attr", None) in ("Column", "mapped_column")
                           or getattr(c.func, "id", None) in ("Column", "mapped_column")
                           for c in calls):
                    continue
                if not _G40_TRUTH_SUFFIX.search(target.id):
                    continue
                root = _G40_TRUTH_SUFFIX.sub("", target.id)
                roots.add(root)
                if "Boolean" in ast.unparse(node.value):
                    boolean_roots.add(root)
    if not roots:
        raise RuntimeError("backend/models*.py 未解析出 `_lN` 真相源列，层级真相源被破坏")
    return frozenset(roots), frozenset(boolean_roots)


def _g40_bool_source(node: ast.AST, bool_roots: frozenset[str]) -> str | None:
    """这条表达式是不是「读一个布尔真相源字段」——`obj.<词根>_lN` 属性或 `.get('<词根>')`。

    两种取法都要认：只认 If 条件里的 `.get()` 会漏掉赋值与 return 形态（#217 AC1 的形状
    不限位置），而 `tracked = item.get('track_inventory') or False` 与
    `if item.get('track_inventory'):` 是同一个缺陷：缺值被静默当成业务假值。
    """
    if isinstance(node, ast.Attribute) and _G40_TRUTH_SUFFIX.search(node.attr or "") \
            and _G40_TRUTH_SUFFIX.sub("", node.attr) in bool_roots:
        return _G40_TRUTH_SUFFIX.sub("", node.attr)
    if (isinstance(node, ast.Call)
            and (getattr(node.func, "attr", None) or getattr(node.func, "id", None)) == "get"
            and len(node.args) == 1 and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str) and node.args[0].value in bool_roots):
        return node.args[0].value
    return None


def _g40_bare_branch_calls(cond: ast.AST) -> list[ast.Call]:
    """分支条件里「整条直接按真假取值」的调用。

    比较过的操作数（`x.get('k') is None`、`== True`）是显式判缺，属正确写法；
    `and` 链里未比较的那一项仍是静默放行。
    `or` 链整条让给 `bool_truth_field_or_fallback` 档处理——那一档不限位置，分支、赋值、
    return 一起覆盖；这里再报一次会让同一行出两条违规，反而看不出主因。
    """
    if isinstance(cond, ast.Compare):
        return []
    if isinstance(cond, ast.BoolOp):
        if isinstance(cond.op, ast.Or):
            return []
        operands = cond.values
    else:
        operands = [cond]
    calls: list[ast.Call] = []
    for operand in operands:
        if isinstance(operand, ast.UnaryOp):
            operand = operand.operand
        if isinstance(operand, (ast.Compare, ast.BoolOp)) or not isinstance(operand, ast.Call):
            continue
        calls.append(operand)
    return calls


@lru_cache(maxsize=None)
def _g40_sanction_pairs() -> frozenset[tuple[str, str]]:
    """豁免登记投影成 (文件, 键) 集合——判据只做成员测试，形状/理由/到期在登记侧校验。"""
    return frozenset((entry.path, entry.key) for entry in _G40_DEFAULT_SANCTIONS)


def _detect_g40(rel: str, tree: ast.Module, *, sanctions: frozenset | None = None):
    """兜底分支禁令（#173/#177/#217/#234）：缺值不得用另一真相源字段、推算值或硬编码业务值顶替。

    sanctions 是 (文件, 键) 判据豁免投影，默认取 _g40_sanction_pairs()（由
    _G40_DEFAULT_SANCTIONS 登记派生）；传空集即「无豁免视角」——冻结清单
    （rules_data_trust.G-48）用它盯住豁免位上的欠账：豁免位对 G-40 不红，
    但欠账仍在册、仍可计数（§2.9：豁免表是欠账登记，不是真特许）。
    """
    if sanctions is None:
        sanctions = _g40_sanction_pairs()
    if rel == "backend/utils/price.py":
        return  # 口径11 行税额兜底的唯一实现本体（特许位置）
    business_keys = _g40_business_keys()
    account_constants = _account_code_constants()
    account_values = set(account_constants.values())
    vocab = _g40_business_vocab()
    truth_roots, bool_truth_roots = _g40_model_truth_roots()
    local_names = _g40_local_names(tree)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and len(node.args) == 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            key, default = node.args[0].value, node.args[1]
            rendered = ast.unparse(default)
            if (not _G40_MONEY_STEM.search(key)
                    or _G40_EMPTY_DEFAULTS.match(rendered)
                    or not isinstance(default, (ast.Attribute, ast.Subscript, ast.Call))):
                business_default = None
            else:
                business_default = rendered
                yield Violation(
                    "G-40", rel, node.lineno,
                    f"缺 {key} 时用 {business_default} 顶替，属兜底分支；缺值请抛 "
                    f"BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                    reason="dict_default_other_source",
                )
                continue
            guessed = _g40_business_default(default, local_names)
            if (guessed is not None
                    and (key in business_keys or key.endswith(_G40_ACCOUNT_KEY_SUFFIX))
                    and (rel, key) not in sanctions
                    and _g40_in_write_path(rel)):
                yield Violation(
                    "G-40", rel, node.lineno,
                    f"缺 {key} 时猜业务值 {guessed}，属兜底分支；缺值请显式要求或抛 "
                    f"BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                    reason="dict_default_business_value",
                )
            # 读侧档（#267/#268）：报表金额键折 0 给出假平衡/负费用结论。
            # 与上面两档形状互斥（那两档要求默认值非零字面量），不会重复报；
            # _G40_DEFAULT_SANCTIONS 全部落在 engine_*/commands/crud/mcp_server，
            # 与本档作用域（services/routers）交集为空，故本档不走豁免表。
            if (key in _g40_report_money_keys()
                    and _g40_in_report_read_scope(rel)
                    and _g40_zero_amount_default(default)):
                yield Violation(
                    "G-40", rel, node.lineno,
                    f"报表金额键 {key} 缺键折成 {rendered}——0 是金额值不是空值，"
                    f"会产出假平衡/负费用结论；请走 services/report_reads.require_report_field "
                    f"抛 TRUTH_SOURCE_FIELD_MISSING，或像核对族那样返回显式无法判定（missing_fields）",
                    reason="dict_default_report_key_zero",
                )
                continue
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            for left, right in zip(node.values, node.values[1:]):
                lf, rf = _g40_money_truth_field(left), _g40_money_truth_field(right)
                if lf and rf and _G40_TRUTH_SUFFIX.sub("", lf) != _G40_TRUTH_SUFFIX.sub("", rf):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"{ast.unparse(left)} 缺失时改用 {rf} 顶替，跨金额字段兜底；"
                        f"缺值请抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="cross_money_truth_field_or",
                    )
                    continue
                # 缺值猜科目：`order.inventory_account_code_l3 or INVENTORY_GOODS`。
                # 只判字段/下标取值；左侧是函数/`.get()` 调用的形态属调用方口径，
                # 见 §2.9「判据未覆盖的形态」。
                guessed_account = _g40_account_default(right, account_constants, local_names)
                if (guessed_account is not None
                        and isinstance(left, (ast.Attribute, ast.Subscript))
                        and _g40_in_write_path(rel)):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"{ast.unparse(left)} 缺失时改用科目 {guessed_account} 顶替，属兜底分支；"
                        f"缺值请抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="guess_account_constant",
                    )
                    continue
                # 真相源字段 or 业务词表字面量：`tx.flow_category_l2 or "operating"`。
                # 左侧带 `_lN` 后缀即为真相源，右侧是枚举成员/科目值即为猜值；
                # 「入参缺省回退到真相源」（date or tx.transaction_date_l1）右侧带后缀，
                # 落不进本档，方向相反属合法（§2.9 判定条款）。
                if (isinstance(right, ast.Constant) and isinstance(right.value, str)
                        and right.value in vocab and right.value not in account_values
                        and isinstance(left, ast.Attribute)
                        and _G40_TRUTH_SUFFIX.search(left.attr or "")
                        and _g40_in_write_path(rel)):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"真相源字段 {ast.unparse(left)} 缺值时猜业务值 {ast.unparse(right)} 顶替，"
                        f"属兜底分支；缺值请抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="truth_field_or_business_literal",
                    )
                # 布尔真相源在**任意位置**被 `or 兜底值` 接住（#217 AC1：形状不限位置）。
                # False/0/"" 对金额字段是幂等空值，对布尔真相源却是业务假值——缺值与
                # 「显式不追踪/不抵扣」不可区分，所以这一档不走 _G40_EMPTY_DEFAULTS 豁免。
                # 赋值形态 `tracked = item.get('track_inventory') or False` 与
                # return 形态、分支形态同险，本档一并覆盖。
                bool_root = _g40_bool_source(left, bool_truth_roots)
                fallback_is_truth_source = (isinstance(right, ast.Attribute)
                                            and _G40_TRUTH_SUFFIX.search(right.attr or ""))
                if (bool_root is not None and not fallback_is_truth_source
                        and (rel, bool_root) not in sanctions
                        and _g40_in_write_path(rel)):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"布尔真相源字段 {bool_root} 缺值时被 {ast.unparse(right)} 接住，"
                        f"缺值与显式 False 不可区分、静默按业务假值入账；请显式判 None 并抛 "
                        f"BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="bool_truth_field_or_fallback",
                    )
        if isinstance(node, ast.IfExp) and _g40_in_write_path(rel):
            for kept, dropped in ((node.body, node.orelse), (node.orelse, node.body)):
                # 三元写法的同一语义：`x if x is not None else "operating"`
                if (isinstance(dropped, ast.Constant) and isinstance(dropped.value, str)
                        and dropped.value in vocab and dropped.value not in account_values
                        and isinstance(kept, ast.Attribute)
                        and _G40_TRUTH_SUFFIX.search(kept.attr or "")):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"真相源字段 {ast.unparse(kept)} 缺值时按三元猜业务值 "
                        f"{ast.unparse(dropped)} 顶替；缺值请抛 "
                        f"BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="truth_field_ternary_business_literal",
                    )
                    break
        if isinstance(node, ast.Call) and _g40_in_write_path(rel):
            for kw in node.keywords:
                # 关键字实参给猜值：`create(..., flow_category="operating")`
                if (kw.arg in truth_roots
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                        and kw.value.value in vocab
                        and (rel, kw.arg) not in sanctions):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"给真相源字段 {kw.arg} 直接传硬编码业务值 "
                        f"{ast.unparse(kw.value)}，值应来自真相源或派生；缺值请抛 "
                        f"BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="business_literal_keyword_argument",
                    )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _g40_in_write_path(rel):
            params = list(zip(reversed(node.args.args), reversed(node.args.defaults)))
            params += list(zip(node.args.kwonlyargs, node.args.kw_defaults))
            for arg, default in params:
                # 默认参数给猜值：调用方省略即落进猜值，与 `or 字面量` 同一语义
                if (default is not None and arg.arg in truth_roots
                        and isinstance(default, ast.Constant)
                        and isinstance(default.value, str)
                        and default.value in vocab
                        and (rel, arg.arg) not in sanctions):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"真相源字段 {arg.arg} 的默认值是硬编码业务值 "
                        f"{ast.unparse(default)}，调用方省略即静默顶替；请改为必填或显式要求",
                        reason="business_literal_default_parameter",
                    )
        if isinstance(node, (ast.If, ast.While, ast.IfExp)) and _g40_in_write_path(rel):
            # elif 在 AST 里本身就是内层 If，逐个节点看 node.test 即可覆盖全部分支且不重复；
            # IfExp 的条件位同理：`True if item.get('x') else False` 也是缺值塌成假值
            for call in _g40_bare_branch_calls(node.test):
                if ((getattr(call.func, "attr", None) or getattr(call.func, "id", None)) != "get"
                        or len(call.args) != 1
                        or not isinstance(call.args[0], ast.Constant)):
                    continue
                key = call.args[0].value
                # 布尔真相源缺值走 falsy 分支：`if item.get('track_inventory')`
                # 键缺失与显式 False 不可区分，会静默放行「不追踪/不抵扣」的老形态
                if (isinstance(key, str) and key in bool_truth_roots
                        and (rel, key) not in sanctions):
                    yield Violation(
                        "G-40", rel, node.lineno,
                        f"布尔真相源字段 {key} 用 .get() 取值后直接当分支条件，缺值与 False "
                        f"不可区分、静默走另一支；请显式判 None 并抛 "
                        f"BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="bool_truth_field_falsy_branch",
                    )


# ---------- G-40 豁免登记的不变量（#244） ----------


def _g40_business_sites(tree: ast.Module) -> list[tuple[int, str, str]]:
    """文件内所有「形状 × 业务键 × 业务值默认」的落点，返回 (行号, 键, 形状)。

    与 _detect_g40 的判定共用同一批辅助函数（_g40_business_default / 词表 / 键集），
    不另造第二套「什么算猜值」的定义——判据与豁免登记一旦各用一套尺子，
    登记就会漏掉判据真会报的位置（本票要消灭的正是这种沉默）。
    """
    local_names = _g40_local_names(tree)
    business_keys = _g40_business_keys()
    vocab = _g40_business_vocab()
    sites: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if (kw.arg and kw.arg in business_keys
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                        and kw.value.value in vocab):
                    sites.append((node.lineno, kw.arg, "keyword_argument"))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = list(zip(reversed(node.args.args), reversed(node.args.defaults)))
            params += list(zip(node.args.kwonlyargs, node.args.kw_defaults))
            for arg, default in params:
                # 与 _detect_g40 的默认参数档同口径：只认词表内的字符串字面量。
                # 登记口径不能比判据宽，否则「查得回」判据恒成立、豁免就永远不过期。
                if (default is not None and arg.arg in business_keys
                        and isinstance(default, ast.Constant)
                        and isinstance(default.value, str)
                        and default.value in vocab):
                    sites.append((node.lineno, arg.arg, "default_parameter"))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"):
            if len(node.args) == 2 and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                key = node.args[0].value
                if (key in business_keys or key.endswith(_G40_ACCOUNT_KEY_SUFFIX)) \
                        and _g40_business_default(node.args[1], local_names) is not None:
                    sites.append((node.lineno, key, "dict_default"))
            elif len(node.args) == 1 and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                sites.append((node.lineno, node.args[0].value, "bool_branch"))
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            for left in node.values[:-1]:
                if isinstance(left, ast.Call) and isinstance(left.func, ast.Attribute) \
                        and left.func.attr == "get" and len(left.args) == 1 \
                        and isinstance(left.args[0], ast.Constant) \
                        and isinstance(left.args[0].value, str):
                    sites.append((node.lineno, left.args[0].value, "bool_branch"))
    return sites


def g40_sanction_problems(repo_root: Path, *, today: date | None = None) -> list[str]:
    """豁免登记的不变量：查得回、理由齐、条目只减不增、到期须复核。

    四条都是「豁免不得静默注销」的必要条件，缺一条就退化成第二张 allowlist：
    - 查得回：登记的 (文件, 键, 形状) 必须在源文件里仍有对应的业务值默认落点；
      存量修完就红，要求删条目（自过期）；
    - 理由齐：reason / doc_ref / expires 缺一即红（构造时也校验，这里防 monkeypatch 绕过）；
    - 棘轮：条目数 > _G40_SANCTION_RATCHET_MAX 即红，新增豁免必须同轮抬高上限并被评审看见；
    - 到期：expires 早于今天即红，复核后延长或删除。
    键集差异登记另有一条：两套键集一旦统一，该登记失去意义，必须删。
    """
    today = today or date.today()
    problems: list[str] = []
    if len(_G40_DEFAULT_SANCTIONS) > _G40_SANCTION_RATCHET_MAX:
        problems.append(
            f"[G-40] 豁免登记涨到 {len(_G40_DEFAULT_SANCTIONS)} 条，超过棘轮上限 "
            f"{_G40_SANCTION_RATCHET_MAX} 条：豁免只能减不能增，新增位置须先修缺陷")
    for entry in _G40_DEFAULT_SANCTIONS:
        label = f"{entry.path}:{entry.key}"
        if not entry.reason.strip() or not entry.doc_ref.strip() or not entry.expires.strip():
            problems.append(f"[G-40] 豁免登记 {label} 的 reason/doc_ref/expires 必须齐全")
            continue
        if _parse_iso_date(entry.expires) < today:
            problems.append(
                f"[G-40] 豁免登记 {label} 已于 {entry.expires} 到期：复核后延长 expires 或删除条目")
        path = repo_root / entry.path
        if not path.is_file():
            problems.append(f"[G-40] 豁免登记指向不存在的文件：{entry.path}")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError) as error:
            problems.append(f"[G-40] 豁免登记 {label} 解析失败：{error}")
            continue
        if not any(key == entry.key and shape == entry.shape
                   for _line, key, shape in _g40_business_sites(tree)):
            problems.append(
                f"[G-40] 豁免登记 {label} 在源文件里已查不到「{entry.shape}」形状的业务值默认；"
                f"该欠账已修完，删除该条目")
    for entry in _G40_KEY_SET_GAP:
        label = "键集口径差异"
        if not entry.reason.strip() or not entry.doc_ref.strip() or not entry.expires.strip():
            problems.append(f"[G-40] {label}登记的 reason/doc_ref/expires 必须齐全")
            continue
        if _parse_iso_date(entry.expires) < today:
            problems.append(
                f"[G-40] {label}登记已于 {entry.expires} 到期：复核后延长 expires 或删除条目")
        if _g40_business_keys() == _g40_model_truth_roots()[0]:
            problems.append(
                f"[G-40] 键集口径已统一（business_keys 与 truth_roots 相同），"
                f"{label}登记失去意义；删除 _G40_KEY_SET_GAP 并收掉两套键集")
    return problems


def _parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        # 非法到期日在构造时已被拦下；这里返回「很久以前」让不变量判红而不是崩。
        return date.min


# ---------- 宽容状态码断言（G-41） ----------


def _status_code_memberships(node: ast.Assert):
    """yield 该断言表达式里每处 `x.status_code in <整数字面量容器>` 的容器节点。

    遍历 test 内所有 Compare（不止最外层），因此 all()/any() 包裹的批量断言
    （并发用例常见 `assert all(r.status_code in (200, 422) for r in ...)`）同样
    纳入——每个响应要么成功要么校验失败，真实结果仍未知，属同一形态的假绿。
    跳过 msg 部分。容器含非整数字面量（变量/表达式）时无法判定，保守放过。
    """
    for cmp in ast.walk(node.test):
        if not isinstance(cmp, ast.Compare) or not isinstance(cmp.left, ast.Attribute):
            continue
        if cmp.left.attr != "status_code" or len(cmp.ops) != 1:
            continue
        if not isinstance(cmp.ops[0], ast.In) or len(cmp.comparators) != 1:
            continue
        container = cmp.comparators[0]
        if not isinstance(container, (ast.Tuple, ast.List, ast.Set)):
            continue
        codes = [element.value for element in container.elts
                 if isinstance(element, ast.Constant)
                 and isinstance(element.value, int) and not isinstance(element.value, bool)]
        if len(codes) == len(container.elts) and codes:
            yield container, codes


def _detect_g41(rel: str, tree: ast.Module):
    """宽容状态码断言（#201）：同一个 `status_code in (...)` 里既放成功码又放错误码。

    这种断言无论接口返回 200 还是 4xx/5xx 都通过，等于「我不知道它到底该成功
    还是该失败」，是结构性假绿的主要来源（半年业务模拟 / 会计准则校验里对
    资产负债表、折旧接口就是这么写的，参数早已失效却常年绿）。

    豁免：409（POST/execute 幂等与并发冲突的正常结果，(200, 409) 合法）；
    纯错误码家族（(400, 422)「任一校验错误都算拦截成功」不含成功码，不拦）。
    """
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        for container, codes in _status_code_memberships(node):
            has_success = any(code < 400 for code in codes)
            has_error = any(code >= 400 and code != 409 for code in codes)
            if has_success and has_error:
                yield Violation(
                    "G-41", rel, node.lineno,
                    f"status_code in {ast.unparse(container)} 同时放行成功码与"
                    f"错误码（409 除外），接口真实结果未知即假绿；钉死到单一状态码",
                )


# ---------- 层级后缀属性访问的存在性（G-42） ----------


@lru_cache(maxsize=None)
def _g42_lineage():
    """血缘注册表模块：层级后缀与映射列对照表只从这一处取，不另造第二份列名集合。

    rules.py 平时不 import 业务模块，这里惰性把 backend/ 加进 sys.path——路径由
    本文件位置派生；求映射表会拉起整个模型层，首次调用付出一次 import 成本。
    """
    backend_dir = Path(__file__).resolve().parents[2] / "backend"
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))
    import lineage
    return lineage


@lru_cache(maxsize=None)
def _g42_orm_columns() -> dict[str, frozenset[str]]:
    """映射类名 → 列名集合。对照表为空时判据恒真，因此取不到就直接报错而不是放过。"""
    lineage = _g42_lineage()
    table = {model: frozenset(columns) for model, columns in lineage.mapped_columns().items()}
    if not any(lineage.suffix_tier(name) for names in table.values() for name in names):
        raise RuntimeError(
            "G-42 的映射对照表里没有带层级后缀的列：模型层没导入成功，判据已失效（不是通过）")
    return table


@lru_cache(maxsize=None)
def _g42_column_models() -> dict[str, frozenset[str]]:
    """列名 → 拥有它的模型集合（层级后缀在全仓是唯一命名空间）。"""
    index: dict[str, set[str]] = {}
    for model, names in _g42_orm_columns().items():
        for name in names:
            index.setdefault(name, set()).add(model)
    return {name: frozenset(models) for name, models in index.items()}


def _g42_tiered(name: str) -> bool:
    return bool(_g42_lineage().suffix_tier(name))


def _g42_stem(name: str) -> str:
    """去掉层级后缀得到词根；后缀表来自血缘 SUFFIX_TIER，长后缀优先。"""
    for suffix in sorted(_g42_lineage().SUFFIX_TIER, key=len, reverse=True):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


@dataclass(frozen=True)
class _G42Exempt:
    """判据一（名字必须存在于映射列）的显式排除条目。"""

    rel: str  # 相对仓库根 POSIX 路径
    name: str  # 带层级后缀、但不是任何映射列的属性名
    host: str  # 宿主类型 "模块名.类名"，测试校验它仍以该名字声明字段
    reason: str  # 为什么这个访问不是列名笔误


#: 这些名字是测算结果对象的字段，不是列名笔误。逐条写宿主类型与理由，不做整文件
#: 豁免；`test_guard_attr_mapped_columns.py` 校验宿主类型仍以该名字声明字段、宿主
#: 文件仍在读它、名字仍未混进映射列——清单烂掉即红。
_G42_RESULT_OBJECT_FIELDS: tuple[_G42Exempt, ...] = (
    _G42Exempt(
        "backend/engine_tax.py", "profit_l2", "engine_income_tax.IncomeTaxResult",
        "所得税测算结果对象的利润字段，不是映射列"),
    _G42Exempt(
        "backend/engine_tax.py", "posted_l2", "engine_income_tax.IncomeTaxResult",
        "所得税测算结果对象的已过账字段，不是映射列"),
    _G42Exempt(
        "backend/engine_tax.py", "delta_l2", "engine_income_tax.IncomeTaxResult",
        "所得税测算结果对象的差额字段，不是映射列"),
    _G42Exempt(
        "backend/engine_tax.py", "tax_payable_l2", "engine_income_tax.IncomeTaxResult",
        "所得税测算结果对象的应缴额字段，不是映射列"),
    _G42Exempt(
        "backend/commands/tax_declaration_commands.py", "delta_l2",
        "engine_income_tax.IncomeTaxResult",
        "申报命令读取所得税测算结果的差额字段，不是映射列"),
    _G42Exempt(
        "backend/commands/tax_declaration_commands.py", "tax_payable_l2",
        "engine_income_tax.IncomeTaxResult",
        "申报命令读取所得税测算结果的应缴额字段，不是映射列"),
    _G42Exempt(
        "backend/engine_income_tax.py", "delta_l2",
        "engine_income_tax.IncomeTaxResult",
        "所得税测算结果对象自身的差额字段（资格闸判定与错误回显），不是映射列"),
    _G42Exempt(
        "backend/commands/month_end_preview.py", "profit_l2",
        "engine_income_tax.IncomeTaxResult",
        "月结预检读取所得税测算结果的利润字段，不是映射列"),
    _G42Exempt(
        "backend/commands/month_end_preview.py", "tax_payable_l2",
        "engine_income_tax.IncomeTaxResult",
        "月结预检读取所得税测算结果的应缴额字段，不是映射列"),
    _G42Exempt(
        "backend/commands/month_end_preview.py", "posted_l2",
        "engine_income_tax.IncomeTaxResult",
        "月结预检读取所得税测算结果的已计提字段，不是映射列"),
    _G42Exempt(
        "backend/commands/month_end_preview.py", "delta_l2",
        "engine_income_tax.IncomeTaxResult",
        "月结预检读取所得税测算结果的差额字段，不是映射列"),
)

_G42_EXEMPT_KEYS = frozenset((entry.rel, entry.name) for entry in _G42_RESULT_OBJECT_FIELDS)

#: 判据三的证据强度下限：name/period/status 这类跨表同名列一两条就把变量钉到错误
#: 的模型；至少两条独立列名证据且交集唯一才允许定性。
_G42_MIN_EVIDENCE = 2


def _g42_parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parent: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[id(child)] = node
    return parent


def _g42_scope_of(node: ast.AST, parent: dict[int, ast.AST], tree: ast.AST) -> ast.AST:
    """最近的函数作用域（没有函数就是模块）。"""
    cur = parent.get(id(node))
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)) or isinstance(cur, ast.Module):
            return cur
        cur = parent.get(id(cur))
    return tree


def _g42_binds(target: ast.AST, name: str) -> bool:
    for node in ast.walk(target):
        if isinstance(node, ast.Name) and node.id == name:
            return True
        if isinstance(node, ast.arg) and node.arg == name:
            return True
    return False


def _g42_binding_lines(scope: ast.AST, name: str) -> list[int]:
    """作用域内该名字的绑定点行号：循环/推导式目标、赋值、with/except、形参、海象。"""
    lines: list[int] = []
    for node in ast.walk(scope):
        targets: list[ast.AST] = []
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.For) or isinstance(node, ast.AsyncFor):
            targets = [node.target]
        elif isinstance(node, ast.comprehension):
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        elif isinstance(node, ast.withitem):
            targets = [node.optional_vars] if node.optional_vars is not None else []
        elif isinstance(node, ast.ExceptHandler):
            if node.name == name:
                lines.append(node.lineno)
            continue
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is scope:
            targets = [node.args]
        else:
            continue
        for target in targets:
            if _g42_binds(target, name):
                lines.append(getattr(target, "lineno", line) or line)
    return sorted({line for line in lines if line is not None})


def _g42_bound_at(scope: ast.AST, name: str, lineno: int,
                  cache: dict[tuple[int, str], list[int]]) -> int | None:
    """这次访问挂在哪个绑定点后面（同名变量在同一个函数里被重新绑定时，各组证据不混）。"""
    key = (id(scope), name)
    if key not in cache:
        cache[key] = _g42_binding_lines(scope, name)
    prior = [line for line in cache[key] if line <= lineno]
    return prior[-1] if prior else None


def _g42_comprehension_key(node: ast.AST, holder: str, parent: dict[int, ast.AST]) -> int | None:
    """访问点若被某层推导式目标绑定，按那一层推导式分组证据（返回推导式节点 id）。

    推导式的 for 子句在 AST 里是元素表达式的兄弟节点、在词法上位于其后，按行号
    找最近绑定点会把同一推导式内的访问劈成两组、丢掉决定性的证据列；同一层推导
    式内的访问共享一个绑定。内层推导式不绑定该名时继续向外找（名字来自外层绑定）。
    """
    cur = parent.get(id(node))
    while cur is not None:
        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for generator in cur.generators:
                if _g42_binds(generator.target, holder):
                    return id(generator)
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)):
            return None
        cur = parent.get(id(cur))
    return None


def _g42_qualified_model(node: ast.Attribute, model_names: frozenset[str]) -> str | None:
    """属性链上是否出现映射类名：`BankStatementLine.amount_l2`、`models.X.amount_l2`。

    只认「直接挂在该类名上的那一级」，`p.inventory.quantity_l4` 里 inventory 是关系
    不是列归属证据，返回 None（跨关系链不在本判据射程，见 _detect_g42 的边界说明）。
    """
    holder = node.value
    while True:
        if isinstance(holder, ast.Name):
            return holder.id if holder.id in model_names else None
        if isinstance(holder, ast.Attribute):
            if holder.attr in model_names:
                return holder.attr
            holder = holder.value
            continue
        return None


def _g42_hints(name: str, pool) -> str:
    """报错时给出相近列名，让改的人不用回去翻模型。"""
    from difflib import get_close_matches

    matches = get_close_matches(name, sorted(pool), n=3, cutoff=0.6)
    return f"相近列：{', '.join(matches)}。" if matches else ""


def _detect_g42(rel: str, tree: ast.Module):
    """带层级后缀（`_l1`~`_l4`）的属性访问必须对得上 ORM 映射列。

    拦的是「名字写对了形状、指错了对象」的属性笔误：ruff F821 只查未定义名、不查
    属性名，`l.amount_l2` 而 `BankStatementLine` 只有 `amount_l1` 时，对账单一旦有
    行就 AttributeError→500。层级后缀在全仓是唯一命名空间，三条判据共用
    `mapped_columns()` 一张对照表，不另造第二份列名集合：

      一 名字存在性：属性名不在任何映射列里 → 红；测算结果对象字段按
         `_G42_RESULT_OBJECT_FIELDS` 逐条登记宿主类型与理由后放行；
      二 模型类名限定：访问链上出现映射类名时，属性必须是该类的列；
      三 同绑定对象钉定：同一绑定点上其它能在映射列里查到的属性（≥2 条）唯一
         确定一个模型时，被检属性必须是该模型的列。仅当被检属性的词根（去掉
         `_lN`）在该模型的任何列（含非层级列）出现才报红：词根不在，说明这个
         变量多半是查询投影行或 DTO，不是那个模型，不报。

    不覆盖（边界）：跨关系链（`p.inventory.quantity_l4` 的 `inventory` 是关系，
    不是列归属）、`getattr(o, "x_l1")` 字符串形态、多实体 `query(A, B)` 投影行、
    `self`/`cls` 上的访问、以及「词根不同但名字在别的模型真实存在」的笔误。
    """
    columns = _g42_orm_columns()
    column_models = _g42_column_models()
    model_names = frozenset(columns)
    parent = _g42_parent_map(tree)
    aliases = _g42_imported_names(tree) | {"self", "cls"}
    binding_cache: dict[tuple[int, str], list[int]] = {}
    evidence: dict[tuple, set[str]] = {}
    pending: list[tuple] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        tiered = _g42_tiered(node.attr)
        if tiered:
            qualified = _g42_qualified_model(node, model_names)
            if qualified is not None:
                if node.attr not in columns[qualified]:
                    yield Violation(
                        "G-42", rel, node.lineno,
                        f"模型 {qualified} 没有列 {node.attr}（{ast.unparse(node)}）；"
                        f"{_g42_hints(node.attr, columns[qualified])}"
                        f"层级后缀 {node.attr[-3:]} 是层级唯一真相，改之前先确认这行读的是哪张表",
                    )
                continue
            if node.attr not in column_models and (rel, node.attr) not in _G42_EXEMPT_KEYS:
                yield Violation(
                    "G-42", rel, node.lineno,
                    f"带层级后缀的属性 {node.attr} 对不进任何 ORM 映射列（{ast.unparse(node)}）；"
                    f"{_g42_hints(node.attr, column_models)}"
                    f"确属非列名访问请在 rules._G42_RESULT_OBJECT_FIELDS 登记宿主类型与理由",
                )
        holder = node.value
        if not isinstance(holder, ast.Name):
            continue
        if holder.id in model_names or holder.id in aliases:
            continue
        scope = _g42_scope_of(node, parent, tree)
        comp_key = _g42_comprehension_key(node, holder.id, parent)
        binding = comp_key if comp_key is not None else _g42_bound_at(
            scope, holder.id, node.lineno, binding_cache)
        key = (id(scope), holder.id, binding)
        evidence.setdefault(key, set()).add(node.attr)
        if tiered:
            pending.append((key, node))

    for key, node in pending:
        attrs = evidence.get(key, set())
        supports = {a for a in attrs if a in column_models and a != node.attr}
        if len(supports) < _G42_MIN_EVIDENCE:
            continue
        possible = frozenset.intersection(*(column_models[a] for a in supports))
        if len(possible) != 1:
            continue
        model = next(iter(possible))
        model_columns = columns[model]
        if node.attr in model_columns:
            continue
        # 词根对照看该模型的全部列：模型只有非层级 amount 列时读 amount_l2 同样是笔误
        stems = {_g42_stem(name) for name in model_columns}
        if _g42_stem(node.attr) not in stems:
            continue
        yield Violation(
            "G-42", rel, node.lineno,
            f"{ast.unparse(node)}：变量 {node.value.id} 上的其它属性（{', '.join(sorted(supports))}）"
            f"唯一指向模型 {model}，该模型没有列 {node.attr}；"
            f"{_g42_hints(node.attr, model_columns)}"
            f"相近词根的列：{', '.join(sorted(n for n in model_columns if _g42_stem(n) == _g42_stem(node.attr)))}",
        )


def _g42_imported_names(tree: ast.Module) -> set[str]:
    """导入名：`models.Inventory.quantity_l4` 的链头是模块，不能当对象参与钉定。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


# ---------- 金额容差字面量（G-35） ----------


@lru_cache(maxsize=None)
def _money_tolerance_values() -> frozenset[str]:
    """从金额容差真相源 backend/utils/price.py 解析三档常量数值。"""
    truth_source = Path(__file__).resolve().parents[2] / "backend" / "utils" / "price.py"
    tree = ast.parse(truth_source.read_text(encoding="utf-8"))
    names = {"MONEY_TOLERANCE", "RECONCILE_TOLERANCE", "HALF_CENT_THRESHOLD"}
    values: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        targets = {target.id for target in node.targets if isinstance(target, ast.Name)}
        matched = names.intersection(targets)
        if not matched:
            continue
        value = node.value
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id == "Decimal" and value.args
                and isinstance(value.args[0], ast.Constant)
                and isinstance(value.args[0].value, str)):
            for name in matched:
                values[name] = value.args[0].value
    missing = names - set(values)
    if missing:
        raise RuntimeError(f"backend/utils/price.py 缺少容差常量 {sorted(missing)}，容差真相源被破坏")
    return frozenset(values.values())


def _detect_g35(rel: str, tree: ast.Module):
    """比较语境的容差字面量必须改读 utils.price 的三档命名常量（#149）。"""
    tolerances = _money_tolerance_values()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        if not any(isinstance(op, ast.Call) and _attr_chain(op.func) == "abs" for op in operands):
            continue
        for op in operands:
            if not (isinstance(op, ast.Call) and isinstance(op.func, ast.Name)
                    and op.func.id == "Decimal" and op.args
                    and isinstance(op.args[0], ast.Constant)
                    and op.args[0].value in tolerances):
                continue
            yield Violation(
                "G-35", rel, node.lineno,
                "比较语境写死金额容差；改用 utils.price 的 MONEY_TOLERANCE（一分）/"
                "RECONCILE_TOLERANCE（两分）/HALF_CENT_THRESHOLD（半分界），"
                "非零结转判据用 utils.Q2，不要在调用点抄数值",
            )
            break


# ---------- 身份解析绕过（G-36） ----------

_G36_PRIVILEGED_PREFIXES = (
    "backend/services/taxpayer_history.py",
    "backend/policy/",
    "backend/accounting_guide/",
    "backend/routers/auth.py",
    "backend/routers/bootstrap.py",
    # 写入链路与展示层回显：只按当前记录值回显或播种，不做身份业务决策；
    # 业务决策读方必须走 resolve_identity_record 或 policy 唯一映射（审查 M7 起
    # 含 backend/main.py 端点回显与 mcp_server 展示文件）。
    "backend/services/accounts.py",
    "backend/commands/account_commands.py",
    "backend/main.py",
    "mcp_server/account_context.py",
    "mcp_server/prompts.py",
)


def _g36_surcharge_derivation(node: ast.AST) -> bool:
    """值是否从 taxpayer_type/vat_type 推导附加税减半标志。"""
    if not isinstance(node, (ast.Compare, ast.IfExp, ast.BoolOp)):
        return False
    text = ast.unparse(node)
    return "taxpayer_type" in text or "vat_type" in text


def _detect_g36(rel: str, tree: ast.Module):
    """禁止绕过身份解析器直读当前纳税人类型或推导附加税减半（#149）。"""
    if rel.startswith(_G36_PRIVILEGED_PREFIXES):
        return
    skip = _lineage_decorator_node_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "taxpayer_type_l3" \
                and id(node) not in skip:
            yield Violation(
                "G-36", rel, node.lineno,
                "禁止直读账本当前纳税人类型；改用 services.taxpayer_history.resolve_identity_record "
                "按业务日期解析，历史属期不得拿当前身份回算",
            )
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "getattr" and len(node.args) >= 2
              and isinstance(node.args[1], ast.Constant)
              and node.args[1].value == "taxpayer_type_l3"):
            yield Violation(
                "G-36", rel, node.lineno,
                "禁止用 getattr 绕过身份解析器；改用 resolve_identity_record 按业务日期取身份",
            )
        elif isinstance(node, ast.Assign):
            targets = [ast.unparse(target) for target in node.targets]
            if any(target.endswith("surcharge_halved_l3") for target in targets) \
                    and _g36_surcharge_derivation(node.value):
                yield Violation(
                    "G-36", rel, node.lineno,
                    "附加税减半标志不得从 taxpayer_type 推导；改读 Account.surcharge_halved_l3（BR-25）",
                )
        elif isinstance(node, ast.keyword) and node.arg == "surcharge_halved_l3" \
                and _g36_surcharge_derivation(node.value):
            yield Violation(
                "G-36", rel, node.lineno,
                "附加税减半标志不得从 taxpayer_type 推导；改读 Account.surcharge_halved_l3（BR-25）",
            )


# ---------- 政策税率/因子字面量（G-37） ----------

_POLICY_FACT_FILES = (
    "backend/policy/surcharge_facts.py",
    "backend/policy/vat_facts.py",
    "backend/policy/income_tax_facts.py",
)


@lru_cache(maxsize=None)
def _policy_rate_values() -> frozenset[str]:
    """从政策事实真相源 AST 解析 0<税率/因子<1 的数值（阈值与零值不是税率）。"""
    values: set[str] = set()
    for relative in _POLICY_FACT_FILES:
        tree = ast.parse((Path(__file__).resolve().parents[2] / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "Decimal" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                continue
            try:
                value = Decimal(node.args[0].value)
            except InvalidOperation:
                continue
            if 0 < value < 1:
                values.add(node.args[0].value)
    if not values:
        raise RuntimeError("policy/*_facts.py 未解析到任何税率/因子，政策真相源被破坏")
    return frozenset(values)


def _g37_constant_definition(node: ast.Call, parent: dict) -> bool:
    """命名常量定义（全大写目标）是真相源本体，不是业务抄本。"""
    holder = parent.get(node)
    if isinstance(holder, ast.Dict):
        holder = parent.get(holder)
    if isinstance(holder, ast.Assign):
        return all(isinstance(target, ast.Name) and target.id.isupper() for target in holder.targets)
    if isinstance(holder, ast.AnnAssign):
        return isinstance(holder.target, ast.Name) and holder.target.id.isupper()
    return False


def _detect_g37(rel: str, tree: ast.Module):
    """业务代码禁止硬写政策税率/因子，必须读 policy facts（#149）。"""
    rates = _policy_rate_values()
    parent: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "Decimal" and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            continue
        value = node.args[0].value
        if value not in rates:
            continue
        holder = parent.get(node)
        if isinstance(holder, ast.Call) and _attr_chain(holder.func).endswith("quantize"):
            continue
        if _g37_constant_definition(node, parent):
            continue
        yield Violation(
            "G-37", rel, node.lineno,
            f"政策税率/因子 {value} 不得硬写；改读 backend/policy 的 PolicyFact"
            "（附加税读 surcharge_facts、增值税读 vat_facts、所得税读 income_tax_facts）",
        )


# ---------- 读取侧禁令（G-38A / G-38B，#150 v2） ----------

_FORBIDDEN_STATIC_PRICE = frozenset({"purchase_price_l3", "sale_price_l3", "surcharge_stamp"})
_FORBIDDEN_STATIC_PRICE_FULL = frozenset({
    "Product.purchase_price_l3", "Product.sale_price_l3", "surcharge_stamp",
})
_LINEAGE_DECLARATIONS = ("writes", "derives", "reads")


def _lineage_declaration_path(node: ast.AST) -> str | None:
    """血缘声明首参 → "Model.field"；只认列引用（字符串写法已在 #207 删除）。

    列引用的首参是属性链，拼回同一个键。函数调用、下标、局部变量这些形状不参与
    派生，免得把无关名字喂进特许集；特许集一条都没解析到时 _lineage_modules 直接抛，
    不会静默少一批。
    """
    if isinstance(node, ast.Attribute):
        parts = _attr_chain(node).split(".")
        if len(parts) == 2 and parts[0][:1].isupper():
            return ".".join(parts)
    return None


@lru_cache(maxsize=None)
def _lineage_modules(kinds: tuple[str, ...]) -> dict[str, frozenset[str]]:
    """从 @writes/@derives/@reads 声明 AST 派生字段 -> 声明模块集合，不手写路径。"""
    root = Path(__file__).resolve().parents[2]
    privileged: dict[str, set[str]] = {}
    for base in ("backend", "mcp_server"):
        for path in sorted((root / base).rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if rel.startswith(("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/")):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                for decorator in node.decorator_list:
                    if not isinstance(decorator, ast.Call):
                        continue
                    chain = _attr_chain(decorator.func)
                    if chain.rsplit(".", 1)[-1] not in kinds or not decorator.args:
                        continue
                    field = _lineage_declaration_path(decorator.args[0])
                    if field:
                        privileged.setdefault(field, set()).add(rel)
    if not privileged:
        raise RuntimeError(f"未解析到任何 @{'/@'.join(kinds)} 声明，lineage 特许派生被破坏")
    return {field: frozenset(paths) for field, paths in privileged.items()}


def _lineage_decorator_node_ids(tree: ast.Module) -> set[int]:
    """收集 @writes/@derives/@reads 首参节点 id（声明不是读取）；首参只有列引用一种。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = _attr_chain(node.func)
        if chain.rsplit(".", 1)[-1] not in _LINEAGE_DECLARATIONS or not node.args:
            continue
        if _lineage_declaration_path(node.args[0]) is not None:
            ids.update(id(sub) for sub in ast.walk(node.args[0]))
    return ids


def _detect_g38a(rel: str, tree: ast.Module):
    """报表/凭证层禁止读主数据静态价（#149；G-38A/#150）。"""
    privileged = _lineage_modules(("writes", "derives", "reads"))
    skip = (_lineage_decorator_node_ids(tree) | _docstring_node_ids(tree)
            | _fstring_part_node_ids(tree))
    for node in ast.walk(tree):
        field = None
        if (isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_STATIC_PRICE
                and id(node) not in skip):
            field = "surcharge_stamp" if node.attr == "surcharge_stamp" else f"Product.{node.attr}"
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "getattr" and len(node.args) >= 2
              and isinstance(node.args[1], ast.Constant)
              and node.args[1].value in _FORBIDDEN_STATIC_PRICE):
            attr = node.args[1].value
            field = "surcharge_stamp" if attr == "surcharge_stamp" else f"Product.{attr}"
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and node.value in _FORBIDDEN_STATIC_PRICE_FULL and id(node) not in skip):
            field = node.value
        if field is None or rel in privileged.get(field, frozenset()):
            continue
        yield Violation(
            "G-38A", rel, node.lineno,
            f"报表/凭证层读 {field}（主数据静态价，不反映实际采购成本）。"
            "库存价值改调 reports.inventory.inventory_value(snapshot)；出库成本读 SaleItem.unit_cost_l2；"
            "总账口径用 crud.finance._snapshot.LedgerSnapshot.bal()/crd()/pnl_dc()。"
            "主数据展示点请显式加 @reads 声明（注册表派生特许位置，#150）",
        )


_FORBIDDEN_DOC_MODELS = frozenset({"SaleOrder", "PurchaseOrder", "Expense"})
_FORBIDDEN_DOC_FIELDS = frozenset({"total_price_l1", "amount_l1"})
_AGGREGATE_CALLS = frozenset({"sum", "func.sum", "sqlfunc.sum", "func.coalesce", "sqlfunc.coalesce"})


def _doc_sum_field(node: ast.AST) -> str | None:
    chain = _attr_chain(node)
    for model in _FORBIDDEN_DOC_MODELS:
        for field in _FORBIDDEN_DOC_FIELDS:
            if chain.endswith(f"{model}.{field}"):
                return f"{model}.{field}"
    return None


def _detect_g38b(rel: str, tree: ast.Module):
    """报表/凭证层禁止用 Σ(单据合计) 代替总账取数（#149；G-38B/#150）。"""
    privileged = _lineage_modules(("writes", "derives"))
    parent: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    seen_lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = _attr_chain(node.func)
        if chain not in _AGGREGATE_CALLS and not chain.endswith((".sum", ".coalesce")):
            continue
        fields = sorted({
            field for sub in ast.walk(node) if isinstance(sub, ast.Attribute)
            for field in [_doc_sum_field(sub)] if field
        })
        if not fields:
            continue
        holder = parent.get(node)
        if (isinstance(holder, ast.Assign)
                and any(_attr_chain(target).endswith(tuple(f.rsplit(".", 1)[-1] for f in fields))
                        for target in holder.targets)):
            continue
        if any(rel in privileged.get(field, frozenset()) for field in fields):
            continue
        if node.lineno in seen_lines:
            continue
        seen_lines.add(node.lineno)
        yield Violation(
            "G-38B", rel, node.lineno,
            f"用 Σ({fields[0]}) 代替总账取数。期间收入用 "
            "LedgerSnapshot.pnl_dc(MAIN_BUSINESS_INCOME, start, end)；"
            "应收/应付余额用 .bal(ACCOUNTS_RECEIVABLE)/.crd(ACCOUNTS_PAYABLE)；"
            "需追溯行的用 trace_pnl_dc()/trace_bal()。看板口径请在 enums.py 命名并登记豁免原因（#150）",
        )


# ---------- 季度/期间公式（G-39） ----------

_QUARTER_FORMULA_PATTERNS = (
    re.compile(r"\(\s*[A-Za-z_.]*month\s*-\s*1\s*\)\s*//\s*3"),
    re.compile(r"\(\s*[A-Za-z_.]*[qQ][A-Za-z_]*\s*-\s*1\s*\)\s*\*\s*3"),
    re.compile(r"\b[qQ][A-Za-z_]*\s*\*\s*3\s*[-+]\s*[12]\b"),
    re.compile(r"\(\s*3\s*,\s*6\s*,\s*9\s*,\s*12\s*\)"),
)


def _is_quarter_label_fstring(node: ast.JoinedStr) -> bool:
    text = ast.unparse(node)
    return ("-Q" in text or "年第" in text) and any(
        isinstance(sub, ast.FormattedValue) for sub in ast.walk(node)
    )


def _detect_g39(rel: str, tree: ast.Module):
    """季度/期间公式只允许 utils/period.py 实现（#149；G-39/#152）。"""
    seen_lines: set[int] = set()
    for node in ast.walk(tree):
        text = None
        if isinstance(node, ast.JoinedStr):
            if _is_quarter_label_fstring(node):
                text = ast.unparse(node)
        elif isinstance(node, (ast.BinOp, ast.Compare, ast.Tuple)):
            text = ast.unparse(node)
        if text is None or node.lineno in seen_lines:
            continue
        if not any(pattern.search(text) for pattern in _QUARTER_FORMULA_PATTERNS):
            continue
        seen_lines.add(node.lineno)
        yield Violation(
            "G-39", rel, node.lineno,
            "季度/期间公式不得在调用点重算；改用 backend/utils/period.py 的 "
            "quarter_of_month/quarter_bounds/quarter_start/quarter_end/"
            "quarter_period/quarter_label 等唯一实现",
        )


# ---------- 跨文件重复正文（G-27） ----------
# 一行断言（如 assert 1 + 1 == 2）天然会重复，不纳入判定。
_DUPLICATE_BODY_MIN_CHARS = 80


def _alpha_rename(node: ast.AST, body: list[ast.stmt]) -> list[ast.stmt]:
    """把参数与体内标识符按首次出现顺序替换成 v1、v2…，只改变量名不改语义的复制也能同哈希。

    参数名先于正文收集，保证结构相同的两个函数得到同一映射；属性名、关键字参数名、
    字符串常量是 API 表面，保留原名（client.get 与 db.get 算不同正文）。
    """
    counter = itertools.count(1)
    mapping: dict[str, str] = {}

    def bind(name: str) -> str:
        if name not in mapping:
            mapping[name] = f"v{next(counter)}"
        return mapping[name]

    args = node.args
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
        if arg is not None:
            bind(arg.arg)

    class _Renamer(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.Name:
            node.id = bind(node.id)
            return node

        def visit_arg(self, node: ast.arg) -> ast.arg:
            node.arg = bind(node.arg)
            return node

        def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
            node.name = bind(node.name)
            self.generic_visit(node)
            return node

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
            node.name = bind(node.name)
            self.generic_visit(node)
            return node

        def visit_Global(self, node: ast.Global) -> ast.Global:
            node.names = [bind(name) for name in node.names]
            return node

        visit_Nonlocal = visit_Global

        # ast.Attribute.attr 与 ast.keyword.arg 不改写：调用目标与关键字名是 API 表面。

    renamer = _Renamer()
    return [renamer.visit(copy.deepcopy(stmt)) for stmt in body]


def _normalize_test_body(node: ast.AST) -> str:
    """函数体去掉文档字符串并做标识符规范化；只改文档或只改变量名的复制都要能被识别。"""
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    source = "\n".join(ast.unparse(stmt) for stmt in _alpha_rename(node, body))
    return re.sub(r"\s+", " ", source).strip()


def _test_body_entries(rel: str, source: str):
    """产出 (相对路径, 行号, 用例名, 规范化正文)。"""
    tree = ast.parse(source)
    entries: list[tuple[str, int, str, str]] = []

    def visit(nodes) -> None:
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                visit(node.body)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                body = _normalize_test_body(node)
                if len(body) >= _DUPLICATE_BODY_MIN_CHARS:
                    entries.append((rel, node.lineno, node.name, body))

    visit(tree.body)
    return entries


def _duplicate_body_violations(entries) -> list[Violation]:
    """同一正文出现在两个不同文件即报红；单文件内重复不在此列。"""
    grouped: dict[str, list[tuple[str, int, str]]] = {}
    for rel, line, name, body in entries:
        digest = hashlib.sha1(body.encode("utf-8")).hexdigest()
        grouped.setdefault(digest, []).append((rel, line, name))
    problems: list[Violation] = []
    for group in grouped.values():
        files = {rel for rel, _, _ in group}
        if len(files) < 2:
            continue
        for rel, line, name in group:
            others = sorted(file for file in files if file != rel)
            problems.append(
                Violation(
                    "G-27", rel, line,
                    f"测试正文与 {', '.join(others)} 完全相同（{name}）：抽公共辅助或删除重复用例",
                )
            )
    return problems


# ---------- 跨文件同名测试（G-30，review 级） ----------


def _test_name_entries(rel: str, source: str):
    """产出模块级 test_* 函数的 (相对路径, 行号, 函数名)。类内方法不在此列。"""
    tree = ast.parse(source)
    entries: list[tuple[str, int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            entries.append((rel, node.lineno, node.name))
    return entries


def _duplicate_name_violations(entries) -> list[Violation]:
    """同名模块级测试出现在 ≥2 个文件 → 每对文件一条 review 级违规。

    review 级：不阻塞提交与真实目录扫描的 error 断言，但必须登记进
    allowlist.REVIEW_ACKNOWLEDGED 才算显式确认（分层镜像等合法同名）。
    """
    grouped: dict[str, set[str]] = {}
    for rel, _line, name in entries:
        grouped.setdefault(name, set()).add(rel)
    problems: list[Violation] = []
    for name, files in grouped.items():
        if len(files) < 2:
            continue
        ordered = sorted(files)
        for i, first in enumerate(ordered):
            for second in ordered[i + 1:]:
                problems.append(
                    Violation(
                        "G-30", f"{first} vs {second}", 0,
                        f"跨文件同名测试 {name}：近似重复的高危信号（流程相同、数据微调即漏网），"
                        "确认合法（分层镜像）须登记 allowlist.REVIEW_ACKNOWLEDGED",
                    )
                )
    return problems


# ---------- 运行期条件跳过（G-28） ----------


def _pytest_skip_call_names(tree: ast.Module) -> frozenset[str]:
    """收集等价于 pytest.skip(...) 调用的 `_attr_chain` 形态。

    覆盖三种写法：`import pytest`（含 as 别名）、`from pytest import skip`（含 as 别名）、
    以及不经过别名的直写 `pytest.skip`。属性调用目标（如 pytest.mark.skip）不在其中。
    """
    pytest_aliases = {"pytest"}
    skip_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest":
                    pytest_aliases.add(alias.asname or "pytest")
        elif isinstance(node, ast.ImportFrom) and node.module == "pytest":
            for alias in node.names:
                if alias.name == "skip":
                    skip_names.add(alias.asname or "skip")
    return frozenset({"pytest.skip", *(f"{name}.skip" for name in pytest_aliases), *skip_names})


def _detect_g28(rel: str, tree: ast.Module) -> list[Violation]:
    """运行期 pytest.skip(...) 调用一律报红；显式 skip/skipif 标记是声明，不在检测范围。"""
    call_names = _pytest_skip_call_names(tree)
    problems: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _attr_chain(node.func) in call_names:
            problems.append(
                Violation(
                    "G-28", rel, node.lineno,
                    "运行期条件跳过（pytest.skip 调用）：环境预置保证数据、"
                    "@pytest.mark.skip/skipif 显式标记，或删除用例",
                )
            )
    return problems


# ---------- JS/前端检测器（签名：rel_path, source -> Iterable[Violation]） ----------

_G05_JS = re.compile(r"\b(test|it|describe)\.(?:skip|fixme)\(([^)]*)\)")
# G-08：固定等待是 e2e 不稳定的主要来源。裸 setTimeout（如
# new Promise(resolve => setTimeout(resolve, 300))）属于固定等待；
# test.setTimeout(ms) 是用例总时长上限，不产生等待，不在此列。
_G08 = (
    (re.compile(r"\bwaitForTimeout\s*\("), "waitForTimeout"),
    (re.compile(r"\bsetTimeout\s*\("), "setTimeout"),
)
# 只豁免 test.setTimeout；window.setTimeout 等其它写法仍按固定等待报错。
_TEST_TIMEOUT_RECEIVER = re.compile(r"\btest\s*\.\s*$")
# G-08 简单别名：const/let/var 直接赋值为 setTimeout（含 window.setTimeout）。
# 不做作用域分析；只识别「声明后按名字调用」这一种低风险写法，复杂间接引用不在覆盖范围。
_SET_TIMEOUT_ALIAS = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:window\.)?setTimeout\s*(?=[;\n]|$)"
)
_G18 = (re.compile(r"\bconsole\.log\s*\("), re.compile(r"\bdebugger\b"))

# ---------- 金额推导唯一入口（G-29，#117） ----------

_G29_JS = (
    re.compile(r"/\s*\(\s*1\s*\+"),  # 价税分离：/ (1+税率)，含 /(1+ 与 / (1 +
    re.compile(r"\*\s*tax_?rate\b", re.IGNORECASE),  # 乘税率出税额（tax_rate/taxRate）
)


def _is_one_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and node.value == 1


def _detect_g29_py(rel: str, tree: ast.Module):
    """金额/税额推导只准走 utils/price.py（真相源自身在扫描范围外）。"""
    for node in ast.walk(tree):
        # 价税分离公式：x / (1 + r) 或 x / (r + 1)
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.BinOp) and isinstance(node.right.op, ast.Add)
                and (_is_one_literal(node.right.left) or _is_one_literal(node.right.right))):
            yield Violation(
                "G-29", rel, node.lineno,
                "价税分离公式不得手写，改用 utils.price.split_amounts / without_tax_from",
            )
        # 乘/除结果直接 quantize 且未指定 rounding：默认 ROUND_HALF_EVEN，与真相源
        # HALF_UP 在半分界值漂移（#116 fixed_assets/_intake 真实 bug 形态；#118 扩展
        # 到任意乘除，含成本、分摊、折旧、报表换算）
        # 接收者必须先确认是 ast.Attribute 再取 .value：`_attr_chain` 把裸调用
        # quantize(y) 也还原成 "quantize"，而 ast.Name 没有 .value，直取会 AttributeError
        # 崩栈（护栏自身缺陷）。裸 quantize(y) 不是乘除结果，语义上不在拦截范围，
        # 这里只保证不崩，不把它变成命中。
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and _attr_chain(node.func) == "quantize"
              and not node.keywords
              and isinstance(node.func.value, ast.BinOp)
              and isinstance(node.func.value.op, (ast.Mult, ast.Div))):
            yield Violation(
                "G-29", rel, node.lineno,
                "乘/除结果的 quantize 必须显式 rounding=ROUND_HALF_UP（默认 HALF_EVEN 口径漂移）；"
                "数量×单价走 utils.price.line_amount_from，金额×税率走 tax_from_rate",
            )


def _detect_g29_js(rel: str, source: str):
    for pattern in _G29_JS:
        for match in pattern.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            yield Violation(
                "G-29", rel, line,
                "金额/税额推导禁止前端手写，改调 /api/invoices/derive-amounts",
            )
_G19 = (re.compile(r"\binnerHTML\s*="), re.compile(r"\bv-html\b"))
_G09 = (re.compile(r"\bconsole\.log\s*\("), re.compile(r"\bdebugger\b"))
_G21 = re.compile(
    r"\bconsole\.(?:log|debug|info|warn|error|trace|assert|table)\s*\("
)
# 这两个 spec 专门捕获页面 console 并断言，允许它们输出诊断信息。
_CONSOLE_CAPTURE_FILES = {"accountingGuide.spec.js", "consoleErrors.spec.js"}


def _detect_g05_js(rel: str, source: str):
    for match in _G05_JS.finditer(source):
        args = match.group(2).strip()
        if "," in args:
            continue
        line = source.count("\n", 0, match.start()) + 1
        yield Violation("G-05", rel, line, "e2e 静默跳过：test.skip()/fixme() 缺 reason")


def _detect_g18(rel: str, source: str):
    for pattern in _G18:
        for match in pattern.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            yield Violation("G-18", rel, line, f"frontend/src 禁止调试残留（{pattern.pattern}）")


def _detect_g19(rel: str, source: str):
    for pattern in _G19:
        for match in pattern.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            yield Violation("G-19", rel, line, f"frontend/src 禁止 HTML 注入入口（{pattern.pattern}），防 XSS")


def _detect_g20(rel: str, source: str):
    name = Path(rel).name
    if name.startswith("debug-") and name.endswith(".spec.js"):
        yield Violation("G-20", rel, 0, "禁止 debug-*.spec.js 调试 spec 入库")


def _detect_g08(rel: str, source: str):
    for pattern, name in _G08:
        for match in pattern.finditer(source):
            if name == "setTimeout" and _TEST_TIMEOUT_RECEIVER.search(source, 0, match.start()):
                continue
            line = source.count("\n", 0, match.start()) + 1
            detail = "（test.setTimeout 用例总时长上限除外）" if name == "setTimeout" else ""
            yield Violation(
                "G-08", rel, line,
                f"e2e 禁止固定等待（{name}）{detail}：等元素用 waitForSelector/toBeVisible，"
                "等请求用 waitForResponse，等状态用 waitForFunction",
            )
    aliases = {match.group(1) for match in _SET_TIMEOUT_ALIAS.finditer(source)}
    for alias in sorted(aliases - {"setTimeout"}):
        call = re.compile(rf"(?<![\w$.]){re.escape(alias)}\s*\(")
        for match in call.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            yield Violation(
                "G-08", rel, line,
                f"e2e 禁止固定等待（setTimeout 别名 {alias}）：等元素用 waitForSelector/toBeVisible，"
                "等请求用 waitForResponse，等状态用 waitForFunction",
            )


def _detect_g09(rel: str, source: str):
    if Path(rel).name in _CONSOLE_CAPTURE_FILES:
        return
    for pattern in _G09:
        for match in pattern.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            yield Violation("G-09", rel, line, f"前端测试禁止调试残留（{pattern.pattern}）")


def _detect_g21(rel: str, source: str):
    if Path(rel).name in _CONSOLE_CAPTURE_FILES:
        return
    for match in _G21.finditer(source):
        line = source.count("\n", 0, match.start()) + 1
        yield Violation(
            "G-21", rel, line,
            "前端测试禁止 console 调试输出（log/debug/info/warn/error/trace/assert/table），"
            "改用断言或 test.info().annotations",
        )


# ---------- 前端枚举下拉抄本（G-33 JS 侧） ----------

_G33_JS_ARRAY = re.compile(r"\[([^\[\]{}<>]{2,400}?)\]")
_G33_JS_QUOTED = re.compile(r"""['"]([^'"\n]{1,24})['"]""")
_G33_JS_OPTION_LABEL = re.compile(r"""<el-option\b[^>]*?label=["']([^"']+)["']""")
# 最内层对象字面量（内容不再含花括号）；键位只认 `{` 或 `,` 之后的标识符/引号键，
# 排除三元表达式 `cond ? 'a' : 'b'`、方法名 `handle()`、解构默认值等伪键。
_G33_JS_OBJECT = re.compile(r"\{([^{}]{2,400}?)\}")
_G33_JS_OBJECT_KEY = re.compile(
    r"""(?:\{|,)\s*(?:([A-Za-z_$][A-Za-z0-9_$]*)|(['"])([^'"\n]{1,24})\2)\s*:""")


def _detect_g33_js(rel: str, source: str):
    """前端禁止抄写枚举下拉集合：选项数组、<el-option> 字面量组与对象键集一律改接 /api/enums（#139）。

    与 Python 侧同一判据——必须≥2 项且全部来自同一真相源集合，散值不判。

    对象字面量键集（#331）：`{ resale: '销售商品', service: '维修等服务' }` 的键位就是
    值集的键位投影——后端给该枚举加值，这份键表不会跟着长。判据把键集当值集判。
    **③ branchPurposeLabels 类标签表的明确处置**：值集已同源（选项由 /api/enums 下发的
    值集 map 生成，字面量只承载界面文案，缺标签回落原值可见不丢选项），收编方向是标签
    随 /api/enums 下发后前端改读 enumsStore——在那之前，存量 16 处键集抄本按文件登记在
    allowlist.CLEANUP_ENTRIES（rule=G-33，票号 #331，带理由与上限；违规消失不删条目，
    apply_allowlist 的过期防呆会红；同一文件新增第 17 处键集抄本立即红）。
    """
    for match in _G33_JS_ARRAY.finditer(source):
        values = _G33_JS_QUOTED.findall(match.group(1))
        if len(values) < 2:
            continue
        names = _copies_of_truth_set(values)
        if names:
            line = source.count("\n", 0, match.start()) + 1
            yield Violation(
                "G-33", rel, line,
                f"下拉选项抄写枚举集合（{'/'.join(names)} 的 {len(set(values))} 值），改接 /api/enums 真相源",
            )
    first = _G33_JS_OPTION_LABEL.search(source)
    if first is not None:
        labels = [m.group(1) for m in _G33_JS_OPTION_LABEL.finditer(source)]
        names = _copies_of_truth_set(labels)
        if names:
            line = source.count("\n", 0, first.start()) + 1
            yield Violation(
                "G-33", rel, line,
                f"<el-option> 硬编码枚举选项（{'/'.join(names)}），改 v-for 接 /api/enums 真相源",
            )
    for match in _G33_JS_OBJECT.finditer(source):
        # 对含花括号的完整匹配取键：开括号是首键的锚点，只扫 group(1) 会漏掉第一个键
        keys = [a or c for a, _, c in _G33_JS_OBJECT_KEY.findall(match.group(0))]
        if len(keys) < 2:
            continue
        names = _copies_of_truth_set(keys)
        if names:
            line = source.count("\n", 0, match.start()) + 1
            yield Violation(
                "G-33", rel, line,
                f"对象字面量键位抄写枚举集合（{'/'.join(names)} 的 {len(set(keys))} 键），"
                f"键位取值改接 /api/enums 真相源；界面文案映射的存量处置见 allowlist.CLEANUP_ENTRIES",
            )


# ---------- 前端抄来源类型标签映射（G-43，#234 主线D 追加项）----------
# 「这一条记录/这一行数字来自哪张单」的种类取值只有两族：单据族
# （backend/operation_result.py 的 EntityType）与报表族（backend/enums.py 的
# ReportSourceKind）。标签也只有一个去处：随 /api/enums 下发。界面再写一份
# `{account_move: '凭证'}` 就是第二份真相源——枚举加一种来源，前端那份不会跟着长，
# 新来源在界面显示成空白或旧说法；写一份 `{bank_txn: 'bank_transaction'}` 的改名表
# 更会把界面认得的旧别名当取值发给后端，直接 422。
# 认「这是不是来源标签表」只认**报表族词**（#203/#211：两族不并表）：报表族 7 个词是
# 来源概念专用的，出现在对象字面量的键位就只可能是在抄来源标签；单据族词同时被
# 「交易场景」「操作日志业务对象列」等别的词表复用，拿它们当证据会误拦（实测 3 处）。
# 单值出现不判——`if (t === 'account_move')` 的分支、`{source_type: 'report_version'}`
# 这种构造来源引用都是正常使用一个取值，不是抄清单。
_G43_SOURCE_DOC_HOST = "backend/operation_result.py"
_G43_SOURCE_DOC_CLASS = "EntityType"
_G43_SOURCE_REPORT_CLASS = "ReportSourceKind"
_G43_JS_PAIR = re.compile(
    r"""(?<![A-Za-z0-9_$])(?P<key>[A-Za-z_$][A-Za-z0-9_$]*)\s*:\s*(?P<q>['"])(?P<val>[^'"]*)(?P=q)""")
_G43_CJK = re.compile(r"[\u4e00-\u9fff]")


@lru_cache(maxsize=None)
def _source_ref_type_values() -> frozenset[str]:
    """来源类型成员集 = 单据族 ∪ 报表族，两族都从真相源 AST 派生，不手抄。"""
    report_family = _enum_truth_sets().get(_G43_SOURCE_REPORT_CLASS)
    doc_family = _string_enum_classes(_G43_SOURCE_DOC_HOST).get(_G43_SOURCE_DOC_CLASS)
    missing = [name for name, family in
               ((_G43_SOURCE_REPORT_CLASS, report_family), (_G43_SOURCE_DOC_CLASS, doc_family))
               if not family]
    if missing:
        # 族名被改动时必须炸，不能静默退化成空集（空集 = 判据永不命中 = 假绿）
        raise RuntimeError(f"来源类型真相源族解析不到 {missing}，G-43 的期望集被破坏")
    return frozenset(report_family) | frozenset(doc_family.values())


@lru_cache(maxsize=None)
def _source_ref_report_family() -> frozenset[str]:
    """报表族取值集合——判据的键集，从 `enums.py` 的 `ReportSourceKind` AST 派生，不手抄。

    为什么用报表族而不是「唯一标签表的全部键」，也不用「两族成员全集」（#203/#211
    定了来源引用分两族且不并表）：

    - 报表族这 7 个词（account_move / report_version / report_evidence / intake_fact /
      tax_declaration / user_statement / rule）是**来源概念专用**的，前端对象里出现它们
      作键、还配一个中文标签，只可能是又抄了一份来源标签表；
    - 单据族词（personal_advance / product / invoice …）天然同时被别的词表复用——
      知识规则的「交易场景」、操作日志的「业务对象类型」列都在用同一批字符串。
      拿它们当「这是来源标签表」的证据不成立，按它们判就是误拦。

    按成员派生而不是把 7 个词写成字面量：枚举新增一种报表来源，判据自动跟着长，
    不需要回来改判据（表长大后不自动跟，是上一轮误拦的根因）。
    """
    values = _enum_truth_sets().get(_G43_SOURCE_REPORT_CLASS)
    if not values:
        # 解析不到必须炸：静默退化成空集等于判据永不命中，是假绿不是通过
        raise RuntimeError(f"报表族 {_G43_SOURCE_REPORT_CLASS} 解析不到，G-43 的期望集被破坏")
    return frozenset(values)


def _detect_g43_js(rel: str, source: str):
    """前端禁止再写一份「来源类型 → 中文标签」或「旧别名 → 新取值」映射（#217/#234）。

    成立条件：对象字面量里**至少一个键是报表族取值**，且配中文标签或另一个来源类型成员值。
    只有单据族词的映射不判——那是别的词表在复用同一批字符串。
    """
    report_family = _source_ref_report_family()
    family_values = _source_ref_type_values()
    for lineno, line in enumerate(source.splitlines(), start=1):
        for match in _G43_JS_PAIR.finditer(line):
            key, val = match.group("key"), match.group("val")
            if key not in report_family:
                continue
            if val in family_values:
                yield Violation(
                    "G-43", rel, lineno,
                    f"来源类型改名/恒等映射抄本 {key}: '{val}'，界面不写第二份映射："
                    f"取值与中文名都随 /api/enums 的 source_ref_types 下发",
                    reason="source_type_renaming_map",
                )
            elif _G43_CJK.search(val):
                yield Violation(
                    "G-43", rel, lineno,
                    f"来源类型标签抄本 {key}: '{val}'，改接 /api/enums 的 "
                    f"source_ref_types 标签，界面不写第二份映射",
                    reason="source_type_label_map",
                )


# ---------- 借贷定号散写（G-49，符号池）----------
# 定号算式的唯一去处是 backend/domain/ledger_sign.py（符号池函数 + 视图引用的
# SIGNED_AMOUNT_CASE_SQL）。认三种形状：Python 里两端都是分录行借贷字段的减法、
# SQL 字符串里的同一减法、SQL 字符串里手写 account_type 定号 CASE（视图之外再抄一份）。
# 两类形状不判，且都不是豁免表而是判据定义：
#   - 校验式（原报告 §8.1 硬约束 6：校验留在读侧，合进引擎就变成自证）——
#     abs(借-贷) 的借贷平衡校验、消息串里展示的减号；
#   - 短名变量减法（d - c）——那是展示层跨字段减法，属公式池的逐条定性范围。
# 视图所在文件不写第二份 CASE（它 import 片段），所以只放行符号池本体。
# 本判据只管「定号算式」，与 DDL 语句无关：视图模块的 `DROP VIEW IF EXISTS` 删的是
# 读侧视图对象，不在本判据射程，也不该登记成豁免——「摘防线」是 #256 的射程，
# 那条判据要分档：防线指真相源表的触发器，视图不是防线。

_G49_SIGN_SOURCE = "backend/domain/ledger_sign.py"
_G49_LEDGER_FIELDS = frozenset({"debit", "credit", "debit_l2", "credit_l2"})
# 金额转换 helper：`_d(...)` 与 `utils.to_decimal(...)`。被它包裹的借贷字段同样算借贷
# 定号（helper 只做类型转换，定号语义没变），否则 `_d(debit) - _d(credit)` 在 G-49
# 与 G-50 两面都看不见——G-49 只认直接 Name/Attribute，G-50 把借贷成对相减让给 G-49。
_G49_MONEY_HELPERS = frozenset({"to_decimal", "_d"})
_G49_SQL_SUBTRACTION = re.compile(
    r"\b(?:debit|credit)(?:_l2)?\s*-\s*(?:[\w.]*\.)?(?:debit|credit)(?:_l2)?\b",
    re.IGNORECASE,
)
_G49_SQL_SIGN_CASE = re.compile(r"\bcase\b.{0,600}?\bthen\b", re.IGNORECASE | re.DOTALL)
_G49_SQL_MINUS = re.compile(r"[\w.]+\s*-\s*[\w.]+")


def _g49_operand_name(node: ast.AST) -> str | None:
    """裸名与 line.debit / AccountMoveLine.debit_l2 这类末端名字。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _g49_helper_operand(node: ast.AST) -> str | None:
    """金额转换 helper 包裹的借贷字段：`_d(debit)` / `to_decimal(row.credit_l2)`。

    helper 把短名读数变回 Decimal，词根与层级后缀都看不见；只认「实参就是借贷字段」
    这一种形态，别的实参不顶借贷身份（否则任何 `_d(x) - _d(y)` 都会进射程）。
    """
    if not (isinstance(node, ast.Call) and node.args):
        return None
    callee = _attr_chain(node.func).lower()
    if callee.rsplit(".", 1)[-1] not in _G49_MONEY_HELPERS:
        return None
    return _g49_operand_name(node.args[0])


def _g49_display_node_ids(tree: ast.Module) -> set[int]:
    """abs(...) 的参数子树与 f-string 子树：两处都不产出带号金额，不属定号散写。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _attr_chain(node.func) == "abs":
            for arg in list(node.args) + [kw.value for kw in node.keywords]:
                ids.update(id(sub) for sub in ast.walk(arg))
        elif isinstance(node, ast.JoinedStr):
            ids.update(id(sub) for sub in ast.walk(node))
    return ids


def _detect_g49(rel: str, tree: ast.Module):
    """借贷方向定号只能在符号池算一次，Python 与 SQL 两面都不得在别处重算。"""
    if rel == _G49_SIGN_SOURCE:
        return
    skipped = _g49_display_node_ids(tree) | _docstring_node_ids(tree)
    for node in ast.walk(tree):
        if id(node) in skipped:
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
            left = _g49_operand_name(node.left)
            right = _g49_operand_name(node.right)
            if left in _G49_LEDGER_FIELDS and right in _G49_LEDGER_FIELDS:
                yield Violation(
                    "G-49", rel, node.lineno,
                    "借贷定号散写；按科目类型取带号金额用 domain.ledger_sign.signed_aml_amount，"
                    "按取数口径用 signed_by_side——同一规则在 Python 与 SQL 各算一遍，"
                    "就只修得动一边",
                    reason="python_sign_subtraction",
                )
            elif (_g49_helper_operand(node.left) in _G49_LEDGER_FIELDS
                  and _g49_helper_operand(node.right) in _G49_LEDGER_FIELDS):
                yield Violation(
                    "G-49", rel, node.lineno,
                    "借贷定号散写（金额转换 helper 包裹的借贷字段）；helper 只做类型转换，"
                    "定号语义没变——按科目类型取带号金额用 domain.ledger_sign.signed_aml_amount，"
                    "按取数口径用 signed_by_side",
                    reason="python_sign_subtraction_helper_wrapped",
                )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            statement = node.value
            if _G49_SQL_SUBTRACTION.search(statement):
                yield Violation(
                    "G-49", rel, node.lineno,
                    "SQL 里手写借贷减法定号；读视图 v_account_move_lines_signed 的 "
                    "signed_amount 列（定义在 domain.ledger_sign.SIGNED_AMOUNT_CASE_SQL）",
                    reason="sql_sign_subtraction",
                )
            elif ("account_type" in statement and _G49_SQL_SIGN_CASE.search(statement)
                    and _G49_SQL_MINUS.search(statement)):
                yield Violation(
                    "G-49", rel, node.lineno,
                    "SQL 里手写按 account_type 定号的 CASE；跨表定号已由视图 "
                    "v_account_move_lines_signed 承担，改读 signed_amount",
                    reason="sql_handwritten_sign_case",
                )


# ---------- 展示层跨字段金额运算（G-50，公式池）----------
# 公式池收编之后，展示层只剩路由装配：跨字段金额乘除/减法一律在引擎/服务/
# 取数层算好，路由层再手写就属漂移，新增即红（零容忍：不设基线、不设 allowlist）。
# 射程是「跨字段」——两个操作数都顶金额身份才判；字段×标量（amount_l1 * 2）不在本判据
# 形状里，那种手写推导由 G-29（金额/税额推导唯一入口 utils/price.py）按公式形状拦截。
# 金额身份口径（操作数级，满足其一）：
#   ① 叶子标识符（不含被调函数名）带 _l1~_l4 层级后缀——层级列名本身就说明它在读侧
#      顶替了真相源字段；
#   ② 标识符下划线分词命中登记金额词根（宁窄勿宽：整词相等，pricing/taxonomy 不命中）；
#   ③ 操作数被金额转换 helper（utils.to_decimal 或 crud 惯用的 _d）包裹——helper 把
#      短名（ta/tle）读回成 Decimal，词根看不见，但语义就是金额读数。
# 以下形状不判，属判据定义而非豁免表：
#   - 日期运算：命中层级后缀但分词含日期/时间词（end_date_l2 - start_date_l1、
#     timedelta 算术）——它们不是金额；
#   - 纯字面量算术（5 * 1024 * 1024）与分页算式（(page - 1) * page_size）：操作数
#     不顶金额身份；
#   - 百分比读数换算（rate_l2 * 100）：字面量不顶身份，天然跨不了字段——但**单侧金额**
#     乘除标量（amount_l1 * 2、total_price_l1 / 12）是另一回事：它把金额派生出一个新数，
#     归本判据的第二档（单侧 + 标量），与「跨字段」档共用同一份金额身份口径；
#   - 赋值目标名为 diff/delta 的减法：零散读数差，不产出新金额。**豁免只认「赋值目标直接
#     就是这个减法」**（`isinstance(node.value, ast.BinOp)`）：被 `.quantize(...)` 或三元包一层
#     就吃不到。这条窄口径是刻意的——它和 `# @verifies:` 是两套豁免理由，叠起来会让「哪些
#     减法没人判」重新变得不可枚举；要扩到「赋值链任意层」须先给出可枚举的口径，另开票；
#   - 借贷字段成对相减（debit/credit(_lN) 两侧同族）：定号减法属符号池 G-49 射程，
#     G-50 不重复判（归属边界，不是豁免）。
# 校验式按形状豁免，不是整文件失明：
#   - `# @verifies:` 注释所在函数体内的减法不判（乘除仍判——校验只读数不派生，
#     乘除出现即说明有东西在被推导）；
#   - 运算在 signed_by_side/signed_aml_amount 的实参里、或以其返回值为操作数，视为
#     已声明走符号池唯一实现；符号池本体文件不扫。

_G50_SIGN_SOURCE = "backend/domain/ledger_sign.py"
_G50_POOL_FUNCS = frozenset({"signed_by_side", "signed_aml_amount"})
# 金额转换 helper：把任意读数变回 Decimal 的唯一惯用写法，包裹即金额读数（utils 本体
# 与 crud/finance 的 _d 别名同名同义）。
_G50_MONEY_HELPERS = frozenset({"to_decimal", "_d"})
_G50_AMOUNT_STEMS = frozenset({
    "amount", "debit", "credit", "price", "cost", "tax", "balance", "rate",
})
# 日期/时间词：层级后缀列命中这些词时是日期运算不是金额运算（due_date_l2 等）。
_G50_DATE_TOKENS = frozenset({
    "date", "datetime", "time", "timedelta", "day", "days", "week", "weeks",
    "month", "months", "year", "years",
})
_G50_DIFF_TOKENS = frozenset({"diff", "delta"})
_G50_LEVEL_SUFFIX = re.compile(r"_l[1-4]$")
# 比率后缀：叶子名的最后一个词段落在这里即「比率读数」，不顶金额身份（见 _g50_rate_leaf）。
_G50_RATIO_SUFFIXES = frozenset({"rate", "percent", "ratio"})
_G50_TOKEN = re.compile(r"[a-z0-9]+")
_G50_VERIFIES = re.compile(r"^\s*#\s*@verifies\b")
# 借贷字段族（G-49 已登记的确切名称）：两侧同族相减属定号减法，归 G-49 判。
_G50_LEDGER_FIELDS = frozenset(
    {"debit", "credit"} | {f"{f}_l{i}" for f in ("debit", "credit") for i in range(1, 5)}
)


def _g50_callee_name(node: ast.Call) -> str:
    """被调目标的本名：`signed_by_side(...)`、`ledger_sign.signed_by_side(...)` 都归到末段。"""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr.lower()
    if isinstance(func, ast.Name):
        return func.id.lower()
    return ""


def _g50_operand_names(node: ast.AST) -> set[str]:
    """操作数里的叶子标识符（Name.id 与 Attribute.attr），排除被调函数名链。"""
    excluded: set[int] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            while isinstance(func, (ast.Attribute, ast.Name)):
                excluded.add(id(func))
                func = func.value if isinstance(func, ast.Attribute) else None
    names: set[str] = set()
    for sub in ast.walk(node):
        if id(sub) in excluded:
            continue
        if isinstance(sub, ast.Attribute):
            names.add(sub.attr.lower())
        elif isinstance(sub, ast.Name):
            names.add(sub.id.lower())
    return names


def _g50_is_amount_name(name: str) -> bool:
    """单个标识符是否顶金额身份：词根命中 > 日期词排除 > 层级后缀。"""
    tokens = set(_G50_TOKEN.findall(name))
    if tokens & _G50_AMOUNT_STEMS:
        return True
    if tokens & _G50_DATE_TOKENS:
        return False
    return bool(_G50_LEVEL_SUFFIX.search(name))


def _g50_amount_names(node: ast.AST) -> set[str]:
    """操作数里顶金额身份的标识符（词根/层级两档；helper 档不产名字，见 _g50_helper_wrapped）。"""
    return {name for name in _g50_operand_names(node) if _g50_is_amount_name(name)}


def _g50_helper_wrapped(node: ast.AST) -> bool:
    """操作数子树里出现金额转换 helper 调用：短名读数经 helper 顶金额身份。"""
    return any(isinstance(sub, ast.Call) and _g50_callee_name(sub) in _G50_MONEY_HELPERS
               for sub in ast.walk(node))


def _g50_operand_is_amount(node: ast.AST) -> bool:
    return bool(_g50_amount_names(node)) or _g50_helper_wrapped(node)


def _g50_scalar_operand(node: ast.AST) -> bool:
    """单侧档的「标量」：数字字面量、普通名字或属性（不是金额身份、也不是算式）。

    只认这三种叶子形状：`amount_l1 * 2`、`total_price_l1 / 12`、`amount * factor`。
    嵌套算式（`(a - b) * c`）由「跨字段」档或减法档各自判，不在本档重复计。
    """
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    return isinstance(node, (ast.Name, ast.Attribute))


def _g50_rate_leaf(name: str) -> bool:
    """叶子名是否是比率读数：去掉层级后缀后，最后一个词段是 rate/percent/ratio。

    顺序不能反：先认比率后缀，再谈金额词根。`tax_rate_l2` 的分词里同时有 `tax`（金额
    词根）与 `rate`（比率后缀），按词根包含会把它误判成金额——语义由**后缀**决定。
    """
    base = _G50_LEVEL_SUFFIX.sub("", name.lower())
    tokens = _G50_TOKEN.findall(base)
    return bool(tokens) and tokens[-1] in _G50_RATIO_SUFFIXES


def _g50_is_percentage_readout(amount_operand: ast.AST, scalar_operand: ast.AST) -> bool:
    """百分比读数换算：`rate_l2 * 100` 把比率转成百分数显示，不派生新金额。

    判据定义（不是豁免表）：金额操作数的词只有 rate 系（比率本身就是读数），且另一侧
    是字面量 100。`amount_l1 * 2` 这类真派生不落在这里。
    """
    if not (isinstance(scalar_operand, ast.Constant) and scalar_operand.value == 100):
        return False
    # 读数是比率本身：叶子名的最后一个词段就是 rate（tax_rate_l2、reduced_rate），
    # 而不是「词根里出现过 rate」（tax_rate 同时带 tax，按词根会漏判）。
    names = _g50_operand_names(amount_operand)
    rate_names = [n for n in names if _g50_rate_leaf(n)]
    return bool(rate_names)


def _g50_is_debit_credit_pair(left: ast.AST, right: ast.AST) -> bool:
    """两侧都只由借贷字段族顶身份：`debit - credit` 定号减法属 G-49 射程。"""
    for side in (left, right):
        evidence = _g50_amount_names(side)
        if not evidence or not evidence <= _G50_LEDGER_FIELDS:
            return False
    return True


def _g50_pool_skips(tree: ast.Module) -> tuple[set[int], set[int]]:
    """(符号池调用实参的全部子节点 id, 符号池调用节点 id)。

    前者让「算式喂进唯一实现」的位置不判；后者供检测器反查操作数子树——
    以池返回值为操作数的运算同样已声明口径，两处都只认调用形状，不认文件。
    """
    arg_ids: set[int] = set()
    call_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _g50_callee_name(node) in _G50_POOL_FUNCS:
            call_ids.add(id(node))
            for arg in list(node.args) + [kw.value for kw in node.keywords if kw.value is not None]:
                arg_ids.update(id(sub) for sub in ast.walk(arg))
    return arg_ids, call_ids


def _g50_verified_node_ids(source: str, tree: ast.Module) -> set[int]:
    """带 `# @verifies:` 注释的函数体全部节点 id（注释只豁免减法，作用域到函数为止）。

    注释不在 AST 里，必须按源文本行号回映射到函数行区间；模块级注释不顶给任何函数，
    同一个文件里没标注的函数照判——这就是「按形状豁免、不对文件失明」。
    """
    marked = {i for i, line in enumerate(source.splitlines(), start=1) if _G50_VERIFIES.match(line)}
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = node.end_lineno or node.lineno
            if any(node.lineno <= line <= end for line in marked):
                ids.update(id(sub) for sub in ast.walk(node))
    return ids


def _g50_diff_assign_ids(tree: ast.Module) -> set[int]:
    """赋值目标命名为 diff/delta 的减法：零散读数差，不产出新金额，不判。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.BinOp):
            names = []
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.append(target.id.lower())
                elif isinstance(target, ast.Attribute):
                    names.append(target.attr.lower())
            if names and all(set(_G50_TOKEN.findall(name)) & _G50_DIFF_TOKENS for name in names):
                ids.add(id(node.value))
    return ids


def _detect_g50(rel: str, tree: ast.Module, source: str):
    """展示层新增未标注校验身份的跨字段金额乘除/减法一律拦截。"""
    if rel == _G50_SIGN_SOURCE:
        return
    pool_arg_ids, pool_call_ids = _g50_pool_skips(tree)
    verified_ids = _g50_verified_node_ids(source, tree)
    diff_assigned_ids = _g50_diff_assign_ids(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.BinOp):
            continue
        is_sub = isinstance(node.op, ast.Sub)
        if not is_sub and not isinstance(node.op, (ast.Mult, ast.Div)):
            continue
        if id(node) in pool_arg_ids:
            continue
        if any(id(sub) in pool_call_ids
               for sub in itertools.chain(ast.walk(node.left), ast.walk(node.right))):
            continue
        # 两档：跨字段（两个操作数都顶金额身份）与单侧 + 标量（一个金额、一个标量）。
        # 单侧档只对乘除成立——加减一个标量不派生新金额，仍是同一个金额的平移。
        cross_field = _g50_operand_is_amount(node.left) and _g50_operand_is_amount(node.right)
        single_scalar = False
        if not is_sub and not cross_field:
            for amount_side, scalar_side in ((node.left, node.right), (node.right, node.left)):
                if not (_g50_operand_is_amount(amount_side) and _g50_scalar_operand(scalar_side)):
                    continue
                if _g50_is_percentage_readout(amount_side, scalar_side):
                    continue
                single_scalar = True
                break
        if not (cross_field or single_scalar):
            continue
        if is_sub:
            if _g50_is_debit_credit_pair(node.left, node.right):
                continue
            if id(node) in verified_ids or id(node) in diff_assigned_ids:
                continue
            reason, verb = "display_amount_subtraction", "减法"
        elif single_scalar and not cross_field:
            reason = ("display_amount_scalar_multiplication" if isinstance(node.op, ast.Mult)
                      else "display_amount_scalar_division")
            verb = "乘除标量"
        else:
            reason = ("display_amount_multiplication" if isinstance(node.op, ast.Mult)
                      else "display_amount_division")
            verb = "乘除"
        yield Violation(
            "G-50", rel, node.lineno,
            f"展示层未标注校验身份的金额{verb}：公式池收编后派生只写在引擎/服务/取数层"
            "（金额恒等式走 backend/utils/price.py，带号走 domain/ledger_sign 的 "
            "signed_by_side/signed_aml_amount），路由装配层不重算；确属校验式（只读数不派生）"
            "请在函数内标 `# @verifies:` 说明对账的两个数，减法可留在读侧",
            reason=reason,
        )


# ---------- 摘账本存储防线不成对（G-51，测试与脚本射程）----------
# 不可变触发器（trg_immutable_*）与行级约束触发器（trg_check_*）是账本防线的执行体。
# 测试里为了造历史脏数据或做破坏自检可以摘，但必须在同一个函数内装回来：只摘不装，
# 同进程后续用例就在没有防线的库上跑（#256 实测到的形状）。
# 判据定义（不是豁免表）：
#   - 恢复动作要在摘除**之后**出现，或落在该函数的 try/finally 里——函数开头那次
#     安装算 setup，不能当 restore；
#   - 防线安装器本体在 backend/migrations/，不属射程（那是防线的建法，不是摘法）；
#   - 模块级（不在任何函数内）的摘除不判：没有函数作用域可配对，交给评审。
_G51_DROP_TRIGGER = re.compile(r"DROP\s+TRIGGER", re.IGNORECASE)
_G51_DEFENSE_NAME = re.compile(r"\btrg_(?:immutable|check)_[a-z0-9_]+", re.IGNORECASE)
# 恢复调用：裸名（幂等安装入口）与 `immutable_triggers.run(...)` 这类属性调用两种写法。
_G51_RESTORE_BARE = frozenset({"run_immutable_triggers", "init_db", "create_all"})
_G51_RESTORE_ATTRS = frozenset({"run", "create_all"})
# 属主限定：属性调用的接收者要叫得上防线模块的名字，避免把任意 xxx.run() 当恢复。
_G51_RESTORE_OWNERS = ("immutable_triggers", "triggers")


def _g51_disarms(func: ast.FunctionDef) -> list[ast.Constant]:
    """该函数内摘账本防线的 SQL 字符串常量（DROP TRIGGER + trg_immutable_*/trg_check_*）。"""
    out = []
    for node in ast.walk(func):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _G51_DROP_TRIGGER.search(node.value) and _G51_DEFENSE_NAME.search(node.value):
                out.append(node)
    return out


def _g51_restore_linenos(func: ast.FunctionDef) -> tuple[set[int], bool]:
    """返回 (恢复调用出现的行号集合, 是否出现在 finally 块里)。"""
    linenos: set[int] = set()
    in_finally = False
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        matched = (isinstance(callee, ast.Name) and callee.id in _G51_RESTORE_BARE) or (
            isinstance(callee, ast.Attribute) and callee.attr in _G51_RESTORE_ATTRS
            and any(owner in ast.unparse(callee.value) for owner in _G51_RESTORE_OWNERS))
        if not matched:
            continue
        linenos.add(node.lineno)
        for holder in ast.walk(func):
            if isinstance(holder, ast.Try) and any(node is stmt or node in ast.walk(stmt)
                                                   for stmt in holder.finalbody):
                in_finally = True
    return linenos, in_finally


# ---------- 测试导入期写库（G-52，测试隔离）----------
# 测试模块在**导入期**（模块顶层，第 0 列）建会话、建账、建库，会与同进程里其它层的
# 类级 drop_all + create_all 组成「单跑必绿、合跑才红」的顺序耦合：导入期缓存下来的
# 账本 ID / 会话工厂在别人整表重建之后指向已不存在的记录。
# 判据形状（只看模块顶层语句；函数/类体内的语句导入期不执行，其 body 不看，
# 但装饰器与参数默认值会求值，仍看）：
#   - 建会话：SessionLocal()、sessionmaker(...)、get_engine()；
#   - 建账/建库：init_db()、ensure_workspace()、_ensure_account_identity()、
#     ensure_default_account()、create_account()、ensure_test_*()/create_account_*() 形态；
#   - 把会话工厂以**名字**绑进本模块：from database import SessionLocal 后在模块作用域
#     直接用它——必须改为调用时解析（database.SessionLocal()），否则绑的是导入期那份。
# 不判（判据定义，不是豁免表）：函数/夹具体内的建账与建会话（调用时才执行）。
# conftest 不整文件豁免：它里面的导入期建库动作同样按形状判，确属工装的走下面
# 的显式缺口登记（逐 (文件, 符号)，带 reason/doc_ref/expires；登记项必须查得回源
# 文件里的同名调用，查不回即红，防退化成第二张 allowlist）。
_G52_SESSION_CALLS = frozenset({"SessionLocal", "sessionmaker", "get_engine"})
_G52_WRITE_CALLS = frozenset({
    "init_db", "ensure_workspace", "_ensure_account_identity", "ensure_account_identity",
    "ensure_default_account", "create_account",
})
_G52_WRITE_PREFIXES = ("ensure_test_", "create_account_")
_G52_SESSION_FACTORY_IMPORT = "SessionLocal"
# conftest 的独立临时 engine 工装：create_engine 指向 tmp/内存库，sessionmaker 与
# create_all 绑在那个临时 engine 上——建的是本进程专用的库，不与别的层共享，
# 不构成「导入期写共享库」的顺序耦合。按形状认（实参里出现临时库标识），
# 不按「整文件跳过 conftest」——那等于给自己开一张免检牌。
_G52_TOOLING_CALLS = frozenset({"create_engine", "sessionmaker", "create_all"})
_G52_TEMP_ENGINE_MARK = re.compile(
    r"sqlite:///:memory:|tempfile|gettempdir|_temp|test_engine|tmp_path", re.IGNORECASE)
# (相对路径, 符号) -> (reason, doc_ref, expires)。登记的是「导入期必须做、且不写共享库」的
# 工装动作；每条都要在源文件里查得回同名调用（g52_unresolvable_gaps 校验），查不回即红。
_G52_IMPORT_TIME_GAPS: dict[tuple[str, str], tuple[str, str, str]] = {
    ("tests/conftest.py", "ensure_workspace"): (
        "本进程自建自有测试工作区目录：必须在任何应用模块导入前完成，否则 workspace 的"
        "测试工作区校验会拒绝加载业务库；它只建本进程私有目录，不写任何共享库或账本",
        "docs/规范/测试规范.md §测试隔离",
        "2027-03-31",
    ),
    ("tests/integration/conftest.py", "init_db"): (
        "本层在导入期自建独立临时库：init_db 之前 database._engine 已换到本层自己的"
        "临时引擎，建的是本层专用库，不与其它层共享，因此不构成顺序耦合",
        "docs/规范/测试规范.md §测试隔离",
        "2027-03-31",
    ),
    ("tests/conftest.py", "init_db"): (
        "收集期的最小前提：多个集成测试模块在导入期就要取账本 ID（helpers.get_account_id），"
        "而 pytest 收集发生在任何夹具执行之前。这里只建表结构（DDL + 迁移），不建账、"
        "不写业务数据——建账仍由各层夹具在调用时执行。不建表则收集阶段报 "
        "no such table: accounts，那是表结构缺失而不是导入期写业务数据，与本判据要拦的"
        "顺序耦合不同",
        "docs/规范/测试规范.md §测试隔离",
        "2027-03-31",
    ),
}


def _g52_top_level_calls(node: ast.stmt):
    """模块顶层语句里真正在导入期求值的调用。

    函数/类定义的 body 不执行，但装饰器与参数默认值会求值，所以那部分仍要进去看。
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        extras = list(node.decorator_list) + list(node.args.defaults) \
            + [d for d in node.args.kw_defaults if d]
    elif isinstance(node, ast.ClassDef):
        extras = list(node.decorator_list) + list(node.bases) + [kw.value for kw in node.keywords]
    else:
        extras = None
    if extras is None:
        yield from (n for n in ast.walk(node) if isinstance(n, ast.Call))
        return
    for extra in extras:
        if extra is None:
            continue
        yield from (n for n in ast.walk(extra) if isinstance(n, ast.Call))


def _g52_bound_session_factory(tree: ast.Module) -> set[str]:
    """本模块以名字绑进来的会话工厂别名（from database import SessionLocal [as X]）。"""
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "database":
            for alias in node.names:
                if alias.name == _G52_SESSION_FACTORY_IMPORT:
                    bound.add(alias.asname or alias.name)
    return bound


def _g52_module_scope_names(tree: ast.Module, names: set[str]) -> set[str]:
    """模块作用域（不含函数/类体）里出现过的名字。"""
    used: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in names:
                used.add(sub.id)
    return used


def _g52_call_name(call: ast.Call) -> str:
    return getattr(call.func, "id", None) or getattr(call.func, "attr", None) or ""


def _detect_g52(rel: str, tree: ast.Module):
    """测试模块导入期不得建会话/建账/建库，也不得把会话工厂按名字绑进本模块。"""
    bound = _g52_bound_session_factory(tree)
    for node in tree.body:
        for call in _g52_top_level_calls(node):
            name = _g52_call_name(call)
            if not name:
                continue
            if name in _G52_TOOLING_CALLS and _G52_TEMP_ENGINE_MARK.search(ast.unparse(call)):
                continue
            is_session = name in _G52_SESSION_CALLS
            is_write = name in _G52_WRITE_CALLS or name.startswith(_G52_WRITE_PREFIXES)
            if not (is_session or is_write):
                continue
            if (rel, name) in _G52_IMPORT_TIME_GAPS:
                continue
            yield Violation(
                "G-52", rel, getattr(node, "lineno", call.lineno),
                f"测试模块在导入期调用了 {name}()：导入期建会话/建账/建库会与同进程其它层的"
                "类级整表重建错位（缓存的账本 ID 指向已不存在的记录），表现为单跑绿、合跑红；"
                "请搬进夹具（函数体）或改为调用时解析（database.SessionLocal()）",
                reason="module_level_write_at_import",
            )
    used = _g52_module_scope_names(tree, bound)
    for alias in sorted(used):
        if (rel, alias) in _G52_IMPORT_TIME_GAPS:
            continue
        yield Violation(
            "G-52", rel, 1,
            f"模块导入期把会话工厂 {alias} 绑进了本模块作用域：from database import "
            f"{alias} 绑的是导入期那份工厂，别的层换库后仍指向旧引擎；"
            "改用 database.SessionLocal() 在调用时解析",
            reason="module_level_session_factory_binding",
        )


def g52_unresolvable_gaps(repo_root: Path) -> list[str]:
    """登记项必须查得回原表：源文件里得真找得到同名调用或同名绑定。"""
    problems: list[str] = []
    for (rel, symbol), (reason, doc_ref, expires) in sorted(_G52_IMPORT_TIME_GAPS.items()):
        if not reason.strip() or not doc_ref.strip() or not expires.strip():
            problems.append(f"[G-52] 缺口登记 {rel}:{symbol} 的 reason/doc_ref/expires 必须齐全")
            continue
        path = repo_root / rel
        if not path.is_file():
            problems.append(f"[G-52] 缺口登记指向不存在的文件：{rel}")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError) as error:
            problems.append(f"[G-52] 缺口登记 {rel} 解析失败：{error}")
            continue
        still_there = symbol in _g52_bound_session_factory(tree) or any(
            _g52_call_name(call) == symbol
            for node in tree.body for call in _g52_top_level_calls(node))
        if not still_there:
            problems.append(
                f"[G-52] 缺口登记 {rel}:{symbol} 在源文件里已查不到同名调用；删除该登记")
    return problems


# ---------- 金额缺省取 0（G-54，金额零默认）----------
# 0 在账里的含义是「这笔钱没发生」，与「没说这笔钱是多少」是两件事；`l1` 录入型数据与
# 各级数据一律不许猜（§2.9 录入侧总口径，bigboss 2026-11-04 定）。判据认五种落点，
# 每条 yield 带 reason 说明是哪一种形状：
#   money_key_zero_default     `.get(<金额键>, 0/0.0/"0"/Decimal("0"))`
#   money_field_or_zero        `obj.<金额字段> or 0/Decimal("0")`
#   money_ternary_else_zero    三元 else 分支落 0（`x if x is not None else 0`）
#   money_default_parameter    函数默认参数 `金额=0`（调用方省略即静默落 0）
#   column_default_zero        `Column(default=Decimal("0")/0)` 列默认（模型层猜事实）
# 判据定义不判（不是豁免表）：
#   - 左侧/右侧落向另一个金额真相源字段（方向相反的入参回退，§2.9 允许）；
#   - 布尔真相源（`_G40_BOOL_*` 那一族）：缺值与 False 的区分由 G-40 布尔档管，
#     这里只看金额/数量字段；
#   - 聚合初值 `sum(..., Decimal("0"))`：求和的真实 0，不是缺值兜底。
# 存量分档（A/B/C）与逐条处置见交付报告；A 档（单笔业务事实被猜成 0）按票面口径
# 逐条改造，本判据先让形状可见。
_G54_MONEY_KEYS = _G40_MONEY_STEM
_G54_ZERO = re.compile(r'^(?:Decimal\(\s*["\']0(?:\.0+)?["\']\s*\)|0|0\.0|"0"|\'0\')$')
_G54_BOOL_ROOTS = frozenset({"track_inventory", "has_invoice", "enable_vat_deduction"})

# 政策判定型三元的条件名：`x if enable_vat else 0` 里的 False 是「明确不可抵扣」的
# 结论（来自 input_vat_deductible 等政策函数），不是缺值。这类 0 是政策事实，不判。
_G54_POLICY_CONDITIONS = re.compile(
    r"(enable_vat|vat_deduction|is_general|taxpayer_type|exempt|deductible)", re.I)

# 「默认值随后被显式拒绝兜住」：赋值后紧邻的几行里有 raise / return 拒绝。
# 例：`unit_price = Decimal(str(cmd.purchase_price or "0"))` 下一行
# `if unit_price <= 0: raise BusinessError(...)` —— 0 走不到记账路径。
_G54_REJECTION = re.compile(r"\b(raise|return)\b")
_G54_REJECTION_LOOKAHEAD = 3


def _g54_is_zero(node: ast.AST) -> bool:
    return bool(_G54_ZERO.match(ast.unparse(node)))


def _g54_is_policy_ternary(node: ast.IfExp) -> bool:
    """`x if <政策条件> else 0` —— 条件本身是政策判定的结论，0 是明确语义。"""
    return bool(_G54_POLICY_CONDITIONS.search(ast.unparse(node.test)))


def _g54_guarded_by_rejection(tree: ast.Module, lineno: int) -> bool:
    """赋值行之后（同函数内）紧邻若干行里有显式 raise/return，即 0 到不了记账路径。

    只做保守判定：靠 AST 找同一父节点下、行号紧随其后的语句，不跨函数。
    """
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for idx, stmt in enumerate(body):
            if not isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                continue
            if getattr(stmt, "lineno", None) != lineno:
                continue
            following = body[idx + 1: idx + 1 + _G54_REJECTION_LOOKAHEAD]
            for nxt in following:
                if isinstance(nxt, ast.If):
                    # if 条件里带比较（x <= 0 / not x）且 body 里有 raise/return
                    if any(_G54_REJECTION.search(ast.unparse(n))
                           for n in ast.walk(nxt)):
                        return True
                if isinstance(nxt, ast.Raise):
                    return True
    return False


def _g54_money_field_name(node: ast.AST) -> str | None:
    """金额/数量字段名：带 `_lN` 后缀且词根命中金额词集，或裸金额词。"""
    if isinstance(node, ast.Attribute):
        name = node.attr
    elif isinstance(node, ast.Name):
        name = node.id
    else:
        return None
    if name.lower() in _G54_BOOL_ROOTS:
        return None
    if not _G54_MONEY_KEYS.search(name):
        return None
    return name


def _detect_g54(rel: str, tree: ast.Module, source: str = ""):
    """金额缺省取 0 的五种落点：0 是金额值不是空值，缺值应显式要求或抛 TRUTH_SOURCE_FIELD_MISSING。

    source 用于豁免匹配（按行文本判断该行是否命中已登记的豁免字段）。
    """
    src_lines = source.splitlines() if source else []

    def sanctioned(lineno: int, window_lines: int = 0) -> bool:
        if not src_lines or lineno - 1 >= len(src_lines):
            return False
        window = ""
        if window_lines:
            window = "\n".join(src_lines[lineno - 1: lineno - 1 + window_lines])
        return _g54_is_sanctioned(rel, src_lines[lineno - 1], window=window)

    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and len(node.args) == 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and _G54_MONEY_KEYS.search(node.args[0].value)
                and _g54_is_zero(node.args[1])):
            # 赋值后紧跟显式拒绝（if x <= 0: raise）时，0 走不到记账路径
            if _g54_guarded_by_rejection(tree, node.lineno):
                continue
            if sanctioned(node.lineno):
                continue
            yield Violation(
                "G-54", rel, node.lineno,
                f"金额键 {node.args[0].value!r} 缺值时取 {ast.unparse(node.args[1])}：0 是金额值不是空值，"
                "缺值请显式要求或抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                reason="money_key_zero_default",
            )
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            for left, right in zip(node.values, node.values[1:]):
                if _g54_money_field_name(left) and _g54_is_zero(right):
                    # 赋值后紧跟显式拒绝（if x <= 0: raise）时，0 走不到记账路径
                    if _g54_guarded_by_rejection(tree, node.lineno):
                        continue
                    if sanctioned(node.lineno):
                        continue
                    yield Violation(
                        "G-54", rel, node.lineno,
                        f"金额字段 {ast.unparse(left)} 缺值时取 {ast.unparse(right)}：0 是金额值不是空值，"
                        "缺值请显式要求或抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="money_field_or_zero",
                    )
        elif isinstance(node, ast.IfExp):
            body_name = _g54_money_field_name(node.body)
            if body_name and _g54_is_zero(node.orelse):
                # 政策判定型三元（x if enable_vat else 0）：0 是「明确不适用」的政策结论
                if _g54_is_policy_ternary(node):
                    continue
                if sanctioned(node.lineno):
                    continue
                yield Violation(
                    "G-54", rel, node.lineno,
                    f"金额字段 {body_name} 的三元 else 落 0：0 是金额值不是空值，"
                    "缺值请显式要求或抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                    reason="money_ternary_else_zero",
                )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = node.args.defaults
            # 默认参数违规报的是 def 那一行，字段名在签名后续行里：
            # 豁免匹配要放宽到整个签名块（def 行起 8 行足够覆盖多行签名）。
            sig_window = 8
            if defaults:
                for arg, default in zip(node.args.args[-len(defaults):], defaults):
                    if _G54_MONEY_KEYS.search(arg.arg) and _g54_is_zero(default):
                        if sanctioned(node.lineno, sig_window):
                            continue
                        yield Violation(
                            "G-54", rel, node.lineno,
                            f"函数默认参数 {arg.arg}={ast.unparse(default)}：调用方省略即静默落 0，"
                            "缺值请显式要求或抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                            reason="money_default_parameter",
                        )
            for kwarg, kwdefault in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if kwdefault is None or kwarg.arg is None:
                    continue
                if _G54_MONEY_KEYS.search(kwarg.arg) and _g54_is_zero(kwdefault):
                    if sanctioned(node.lineno):
                        continue
                    yield Violation(
                        "G-54", rel, node.lineno,
                        f"函数默认参数 {kwarg.arg}={ast.unparse(kwdefault)}：调用方省略即静默落 0，"
                        "缺值请显式要求或抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                        reason="money_default_parameter",
                    )
        elif (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Column"
              and (keywords := {kw.arg: kw.value for kw in node.keywords if kw.arg}).get("default") is not None
              and _g54_is_zero(keywords["default"])):
            if sanctioned(node.lineno):
                continue
            yield Violation(
                "G-54", rel, node.lineno,
                f"ORM 列默认值 {ast.unparse(keywords['default'])}：列默认在数据库层替调用方猜事实，"
                "缺值请显式传或抛 BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)",
                reason="column_default_zero",
            )


# ---------- G-54 豁免登记（#394）----------
#
# 判据能自动识别两类合法形态（政策判定三元、被后续显式拒绝兜住），剩下的
# 「刻意如此但判据认不出」的形态走这里登记。登记必须自证：理由 + 判据来源 +
# 票号 + 到期日，四样缺一即红——与 G-40 的 SanctionEntry 同一套纪律。
#
# 棘轮：条目数不得超过 _G54_SANCTION_RATCHET_MAX，只降不升。新增一条要同时
# 把另一条烧掉，防止「豁免表变成第二份基线」。
_G54_SANCTION_RATCHET_MAX = 2

_G54_SANCTIONS: tuple[SanctionEntry, ...] = (
    SanctionEntry(
        "backend/engine_ledger.py", "balance_l4", "money_ternary_else_zero", "#394",
        "叶子科目没有余额行时返回 0：这是刻意设计（原注释写明「报表查询不应中断」）。"
        "余额行未初始化属另一类问题（建账/迁移该预建），不在这条判据的射程内；"
        "改成报错会让报表在余额表未补齐时整体不可用。",
        "docs/架构/G-54存量分档清单.md「B 档为什么保留」第 2 类",
        "2027-06-30"),
    SanctionEntry(
        "backend/policy/policy_engine.py", "input_tax_l1", "money_default_parameter", "#394",
        "政策引擎公开契约：小规模纳税人本来就没有进项，input_tax_l1/carry_forward_l1 的"
        "默认 0 是合法语义而非缺值。真实调用方 DeclareVATHandler 显式传全部参数；"
        "改成必填会破坏 calculate_vat 的纯函数契约与全部参考计算调用点。",
        "docs/架构/G-54存量分档清单.md「B 档为什么保留」第 3 类",
        "2027-06-30"),
)


def g54_sanction_problems(repo_root: Path) -> list[str]:
    """G-54 豁免登记的不变量：条目数不超棘轮、字段齐全、到期未过、指向的代码还在。"""
    problems: list[str] = []
    if len(_G54_SANCTIONS) > _G54_SANCTION_RATCHET_MAX:
        problems.append(
            f"[G-54] 豁免登记涨到 {len(_G54_SANCTIONS)} 条，超过棘轮上限 "
            f"{_G54_SANCTION_RATCHET_MAX}（只降不升）")
    today = date.today().isoformat()
    for entry in _G54_SANCTIONS:
        label = f"{entry.path}:{entry.key}"
        if entry.shape not in _G54_SANCTION_SHAPES:
            problems.append(f"[G-54] 豁免登记 {label} 形状非法：{entry.shape!r}")
        if not entry.reason.strip() or not entry.doc_ref.strip():
            problems.append(f"[G-54] 豁免登记 {label} 的 reason/doc_ref 必须齐全")
        if entry.expires < today:
            problems.append(f"[G-54] 豁免登记 {label} 已于 {entry.expires} 到期："
                            "复核后延长 expires 或删除条目")
        target = repo_root / entry.path
        if not target.is_file():
            problems.append(f"[G-54] 豁免登记 {label} 指向不存在的文件")
        elif entry.key not in target.read_text(encoding="utf-8"):
            problems.append(f"[G-54] 豁免登记 {label} 在源文件里已查不到「{entry.key}」："
                            "违规已消失，请删除条目")
    return problems


def g54_sanctioned_pairs() -> frozenset[tuple[str, str]]:
    """豁免登记的 (path, 关键字段名) 集合，供扫描侧过滤。"""
    return frozenset((entry.path, entry.key) for entry in _G54_SANCTIONS)


def _g54_is_sanctioned(rel: str, line_text: str, *, window: str = "") -> bool:
    """该行的违规是否已被豁免登记覆盖（按 path + 字段名匹配）。

    `window`：函数默认参数类违规报的是 `def` 那一行，字段名在签名后续行里，
    所以匹配范围要放宽到整个签名块；其他形状只匹配当行。
    """
    haystack = line_text + "\n" + window
    for path, key in g54_sanctioned_pairs():
        if path != rel:
            continue
        if key and key in haystack:
            return True
    return False

# ---------- quantize 必须显式指定 rounding（G-58，#259 阶段2）----------
# 金额池 backend/utils/price.py 的口径是 ROUND_HALF_UP；`.quantize(Q2)` 不写 rounding 吃
# Python 默认的 ROUND_HALF_EVEN，同一文件里就会出现两套舍入，0.005 边界上分位会漂。
# 本判据只认「写了 rounding=」这一个形状：金额类走 price 的具名入口，数量/比率类写它们
# 自己的 rounding——留空吃默认一律拦。判据是零容忍：不设基线、不设 allowlist。
def _detect_g58(rel: str, tree: ast.Module):
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "quantize"):
            continue
        if any(kw.arg == "rounding" for kw in node.keywords):
            continue
        yield Violation(
            "G-58", rel, node.lineno,
            "quantize() 未显式指定 rounding：不写就走 Python 默认的 ROUND_HALF_EVEN，"
            "与金额池 backend/utils/price.py 的 ROUND_HALF_UP 形成两套舍入，0.005 边界上"
            "分位会漂。金额类改走 price 的具名入口（ROUND_HALF_UP），数量/比率类显式写出"
            "它们自己的 rounding",
            reason="quantize_missing_rounding",
        )


# ---------- 报表生产路径不得出现 legacy 生成器或回退构造（G-59，#404/#414）----------
# 只认代码里的标识符：注释/文档字符串里提历史函数名不算复活。射程覆盖 backend、
# mcp_server 与仓库根 scripts（含 backend/scripts），ARCHIVE 按既有口径排除。
_REPORT_LEGACY_TOKENS = frozenset({
    "ESCAPE_HATCH",
    "OpeningFallback",
    "SubaccountFallback",
    "OPENING_FALLBACK",
    "SUBACCOUNT_FALLBACK",
    "generate_balance_sheet",
    "generate_income_statement",
    "generate_cash_flow_statement",
})


def _detect_g59(rel: str, tree: ast.Module):
    found: dict[str, int] = {}
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.alias):
            names.extend(name for name in (node.name, node.asname) if name)
        for name in names:
            if name in _REPORT_LEGACY_TOKENS and name not in found:
                found[name] = node.lineno
    for name, lineno in sorted(found.items()):
        yield Violation(
            "G-59", rel, lineno,
            f"报表生产代码又出现已删除的 legacy/回退构造 {name}：报表只走 "
            "services.report_statements 的 DSL 读入口；回退分支与 legacy 生成器已随 "
            "#404 删除，不得复活",
            reason="report_legacy_construct",
        )


# ---------- 规则声明层的静态判据（AS-11/AS-12/AS-13，#279）----------
# `backend/rules/rules_definition.py` 的 AS-11/AS-12/AS-13 有完整声明（invariants +
# prohibited + related_fields）但没有任何执行处：enforce_rules 不消费它们，护栏也不判这些
# 形状，等于「禁令只写在声明里」。这三档让防线看见违规写法；运行时拦截另立票。
#
# 射程按形状而不是按文件：退货处理路径、申报路径都由「模块里出现过对应入口函数名」识别，
# 不手写文件清单——清单会随重构腐掉，函数名是声明层自己写的触发条件。
# 退货处理路径：声明层的两个入口 Handler（按形状认，不写文件清单）。
_AS_RETURN_ENTRY = re.compile(r"ReturnSaleOrderHandler|ReturnPurchaseOrderHandler")
# 申报路径：声明层写的是 calculate_vat / compute_vat_declaration_facts，但实际实现分散在
# 引擎、政策引擎、申报 CRUD 与税种模块里（_general_segment_vat / build_module_vat 等），
# 只认那两个名字会把射程缩到 1 个文件。按「申报/增值税口径的函数名族」认路径，
# 且**排除**非申报语境（校验、期间解析、发票辅助校验）。
_AS_DECLARATION_ENTRY = re.compile(
    r"compute_vat_declaration_facts|compute_vat_transfer_out_ytd|"
    r"calculate_vat|generate_vat_declaration|build_module_vat|_general_segment_vat|"
    r"_small_scale_vat|compute_vat_prepaid|aggregate_vat_invoices|resolve_small_scale_vat_policy")
_AS_DECLARATION_EXCLUDE = re.compile(
    r"check_vat|vat_check|_has_declared_vat|resolve_vat_period|vat_calendar_window|"
    r"vat_declaration_period_of|validate_private_advance_purchase")
_AS_RATE_LITERAL = re.compile(r"^(?:0[.][0-9]+|1)$")


def _as_module_text(tree: ast.Module) -> str:
    """模块里出现过的标识符文本（用来认「这个文件是不是退货/申报路径」）。"""
    return "\n".join(ast.unparse(node) for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))


def _detect_as11(rel: str, tree: ast.Module):
    """AS-11：退货成本不许用平均成本顶替原 StockMove 的历史快照。"""
    if not _AS_RETURN_ENTRY.search(_as_module_text(tree)):
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "average_cost_l4":
            yield Violation(
                "G-55", rel, node.lineno,
                "退货成本用 Inventory.average_cost_l4 顶替：退货必须溯源到原 StockMove 的历史成本快照"
                "（AS-11「反向 StockMove.total_cost_l2 = 原入库 total_cost_l2 / 原数量 × 退货数量」），"
                "平均成本会随后续入库漂移，冲回金额与原单不符",
                reason="return_cost_average_cost",
            )
        elif isinstance(node, ast.Attribute) and node.attr == "unit_cost":
            yield Violation(
                "G-55", rel, node.lineno,
                "退货成本用 original.unit_cost 顶替：应改读原 StockMove.total_cost_l2 / quantity，"
                "单价快照在退货时点已不代表原入库成本（AS-11 prohibited 第 2 条）",
                reason="return_cost_original_unit_cost",
            )


def _detect_as12(rel: str, tree: ast.Module):
    """AS-12：报税数据源单一——禁硬编码税率字面量、禁读当前身份快照。"""
    text = _as_module_text(tree)
    if not _AS_DECLARATION_ENTRY.search(text) or _AS_DECLARATION_EXCLUDE.search(text):
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            for side in (node.left, node.right):
                if not (isinstance(side, ast.Call) and getattr(side.func, "id", None) == "Decimal"
                        and side.args and isinstance(side.args[0], ast.Constant)):
                    continue
                rendered = str(side.args[0].value)
                if not _AS_RATE_LITERAL.match(rendered) or not 0 < float(rendered) <= 1:
                    continue
                yield Violation(
                    "G-56", rel, node.lineno,
                    f"申报路径用硬编码税率字面量 Decimal({rendered!r}) 参与乘法算税额：税率是政策事实，"
                    "改读 backend/policy 的 PolicyFact 或 InvoiceItem.tax_rate_l1（AS-12 prohibited 第 1 条）",
                    reason="declaration_hardcoded_rate",
                )
        elif (isinstance(node, ast.Attribute) and node.attr == "taxpayer_type_l3"
              and isinstance(node.value, ast.Name) and node.value.id != "TaxpayerTypeHistory"):
            yield Violation(
                "G-56", rel, node.lineno,
                f"申报路径直读 {ast.unparse(node)} 当前快照：身份必须按业务日期经 "
                "services.taxpayer_history.resolve_identity_record / TaxpayerTypeHistory 解析"
                "（AS-12 invariants 第 3 条：不读 Account.taxpayer_type_l3 当前快照）",
                reason="declaration_current_identity_snapshot",
            )


def _detect_as13(rel: str, tree: ast.Module):
    """AS-13：库存调整 delta != 0 时 reason 必填（schema/命令层不得可空或带默认值）。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        # 只认「库存调整」相关的 schema/命令类：类名含 adjustment/adjust
        if "adjust" not in node.name.lower():
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                continue
            if stmt.target.id != "reason":
                continue
            # 必填写法有两种：reason: str 与 reason: str = Field(pattern=...)（无 default）。
            # 只有「Optional 标注」或「真给了默认值」才算可空/可省略。
            optional = (isinstance(stmt.annotation, ast.Subscript)
                        and getattr(stmt.annotation.value, "id", None) == "Optional")
            has_default = stmt.value is not None
            if isinstance(stmt.value, ast.Call) and getattr(stmt.value.func, "id", None) == "Field":
                keywords = {kw.arg: kw.value for kw in stmt.value.keywords if kw.arg}
                if "default" in keywords:
                    has_default = True
                elif stmt.value.args:
                    # 首参是 Ellipsis 表示必填（pydantic 语义），其余位置首参就是默认值
                    first = stmt.value.args[0]
                    has_default = not (isinstance(first, ast.Constant) and first.value is Ellipsis)
                else:
                    has_default = False
            if optional or has_default:
                yield Violation(
                    "G-57", rel, stmt.lineno,
                    f"库存调整 {node.name}.reason 可空或带默认值：delta != 0 的调整必须写明原因，"
                    "「空着的去向由必填决定」（AS-13 invariants 第 3 条）；另两条（DELETE 403、"
                    "/reverse 二次确认）是运行时中间件行为，静态判据不覆盖，另立运行时票",
                    reason="stock_adjustment_reason_optional",
                )

def _detect_g51(rel: str, tree: ast.Module):
    """测试/脚本摘掉账本存储防线触发器，必须在同一函数内装回来。"""
    for func in (n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        disarms = _g51_disarms(func)
        if not disarms:
            continue
        restore_lines, in_finally = _g51_restore_linenos(func)
        for disarm in disarms:
            if in_finally or any(line > disarm.lineno for line in restore_lines):
                continue
            yield Violation(
                "G-51", rel, disarm.lineno,
                "摘除账本存储防线触发器后同一函数内没有装回来："
                "防线安装是幂等的，收尾调 immutable_triggers.run(bind) / "
                "run_immutable_triggers(bind)（或放进 try 的 finally）即可；"
                "只摘不装会让同进程后续用例在没有防线的库上跑（#256）",
                reason="unpaired_defense_disarm",
            )
            break


# ---------- 展示层直调账簿写原语（G-53，routers 射程）----------
# import-linter 的 forbidden 契约只到模块粒度，判不出「同一模块里哪个符号是写原语」。
# finance_integration 把写原语（post_journal/reverse_journal）与编排/读取函数
# （get_or_create_ledger_id/get_existing_ledger_id）放在一起，模块级一刀切会误伤读侧。
# 本判据按**符号**补这一层：
#   - routers 里出现 post_journal / reverse_journal 的调用或 import 即红；
#   - get_or_create_ledger_id / get_existing_ledger_id 等读侧符号不在射程（经
#     services.finance_reads 出口调用，见 .importlinter 的 forbidden-write-primitives 契约说明）；
#   - 写原语定义本体（backend/finance_integration.py）不扫，那是写原语的建法不是用法。
_G53_WRITE_PRIMITIVES = frozenset({"post_journal", "reverse_journal"})


def _detect_g53(rel: str, tree: ast.Module):
    """展示层不得直调账簿写原语：写入必须走命令层（dispatch(Command)）。"""
    for node in ast.walk(tree):
        # from finance_integration import post_journal / reverse_journal
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("finance_integration"):
            for alias in node.names:
                if alias.name in _G53_WRITE_PRIMITIVES:
                    yield Violation(
                        "G-53", rel, node.lineno,
                        f"展示层直接 import 账簿写原语 {alias.name}：写入必须经命令层，"
                        "路由只 dispatch；写原语会让命令层的校验、幂等与审计失效（#271）",
                        reason="router_calls_journal_write_primitive",
                    )
        # post_journal(...) / reverse_journal(...) 调用（含别名/属性形态）
        if isinstance(node, ast.Call):
            callee = node.func
            name = callee.id if isinstance(callee, ast.Name) else (
                callee.attr if isinstance(callee, ast.Attribute) else None)
            if name in _G53_WRITE_PRIMITIVES:
                yield Violation(
                    "G-53", rel, node.lineno,
                    f"展示层直接调用账簿写原语 {name}：写入必须经命令层，路由只 dispatch；"
                    "写原语会让命令层的校验、幂等与审计失效（#271）",
                    reason="router_calls_journal_write_primitive",
                )


PYTHON_DETECTORS = {
    "G-01": _detect_g01,
    "G-02": _detect_g02,
    "G-03": _detect_g03,
    "G-04": _detect_g04,
    "G-05": _detect_g05_python,
    "G-06": _detect_g06,
    "G-10": _detect_g10,
    "G-11": _detect_g11,
    "G-12": _detect_g12,
    "G-13": _detect_g13,
    "G-14": _detect_g14,
    "G-15": _detect_g15,
    "G-16": _detect_g16,
    "G-26": _detect_g26,
    "G-28": _detect_g28,
    "G-29": _detect_g29_py,
    "G-31": _detect_g31,
    "G-32": _detect_g32,
    "G-33": _detect_g33,
    "G-34": _detect_g34,
    "G-35": _detect_g35,
    "G-36": _detect_g36,
    "G-37": _detect_g37,
    "G-38A": _detect_g38a,
    "G-38B": _detect_g38b,
    "G-39": _detect_g39,
    "G-40": _detect_g40,
    "G-41": _detect_g41,
    "G-42": _detect_g42,
    "G-49": _detect_g49,
    "G-50": _detect_g50,
    "G-51": _detect_g51,
    "G-53": _detect_g53,
    "G-52": _detect_g52,
    "G-54": _detect_g54,
    "G-55": _detect_as11,
    "G-56": _detect_as12,
    "G-57": _detect_as13,
    "G-58": _detect_g58,
    "G-59": _detect_g59,
}

JS_DETECTORS = {
    "G-05": _detect_g05_js,
    "G-08": _detect_g08,
    "G-09": _detect_g09,
    "G-18": _detect_g18,
    "G-19": _detect_g19,
    "G-20": _detect_g20,
    "G-21": _detect_g21,
    "G-29": _detect_g29_js,
    "G-33": _detect_g33_js,
    "G-43": _detect_g43_js,
}

# ---------- 规则元数据 ----------


@dataclass(frozen=True)
class RuleMeta:
    rule_id: str
    description: str
    severity: str  # error=阻塞；cleanup=清理期临时允许（见 allowlist）；review=人工


RULE_META_ENTRIES: tuple[RuleMeta, ...] = (
    RuleMeta("G-01", "测试内 print", "error"),
    RuleMeta("G-02", "tests 内 time.sleep", "error"),
    # 一条 G-03 覆盖三种形态（_detect_g03 的三处 yield 全用 "G-03"）：拆分或重复
    # 注册会让 dict 推导静默保留最后一条，报出来的描述与实际判据不一致。
    RuleMeta("G-03", "assert True / 空测试 / 断言位于 If 分支内可能空转（#120 H-5）", "error"),
    RuleMeta("G-04", "try/except: pass / suppress(Exception|BaseException)", "error"),
    RuleMeta("G-05", "skip 无 reason / xfail（pytest + e2e）", "error"),
    RuleMeta("G-06", "非单元测试无显式断言", "error"),
    RuleMeta("G-08", "e2e 固定等待（waitForTimeout/裸 setTimeout/直接赋值别名；test.setTimeout 除外）", "error"),
    RuleMeta("G-09", "前端测试 console.log/debugger", "error"),
    RuleMeta("G-10", "backend `== None` / `!= None`", "error"),
    RuleMeta("G-11", "backend 裸 except:", "error"),
    RuleMeta("G-12", "eval/exec/os.system/shell=True", "error"),
    RuleMeta("G-13", "SQL f-string 拼接", "error"),
    RuleMeta("G-14", "请求处理模块内 print", "error"),
    RuleMeta("G-15", "业务日期取当前时间", "error"),
    RuleMeta("G-16", "金额运算用 float", "error"),
    RuleMeta("G-18", "frontend/src console.log/debugger", "error"),
    RuleMeta("G-19", "frontend/src innerHTML/v-html", "error"),
    RuleMeta("G-20", "frontend/tests/e2e debug-*.spec.js", "error"),
    RuleMeta("G-21", "前端测试 console.log/debug/info/warn/error/trace/assert/table（console 捕获器白名单）", "error"),
    RuleMeta("G-26", "引擎直读账本当前纳税人类型（engine_finance/engine_tax_check）", "error"),
    RuleMeta("G-27", "跨文件测试正文完全相同（抽公共辅助或删除重复用例）", "error"),
    RuleMeta("G-28", "运行期条件跳过（pytest.skip 调用，含别名/from 导入/辅助函数内）", "error"),
    RuleMeta("G-29", "金额/税额推导唯一入口：手写 /(1+税率)、乘除结果 quantize 无 rounding（#118 扩展到任意乘除）、前端推导公式", "error"),
    RuleMeta("G-30", "跨文件同名模块级测试：近似重复高危信号（review 级，须登记 allowlist.REVIEW_ACKNOWLEDGED）", "review"),
    RuleMeta("G-31", "backend 散写科目字面量（含未建账附录科目与历史/退役编号）与科目正则候选集，"
                      "改用 account_codes 命名常量、APPENDIX/LEGACY/RETIRED 登记表或派生 pattern（#128/#230）", "error"),
    RuleMeta("G-32", "backend 散写实体类型字符串与实体正则候选集（值集合从 EntityType 全成员派生），改用 EntityType.X.value/派生 pattern（#129；#164 project_cost_entry；#165 project_issue；#166 project_transfer；2026-11-02 审查补 related_entity_type 关键字参数与字典值形态、move_type/subject_type；#210 扩到来源引用形状：类型与标识成对、标识非空、类型不写字面量，实体/来源字段的 Literal 标注不再豁免）", "error"),
    RuleMeta("G-33", "散写枚举集合抄本：≥2 项且全部来自同一 enums.py 集合的 list/tuple/set、校验正则候选集、前端下拉选项（#139）", "error"),
    RuleMeta("G-34", "合法值提示渲染：details 手拼合法值、消息里写死顿号清单抄本、f-string 内插集合常量（#144）", "error"),
    RuleMeta("G-35", "比较语境写死金额容差：abs(...) 与 Decimal 容差字面量比较，改用 utils.price 三档命名常量（#149）", "error"),
    RuleMeta("G-36", "身份解析绕过：直读 Account.taxpayer_type_l3 或从 taxpayer_type 推导附加税减半，改用 resolve_identity_record / Account.surcharge_halved_l3（#149）；作用域含 mcp_server 与 backend/main.py，展示回显整文件豁免（审查 M7）", "error"),
    RuleMeta("G-37", "政策税率/因子字面量硬写：业务代码写 Decimal 政策值，改读 backend/policy 的 PolicyFact（#149）", "error"),
    RuleMeta("G-38A", "主数据静态价禁读：报表/凭证层读 Product.purchase_price_l3/sale_price_l3/surcharge_stamp，改读实际成本/总账（#149/#150）", "error"),
    RuleMeta("G-38B", "单据合计代替总账：报表/凭证层 Σ(SaleOrder/PurchaseOrder/Expense)，改读 LedgerSnapshot 聚合（#149/#150）", "error"),
    RuleMeta("G-39", "季度/期间公式重算：调用点实现季度序号/季初季末/标签，改用 backend/utils/period.py 唯一实现（#149/#152）", "error"),
    RuleMeta("G-40", "兜底分支：缺值用另一金额真相源字段、推算值、科目常量或读侧报表金额键折 0 顶替，改抛 TRUTH_SOURCE_FIELD_MISSING（#173/#267/#268）", "error"),
    RuleMeta("G-41", "宽容状态码断言：`status_code in (...)` 同时放行成功码与错误码（409 豁免），接口真实结果未知即假绿；钉死单一状态码（#201）", "error"),
    RuleMeta(
        "G-42",
        "层级后缀属性访问存在性：带 _l1~_l4 后缀的属性必须对得上 ORM 映射列"
        "（名字存在性/模型类名限定/同绑定对象钉定三段判据，对照表只用 lineage.mapped_columns()）",
        "error",
    ),
    RuleMeta(
        "G-43",
        "前端抄来源类型映射：对象字面量里以报表族取值（enums.ReportSourceKind，来源概念专用词）"
        "为键，配中文标签或另一个来源类型成员值，即第二份标签/改名真相源；"
        "取值与中文名只随 /api/enums 的 source_ref_types 下发。"
        "只用单据族词作键的映射不判（那些词同时是交易场景/日志对象列等别词表的用词，"
        "#203/#211 两族不并表）；单值出现不判（#234 追加项，标签表收敛本体见 #212）",
        "error",
    ),
    RuleMeta(
        "G-49",
        "借贷定号散写：分录行借贷字段的减号（Python 与 SQL 字符串两个面）只允许出现在"
        "domain/ledger_sign 符号池，SQL 侧改读视图 v_account_move_lines_signed 的 signed_amount；"
        "借贷字段被金额转换 helper（_d/to_decimal）包裹后相减同属本判据——helper 只做类型转换，"
        "定号语义没变，而短名读数让词根与层级后缀都看不见，G-50 又按归属把借贷成对相减让给"
        "G-49，两面都不判就是无人判；abs(借-贷) 的平衡校验与消息串展示、短名变量减法"
        "（公式池范围）、helper 包裹的**非**借贷字段不判",
        "error",
    ),
    RuleMeta(
        "G-50",
        "展示层金额运算两档：①跨字段——两个操作数都顶金额身份（_l1~_l4 层级后缀列、"
        "分词命中 amount/debit/credit/price/cost/tax/balance/rate 登记词根、或被 "
        "to_decimal/_d 金额转换 helper 包裹）；②单侧 + 标量——一个金额操作数乘除数字字面量、"
        "普通名字或属性（amount_l1 * 2、total_price_l1 / 12、amount * factor），把金额派生出"
        "一个新数（加减标量不判，那是同一金额的平移）。派生写在引擎/服务/取数层（恒等式走 "
        "utils/price.py，带号走 domain/ledger_sign 符号池），校验式在函数内标 `# @verifies:` "
        "只豁免减法。日期与 timedelta 运算、纯字面量算术、分页算式、乘除字面量 100 的百分比"
        "换算（rate_l2 * 100 字面量不顶金额身份）、赋值给 diff/delta 的零散减法、借贷字段族"
        "成对相减（G-49 符号池射程）属判据定义不判；零容忍，不设基线与 allowlist",
        "error",
    ),
    RuleMeta(
        "G-51",
        "摘账本防线不成对：测试/脚本里 DROP TRIGGER 打 trg_immutable_*/trg_check_* 时，"
        "同一函数内必须在摘除之后装回来（immutable_triggers.run / run_immutable_triggers / "
        "create_all / init_db，或放进 try 的 finally）；只摘不装会让同进程后续用例在没有"
        "防线的库上跑。防线安装器本体（backend/migrations/）不在射程；函数开头的安装算 "
        "setup 不算 restore；模块级摘除不判（无函数作用域可配对）（#256）",
        "error",
    ),
    RuleMeta(
        "G-53",
        "展示层直调账簿写原语：backend/routers/** 出现 post_journal / reverse_journal 的"
        "import 或调用即红（写入必须经命令层，路由只 dispatch）；get_or_create_ledger_id /"
        "get_existing_ledger_id 等读侧符号不在射程，读侧经 services.finance_reads 出口。"
        "写原语定义本体（backend/finance_integration.py）不扫。import-linter 的 forbidden "
        "契约只到模块粒度，本判据补符号级那一层（#271）",
        "error",
    ),
    RuleMeta(
        "G-52",
        "测试模块导入期写库/绑会话工厂：模块顶层（第 0 列，函数与类体外）出现"
        "SessionLocal()/sessionmaker()/get_engine()、init_db()/ensure_workspace()/建账调用，"
        "或 from database import SessionLocal 后在模块作用域直接用它，一律拦截——导入期"
        "建库与同进程其它层的类级整表重建错位，表现为单跑绿、合跑红。搬进夹具或改"
        "调用时解析（database.SessionLocal()）；conftest 的独立临时 engine 工装与函数体内"
        "建账属判据定义不判，conftest 里的导入期建库走显式缺口登记（查得回源文件才放行）（#257）",
        "error",
    ),
    RuleMeta(
        "G-54",
        "金额缺省取 0：0 是金额值不是空值（§2.9「空不是 0」），缺金额写 0 等于宣称「这笔钱没发生」。"
        "五种落点各带 reason：.get(<金额键>, 0) 记 money_key_zero_default、obj.<金额字段> or 0 记 "
        "money_field_or_zero、三元 else 落 0 记 money_ternary_else_zero、函数默认参数 金额=0 记 "
        "money_default_parameter、Column(default=Decimal(零)/0) 记 column_default_zero。"
        "判据定义不判：落向另一个金额真相源字段（§2.9 入参回退）、布尔真相源（由 G-40 布尔档管）、"
        "聚合初值 sum(..., Decimal(零)) 是求和的真实 0。存量按 A/B/C 三档定性，A 档"
        "（单笔业务事实被猜成 0）逐条改造另票推进（#245）",
        "error",
    ),
    RuleMeta(
        "G-55",
        "AS-11 退货成本溯源：退货处理路径（ReturnSaleOrderHandler/ReturnPurchaseOrderHandler 所在模块）"
        "内不得用 Inventory.average_cost_l4 或 original.unit_cost 顶替原 StockMove 的历史成本快照；"
        "正确形状是原 StockMove.total_cost_l2 / quantity × 退货数量（#279）",
        "error",
    ),
    RuleMeta(
        "G-56",
        "AS-12 报税数据源单一：申报路径（calculate_vat/compute_vat_declaration_facts 所在模块）内不得用"
        "硬编码税率字面量 Decimal(0.x) 参与乘法算税额（改读 policy 的 PolicyFact 或 "
        "InvoiceItem.tax_rate_l1），也不得直读 Account.taxpayer_type_l3 当前快照（身份按业务日期"
        "经 TaxpayerTypeHistory / resolve_identity_record 解析）（#279）",
        "error",
    ),
    RuleMeta(
        "G-57",
        "AS-13 库存调整原因必填：库存调整 schema/命令类的 reason 不得 Optional、不得带默认值"
        "（delta != 0 时 reason 必填）。AS-13 另两条（已过账 DELETE 被 403 拦、/reverse 受二次确认）"
        "是运行时中间件行为，静态判据不覆盖，显式登记另立运行时票（#279）",
        "error",
    ),
    RuleMeta(
        "G-58",
        "quantize() 必须显式指定 rounding：不写就走 Python 默认的 ROUND_HALF_EVEN，与金额池 "
        "backend/utils/price.py 的 ROUND_HALF_UP 形成两套舍入，0.005 边界上分位会漂。"
        "金额类改走 price 的具名入口（ROUND_HALF_UP），数量/比率类显式写出自己的 rounding；"
        "留空吃默认一律拦。零容忍，不设基线、不设 allowlist（#259 阶段2）",
        "error",
    ),
    RuleMeta(
        "G-59",
        "报表生产路径不得出现已删除的 legacy 生成器与回退构造："
        "generate_balance_sheet / generate_income_statement / generate_cash_flow_statement / "
        "ESCAPE_HATCH / OPENING_FALLBACK / SUBACCOUNT_FALLBACK。报表只走 "
        "services.report_statements 的 DSL 读入口（#404/#414）",
        "error",
    ),
)


def _index_rule_meta(entries: tuple[RuleMeta, ...]) -> dict[str, RuleMeta]:
    """按 rule_id 索引规则元数据；重复注册立刻报错。

    `{meta.rule_id: meta for meta in (...)}` 会把后写的同 ID 静默覆盖前一条，
    护栏报出来的描述与检测器实际判据脱节，且 dict 建好后再查唯一性永远为真
    （键已折叠），所以唯一性必须在索引前、在这一步拦住。
    """
    index: dict[str, RuleMeta] = {}
    counts: dict[str, int] = {}
    for meta in entries:
        counts[meta.rule_id] = counts.get(meta.rule_id, 0) + 1
    duplicated = sorted(rule_id for rule_id, count in counts.items() if count > 1)
    if duplicated:
        raise ValueError(f"RULE_META_ENTRIES 规则 ID 重复注册（dict 会静默覆盖描述）：{duplicated}")
    for meta in entries:
        index[meta.rule_id] = meta
    return index


RULE_META = _index_rule_meta(RULE_META_ENTRIES)

ALL_RULE_IDS = frozenset(RULE_META)

# ---------- 扫描范围 ----------


@dataclass(frozen=True)
class FileScope:
    """(根目录, glob 模式) 列表 + 排除前缀（相对仓库根，POSIX 斜杠）。"""

    includes: tuple[tuple[str, str], ...]
    excludes: tuple[str, ...] = ()


SCOPES = {
    # tests/fixtures 是测试数据生成脚本（CLI 输出 base64），不是测试用例。
    "python_tests": FileScope(
        includes=(("tests", "**/*.py"),),
        excludes=("tests/fixtures/",),
    ),
    # G-51 摘防线不成对：射程 = 测试与仓内脚本（防线安装器本体在 backend/migrations/，
    # 那是防线的建法不是摘法，不扫）。
    "python_ledger_defense": FileScope(
        includes=(("tests", "**/*.py"), ("scripts", "**/*.py")),
        excludes=("tests/fixtures/", "scripts/ARCHIVE/"),
    ),
    # AS-11/AS-12/AS-13 静态判据（#279）：退货/申报路径按形状识别（模块里出现过声明层的
    # 入口函数名即算该路径），射程 = 现役生产码；运行时拦截（DELETE 403、/reverse 二次确认）
    # 静态判不了，显式登记不覆盖，另立运行时票。
    # G-58 quantize 必须写 rounding（#259 阶段2）：射程 = 现役生产码 + MCP；排除
    # migrations/scripts/ARCHIVE 与金额池本体（池子自己就是 ROUND_HALF_UP 的声明处）。
    "python_quantize_rounding": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
                  "backend/utils/price.py"),
    ),
    "python_rule_declarations": FileScope(
        includes=(("backend", "**/*.py"),),
        excludes=("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/"),
    ),
    # G-54 金额缺省取 0（#394 接入）：射程 = **写路径**（进凭证/进申报的代码）。
    #
    # 为什么只扫写路径而不是 backend/**：判据的实质风险是「0 进账本/进申报表」。
    # 读路径（models 列默认、rules 校验函数、routers 展示、accounting_guide 知识库）
    # 取 0 的后果是「漏报/展示偏差」，不产生错账，且存量 117 处属 #250 口径，
    # 一次接入会让门禁红一片（等于用基线吞红）。分两步走：先守住写路径，
    # 读路径按 #250 逐步烧完后另行接入。
    #
    # 写路径判据能自动识别两类合法形态（政策判定三元、被后续显式拒绝兜住），
    # 其余刻意写法走 _G54_SANCTIONS 登记（棘轮 2 条，只降不升）。
    "python_money_zero_default": FileScope(
        includes=(
            ("backend", "engine_journal.py"),
            ("backend", "engine_finance.py"),
            ("backend", "engine_fixed_asset.py"),
            ("backend", "engine_intangible_asset.py"),
            ("backend", "engine_ledger.py"),
            ("backend", "finance_orchestrator.py"),
            ("backend/commands", "**/*.py"),
            ("backend/policy", "**/*.py"),
            ("mcp_server", "tools.py"),
        ),
        excludes=(),
    ),
    # G-52 测试导入期写库：射程 = 测试目录 + 测试工装包（conftest 与 test_support 都要判——
    # conftest 里的导入期建库同样是顺序耦合的来源，整文件跳过等于给自己开一张免检牌；
    # test_support 是各层共用的工装，它若在导入期写库，被它 import 的层全都继承这个错位）。
    "python_test_isolation": FileScope(
        includes=(("tests", "**/*.py"), ("test_support", "**/*.py")),
        excludes=("tests/fixtures/",),
    ),
    # G-06 只覆盖非单元测试；单元测试的断言由 tests/unit/test_test_spec_guard.py 负责。
    "python_tests_non_unit": FileScope(
        includes=(("tests", "**/*.py"),),
        excludes=("tests/unit/",),
    ),
    "python_backend": FileScope(
        includes=(("backend", "**/*.py"),),
        excludes=("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/"),
    ),
    # G-15 排除 policy/：政策评估的默认参考日不写入业务单据，历史期间由调用方显式传
    # ref_date；该目录内的 date.today() 是纯计算默认值，不是业务记录日期。
    "python_business_date": FileScope(
        includes=(("backend", "**/*.py"),),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/policy/",
        ),
    ),
    # G-16 只覆盖金额计算与报表聚合模块；其他位置的 float() 多为 JSON 序列化。
    # #149 扩到 routers：端点层同样有金额运算，扩前探针基线为 0。
    "python_money": FileScope(
        includes=(
            ("backend/crud/finance", "**/*.py"),
            ("backend/reports", "**/*.py"),
            ("backend/crud", "reports.py"),
            ("backend/routers", "**/*.py"),
            ("backend", "accounting_engine.py"),
            ("backend", "cost_engine.py"),
        ),
    ),
    "python_handlers": FileScope(
        includes=(
            ("backend/routers", "**/*.py"),
            ("backend/commands", "**/*.py"),
            ("backend/crud", "**/*.py"),
            ("backend/services", "**/*.py"),
            ("backend", "engine_*.py"),
        ),
        excludes=("backend/scripts/",),
    ),
    # G-26 只盯身份解析的引擎入口；policy/entity_profile 与解析器是合法读取位置。
    "python_identity_engines": FileScope(
        includes=(("backend", "engine_finance.py"), ("backend", "engine_tax_check.py")),
    ),
    "js_e2e": FileScope(includes=(("frontend/tests/e2e", "**/*.spec.js"),)),
    # G-29 只拦真相源之外的推导副本；utils/price.py 是唯一合法实现处。
    "python_price_derivation": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/ARCHIVE/", "backend/scripts/DANGEROUS/",
            "backend/ARCHIVE/", "backend/utils/price.py",
        ),
    ),
    # G-31 拦散写科目字面量；account_codes.py 是真相源本体（常量定义处）。
    # #149：mcp_server 与 backend/scripts（除 ARCHIVE/DANGEROUS）同属生产码。
    "python_account_codes": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/ARCHIVE/", "backend/scripts/DANGEROUS/",
            "backend/ARCHIVE/", "backend/account_codes.py",
        ),
    ),
    # G-32 拦散写实体类型字符串（值集合从 EntityType 全成员派生）；operation_result.py 是真相源本体；
    # account_codes.py 的账户类型分类（asset/expense/income…）与实体键在 "expense"
    # 上同名但属另一命名空间，一并排除。
    "python_entity_types": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/operation_result.py", "backend/account_codes.py",
        ),
    ),
    # G-33 拦枚举集合抄本；enums.py 是真相源本体。mcp_server 的入参模板同样
    # 是抄本高发区（#139 实测 tools.py 11 处），与 backend 共用一个 Python 范围。
    "python_enum_copies": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/ARCHIVE/", "backend/scripts/DANGEROUS/",
            "backend/ARCHIVE/", "backend/enums.py",
        ),
    ),
    # G-34 只管面向用户的错误消息怎么渲染合法值；errors.py 是模板注册处本身，
    # migrations/scripts/ARCHIVE 属历史与工具脚本，不进现役消息口径。
    "python_user_messages": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/errors.py",
        ),
    ),
    # G-40 拦兜底分支；utils/price.py 是口径11 行税额兜底的唯一实现本体（特许位置，
    # 另一处特许盘盈估价现有判据碰不到，见 _detect_g40 注释）。
    "python_no_fallback": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/utils/price.py",
        ),
    ),
    # G-59 报表 legacy/回退构造（#404/#414）：射程覆盖生产后端、MCP 与仓库根 scripts；
    # ARCHIVE 与迁移脚本按既有口径排除。
    "python_report_production": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py"), ("scripts", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/ARCHIVE/", "backend/ARCHIVE/",
            "mcp_server/ARCHIVE/", "scripts/ARCHIVE/",
        ),
    ),
    # G-35 容差字面量：政策目录与容差真相源本体不扫。
    "python_tolerance_literals": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/policy/", "backend/utils/price.py",
        ),
    ),
    # G-36 身份直读：只扫生产代码的读方；解析器/政策/展示层由检测器白名单豁免。
    # 审查 M7：mcp_server 同为生产码（tools.py 曾以直读身份定申报期频率），
    # backend/main.py 端点回显一并纳入：这两处都是生产码的业务读方，漏扫即成作用域盲区。
    # main.py 与 mcp_server 展示文件（account_context/prompts）的回显读由
    # _G36_PRIVILEGED_PREFIXES 整文件豁免，tools.py 的业务读方仍可拦。
    "python_identity_reads": FileScope(
        includes=(
            ("backend/routers", "**/*.py"),
            ("backend/services", "**/*.py"),
            ("backend/crud", "**/*.py"),
            ("backend/commands", "**/*.py"),
            ("backend", "main.py"),
            ("backend", "engine_*.py"),
            ("mcp_server", "**/*.py"),
        ),
        excludes=("backend/scripts/",),
    ),
    # G-37 政策数值字面量：政策本体与精度真相源不扫。
    "python_policy_literals": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/policy/", "backend/utils/price.py", "backend/domain/money.py",
            "backend/services/report_contract.py",
        ),
    ),
    # G-38A 静态价读方身份：models 列定义与金额推导本体不扫。
    "python_static_price_reads": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/models.py", "backend/utils/price.py",
        ),
    ),
    # G-38B 单据合计读方身份：只扫申报口径取数层（#150 v2 §6）。
    "python_statement_readers": FileScope(
        includes=(
            ("backend/reports", "**/*.py"),
            ("backend/crud/finance", "**/*.py"),
            ("backend/services", "report_*.py"),
            ("backend", "engine_journal.py"),
            ("backend", "engine_income_tax.py"),
            ("backend", "accounting_engine.py"),
            ("backend", "engine_ledger.py"),
        ),
        excludes=("backend/ARCHIVE/",),
    ),
    # G-39 期间公式：period 真相源本体不扫。
    "python_period_formulas": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=(
            "backend/migrations/", "backend/scripts/", "backend/ARCHIVE/",
            "backend/utils/period.py",
        ),
    ),
    # G-42 层级后缀属性访问：只看现役生产码；migrations/scripts/ARCHIVE 不是现役
    # 生产码，与其它 backend 范围的排除口径一致。
    "python_attr_columns": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/"),
    ),
    # G-49 借贷定号散写：migrations 要扫——带号视图与按科目取余额的 SQL 就在这一层，
    # 漂移最容易从那里长出来；只排除 scripts/ARCHIVE 两处非现役码。
    "python_ledger_sign": FileScope(
        includes=(("backend", "**/*.py"), ("mcp_server", "**/*.py")),
        excludes=("backend/scripts/", "backend/ARCHIVE/"),
    ),
    # G-50 展示层跨字段金额运算：射程 = 路由装配层。公式池收编后派生与校验都在
    # 引擎/服务/取数层落位，路由只装配；这一层重写金额乘除/减法即漂移。服务/取数层
    # （services、reports、crud/finance、mcp_server）里的运算属收编去处与扩面候选，
    # 扩面另立票处理，不在本判据射程。
    "python_display_reads": FileScope(
        includes=(("backend/routers", "**/*.py"),),
    ),
    # G-53 展示层直调写原语：射程同 G-50（路由装配层）。写原语定义本体不扫——
    # 那是写原语的建法，不是用法；读侧经 services.finance_reads 出口后不在此范围。
    "python_router_write_primitives": FileScope(
        includes=(("backend/routers", "**/*.py"),),
    ),
    "js_frontend_tests": FileScope(
        includes=(("frontend/tests", "**/*.js"),),
        excludes=("frontend/tests/e2e/qiaoyou-",),
    ),
    "js_src": FileScope(
        includes=(
            ("frontend/src", "**/*.js"),
            ("frontend/src", "**/*.ts"),
            ("frontend/src", "**/*.jsx"),
            ("frontend/src", "**/*.tsx"),
            ("frontend/src", "**/*.vue"),
        ),
    ),
}

# 每个范围跑哪些规则（Python 范围用 PYTHON_DETECTORS，JS 范围用 JS_DETECTORS）
SCOPED_RULES = {
    "python_tests": ("G-01", "G-02", "G-03", "G-04", "G-05", "G-28", "G-41"),
    # AS-11/AS-12/AS-13 静态判据（#279）：射程 = 现役生产码（退货与申报路径按形状识别，
    # 不手写文件清单）。存量已实测清零（AS-11/AS-12 形状 0 处；AS-13 的 2 处 reason 可空已同轮改必填）。
    "python_rule_declarations": ("G-55", "G-56", "G-57"),
    "python_quantize_rounding": ("G-58",),
    "python_ledger_defense": ("G-51",),
    "python_test_isolation": ("G-52",),
    "python_tests_non_unit": ("G-06",),
    "python_backend": ("G-10", "G-11", "G-12", "G-13"),
    "python_business_date": ("G-15",),
    "python_money": ("G-16",),
    "python_handlers": ("G-14",),
    "python_identity_engines": ("G-26",),
    "python_price_derivation": ("G-29",),
    "python_account_codes": ("G-31",),
    "python_entity_types": ("G-32",),
    "python_enum_copies": ("G-33",),
    "python_user_messages": ("G-34",),
    "python_no_fallback": ("G-40",),
    "python_report_production": ("G-59",),
    # G-54 金额零默认（#394 接入）：判据自动识别「政策判定三元」与「被后续显式拒绝
    # 兜住」两类合法形态；其余刻意写法走 _G54_SANCTIONS 登记（棘轮 2 条，只降不升）。
    # A 档（写路径单笔事实被猜 0）已在 #394 全部改造清零。
    "python_money_zero_default": ("G-54",),
    "python_tolerance_literals": ("G-35",),
    "python_identity_reads": ("G-36",),
    "python_policy_literals": ("G-37",),
    "python_static_price_reads": ("G-38A",),
    "python_statement_readers": ("G-38B",),
    "python_period_formulas": ("G-39",),
    "python_attr_columns": ("G-42",),
    "python_ledger_sign": ("G-49",),
    "python_display_reads": ("G-50",),
    "python_router_write_primitives": ("G-53",),
    "js_e2e": ("G-05", "G-08", "G-20"),
    "js_frontend_tests": ("G-09", "G-21"),
    "js_src": ("G-18", "G-19", "G-29", "G-33", "G-43"),
}


def iter_scope_files(repo_root: Path, scope: FileScope):
    """按范围枚举 (相对路径, 文本内容)；相对路径用 POSIX 斜杠。"""
    seen: set[str] = set()
    for root_rel, pattern in scope.includes:
        root = repo_root / root_rel
        if not root.is_dir():
            continue
        for path in sorted(root.glob(pattern)):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_root).as_posix()
            if rel in seen or any(rel.startswith(prefix) for prefix in scope.excludes):
                continue
            seen.add(rel)
            try:
                yield rel, path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue


@lru_cache(maxsize=None)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """把 FileScope 的 glob 转成正则（`**/` 可匹配零层目录），用于按路径判断范围。

    暂存模式只有索引内容、不能依赖工作区枚举，必须用路径独立判定范围；
    转换规则与 pathlib.glob 的常用语义对齐，并由测试用真实文件枚举校验。
    """
    parts: list[str] = ["^"]
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index:index + 2] == "**":
                if pattern[index + 2:index + 3] == "/":
                    parts.append("(?:.*/)?")
                    index += 3
                    continue
                parts.append(".*")
                index += 2
                continue
            parts.append("[^/]*")
            index += 1
        elif char == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(char))
            index += 1
    parts.append("$")
    return re.compile("".join(parts))


def scope_matches(rel: str, scope: FileScope) -> bool:
    """路径是否属于该范围（不读文件，供暂存模式与测试使用）。"""
    if any(rel.startswith(prefix) for prefix in scope.excludes):
        return False
    return any(
        _glob_regex(f"{root_rel.rstrip('/')}/{pattern}").match(rel)
        for root_rel, pattern in scope.includes
    )


def is_scoped_path(rel: str) -> bool:
    return any(scope_matches(rel, scope) for scope in SCOPES.values())


# ---------- 扫描入口 ----------


class GuardDetectorError(RuntimeError):
    """护栏检测器自身崩溃（护栏缺陷，不是业务违规）。

    全树扫描时裸 AttributeError 不带文件与规则，定位成本极高，因此这里只补定位
    信息（规则 ID + 相对路径）后原样上抛，绝不吞成「0 违规」——静默兜底正是
    G-40 / 开发规范 AP-7.3 要拦的形态；崩栈本身必须让 pytest 与 pre-commit 变红。
    """


def scan_python_source(rel: str, source: str, rule_ids) -> list[Violation]:
    tree = ast.parse(source)
    problems: list[Violation] = []
    for rule_id in rule_ids:
        try:
            detector = PYTHON_DETECTORS[rule_id]
            # 声明第三个参数的检测器需要源文本：G-50 的 `# @verifies:` 是注释，
            # AST 不保留注释，必须按源文本行号映射回函数体。
            args = (rel, tree, source) if detector.__code__.co_argcount == 3 else (rel, tree)
            # list() 显式消费生成器：检测器在 yield 中途崩溃同样要被抓到
            problems.extend(list(detector(*args)))
        except GuardDetectorError:
            raise
        except Exception as error:  # noqa: BLE001 - 崩溃必须上抛，只补规则与文件定位
            raise GuardDetectorError(
                f"护栏检测器 {rule_id} 在 {rel} 上崩溃（护栏自身缺陷，请修检测器，"
                f"不要豁免或吞异常）：{type(error).__name__}: {error}"
            ) from error
    return problems


def scan_javascript_source(rel: str, source: str, rule_ids) -> list[Violation]:
    problems: list[Violation] = []
    for rule_id in rule_ids:
        problems.extend(JS_DETECTORS[rule_id](rel, source))
    return problems


def scan_sources(sources) -> list[Violation]:
    """对调用方提供的 (相对路径, 源码) 跑规则；用于暂存区内容扫描。

    范围按路径独立判定（scope_matches），不依赖工作区文件是否存在。
    """
    problems: list[Violation] = []
    source_list = list(sources)
    for scope_name, rule_ids in SCOPED_RULES.items():
        scope = SCOPES[scope_name]
        is_python = scope_name.startswith("python_")
        for rel, source in source_list:
            if not scope_matches(rel, scope):
                continue
            if is_python:
                problems.extend(scan_python_source(rel, source, rule_ids))
            else:
                problems.extend(scan_javascript_source(rel, source, rule_ids))
    test_scope = SCOPES["python_tests"]
    entries = []
    for rel, source in source_list:
        if scope_matches(rel, test_scope):
            entries.extend(_test_body_entries(rel, source))
    problems.extend(_duplicate_body_violations(entries))
    name_entries = []
    for rel, source in source_list:
        if scope_matches(rel, test_scope):
            name_entries.extend(_test_name_entries(rel, source))
    problems.extend(_duplicate_name_violations(name_entries))
    return problems


def scan_repo(repo_root: Path) -> list[Violation]:
    """对真实目录跑全部已落地规则；返回未过滤的违规列表。"""
    problems: list[Violation] = []
    for scope_name, rule_ids in SCOPED_RULES.items():
        scope = SCOPES[scope_name]
        is_python = scope_name.startswith("python_")
        for rel, source in iter_scope_files(repo_root, scope):
            if is_python:
                problems.extend(scan_python_source(rel, source, rule_ids))
            else:
                problems.extend(scan_javascript_source(rel, source, rule_ids))
    entries = []
    for rel, source in iter_scope_files(repo_root, SCOPES["python_tests"]):
        entries.extend(_test_body_entries(rel, source))
    problems.extend(_duplicate_body_violations(entries))
    name_entries = []
    for rel, source in iter_scope_files(repo_root, SCOPES["python_tests"]):
        name_entries.extend(_test_name_entries(rel, source))
    problems.extend(_duplicate_name_violations(name_entries))
    return problems
