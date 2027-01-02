"""AP-29 射程：ORM 写入也算，不许只按 UPDATE 字样盘点。

旧 VAT 回填已转为只读核对，仍保留逐行核对、明确拒写；实际 ORM 写脚本
继续必须逐行确认、确认在备份前，不借退役旧脚本放宽扫描。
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
ACTUAL_ORM_WRITER = REPO_ROOT / "scripts" / "backfill_income_tax_cumulative_actual.py"


def test_orm_write_script_has_confirm_gate():
    """真实ORM金额写脚本与旧VAT核对都留逐行确认关口。"""
    for path in (SCRIPT, ACTUAL_ORM_WRITER):
        assert path.is_file(), path
        source = path.read_text(encoding="utf-8")
        assert "--confirm-row" in source, path
        assert "unconfirmed" in source, path


def test_gate_runs_before_backup():
    """关口必须在备份之前拦下：拒写时不许留下备份文件。

    用「拒写分支的 return 位置」与「备份调用位置」比，而不是比关键字首次出现——
    后者会被重复行或注释骗过（变异验证实测：插一行重复的 backup 调用不会红）。
    """
    source = ACTUAL_ORM_WRITER.read_text(encoding="utf-8")
    # 拒写分支：判 unconfirmed 之后到 return 2 之间
    gate_block = source.index("unconfirmed = sorted(")
    reject_at = source.index("return 2", gate_block)
    backup_at = source.index("source.backup(target)")
    assert reject_at < backup_at, (
        "拒写分支在备份之后：拒写时会先产生备份文件，不符合 AP-29「关口必须在备份之前」")


def test_only_diff_rows_require_confirmation():
    """VAT旧确认仍只列差异，确认后也不能写；真实累计所得税写入确认fill/diff。"""
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'item.get("status") == "diff"' in source
    writer = ACTUAL_ORM_WRITER.read_text(encoding="utf-8")
    assert 'item["status"] in ("fill", "diff")' in writer
    assert 'source.backup(target)' not in source
    assert 'mode=ro' in source and 'PRAGMA query_only=ON' in source
    tree = ast.parse(source)
    calls = {node.func.attr for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    assert not calls.intersection({'commit', 'init_db', 'set_maintenance_mode', 'backup'})


def _orm_write_scripts(scripts_dir: Path = REPO_ROOT / "scripts") -> list:
    """扫全仓：哪些脚本调 apply_* 迁移函数并 commit（ORM 写库通道）。"""
    found = []
    for path in scripts_dir.glob("*.py"):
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
    """真实ORM写脚本仍必须命中；退役VAT没有提交写入路径。"""
    scripts = _orm_write_scripts()
    assert ACTUAL_ORM_WRITER.name in scripts
    assert SCRIPT.name not in scripts


def test_scan_still_detects_orm_without_literal_update(tmp_path):
    (tmp_path / "writer.py").write_text("apply_backfill(db, plan)\ndb.commit()\n", encoding="utf-8")
    (tmp_path / "auditor.py").write_text("apply_backfill(db, plan)\n", encoding="utf-8")
    assert _orm_write_scripts(tmp_path) == ["writer.py"]
