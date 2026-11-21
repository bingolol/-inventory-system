"""#336 知识规则库来源收口的形态钉子。

ACC-GL 的 active 版本中，title 指向 docs/ 内部映射文档的来源为 project_doc 形态，
不带文号/链接/发布日期；非 active 版本保留各自历史形态。TAX-CIT-001 当前 active
v3 为 verified、主来源指向财政部法规库。
"""


def _shelled(rule):
    """返回规则版本里 title 以 docs/ 开头的来源下标。"""
    return [i for i, source in enumerate(rule.sources) if source.title.startswith('docs/')]


def test_active_acc_versions_carry_corrected_shelled_source(catalog):
    """active 版本的借壳来源是 project_doc，且不带文号/链接/发布日期。"""
    corrected = []
    for rule in catalog.rules:
        if rule.domain != 'accounting' or rule.status != 'active':
            continue
        for i in _shelled(rule):
            source = rule.sources[i]
            assert source.source_type == 'project_doc', (rule.rule_id, rule.version)
            assert (source.document_no, source.url, source.publish_date) == ('', '', ''), (
                rule.rule_id, rule.version, i)
            # ACC-VAT-001 与 ACC-TS-007 的 docs/ 来源为既有 project_doc 形态，
            # 不计入 66 处计数。
            if rule.rule_id not in ('ACC-VAT-001', 'ACC-TS-007'):
                corrected.append((rule.rule_id, rule.version))
    assert len(corrected) == 66


def test_closed_acc_versions_keep_shelled_history(catalog):
    """非 active 版本的借壳来源保持原形态（历史不改写）。"""
    regulation, project = [], []
    for rule in catalog.rules:
        if rule.domain != 'accounting' or rule.status == 'active':
            continue
        for i in _shelled(rule):
            if rule.sources[i].source_type == 'regulation':
                regulation.append((rule.rule_id, rule.version))
            else:
                assert (rule.sources[i].document_no, rule.sources[i].url,
                        rule.sources[i].publish_date) == ('', '', ''), (
                    rule.rule_id, rule.version, i)
                project.append((rule.rule_id, rule.version))
    assert len(regulation) == 69  # 69 处非 active 借壳保持 regulation 形态（含 4001/4101/6711 的 v1）
    for key in (('ACC-GL-4001', 1), ('ACC-GL-4101', 1), ('ACC-GL-6711', 1)):
        assert key in regulation
    assert project == [('ACC-VAT-001', 1)]


def test_source_correction_is_versioned_not_in_place(catalog):
    """ACC-GL 的旧版本关闭于 2026-11-21 并摘卡，2026-11-22 生效的新版本接链带卡。"""
    byrule = {}
    for rule in catalog.rules:
        if rule.domain != 'accounting':
            continue
        byrule.setdefault(rule.rule_id, []).append(rule)
    upgraded = []
    for rule_id, versions in byrule.items():
        if rule_id == 'ACC-VAT-001':
            continue
        active = next((v for v in versions if v.status == 'active'), None)
        if active is None or active.effective_from != '2026-11-22':
            continue
        previous = next(v for v in versions if v.version == active.version - 1)
        assert active.supersedes_version == previous.version, rule_id
        assert previous.status == 'superseded', rule_id
        assert previous.effective_to == '2026-11-21', rule_id
        assert previous.learning_card is None, rule_id
        assert active.learning_card, rule_id
        upgraded.append(rule_id)
    assert len(upgraded) == 66


def test_tax_cit_001_v3_verified_with_official_source(catalog):
    """TAX-CIT-001 当前 active v3：verified + 主席令第六十三号 + 财政部法规库链接。"""
    versions = sorted((rule for rule in catalog.rules if rule.rule_id == 'TAX-CIT-001'),
                      key=lambda item: item.version)
    assert [(rule.version, rule.status) for rule in versions] == [
        (1, 'superseded'), (2, 'superseded'), (3, 'active')]
    v1, v2, v3 = versions
    assert v1.verification_status == 'pending'
    assert (v2.status, v2.effective_to, v2.learning_card,
            v2.verification_status) == ('superseded', '2026-11-21', None, 'pending')
    assert (v3.verification_status, v3.effective_from,
            v3.supersedes_version) == ('verified', '2026-11-22', 2)
    assert v3.learning_card
    assert v3.learning_card['definition'].startswith('企业所得税法定税率为25%')
    primary = next(source for source in v3.sources if source.is_primary)
    assert primary.source_type == 'law'
    assert primary.document_no == '中华人民共和国主席令第六十三号'
    assert primary.publish_date == '2007-03-16'
    assert primary.url == 'https://jgxt.mof.gov.cn/webfile/flfg/2019-07-25/40.html'
    assert primary.review_date == '2026-11-22'
    assert primary.excerpt.startswith('第四条')
