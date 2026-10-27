"""增值税/附加税/企业所得税规则目录；税种规则只引用 #40 政策事实键。"""
from knowledge.spec import CATEGORY_TAX, STATUS_ACTIVE, STATUS_GAP, RuleSpec

VAT_LAW_URL = 'https://fgk.chinatax.gov.cn/zcfgk/c100009/c5237365/content.html'
VAT_2026_10_URL = 'https://fgk.chinatax.gov.cn/zcfgk/c102416/c5247434/content.html'
VAT_2026_4_URL = 'https://fgk.chinatax.gov.cn/zcfgk/c100012/c5247426/content.html'
VAT_2023_19_URL = 'https://fgk.chinatax.gov.cn/zcfgk/c102416/c5210457/content.html'
VAT_2023_1_URL = 'https://fgk.chinatax.gov.cn/zcfgk/c102416/c5201984/content.html'


def _rule(rule_id, tax_type, title, body, effective_from, source_doc, source_clause,
          fact_keys, *, effective_to=None, business_scene=None, conditions=None,
          official_url='', examples=(), common_errors=()):
    """构造税种 active 规则。"""
    applies_to = {'tax_type': tax_type}
    if business_scene:
        applies_to['business_scene'] = business_scene
    return RuleSpec(
        rule_id=rule_id,
        category=CATEGORY_TAX,
        title=title,
        body=body,
        applies_to=applies_to,
        conditions=conditions or {},
        effective_from=effective_from,
        effective_to=effective_to,
        source_doc=source_doc,
        source_clause=source_clause,
        official_url=official_url,
        examples=examples,
        common_errors=common_errors,
        status=STATUS_ACTIVE,
        policy_fact_keys=fact_keys,
    )


VAT_RULES = [
    _rule(
        'KR-TAX-VAT-001', 'vat', '小规模纳税人法定征收率3%',
        '小规模纳税人销售货物、提供劳务的法定征收率为3%。1%是2023—2027年的减征政策，'
        '不是法定征收率；判断税率时必须先看所属期和交易类型。',
        '2009-01-01', '《中华人民共和国增值税暂行条例》第十二条；'
        '《中华人民共和国增值税法》第十一条（2026-01-01 起）', '第十二条；第十一条',
        ['VAT_SMALL_SCALE_SYNDICATED_RATE'], effective_to='2099-12-31',
        business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale'},
        official_url=VAT_LAW_URL,
        examples=('小规模纳税人销售货物，法定征收率3%。',),
        common_errors=('把3%法定征收率和1%减征混为一谈',),
    ),
    _rule(
        'KR-TAX-VAT-002', 'vat', '小规模2023—2025起征点（30万元含本数）',
        '2023—2025年，小规模纳税人季度不含税销售额不超过30万元（含本数）免征增值税；'
        '超过30万元的，全部销售额计税，不是只对超出部分计税。专票按被选择的交易/金额'
        '放弃免税或减税，其他交易继续享受原优惠。',
        '2023-01-01', '财政部 税务总局公告2023年第1号、2023年第19号；'
        '国家税务总局公告2023年第1号',
        '2023年第1号第一条；2023年第19号第一条；税务总局2023年第1号',
        ['SMALL_SCALE_VAT_POLICY_2023_2025'], effective_to='2025-12-31',
        business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'policy_period': '2023-2025'},
        official_url=VAT_2023_19_URL,
        examples=('2024年季度不含税销售额30万元：不超过30万元（含本数），免征。',
                  '2024年季度不含税销售额30.01万元：超过30万元，全部销售额计税。'),
        common_errors=('只对超过30万元的部分计税', '把2026年“正好30万元全额计税”套到2023—2025年'),
    ),
    _rule(
        'KR-TAX-VAT-003', 'vat', '小规模2026—2027起征点（未达到30万元免征）',
        '2026—2027年，小规模纳税人季度不含税销售额未达到30万元免征增值税；'
        '正好30万元属于达到起征点，全部销售额计税，不是只对超出部分计税。'
        '专票按被选择的交易/金额放弃免税或减税，其他交易继续享受原优惠。',
        '2026-01-01', '《中华人民共和国增值税法》；财政部 税务总局公告2026年第10号；'
        '国家税务总局公告2026年第4号',
        '《增值税法》第二十三条；2026年第10号；2026年第4号',
        ['SMALL_SCALE_VAT_POLICY_2026_2027'], effective_to='2027-12-31',
        business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'policy_period': '2026-2027'},
        official_url=VAT_LAW_URL,
        examples=('2026年季度不含税销售额29.99万元：未达到30万元，免征。',
                  '2026年季度不含税销售额30万元：正好达到起征点，全部销售额计税。'),
        common_errors=('把正好30万元当作免征（2026年起不正确）', '只对超过30万元的部分计税'),
    ),
    _rule(
        'KR-TAX-VAT-004', 'vat', '小规模3%减按1%',
        '适用3%征收率的应税销售收入，除销售/出租不动产、转让土地使用权等外，'
        '2023—2027年减按1%征收。专票可以在1%和3%之间按交易选择；'
        '具体比较和计算统一以 #40 政策事实为准，不得另写门槛判断。',
        '2023-01-01', '财政部 税务总局公告2023年第19号；财政部 税务总局公告2026年第10号',
        '2023年第19号第二条；2026年第10号',
        ['VAT_SMALL_SCALE_REDUCED_RATE', 'SMALL_SCALE_VAT_POLICY_2023_2025',
         'SMALL_SCALE_VAT_POLICY_2026_2027'],
        effective_to='2027-12-31', business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'exclude': '不动产/土地使用权等'},
        official_url=VAT_2026_10_URL,
        examples=('适用3%征收率的销售收入100万元，减按1%计算1万元。',),
        common_errors=('对销售/出租不动产、转让土地使用权等也按1%', '把1%当成所有小规模业务都适用'),
    ),
    _rule(
        'KR-TAX-VAT-005', 'vat', '专票按交易/金额放弃免税或减税',
        '在所属期免征范围内的交易，纳税人可以全部或部分放弃免税并开具专票；适用1%减征的，'
        '还可以全部或部分放弃减税按3%开票。只有被选择放弃的交易缴税，其他普票/未开票交易'
        '继续免税；不是“有专票就整季不免税”。免征边界按所属期政策事实判断：'
        '2023—2025 不超过30万元（含本数）免征，2026—2027 未达到30万元免征。',
        '2023-01-01', '国家税务总局公告2026年第4号；财政部 税务总局公告2023年第19号；'
        '国家税务总局公告2023年第1号', '2026年第4号；2023年第19号第二条；税务总局2023年第1号',
        ['SMALL_SCALE_VAT_POLICY_2023_2025', 'SMALL_SCALE_VAT_POLICY_2026_2027'],
        effective_to='2027-12-31', business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'invoice': 'special'},
        official_url=VAT_2026_4_URL,
        examples=('2026年季度销售额20万元，只对一笔专票放弃免税并缴税，其他普票仍免征。',
                  '适用1%的交易选择放弃减税，按3%开专票。'),
        common_errors=('有专票就整季不免税', '按季度一刀切，不按交易/金额选择'),
    ),
    _rule(
        'KR-TAX-VAT-006', 'vat', '放弃免税金额计入季度总额',
        '放弃免税/减税的专票金额仍计入季度总销售额。若因此使季度销售额进入应税区间，'
        '全部销售额计税，其他普票也不再免税；开票前应按含该笔在内的季度总额预判。'
        '是否进入应税区间按所属期政策事实判断：2023—2025 超过30万元，'
        '2026—2027 达到30万元。',
        '2023-01-01', '国家税务总局公告2026年第4号；国家税务总局公告2023年第1号',
        '2026年第4号；税务总局2023年第1号（放弃免税/减税的专票金额计入季度销售额）',
        ['SMALL_SCALE_VAT_POLICY_2023_2025', 'SMALL_SCALE_VAT_POLICY_2026_2027'],
        effective_to='2027-12-31', business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'invoice': 'special'},
        official_url=VAT_2026_4_URL,
        examples=('2026年放弃免税专票10万元+普票25万元=季度35万元，达到起征点，全部计税。',),
        common_errors=('开票前不按含该笔的季度总额预判，导致其他普票也未免税',),
    ),
    _rule(
        'KR-TAX-VAT-007', 'vat', '小规模不适用放弃优惠36个月限制',
        '小规模纳税人按交易/金额放弃免税或减税，不适用“放弃优惠后36个月不得再享受”的限制。'
        '不得把一般纳税人的限制套到小规模专票选择上。',
        '2026-01-01', '《中华人民共和国增值税法》', '第二十七条',
        ['SMALL_SCALE_VAT_POLICY_2026_2027'], effective_to='2027-12-31',
        business_scene='small_scale', conditions={'taxpayer_type': 'small_scale'},
        official_url=VAT_LAW_URL,
        examples=('小规模纳税人本季放弃一笔专票免税，下季仍可按政策判断免税。',),
        common_errors=('把小规模按交易放弃优惠套用一般纳税人36个月限制',),
    ),
    _rule(
        'KR-TAX-VAT-008', 'vat', '一般纳税人税率13%/9%/6%',
        '一般纳税人销售货物适用13%基本税率；农产品、不动产、交通运输等适用9%；'
        '现代服务、金融服务等适用6%。税率必须按交易内容和发票行项判断，不得全部按13%。',
        '2019-04-01', '财政部 税务总局 海关总署公告2019年第39号；财税〔2016〕36号',
        '2019年第39号；财税〔2016〕36号',
        ['VAT_GENERAL_DEFAULT_RATE', 'VAT_GENERAL_RATE_9', 'VAT_GENERAL_RATE_6'],
        business_scene='general', conditions={'taxpayer_type': 'general'},
        examples=('货物13%，运输9%，现代服务6%。',),
        common_errors=('所有业务都按13%', '把9%和6%的适用范围混淆'),
    ),
    _rule(
        'KR-TAX-VAT-009', 'vat', '一般纳税人应纳税额与转出未交',
        '一般纳税人应纳增值税=当期销项税额-当期进项税额-留抵税额；留抵下期继续抵扣，'
        '不确认收入。月末转出未交增值税：借222106转出未交增值税，贷222107未交增值税。',
        '2019-04-01', '《中华人民共和国增值税暂行条例》；《中华人民共和国增值税法》',
        '应纳税额=当期销项税额-当期进项税额；留抵下期',
        ['VAT_GENERAL_DEFAULT_RATE'], business_scene='general',
        conditions={'taxpayer_type': 'general'},
        examples=('销项13万元、进项10万元、留抵0，应纳3万元。',),
        common_errors=('把留抵税额确认为收入', '月末不转出未交增值税'),
    ),
    _rule(
        'KR-TAX-VAT-010', 'vat', '2022年及以前所属期不自动套用2023年口径',
        '所属期早于2023-01-01的小规模业务，系统不自动支持，必须按所属期政策人工确认；'
        '不得把2023年的30万元口径套到2022年及以前。',
        '2023-01-01', '财政部 税务总局公告2023年第1号、2023年第19号',
        '2022年及以前所属期按各自政策版本，不套用2023年口径',
        ['SMALL_SCALE_VAT_POLICY_2023_2025'], business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'period': '<=2022'},
        official_url=VAT_2023_1_URL,
        examples=('2022年季度申报不自动套用2023年30万元口径，需人工确认。',),
        common_errors=('把2023年口径套到2022年',),
    ),
    _rule(
        'KR-TAX-VAT-011', 'vat', '小规模专票1%/3%以外的税率显式报错',
        '小规模专票按1%或3%处理；出现1%/3%以外的专票税率时，系统显式报错，'
        '要求按所属期政策和交易类型人工确认，不得按1%或3%猜测。',
        '2023-01-01', '国家税务总局公告2026年第4号；财政部 税务总局公告2023年第19号',
        '小规模专票按1%或3%处理',
        ['VAT_SMALL_SCALE_REDUCED_RATE', 'VAT_SMALL_SCALE_SYNDICATED_RATE'],
        effective_to='2027-12-31', business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale', 'invoice': 'special'},
        official_url=VAT_2026_4_URL,
        examples=('小规模专票税率5%：系统显式报错，要求人工确认。',),
        common_errors=('把5%不动产征收率套到3%减按1%业务',),
    ),
    _rule(
        'KR-TAX-VAT-012', 'vat', '小规模免税与专票的账务处理',
        '在所属期免征范围内的普票/未开票交易免征增值税，不计销项；已计提的小规模应交增值税'
        '减免转入6301营业外收入-税收减免。专票部分按1%/3%计提222103应交增值税-小规模。',
        '2023-01-01', '财税〔2008〕151号；财政部 税务总局公告2026年第10号',
        '增值税减免转入营业外收入；小规模所属期免征范围处理',
        ['SMALL_SCALE_VAT_POLICY_2023_2025', 'SMALL_SCALE_VAT_POLICY_2026_2027'],
        effective_to='2027-12-31', business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale'},
        examples=('所属期免征范围内的普票免征：不计销项；专票部分按1%/3%计提222103。',),
        common_errors=('把免税收入直接冲减应收账款', '把减免额挂在应交税费长期不转'),
    ),
    _rule(
        'KR-TAX-VAT-013', 'vat', '小规模纳税人年销售额500万元标准',
        '年应征增值税销售额不超过500万元的，可以登记为小规模纳税人。'
        '季度30万元是起征点，不是小规模纳税人认定标准，两者不能混用。',
        '2018-05-01', '财税〔2018〕33号', '年应征增值税销售额≤500万元',
        ['VAT_SMALL_SCALE_ANNUAL_THRESHOLD'], business_scene='small_scale',
        conditions={'taxpayer_type': 'small_scale'},
        examples=('年销售额400万元，符合小规模登记标准；季度起征点另按所属期判断。',),
        common_errors=('把季度30万元起征点当成小规模认定标准',),
    ),
    _rule(
        'KR-TAX-VAT-014', 'vat', '零税率与免税项目',
        '出口货物等适用零税率；免税项目不征增值税。免税项目对应的进项税额不得抵扣，'
        '需按规定转出；零税率和免税不是同一概念。',
        '1994-01-01', '《中华人民共和国增值税暂行条例》第二条；'
        '《中华人民共和国增值税法》（2026-01-01 起关于零税率和免税项目的规定）',
        '第二条；增值税法零税率/免税项目规定',
        ['VAT_ZERO_RATE'], effective_to='2099-12-31',
        conditions={'business_scene': 'export_or_exempt'},
        official_url=VAT_LAW_URL,
        examples=('出口货物适用0%税率；免税项目不征增值税且进项转出。',),
        common_errors=('把零税率和免税混为一谈', '免税项目进项未转出'),
    ),
]

SURCHARGE_RULES = [
    _rule(
        'KR-TAX-SUR-001', 'surcharge', '城建税税率与计税依据',
        '城建税按纳税人所在地分档：市区7%、县城/镇5%、其他1%。计税依据为依法实际缴纳的'
        '增值税、消费税，加增值税免抵税额，减直接减免的两税税额和期末留抵退税退还的增值税；'
        '不是简单按“当期应交增值税”计提。',
        '2021-09-01', '《中华人民共和国城市维护建设税法》；财政部 税务总局公告2021年第28号；'
        '国家税务总局公告2021年第26号', '城建税法第二条；2021年第28号；2021年第26号',
        ['URBAN_CONSTRUCTION_TAX_RATE_CITY', 'URBAN_CONSTRUCTION_TAX_RATE_COUNTY',
         'URBAN_CONSTRUCTION_TAX_RATE_OTHER'],
        examples=('市区企业实际缴纳增值税10万元，城建税7%=7000元。',
                  '计税依据=实缴两税+免抵税额-直接减免两税-期末留抵退税。'),
        common_errors=('按当期应交增值税计提，未按实际缴纳两税和扣减项',
                       '所有地区都按7%'),
    ),
    _rule(
        'KR-TAX-SUR-002', 'surcharge', '教育费附加3%',
        '教育费附加按城建税同一计税依据的3%计算，分项计提，不用12%/6%合并率代替。',
        '1986-07-01', '《征收教育费附加的暂行规定》', '第三条',
        ['EDUCATION_SURCHARGE_RATE'],
        examples=('实缴增值税10万元，教育费附加3%=3000元。',),
        common_errors=('用12%合并率代替分项',),
    ),
    _rule(
        'KR-TAX-SUR-003', 'surcharge', '地方教育附加2%',
        '地方教育附加按城建税同一计税依据的2%计算，与教育费附加分项列示。',
        '2011-01-01', '财税〔2010〕103号；财税〔2011〕13号', '地方教育附加2%',
        ['LOCAL_EDUCATION_SURCHARGE_RATE'],
        examples=('实缴增值税10万元，地方教育附加2%=2000元。',),
        common_errors=('漏计地方教育附加',),
    ),
    _rule(
        'KR-TAX-SUR-004', 'surcharge', '六税两费减半（2022—2027）',
        '增值税小规模纳税人、小型微利企业和个体工商户，城建税、教育费附加、地方教育附加'
        '减半征收，2022—2027年有效；一般纳税人中的小型微利企业也可享受。'
        '减半按分项计算后再乘0.5，不得把适用对象扩大到所有一般企业。',
        '2022-01-01', '财政部 税务总局公告2022年第10号；财政部 税务总局公告2023年第12号、'
        '2023年第18号', '六税两费减半，2022—2027年',
        ['SURCHARGE_HALVING_FACTOR'], effective_to='2027-12-31',
        conditions={'taxpayer': 'small_scale/small_micro/individual'},
        examples=('小规模纳税人城建税7%减半按3.5%计算。',),
        common_errors=('一般企业（非小型微利）也享受减半', '减半后忘记按分项计算'),
    ),
    _rule(
        'KR-TAX-SUR-005', 'surcharge', '教育费附加/地方教育附加季度30万元免征',
        '月销售额不超过10万元、季度销售额不超过30万元（含本数）的缴纳义务人，'
        '免征教育费附加和地方教育附加。该口径与增值税起征点不是同一规则：'
        '2026年增值税“正好30万元”要全额计税，但教育费附加仍按含本数免征。',
        '2016-02-01', '财税〔2016〕12号', '月≤10万元/季度≤30万元（含本数）免征',
        ['EDU_SURCHARGE_QUARTERLY_EXEMPTION'],
        examples=('季度销售额30万元（含本数）：教育费附加、地方教育附加免征。',
                  '2026年季度销售额正好30万元：增值税达到起征点要计税，教育费附加仍免征。'),
        common_errors=('把增值税2026年正好30万元全额计税套到教育费附加',
                       '把城建税也一并免征'),
    ),
    _rule(
        'KR-TAX-SUR-006', 'surcharge', '附加税分项入账（6403/222110/111/112）',
        '附加税申报录入时分项过账：借6403税金及附加（明细640302/640303/640304），'
        '贷222110应交城建税、222111应交教育费附加、222112应交地方教育附加。'
        '222104是已停用旧汇总科目，历史凭证保留，新业务不得使用。',
        '2021-09-01', '《中华人民共和国城市维护建设税法》；《小企业会计准则》',
        '城建税法；小企业会计准则第六十六条；系统科目映射',
        ['URBAN_CONSTRUCTION_TAX_RATE_CITY', 'EDUCATION_SURCHARGE_RATE',
         'LOCAL_EDUCATION_SURCHARGE_RATE'],
        examples=('借640302/640303/640304，贷222110/222111/222112。',),
        common_errors=('用已停用的222104旧汇总科目', '月末自动计提但未按申报分项'),
    ),
    _rule(
        'KR-TAX-SUR-007', 'surcharge', '城建税不适用基金免征',
        '城建税不属于财税〔2016〕12号免征的教育费附加/地方教育附加范围；'
        '增值税直接免征时，城建税计税依据为0，因此不产生城建税，'
        '但这不是“基金免征”，不得把城建税也按季度30万元基金免征处理。',
        '2016-02-01', '财税〔2016〕12号；《中华人民共和国城市维护建设税法》',
        '财税〔2016〕12号免征范围不含城建税',
        ['EDU_SURCHARGE_QUARTERLY_EXEMPTION', 'URBAN_CONSTRUCTION_TAX_RATE_CITY'],
        examples=('增值税直接免征：城建税计税依据为0；但城建税不适用基金免征。',),
        common_errors=('把城建税也按季度30万元基金免征', '增值税免征却仍按估算计提城建税'),
    ),
]

CIT_RULES = [
    _rule(
        'KR-TAX-CIT-001', 'cit', '企业所得税法定税率25%',
        '企业所得税法定税率为25%。不符合小型微利条件的企业按25%计算；'
        '符合条件的小型微利企业按优惠税率计算。',
        '2008-01-01', '《中华人民共和国企业所得税法》', '第四条',
        ['INCOME_TAX_STATUTORY_RATE'],
        examples=('一般企业应纳税所得额100万元，所得税25万元。',),
        common_errors=('所有企业都按5%',),
    ),
    _rule(
        'KR-TAX-CIT-002', 'cit', '小型微利企业条件',
        '小型微利企业需同时符合：年应纳税所得额≤300万元、从业人数≤300人、'
        '资产总额≤5000万元、从事国家非限制和禁止行业。从业人数含劳务派遣；'
        '资产总额和从业人数按全年季度平均值；预缴按截至本期预缴申报所属期末判断。',
        '2023-01-01', '财政部 税务总局公告2023年第12号；国家税务总局公告2023年第6号',
        '2023年第12号；2023年第6号',
        ['INCOME_TAX_SMALL_MICRO_THRESHOLD', 'INCOME_TAX_SMALL_MICRO_EFFECTIVE_RATE'],
        effective_to='2027-12-31', conditions={'entity_type': 'small_micro'},
        examples=('年应纳税所得额≤300万元、从业人数≤300人、资产总额≤5000万元、非限制行业。',),
        common_errors=('只看利润≤300万元，不核对人数和资产', '预缴时按全年预估而不是截至本期期末判断'),
    ),
    _rule(
        'KR-TAX-CIT-003', 'cit', '小型微利企业优惠计算（实际5%）',
        '2023—2027年，小型微利企业减按25%计入应纳税所得额，按20%税率缴纳，'
        '实际税负5%（25%×20%）。不得直接按20%计算，也不得把5%当成法定税率。',
        '2023-01-01', '财政部 税务总局公告2023年第12号', '减按25%计入应纳税所得额，按20%税率',
        ['INCOME_TAX_SMALL_MICRO_DEDUCTION_RATE', 'INCOME_TAX_SMALL_MICRO_RATE',
         'INCOME_TAX_SMALL_MICRO_EFFECTIVE_RATE'],
        effective_to='2027-12-31', conditions={'entity_type': 'small_micro'},
        examples=('应纳税所得额100万元：100×25%×20%=5万元，实际税负5%。',),
        common_errors=('直接按20%计算，忘记减按25%计入', '把5%当成法定税率'),
    ),
    _rule(
        'KR-TAX-CIT-004', 'cit', '个体工商户不缴企业所得税',
        '账本类型为个体工商户（entity_type=personal）时，不缴纳企业所得税，系统应纳所得税为0；'
        '经营者缴纳个人所得税。本系统当前不计算工资/经营所得个税（见 KR-TAX-IIT-001 缺口）。',
        '2008-01-01', '《中华人民共和国企业所得税法》；《中华人民共和国个人所得税法》',
        '企业所得税法第一条；个体工商户缴纳个人所得税',
        ['INCOME_TAX_STATUTORY_RATE'], conditions={'entity_type': 'personal'},
        examples=('账本类型personal：企业所得税应纳0，个税另按个人所得税处理。',),
        common_errors=('个体工商户仍计提企业所得税',),
    ),
    _rule(
        'KR-TAX-CIT-005', 'cit', '亏损不计提企业所得税',
        '利润总额为负时，当期应纳企业所得税为0，不得按负数乘税率计提；'
        '亏损结转和弥补按税法规定处理，不在本系统自动计算。',
        '2008-01-01', '《中华人民共和国企业所得税法》',
        '应纳税所得额=收入总额-不征税收入-免税收入-各项扣除-允许弥补的以前年度亏损',
        ['INCOME_TAX_STATUTORY_RATE'],
        examples=('利润总额-10万元：当期应纳所得税0，亏损结转按税法处理。',),
        common_errors=('亏损仍按利润×税率计提', '把亏损直接冲减实收资本'),
    ),
    _rule(
        'KR-TAX-CIT-006', 'cit', '企业所得税预缴与申报口径',
        '系统按利润总额做简化估算；申报以应纳税所得额/纳税调整后的金额为准。'
        'A200000第30行已预缴按实际申报累计，第32行本期应补按申报口径，'
        '不得用会计计提数替代实际已预缴。',
        '2023-01-01', '国家税务总局公告2023年第6号；A200000（国家税务总局公告2025年第17号）',
        '预缴按截至本期预缴申报所属期末判断；A200000第30/32行',
        ['INCOME_TAX_SMALL_MICRO_THRESHOLD'], effective_to='2027-12-31',
        conditions={'entity_type': 'small_micro'},
        examples=('系统估算应纳5万元；申报表已预缴3万元，则本期应补按申报口径计算。',),
        common_errors=('用计提数替代实际申报已预缴', '用系统估算数直接填A200000第32行'),
    ),
    _rule(
        'KR-TAX-CIT-007', 'cit', '小型微利查账/核定征收均可',
        '小型微利企业查账征收和核定征收均可享受优惠（国家税务总局公告2023年第6号）；'
        '本系统只按查账征收口径做简化估算，核定征收申报不直接套用系统估算数。',
        '2023-01-01', '国家税务总局公告2023年第6号', '小型微利企业查账/核定征收均可享受',
        ['INCOME_TAX_SMALL_MICRO_THRESHOLD'], effective_to='2027-12-31',
        conditions={'entity_type': 'small_micro'},
        examples=('核定征收企业按小型微利条件判断，但申报按核定口径，不套查账估算。',),
        common_errors=('把查账征收的估算套到核定征收申报',),
    ),
]

IIT_GAP = RuleSpec(
    rule_id='KR-TAX-IIT-001',
    category=CATEGORY_TAX,
    title='工资薪金个人所得税（缺口）',
    body='工资个税需按员工逐人累计预扣法计算；本系统当前只做代扣负债222108，'
         '不做个税申报计算。',
    applies_to={'tax_type': 'iit', 'business_scene': 'wage'},
    effective_from='2019-01-01',
    source_doc='《中华人民共和国个人所得税法》；国家税务总局公告2018年第61号',
    source_clause='工资薪金累计预扣法',
    status=STATUS_GAP,
    gap_reason='逐人累计预扣、专项附加扣除和年度汇算不在本票范围；当前不生成个税规则正文。',
)

TAX_RULES = VAT_RULES + SURCHARGE_RULES + CIT_RULES + [IIT_GAP]
