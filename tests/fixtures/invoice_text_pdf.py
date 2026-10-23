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
