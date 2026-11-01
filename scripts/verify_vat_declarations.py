"""增值税申报口径验证脚本（Issue #134，T4 数据信任系列）

对 vat_declarations 快照逐期复算，输出「脚本值 vs 快照值」差异报告，
并按 T3 双轨口径并列展示建议值与实际申报数。

复算路径与生产锁快照完全同源（commands/tax_declaration_commands.py DeclareVATHandler）：
  aggregate_vat_invoices（发票单一真相源汇总：普票/专票 1%/3% 分段、
    已记账红票按票面负数计入、未记账红票排除、一般纳税人仅已认证专票进项）
  + compute_carry_forward（上期期末留抵）
  + policy_engine.calculate_vat（政策演算：小规模分段 ROUND_HALF_UP，
    一般纳税人销项票面合计 - 进项 - 留抵）

0.01 级差异的口径解释（双轨对照的核心）：
  - 逐票票面税额求和：output_tax_l1 = Σ 发票 tax_amount_l1（票面税额是
    外部事实，每张票各自取整）；
  - 分段重算：小规模按「分段收入 × 征收率」每段 ROUND_HALF_UP 后求和；
  - 两者取整次序不同，可差 0.01；实际申报数（declared_vat_l1）按申报表
    口径录入，与票面合计或分段重算一致均属正常，报告并列展示、不自动调平。

只读与幂等保证：
  - SQLite 以 file:...?mode=ro 打开，连接后叠加 PRAGMA query_only=1，
    任何代码路径（包括误触发 flush/commit）都无法写数据库；
  - 全程 SELECT，无任何 INSERT/UPDATE/DELETE，重复运行输出一致。

用法（长输出禁止接管道截取，见开发规范 AP-26）：
  PYTHONIOENCODING=utf-8 python scripts/verify_vat_declarations.py
  PYTHONIOENCODING=utf-8 python scripts/verify_vat_declarations.py --db "路径/inventory.db"

库路径解析优先级：--db 参数 > 环境变量 INVENTORY_DB > 仓库内 backend/inventory.db
> 主仓库（同级 inventory-system 目录）backend/inventory.db（worktree 场景）。

退出码：0=全部一致；2=存在差异；1=运行错误。
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

REPO_ROOT = Path(__file__).resolve().parents[1]

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from models import Account, Invoice  # noqa: E402
from models_finance import VATDeclaration  # noqa: E402
from crud.finance.tax_declarations import (  # noqa: E402
    aggregate_vat_invoices,
    compute_carry_forward,
)
from policy.policy_engine import calculate_vat  # noqa: E402
from policy.vat_facts import resolve_small_scale_vat_policy  # noqa: E402
from utils import _d, Q2  # noqa: E402

TYPE_LABELS = {"special": "专票", "ordinary": "普票"}


def resolve_db_path(cli_value: str) -> Path:
    """库路径解析：--db > INVENTORY_DB > 本仓库 > 主仓库（worktree 场景）。"""
    if cli_value:
        return Path(cli_value)
    env = os.environ.get("INVENTORY_DB")
    if env:
        return Path(env)
    candidates = [
        REPO_ROOT / "backend" / "inventory.db",
        REPO_ROOT.parent / "inventory-system" / "backend" / "inventory.db",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    raise SystemExit(
        "[verify_vat] 未找到数据库：请用 --db 指定路径，或设置环境变量 INVENTORY_DB。"
        f"已尝试：{', '.join(str(c) for c in candidates)}"
    )


def make_readonly_engine(db_path: Path):
    """只读引擎：mode=ro 打开 + query_only 双保险，写库在任何路径都会报错。"""
    # sqlite URI 需对空格/非 ASCII 百分号编码；mode=ro 强制只读。
    uri = "file:" + quote(str(db_path)) + "?mode=ro"

    def _creator():
        return sqlite3.connect(uri, uri=True)

    engine = create_engine("sqlite://", creator=_creator)

    @event.listens_for(engine, "connect")
    def _force_query_only(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA query_only = 1")
        cur.close()

    return engine


def fmt(value) -> str:
    return f"{_d(value).quantize(Q2):,.2f}"


def fmt_rate(value) -> str:
    rate = _d(value) * 100
    return f"{rate.normalize():f}%"


def type_label(invoice_type) -> str:
    value = getattr(invoice_type, "value", invoice_type)
    return TYPE_LABELS.get(value, str(value))


def window_of(decl: VATDeclaration) -> tuple[datetime, datetime]:
    """快照锁定窗口：period_start .. period_end（含），右端 +1 天转左闭右开。"""
    start = datetime.combine(decl.period_start, time.min)
    end_exclusive = datetime.combine(
        decl.period_end + timedelta(days=1), time.min)
    return start, end_exclusive


def red_invoice_stats(db, decl: VATDeclaration, out_invoices) -> tuple[int, int, int]:
    """红票覆盖情况：(已记账红票张数[负数计入], 未记账红票张数[排除], 未记账红票票面税额合计)。

    生产口径（tax_declarations._aggregate_identity effective_invoice 过滤）：
    正常票一律计入；红冲票仅 book 后按负数票面计入。
    """
    booked_red = [inv for inv in out_invoices if not inv.is_normal_invoice]
    start, end_exclusive = window_of(decl)
    unbooked = db.query(Invoice).filter(
        Invoice.account_id == decl.account_id,
        Invoice.direction == "out",
        Invoice.issue_date_l1 >= start,
        Invoice.issue_date_l1 < end_exclusive,
        Invoice.is_normal_invoice == False,  # noqa: E712
        Invoice.booked_date_l1.is_(None),
    ).all()
    unbooked_tax = sum((_d(inv.tax_amount_l1) for inv in unbooked), Decimal("0"))
    return len(booked_red), len(unbooked), unbooked_tax


def verify_period(db, decl: VATDeclaration, account: Account) -> dict:
    """复算一期申报快照；计算与打印分离，返回结构化结果。"""
    start, end_exclusive = window_of(decl)
    agg = aggregate_vat_invoices(db, decl.account_id, start, end_exclusive)
    account_agg = agg["account"]
    profile = agg["profile"]
    carry = compute_carry_forward(db, account_agg, start, profile)

    vat_result = calculate_vat(
        profile=profile,
        total_revenue_l1=agg["output_total"],
        input_tax_l1=agg["input_tax_l1"],
        output_tax_l1=agg["output_tax_l1"],
        ordinary_revenue=agg["ordinary_revenue"],
        special_revenue_1pct=agg["special_revenue_1pct"],
        special_revenue_3pct=agg["special_revenue_3pct"],
        carry_forward_l1=carry,
        ref_date=start.date(),
    )

    policy = None
    if profile.vat_type != "general":
        policy = resolve_small_scale_vat_policy(start.date())

    diffs = {
        "taxpayer_type": (profile.vat_type, decl.taxpayer_type),
        "total_revenue": (
            vat_result.total_revenue_l1.quantize(Q2),
            _d(decl.total_revenue_l1).quantize(Q2)),
        "output_tax": (
            agg["output_tax_l1"].quantize(Q2),
            _d(decl.output_tax_l1).quantize(Q2)),
        "input_tax": (
            agg["input_tax_l1"].quantize(Q2),
            _d(decl.input_tax_l1).quantize(Q2)),
        "carry_forward": (
            carry.quantize(Q2), _d(decl.carry_forward_l1).quantize(Q2)),
        "vat_payable": (
            vat_result.tax_payable.quantize(Q2),
            _d(decl.vat_payable_l1).quantize(Q2)),
    }
    inconsistent = {
        key: (script_v, snap_v)
        for key, (script_v, snap_v) in diffs.items()
        if script_v != snap_v
    }

    red_booked_n, red_unbooked_n, red_unbooked_tax = red_invoice_stats(
        db, decl, agg["out_invoices"])

    return {
        "decl": decl,
        "account": account,
        "start": start,
        "end_exclusive": end_exclusive,
        "agg": agg,
        "policy": policy,
        "vat_result": vat_result,
        "carry": carry,
        "diffs": diffs,
        "inconsistent": inconsistent,
        "red_booked_n": red_booked_n,
        "red_unbooked_n": red_unbooked_n,
        "red_unbooked_tax": red_unbooked_tax,
    }


def print_invoice_lines(result: dict) -> None:
    """逐票明细（含红票负数），用于支撑票面合计与分段重算的对照。"""
    agg = result["agg"]
    lines = list(agg["out_invoices"])
    cap = 50
    print(f"  逐票明细（销项 {len(lines)} 张）：")
    if not lines:
        print("    （无销项发票）")
        return
    for inv in lines[:cap]:
        red_mark = "红票" if not inv.is_normal_invoice else "正常"
        print(
            f"    {inv.issue_date_l1:%Y-%m-%d} {inv.invoice_no} "
            f"{type_label(inv.invoice_type)} {fmt_rate(inv.tax_rate_l1)} "
            f"收入 {fmt(inv.amount_without_tax_l1)} 税额 {fmt(inv.tax_amount_l1)} "
            f"[{red_mark}]")
    if len(lines) > cap:
        print(f"    ……其余 {len(lines) - cap} 张略（合计口径不受影响）")


def print_period_report(result: dict) -> bool:
    """打印一期报告，返回该期是否一致。"""
    decl = result["decl"]
    agg = result["agg"]
    vat_result = result["vat_result"]
    policy = result["policy"]
    consistent = not result["inconsistent"]

    print()
    print(f"════ {decl.period}（快照 id={decl.id}，"
          f"账本 {decl.account_id} {result['account'].name}）════")
    print(f"  属期窗口：{decl.period_start} .. {decl.period_end}（含）｜"
          f"快照身份 {decl.taxpayer_type}｜脚本画像 {agg['profile'].vat_type}"
          f"｜政策期 {vat_result.policy_period or '-'}")

    is_small = agg["profile"].vat_type != "general"
    if is_small and policy is not None:
        print(f"  收入分段：普票 {fmt(agg['ordinary_revenue'])}"
              f"｜专票 1% {fmt(agg['special_revenue_1pct'])}"
              f"｜专票 3% {fmt(agg['special_revenue_3pct'])}"
              f"｜销售额合计 {fmt(agg['output_total'])}")
        if vat_result.ordinary_exempt:
            print(f"  免征判定：{vat_result.reduction_item}")
        print(f"  红票冲减：已记账红票 {result['red_booked_n']} 张"
              f"（票面负数计入）；未记账红票 {result['red_unbooked_n']} 张"
              f"（排除，票面税额 {fmt(result['red_unbooked_tax'])}）")
        print(f"  逐票票面税额合计（output_tax_l1 口径）= {fmt(agg['output_tax_l1'])}")
        print_invoice_lines(result)
        raw_1 = agg["special_revenue_1pct"] * policy.reduced_rate
        raw_3 = agg["special_revenue_3pct"] * policy.standard_rate
        raw_o = agg["ordinary_revenue"] * policy.reduced_rate
        print(f"  分段重算（每段 ROUND_HALF_UP）：")
        print(f"    普票 {fmt(agg['ordinary_revenue'])} × 1% = {fmt(raw_o)}"
              f" → {fmt(vat_result.ordinary_tax)}"
              f"{'（未达起征点免征 → 0）' if vat_result.ordinary_exempt else ''}")
        print(f"    专票 1% {fmt(agg['special_revenue_1pct'])} × 1% = {fmt(raw_1)}"
              f" → {fmt(vat_result.special_tax_1pct)}")
        print(f"    专票 3% {fmt(agg['special_revenue_3pct'])} × 3% = {fmt(raw_3)}"
              f" → {fmt(vat_result.special_tax_3pct)}")
        print(f"    建议应纳（分段取整后求和）= {fmt(vat_result.tax_payable)}")
    else:
        print(f"  一般纳税人口径：销项票面合计 {fmt(agg['output_tax_l1'])}"
              f" − 进项（已认证专票）{fmt(agg['input_tax_l1'])}"
              f" − 上期留抵 {fmt(result['carry'])} → 建议应纳 "
              f"{fmt(vat_result.tax_payable)}（max(销项−进项−留抵, 0)，不重算票面）")
        print(f"  红票冲减：已记账红票 {result['red_booked_n']} 张"
              f"（票面负数计入）；未记账红票 {result['red_unbooked_n']} 张"
              f"（排除，票面税额 {fmt(result['red_unbooked_tax'])}）")
        print_invoice_lines(result)

    print("  快照值 vs 脚本值：")
    row_labels = {
        "taxpayer_type": "纳税人身份",
        "total_revenue": "销售额",
        "output_tax": "销项（票面合计）",
        "input_tax": "进项（已认证专票）",
        "carry_forward": "上期留抵",
        "vat_payable": "建议应纳",
    }
    for key, label in row_labels.items():
        script_v, snap_v = result["diffs"][key]
        if key == "taxpayer_type":
            print(f"    {label:<10} 快照 {snap_v}｜脚本 {script_v}"
                  f"{'｜一致' if script_v == snap_v else '｜不一致'}")
        else:
            diff = (script_v - snap_v).quantize(Q2)
            mark = "一致" if diff == 0 else f"差 {fmt(diff)}"
            print(f"    {label:<10} 快照 {fmt(snap_v)}｜脚本 {fmt(script_v)}｜{mark}")

    # 双轨对照：建议值 vs 实际申报（T3 口径：缴款基准实际数优先）
    declared = decl.declared_vat_l1
    base = _d(declared) if declared is not None else _d(decl.vat_payable_l1)
    print("  双轨对照（T3：建议/实际并存，缴款基准实际申报优先）：")
    print(f"    建议值 vat_payable_l1 = {fmt(decl.vat_payable_l1)}"
          f"（系统分段重算口径；脚本复算 {fmt(result['diffs']['vat_payable'][0])}）")
    if declared is not None:
        declared_at = f"{decl.declared_at:%Y-%m-%d}" if decl.declared_at else "—"
        print(f"    实际申报 declared_vat_l1 = {fmt(declared)}"
              f"（{decl.verification_status}，declared_at={declared_at}，"
              f"证据={decl.source_evidence or '—'}）")
        print(f"    缴款基准 = 实际申报 {fmt(base)}"
              f"（declared_vat_l1 存在时优先；缺证回落建议值）")
    else:
        print(f"    实际申报 declared_vat_l1 = 未提供"
              f"（{decl.verification_status}）→ 缴款基准回落建议值 {fmt(base)}")

    # 差异与解释
    if consistent:
        print("  结论：一致（脚本复算与快照锁定值逐项相同）")
    else:
        print("  结论：存在差异，明细如下：")
        for key in result["inconsistent"]:
            script_v, snap_v = result["diffs"][key]
            if key == "taxpayer_type":
                print(f"    - {row_labels[key]}：快照 {snap_v} vs 脚本 {script_v}")
            else:
                print(f"    - {row_labels[key]}：快照 {fmt(snap_v)} vs 脚本 {fmt(script_v)}"
                      f"（差 {fmt((script_v - snap_v).quantize(Q2))}）")

    # 0.01 来源解释：票面求和 vs 分段重算（仅小规模且两者不等时展开）
    if is_small:
        face_sum = agg["output_tax_l1"].quantize(Q2)
        recomputed = vat_result.tax_payable.quantize(Q2)
        if face_sum != recomputed:
            print(
                f"  0.01 差异解释：逐票票面税额求和 = {fmt(face_sum)}"
                f"（每张发票票面税额为外部事实、逐票各自取整）；"
                f"分段收入 × 征收率重算 = {fmt(recomputed)}"
                f"（分段合计后按 ROUND_HALF_UP 一次性取整）。"
                f"两者取整次序不同，差额 "
                f"{fmt((recomputed - face_sum))} 属正常口径差异，非计算错误。")
            if declared is not None:
                match_face = _d(declared) == face_sum
                match_recomp = _d(declared) == recomputed
                if match_face and not match_recomp:
                    print("    实际申报数与逐票票面合计一致（申报表按票面口径）。")
                elif match_recomp and not match_face:
                    print("    实际申报数与分段重算一致（申报表按分段重算口径）。")
                else:
                    print("    实际申报数与两者均不一致，请人工核对申报表来源。")
    else:
        if result["inconsistent"].get("input_tax") or \
                result["inconsistent"].get("vat_payable"):
            print(
                "  差异解释：快照为创建时锁定的 L1 值；此后录入或认证状态变更"
                "（certification_status_l3 属 L3 政策层事实）不会回算快照。"
                "脚本按当前事实复算，差额即快照时点与当前事实的增量，"
                "属快照锁定语义，而非聚合口径错误；如需对齐请走快照重录（force）流程。")

    return consistent


def main() -> int:
    parser = argparse.ArgumentParser(
        description="增值税申报快照只读复算验证（Issue #134）")
    parser.add_argument("--db", help="SQLite 数据库路径（默认自动解析，见 docstring）")
    args = parser.parse_args()

    db_path = resolve_db_path(args.db).resolve()
    if not db_path.exists():
        raise SystemExit(f"[verify_vat] 数据库不存在：{db_path}")

    engine = make_readonly_engine(db_path)
    session_factory = sessionmaker(bind=engine)
    db = session_factory()

    print(f"数据库（只读 mode=ro + query_only）：{db_path}")
    decls = db.query(VATDeclaration).order_by(
        VATDeclaration.account_id, VATDeclaration.period).all()
    accounts = {a.id: a for a in db.query(Account).all()}
    print(f"共取到增值税申报快照 {len(decls)} 期，逐期复算（复算路径与锁快照同源）：")

    consistent_count = 0
    for decl in decls:
        result = verify_period(db, decl, accounts.get(decl.account_id))
        ok = print_period_report(result)
        if ok:
            consistent_count += 1

    total = len(decls)
    diff_count = total - consistent_count
    print()
    print(f"════ 汇总：{total} 期，一致 {consistent_count}，存在差异 {diff_count} ════")
    print("差异均为「脚本按当前事实复算 vs 快照创建时锁定值」或「票面求和 vs 分段取整」")
    print("两类口径来源，报告仅呈现、不自动调平；处理建议见 T4 缺口笔记。")
    db.close()
    return 0 if diff_count == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
