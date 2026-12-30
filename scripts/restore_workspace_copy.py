"""仅恢复到全新的独立副本，先准备核对，再明确启用；从不覆盖已有工作区。"""
import argparse
import json
from dataclasses import asdict
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from migrations.approved_workspace_copy import activate_approved_isolated_copy, prepare_approved_copy


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="phase", required=True)
    stage = sub.add_parser("prepare", help="从完整备份准备新副本（不可开账）")
    stage.add_argument("--archive", required=True, type=Path, help="原备份压缩包")
    stage.add_argument("--target", required=True, type=Path, help="尚不存在的独立副本目录")
    stage.add_argument("--archive-sha256", required=True, help="已另行核对的原备份 SHA-256")
    live = sub.add_parser("activate-isolated", help="明确批准启用新副本；不变更原工作区")
    live.add_argument("--target", required=True, type=Path)
    live.add_argument("--confirm-receipt", required=True, help="准备步骤返回且已复核的副本确认指纹")
    args = parser.parse_args(argv)
    try:
        if args.phase == "prepare":
            receipt, stamp = prepare_approved_copy(args.archive, args.target, expected_archive_sha256=args.archive_sha256)
            result = {"status": "awaiting_review", "receipt": asdict(receipt), "confirm_receipt": stamp,
                      "next": "核对完整账务、原件和最后已提交增量。此副本不是原工作区，不自动恢复营业。"}
        else:
            receipt = activate_approved_isolated_copy(args.target, confirmed_receipt=args.confirm_receipt)
            result = {"status": "isolated_copy_enabled", "receipt": asdict(receipt),
                      "next": "原工作区和默认设置均未改变。独立副本使用新批次，原批准和旧登录不可沿用。"}
    except (RuntimeError, OSError, ValueError, TypeError, zipfile.BadZipFile) as error:
        print(f"离线恢复未继续：{error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
