"""官方报送表样行次取证（只读）。

证什么：官方 .xls 表样里每个「行次」编号挂在哪一行、行名原文是什么——
即「行次归属」（第 N 行 = 哪个官方项目），并把归属与 reports/cwbb_lines.py
的行次映射表逐行对照，映射表漂移即退出非 0。

不证什么：本脚本不读任何金额格、不做任何金额断言。「某行金额恒 0」之类的
结论与行次归属无关，不属本脚本的证据范围；金额事实由报表取数与对账层证。

用法（仓库根目录）：
    python scripts/inspect_official_report_lines.py            # 对照 + 打印归属
    python scripts/inspect_official_report_lines.py --raw      # 只打印官方原文
"""
import argparse
import re
import sys
from pathlib import Path

import xlrd

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / 'backend'
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
TEMPLATES = (
    ROOT / 'docs' / '财务报表报送与信息采集（小企业会计准则）月季报.xls',
    ROOT / 'docs' / '财务报表报送与信息采集（小企业会计准则）年报.xls',
)


def _normal(value) -> str:
    """行名比较口径：去空白与全半角标点，避免缩进/括号差异淹没归属判断。"""
    return re.sub(r'[\s：:（）()“”"-]', '', str(value))


def official_lines(path: Path) -> dict:
    """{sheet_name: [(line_no, raw_name)]}：按行次列出现顺序提取，只读。"""
    book = xlrd.open_workbook(str(path), formatting_info=True)
    result = {}
    for sheet in book.sheets():
        line_columns = [col for col in range(sheet.ncols)
                        if _normal(sheet.cell_value(0, col)) == ''
                        and any(_normal(sheet.cell_value(row, col)) == '行次'
                                for row in range(min(sheet.nrows, 10)))]
        rows = []
        seen = set()
        for header_row in range(min(sheet.nrows, 10)):
            for line_col in line_columns:
                name_col = line_col - 1
                if name_col < 0:
                    continue
                for row in range(header_row + 1, sheet.nrows):
                    value = sheet.cell_value(row, line_col)
                    if not isinstance(value, float) or value != int(value):
                        continue
                    line_no = int(value)
                    if line_no in seen:
                        continue
                    seen.add(line_no)
                    name = sheet.cell_value(row, name_col) if 0 <= name_col < sheet.ncols else ''
                    rows.append((line_no, str(name)))
        result[sheet.name] = sorted(rows)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw', action='store_true', help='只打印官方原文，不对照映射表')
    args = parser.parse_args()

    from reports.cwbb_lines import (
        CWBB_BALANCE_SHEET_LINES,
        CWBB_CASH_FLOW_LINES,
        CWBB_INCOME_STATEMENT_LINES,
    )
    mapping = {
        '资产负债表': CWBB_BALANCE_SHEET_LINES,
        '利润表': CWBB_INCOME_STATEMENT_LINES,
        '现金流量表': CWBB_CASH_FLOW_LINES,
    }

    drift = False
    for path in TEMPLATES:
        if not path.exists():
            print(f'[缺失] {path}')
            drift = True
            continue
        print(f'=== {path.name} ===')
        for sheet_name, rows in official_lines(path).items():
            print(f'--- {sheet_name}（{len(rows)} 行）---')
            expected = next((lines for title, lines in mapping.items()
                             if sheet_name.startswith(title)), None)
            mapped = {line.line_no: line.name for line in expected} if expected else {}
            for line_no, raw_name in rows:
                print(f'  行次 {line_no:>2}  {raw_name}')
                if args.raw or expected is None:
                    continue
                if line_no not in mapped:
                    print(f'          [漂移] 官方行次 {line_no} 不在映射表里')
                    drift = True
                elif _normal(mapped[line_no]) != _normal(raw_name):
                    print(f'          [行名差异] 映射表：{mapped[line_no]!r}；官方：{raw_name!r}')
            if expected is not None:
                for line in expected:
                    if line.line_no not in {no for no, _name in rows}:
                        print(f'  [漂移] 映射表第 {line.line_no} 行在官方表样里没有对应行次')
                        drift = True
    if args.raw:
        return 0
    print()
    print('[结论口径] 本脚本只证「行次归属」（行次编号 ↔ 官方行名）与映射表一致；'
          '不证任何金额结论（包括「某行金额恒 0」）。')
    return 1 if drift else 0


if __name__ == '__main__':
    sys.exit(main())
