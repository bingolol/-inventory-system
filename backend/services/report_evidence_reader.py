"""本机读取报表资料，文字与候选均为原件数据，不执行其中的指令。"""
from io import BytesIO
import re
from pathlib import Path

from pypdf import PdfReader
import xlrd
from errors import BusinessError, ErrorCode

MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
TITLES = {'资产负债表': 'balance_sheet', '利润表': 'income_statement', '现金流量表': 'cash_flow_statement'}


def read_evidence(content: bytes, filename: str, report_type: str) -> dict:
    """读取有文字PDF或.xls，无法提取时保留原件并明确需人工核对。"""
    suffix = Path(filename).suffix.lower()
    if not content or len(content) > MAX_EVIDENCE_BYTES or suffix not in ('.pdf', '.xls'):
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID, data={'reason': '请选择不超过8MB的PDF或.xls资料'})
    lines = []
    try:
        if suffix == '.pdf':
            if not content.startswith(b'%PDF-'):
                raise ValueError('文件头不是PDF')
            reader = PdfReader(BytesIO(content))
            if reader.is_encrypted or len(reader.pages) > 50:
                raise ValueError('密码保护或页数超过50页')
            for page, source in enumerate(reader.pages, 1):
                lines.extend((f'第{page}页第{number}行', text) for number, text in enumerate((source.extract_text() or '').splitlines(), 1))
        else:
            book = xlrd.open_workbook(file_contents=content)
            for sheet in book.sheets():
                if sheet.nrows > 2000 or sheet.ncols > 100:
                    raise ValueError('工作表超过支持范围')
                lines.append((sheet.name, sheet.name))
                for row in range(sheet.nrows):
                    text = ' '.join(str(int(cell)) if isinstance(cell, float) and cell.is_integer() else str(cell)
                                    for cell in sheet.row_values(row) if cell != '')
                    lines.append((f'{sheet.name}第{row + 1}行', text))
        text = '\n'.join(line for _, line in lines)
        if not text.strip() or len(text) > 300000:
            raise ValueError('没有可读取文字或文字量超过支持范围')
    except Exception:
        return {'extraction_status': 'manual_required', 'extracted_text': '', 'candidates': [],
            'extraction_note': '原件已保存，无法可靠读取文字（可能为扫描件、受保护或格式不支持），请查看原件后手动核对。'}
    unit, statement = None, None
    candidates = []
    for location, line in lines:
        found_unit = re.search(r'(?:金额)?单位\s*[:：]\s*(万元|元)', line)
        if found_unit:
            unit = found_unit.group(1)
        for title, key in TITLES.items():
            if title in line:
                statement = key
        match = re.fullmatch(r'\s*(.+?)\s+(\d{1,2})\s+([-+]?\d[\d,]*(?:\.\d+)?)\s+([-+]?\d[\d,]*(?:\.\d+)?)\s*', line)
        if statement and match:
            fields = ('end_amount', 'start_amount') if statement == 'balance_sheet' else (
                ('cumulative_amount', 'prior_amount') if report_type == 'annual' else ('period_amount', 'cumulative_amount'))
            candidates.append({'statement': statement, 'line_no': int(match[2]), 'name': match[1], 'unit': unit,
                'values': dict(zip(fields, (match[3].replace(',', ''), match[4].replace(',', '')))), 'source': location})
    return {'extraction_status': 'text_ready', 'extracted_text': text, 'candidates': candidates,
        'extraction_note': '仅提取文字和候选，金额、单位、主体、期间及外部结果须人工核对；不识别的表格可补录。'}
