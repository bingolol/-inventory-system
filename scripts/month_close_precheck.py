"""月结预检 CLI — 仓库内只读入口（P0-3）。

警告：模拟目录（Desktop 模拟环境）里的 closeout_precheck.py 是会记账的旧脚本，
不得再用于预检——它调 POST /api/finance/month-close 真执行月结，
require_confirm=True 只是 #168 未结转项目确认闸，不是 dry-run，曾因此把
待核资格的计提记进总账。预检一律走本脚本或 GET /api/finance/month-close/preview，
两者共用 commands/month_end_preview.preview_month_close 同一纯读函数。

位置说明：本脚本在仓库根 scripts/（不在 backend/scripts/）——backend/scripts
登记在分层契约的服务层，不得 import 命令层，而本脚本必须直连命令层的
preview_month_close（同一模块同一函数），分层判据不允许为此加基线条目。

用法（项目根目录）：
    python scripts/month_close_precheck.py --account-id 1 --period 2026-06

输出 JSON（与预检端点同构）。退出码：0 = can_close=True；2 = 有阻断项；
3 = 参数或环境错误。只读：不派发写命令、不进 unit_of_work、不写任何表。
"""
import argparse
import json
import os
import re
import sys

_BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
sys.path.insert(0, _BACKEND)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="月结预检（只读，不写任何数据；阻断时输出仍完整可读）")
    parser.add_argument("--account-id", type=int, required=True, help="账本 ID")
    parser.add_argument("--period", required=True, help="属期 YYYY-MM")
    args = parser.parse_args(argv)

    from commands.month_end_preview import preview_month_close
    from errors import BusinessError
    import database

    if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", args.period):
        print(json.dumps({"error": "period 格式必须为 YYYY-MM",
                          "period": args.period}, ensure_ascii=False))
        return 3

    db = database.SessionLocal()
    try:
        result = preview_month_close(db, args.account_id, args.period)
    except BusinessError as error:
        print(json.dumps({"error": error.message, "code": error.code.value},
                         ensure_ascii=False))
        return 3
    finally:
        db.close()

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result["can_close"] else 2


if __name__ == "__main__":
    sys.exit(main())
