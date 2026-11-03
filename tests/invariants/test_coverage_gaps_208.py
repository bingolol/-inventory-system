"""血缘声明覆盖率与显式缺口清单的门禁（#208）

票面要的不是「绿灯暗示完整」，而是「没声明这件事有一个能对话的位置」。这里钉四件事：

1. 归零口径 = **未声明列为 0，或每一列都在缺口清单里有结论**
   （backend/lineage/coverage_gaps.py）。把列从清单里删掉不是豁免，是红。
2. #208 收尾态：清单只剩最终结论（退出档）——「待补」是分片执行的工作档位，
   必须清零；带层级列的未声明集合要与清单里的退出档行**一一对应**，
   多一个未声明列是漏网，多一行退出结论是空转。
3. 清单自身不变量：结论只许三档、列名必须在 ORM 映射里查得到、不重复、理由与
   判据来源非空、已经进血缘的列不许还占着一行。
4. 注释层级前缀全覆盖：列引用形式的声明在 import 期要求注释带与后缀同层级的
   `[L?-...]` 前缀（registry.validate_column）。缺前缀的列平时不报错，等谁去补
   声明就在那个会话的 import 上炸——#208 上一个执行会话正是这么挂的两个 Turn。
   前缀覆盖做成常驻判据，地基缺什么不再靠下一片撞出来。

取数口径只有一份：backend/truth_source_scanner.py 的 declaration_coverage()。
本文件不复制判据语义，只接线，并配破坏自检。

运行：pytest tests/invariants/test_coverage_gaps_208.py -v
"""
import pytest

import truth_source_scanner as scanner


@pytest.fixture(scope="module")
def coverage():
    """整模块跑一次仓内取数入口。"""
    return scanner.declaration_coverage()


@pytest.fixture(scope="module")
def gaps():
    from lineage import gap_rows

    return gap_rows()


@pytest.fixture(scope="module")
def declared_paths(coverage):
    """带层级后缀且已进血缘声明的列（人群减去未声明，不另开一条取数路径）。"""
    from lineage import mapped_columns, suffix_tier

    tiered = {f"{model}.{field}" for model, columns in mapped_columns().items()
              for field in columns if suffix_tier(field)}
    return tiered - set(coverage["undeclared"])


def test_带后缀列人群非空防空映射永真(coverage):
    """人群为 0 时「每个未声明列都有结论」恒真：先钉住被判对象本身存在"""
    assert coverage["total"] >= 150, (
        f"带层级后缀的列只有 {coverage['total']} 个：模型层没导入成功，"
        f"覆盖率判据形同失效")
    assert not coverage["load_failures"], f"声明模块导入失败: {coverage['load_failures']}"


def test_分层计数与合计自洽(coverage):
    """每层 total = declared + undeclared，四层求和 = 合计；渲染与计数只有一份真相"""
    for tier, counts in coverage["by_tier"].items():
        assert counts["total"] == counts["declared"] + counts["undeclared"], tier
        assert counts["undeclared"] >= counts["zero_reference"], tier
    assert sum(c["total"] for c in coverage["by_tier"].values()) == coverage["total"]
    assert sum(c["declared"] for c in coverage["by_tier"].values()) == coverage["declared"]
    assert (sum(c["undeclared"] for c in coverage["by_tier"].values())
            == coverage["undeclared_count"] == len(coverage["undeclared"]))


def test_取数可重跑且数字稳定(coverage):
    """主会话作废的那两个临时脚本可以错得不一样；仓内入口两次必须一模一样"""
    again = scanner.declaration_coverage()
    assert again["total"] == coverage["total"]
    assert again["declared"] == coverage["declared"]
    assert again["undeclared"] == coverage["undeclared"]
    assert again["zero_reference"] == coverage["zero_reference"]


def test_未声明列全部有结论(coverage, gaps):
    """票面归零口径：未声明==0 或已有结论；清单里没这行等于静默豁免"""
    from lineage import uncovered

    missing = uncovered(coverage["undeclared"])
    assert not missing, "这些带层级列既没声明也不在缺口清单里:\n" + "\n".join(missing)


def _pending_columns():
    from lineage import CONCLUSION_PENDING, gap_rows

    return [r.column for r in gap_rows() if r.conclusion == CONCLUSION_PENDING]


def test_缺口清单待补档清零():
    """#208 收尾态：清单只留退出档。待补是分片执行的工作档位，
    挂着它等于给「以后再补」开无期限的白条——新列要么当场声明要么退出"""
    assert _pending_columns() == [], (
        "缺口清单还有「待补」行，#208 已收尾，未声明列必须当场声明或以退出档收编:\n"
        + "\n".join(_pending_columns()))


def test_未声明列与退出档清单一一对应(coverage):
    """归零断言的最终形态：带层级列的未声明集合 == 清单里退出档的行集合。

    只查退出档的单向「未声明都有结论」会放过两类漂移：清单退出档多记了
    已声明列之外的空转行（说明结论与代码脱节），或未声明列靠着某条不再
    对得上的旧结论蒙混。两边精确相等才叫收尾。
    """
    from lineage import CONCLUSION_PENDING, gap_rows, mapped_columns, suffix_tier

    tiered = {f"{model}.{field}" for model, columns in mapped_columns().items()
              for field in columns if suffix_tier(field)}
    exit_rows = {r.column for r in gap_rows()
                 if r.conclusion != CONCLUSION_PENDING
                 and suffix_tier(r.column.split(".", 1)[1]) in {"L1", "L2", "L3", "L4"}}
    undeclared = set(coverage["undeclared"])
    assert undeclared == exit_rows, (
        "未声明列与缺口清单退出档不一致:\n"
        f"  未声明但清单没有退出结论: {sorted(undeclared - exit_rows)}\n"
        f"  清单有退出结论但已不在未声明集合: {sorted(exit_rows - undeclared)}")


def test_清单结论档只有三种(gaps):
    from lineage import CONCLUSIONS

    illegal = [(r.column, r.conclusion) for r in gaps if r.conclusion not in CONCLUSIONS]
    assert not illegal, f"缺口清单出现未登记的结论档: {illegal}"


def test_清单列名都能在ORM查到(gaps):
    from lineage import mapped_columns

    orm = {f"{model}.{field}" for model, columns in mapped_columns().items() for field in columns}
    ghost = [r.column for r in gaps if r.column not in orm]
    assert not ghost, f"缺口清单指向 ORM 里不存在的列: {ghost}"


def test_清单不重复且理由与判据来源都非空(gaps):
    seen = set()
    duplicated = [r.column for r in gaps if r.column in seen or seen.add(r.column)]
    assert not duplicated, f"同一列在缺口清单里有多条结论: {duplicated}"
    thin = [(r.column, "理由" if not r.reason.strip() else "判据来源") for r in gaps
            if not r.reason.strip() or not r.evidence.strip()]
    assert not thin, f"空串按未填处理，退出档必须给理由: {thin}"


def test_已进血缘的列不得再占缺口清单(gaps, declared_paths):
    """补完声明就删那一行：挂着「待补」却已有声明，或挂着「退出」却已被声明，都是两真相"""
    stale = [r.column for r in gaps if r.column in declared_paths]
    assert not stale, f"这些列已有血缘声明却还在缺口清单里占位: {stale}"


def test_清单行数下限防空清单永真(gaps):
    from lineage import MIN_GAP_ROWS

    assert len(gaps) >= MIN_GAP_ROWS, (
        f"缺口清单只剩 {len(gaps)} 行（下限 {MIN_GAP_ROWS}）：清单被清空的话，"
        f"「每个未声明列都有结论」在零行上也成立")


def test_注释层级前缀全覆盖():
    """带后缀列的注释前缀：缺失 0、与后缀冲突 0（声明的门票先补齐）"""
    prefixes = scanner.comment_prefix_coverage()
    assert prefixes["total"] >= 150, f"带后缀列人群异常: {prefixes['total']}"
    assert not prefixes["missing"], (
        "这些列缺 [L?-...] 注释前缀，谁补声明谁在 import 期被 TS07 拦:\n"
        + "\n".join(prefixes["missing"]))
    assert not prefixes["conflicting"], (
        "注释前缀与字段名后缀冲突（TS07 常驻判据）:\n" + "\n".join(prefixes["conflicting"]))


def _load_draw_lineage():
    """scripts/draw_lineage.py 不在包里，按文件路径加载"""
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "draw_lineage.py"
    spec = importlib.util.spec_from_file_location("draw_lineage_208", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Test出图工具同源:
    """票面要求门禁与出图工具共同读取缺口清单：draw_lineage 的缺口视图
    必须与 lineage.gap_rows() 逐条一致，不能另起一份。"""

    def test_缺口视图与清单同源(self):
        module = _load_draw_lineage()
        from lineage import gap_rows

        assert [(a["column"], a["conclusion"]) for a in module.gap_annotations()] == [
            (r.column, r.conclusion) for r in gap_rows()], (
            "出图工具的缺口视图与缺口清单不一致——两处读取必须同源")

    def test_mermaid渲染缺口节点(self):
        from types import SimpleNamespace

        module = _load_draw_lineage()
        from lineage import gap_rows

        mermaid = module.generate_mermaid(SimpleNamespace(writes=[], reads=[]))
        assert 'subgraph Gaps ["血缘缺口（未声明，带结论）"]' in mermaid
        for row in gap_rows():
            assert module.safe_id("gap_" + row.column) in mermaid, (
                f"缺口行 {row.column} 没有渲染成图节点")

    def test_json带缺口计数(self):
        from types import SimpleNamespace

        module = _load_draw_lineage()
        data = module.generate_json(SimpleNamespace(
            writes=[], reads=[],
            all_written_fields=set, all_read_fields=set))
        assert data["stats"]["gap_rows"] == len(data["gaps"]) > 0
        assert "待补" not in data["stats"]["gap_by_conclusion"], (
            "收尾后的清单不该再有「待补」档进图")


class Test破坏自检:
    """接线有效性：清单少一行、档写错、前缀被抹，上面的断言必须真的红。"""

    def test_清单没这一行覆盖断言就红(self, coverage):
        """负样例：uncovered() 恒返回空的话，「每个未声明列都有结论」会永久成立"""
        from lineage import uncovered

        assert uncovered(coverage["undeclared"]) == [], "现状前提：未声明列都已有结论"
        ghost = "ProbeModel.amount_l2"
        assert uncovered([ghost]) == [ghost], "覆盖判据没上膛：清单里没有这一行仍报无缺口"

    def test_待补档判据真的抓得住(self, monkeypatch):
        """负样例：有人把「待补」行塞回清单时，清零断言必须红而不是静默放过"""
        from lineage import CONCLUSION_PENDING, GapRow
        import lineage.coverage_gaps as gaps_module

        assert _pending_columns() == [], "现状前提：清单无待补行"
        monkeypatch.setattr(gaps_module, "GAP_ROWS", (
            GapRow("ProbeModel.amount_l2", CONCLUSION_PENDING, "测试用理由", "测试用判据"),))
        assert _pending_columns() == ["ProbeModel.amount_l2"], (
            "待补清零判据没上膛：塞回待补行仍报无待补")

    def test_非法结论档被合法档集合排除(self):
        from lineage import CONCLUSIONS, GapRow

        probe = GapRow("StockMove.quantity_l1", "豁免", "测试用理由", "测试用判据")
        assert probe.conclusion not in CONCLUSIONS, (
            "第四档（如「豁免」）能混进清单，三档约束形同失效")

    def test_前缀判据真的抓得住缺前缀(self, monkeypatch):
        """负样例：没有这条，comment_prefix_coverage() 退化成恒真也会全绿"""
        assert scanner.comment_prefix_coverage()["missing"] == [], "本用例前提：现状全有前缀"

        class _Col:
            def __init__(self, comment):
                self.comment = comment

        def fake_mapped():
            return {"ProbeModel": {"amount_l2": _Col(None),
                                   "kept_l1": _Col("[L1-外部] 有前缀"),
                                   "wrong_l3": _Col("[L2-计算] 前缀与后缀冲突")}}

        monkeypatch.setattr("lineage.mapped_columns", fake_mapped)
        result = scanner.comment_prefix_coverage()
        assert result["total"] == 3, result
        assert result["missing"] == ["ProbeModel.amount_l2"], result
        assert result["conflicting"] == ["ProbeModel.wrong_l3"], result
