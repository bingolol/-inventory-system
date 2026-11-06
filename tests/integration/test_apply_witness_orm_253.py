"""AP-29 射程：ORM 写入也算，不许只按 `UPDATE` 字样盘点。

背景（实测教训）：#253 盘点时用「脚本里有没有 `UPDATE` 字样」判射程，
结果把 `scripts/backfill_vat_output_tax.py` 判成「射程外」——
它确实不写裸 SQL，但走 `migrations.vat_output_tax_backfill.apply_backfill(db, plan)`
+ `db.commit()` 逐行改写 `output_tax_l1` 金额列，而且当时没有确认关口。

本文件把这条钉成判据：
1. 该脚本必须有 `--confirm-row` 关口；
2. 关口必须在备份之前；
3. 只有真正会写库的行（status == 'diff'）才要求确认；
4. 用 AST 扫全仓，任何「调 apply_* 迁移函数 + db.commit()」的脚本都要被纳入射程。
"""
import ast

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 走 ORM 写库但不在 AP-29 射程的脚本：必须写明「为什么不改金额/数量/税负」。
# 静默跳过等于把判据变成 allowlist，所以每一条都要有理由。
OUT_OF_SCOPE_REASONS = {
    "migrate_account_renumber.py": "只改科目编码，不动金额列（票面边界明确排除）",
    "seed_knowledge_rules.py": "只 seed 知识规则表，不碰账务数据",
}
SCRIPT = REPO_ROOT / "scripts" / "backfill_vat_output_tax.py"


def test_orm_write_script_has_confirm_gate():
    """走 ORM 写金额列的脚本，同样必须有逐行确认关口。"""
    assert SCRIPT.is_file(), "backfill_vat_output_tax.py 不存在"
    source = SCRIPT.read_text(encoding="utf-8")

    assert "--confirm-row" in source, (
        "backfill_vat_output_tax.py 逐行写 output_tax_l1 金额列却没有 --confirm-row 关口；"
        "AP-29 的射程按「会不会改到金额列」判，不按「脚本里有没有 UPDATE 字样」判")
    assert "unconfirmed" in source, "缺少「缺行即拒」的判定"


def test_gate_runs_before_backup():
    """关口必须在备份之前拦下：拒写时不许留下备份文件。

    用「拒写分支的 return 位置」与「备份调用位置」比，而不是比关键字首次出现——
    后者会被重复行或注释骗过（变异验证实测：插一行重复的 backup 调用不会红）。
    """
    source = SCRIPT.read_text(encoding="utf-8")
    # 拒写分支：判 unconfirmed 之后到 return 2 之间
    gate_block = source.index("unconfirmed = sorted(")
    reject_at = source.index("return 2", gate_block)
    backup_at = source.index("source.backup(target)")
    assert reject_at < backup_at, (
        "拒写分支在备份之后：拒写时会先产生备份文件，不符合 AP-29「关口必须在备份之前」")


def test_only_diff_rows_require_confirmation():
    """只有 status == 'diff' 的行会被真正写入，其余不需要确认。"""
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'item.get("status") == "diff"' in source, (
        "待确认行必须只取 status == diff：unchanged 不动、no_invoices 跳过，"
        "要求它们也确认会让关口变成无意义的全表确认")


def _orm_write_scripts() -> list:
    """扫全仓：哪些脚本调 apply_* 迁移函数并 commit（ORM 写库通道）。"""
    found = []
    for path in (REPO_ROOT / "scripts").glob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        calls_apply = False
        commits = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                continue
            if name.startswith("apply_"):
                calls_apply = True
            if name == "commit":
                commits = True
        if calls_apply and commits:
            found.append(path.name)
    return sorted(found)


def test_orm_write_inventory_is_not_empty_and_guarded():
    """ORM 写库脚本清单不能是空的（空了说明扫描器坏了），且每个都要有关口。"""
    scripts = _orm_write_scripts()
    assert scripts, (
        "扫不出任何「调 apply_* + commit」的脚本：要么扫描器坏了，"
        "要么仓里真的没有 ORM 写库脚本——后者与 backfill_vat_output_tax.py 的存在矛盾")

    # 两种人证形态都算：①逐行确认 --confirm-row；②操作者显式给出金额（--urban 之类）
    missing = []
    for name in scripts:
        source = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
        if "--confirm-row" in source:
            continue
        if "--urban" in source or "--amount" in source or "--split" in source:
            continue  # 操作者逐项显式给出金额，属另一种形态的人证
        # 不在射程的要有明确理由（AP-29：不改金额/数量/税负）
        reason = OUT_OF_SCOPE_REASONS.get(name)
        assert reason, (
            f"{name} 走 ORM 写库但没有确认关口，也没登记「为什么不在射程」的理由；"
            "要么给它加 --confirm-row，要么在 OUT_OF_SCOPE_REASONS 里写明它不改金额")
        continue
    assert not missing, (
        "以下走 ORM 写库的脚本缺 --confirm-row 关口（AP-29 射程内）：" + chr(10)
        + chr(10).join(missing))


def test_scan_finds_the_known_orm_writer():
    """正对照：已知的 ORM 写库脚本必须被扫出来，否则判据是空壳。"""
    scripts = _orm_write_scripts()
    assert "backfill_vat_output_tax.py" in scripts, (
        f"扫描器没扫出已知的 ORM 写库脚本，实际扫到：{scripts}")