"""虚构中文文字PDF；仅用于隔离业务入口测试，不包含真实票据。"""
from io import BytesIO
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject, ArrayObject, TextStringObject, NumberObject

SAMPLE_LINES = [
    '电子发票（增值税专用发票）',
    '发票号码：99990000000000000041',
    '开票日期：2026年09月28日',
    '购买方名称：虚构测试买方有限公司',
    '购买方纳税人识别号：TESTBUYER000000001',
    '销售方名称：虚构测试销方有限公司',
    '销售方纳税人识别号：TESTSELLER00000001',
    '项目名称 规格型号 单位 数量 单价 金额 税率/征收率 税额',
    '*电子设备*过滤器 A1 个 2 50.00 100.00 13% 13.00',
    '*维修服务*检测服务 B2 次 1 100.00 100.00 6% 6.00',
    '合计 ¥200.00 ¥19.00',
    '价税合计（大写）贰佰壹拾玖元整 （小写）¥219.00',
]


def make_pdf(lines=None):
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject({
        NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type0'),
        NameObject('/BaseFont'): NameObject('/STSong-Light'), NameObject('/Encoding'): NameObject('/UniGB-UCS2-H'),
        NameObject('/DescendantFonts'): ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/CIDFontType0'),
            NameObject('/BaseFont'): NameObject('/STSong-Light'),
            NameObject('/CIDSystemInfo'): DictionaryObject({NameObject('/Registry'): TextStringObject('Adobe'),
                NameObject('/Ordering'): TextStringObject('GB1'), NameObject('/Supplement'): NumberObject(4)}),
        })]),
    })
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    stream = DecodedStreamObject()
    stream.set_data(('BT /F1 11 Tf 18 TL 25 800 Td\n' + '\n'.join(
        '<' + line.encode('utf-16-be').hex() + '> Tj T*' for line in (SAMPLE_LINES if lines is None else lines)
    ) + '\nET').encode('ascii'))
    page[NameObject('/Contents')] = writer._add_object(stream)
    result = BytesIO()
    writer.write(result)
    return result.getvalue()


if __name__ == '__main__':
    import base64
    print(base64.b64encode(make_pdf()).decode('ascii'))


# 乱序版式样张：模仿全电发票的文字流（标签先画、值后画、明细跨基线换行），
# 坐标为 PDF 用户空间（y 向上）。全部为虚构数据。
SCRAMBLED_SPANS = [
    # 标签（先画）
    (161, 356, '电子发票（增值税专用发票）'),
    (436, 365, '发票号码：'),
    (438, 340, '开票日期：'),
    (16, 296, '购'), (301, 296, '销'),
    (32, 293, '名称：'), (316, 301, '名称：'),
    (32, 263, '统一社会信用代码/纳税人识别号：'), (317, 263, '统一社会信用代码/纳税人识别号：'),
    (45, 238, '项目名称'), (117, 246, '规格型号'), (188, 246, '单 位'),
    (262, 246, '数 量'), (333, 246, '单 价'), (405, 246, '金 额'),
    (445, 246, '税率/征收率'), (508, 246, '税 额'),
    (58, 122, '合'), (102, 130, '计'),
    (405, 117, '（小写）'), (48, 109, '价税合计（大写）'),
    # 值（后画，顺序与视觉无关）
    (481, 357, '99990000000000000099'),
    (481, 340, '2026年10月25日'),
    (56, 293, '虚构乱序买方有限公司'),
    (340, 293, '虚构乱序卖方科技有限公司'),
    (153, 263, 'TESTBUYER000000002'),
    (437, 263, 'TESTSELLER00000002'),
    # 明细行：品名主行 + 上方换行（贴表头基线）+ 下方换行；税额画在表头基线上
    (12, 228, '*测试服务*维修'),
    (119, 237, '除湿机调试'), (508, 237, '60.00'),
    (119, 215, '项目'),
    (286, 228, '2'), (297, 228, '500.00'), (402, 228, '1000.00'), (467, 228, '6%'),
    # 合计与小写
    (361, 140, '1000.00'), (508, 140, '¥'), (508, 140, '60.00'),
    (440, 124, '¥'), (440, 124, '1060.00'),
]


def make_scrambled_pdf():
    """乱序绘制顺序的虚构文字PDF；坐标路径的回归样张。"""
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject({
        NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type0'),
        NameObject('/BaseFont'): NameObject('/STSong-Light'), NameObject('/Encoding'): NameObject('/UniGB-UCS2-H'),
        NameObject('/DescendantFonts'): ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/CIDFontType0'),
            NameObject('/BaseFont'): NameObject('/STSong-Light'),
            NameObject('/CIDSystemInfo'): DictionaryObject({NameObject('/Registry'): TextStringObject('Adobe'),
                NameObject('/Ordering'): TextStringObject('GB1'), NameObject('/Supplement'): NumberObject(4)}),
        })]),
    })
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    parts = []
    # 仿真实发票结构：位置放 cm（q/Q 包裹），BT 内 Td 0 0；pypdf 对纯 Tm 定位
    # 的部分回调会报 identity 矩阵，cm 定位则每块坐标正确
    for x, y, text in SCRAMBLED_SPANS:
        hex_text = text.encode('utf-16-be').hex()
        parts.append(f'q 1 0 0 1 {x} {y} cm BT /F1 11 Tf 0 0 Td <{hex_text}> Tj ET Q')
    stream = DecodedStreamObject()
    stream.set_data('\n'.join(parts).encode('ascii'))
    page[NameObject('/Contents')] = writer._add_object(stream)
    result = BytesIO()
    writer.write(result)
    return result.getvalue()
