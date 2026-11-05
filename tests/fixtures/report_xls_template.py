"""虚构税务模板：行次与金额列故意不相邻，金额预填数字不能被误认成行次。"""
from io import BytesIO
import xlwt


def build_template(annual=False, amount_prefill=(7.00, 19.00)):
    """amount_prefill=None 时金额格留空（#248 正对照：导出「写 0」与「留空」可区分）。"""
    workbook = xlwt.Workbook()
    amount_style = xlwt.easyxf('font: name Arial; borders: bottom thin;', num_format_str='#,##0.00;[Red]-#,##0.00')
    for title, count in [('资产负债表', 53), ('利润表', 32), ('现金流量表', 22)]:
        sheet = workbook.add_sheet(title)
        sheet.write(0, 0, title)
        sheet.write(0, 8, '金额单位：元，列至角分')
        for row, label in [(1, '纳税人识别号'), (2, '纳税人名称'), (3, '税款所属期起'), (4, '税款所属期止')]:
            sheet.write_merge(row, row, 0, 1, label)
            sheet.write_merge(row, row, 2, 6, '原模板内容')
        columns = ('期末余额', '年初余额') if title == '资产负债表' else (('本年累计金额', '上年金额') if annual else ('本期金额', '本年累计金额'))
        for first_line, last_line, col in ([(1, 30, 2), (31, 53, 10)] if title == '资产负债表' else [(1, count, 2)]):
            sheet.write(6, col - 1, '项目')
            sheet.write(6, col, '行次')
            sheet.write(6, col + 2, columns[0])
            sheet.write(6, col + 4, columns[1])
            for line in range(first_line, last_line + 1):
                row = 8 + line - first_line
                sheet.write(row, col - 1, '虚构项目' + str(line))
                sheet.write(row, col, line)
                if amount_prefill is not None:
                    sheet.write(row, col + 2, amount_prefill[0], amount_style)
                    sheet.write(row, col + 4, amount_prefill[1], amount_style)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


if __name__ == '__main__':
    import base64
    print(base64.b64encode(build_template()).decode('ascii'))
