"""C1 成本归集地基（#164）：4001 科目真相源、垫付白名单/JR 规则同步、
Project / ProjectCostEntry 模型、EntityType 扩展、存量库平滑补表。

决策依据：docs/adr/0007-项目成本归集两条线.md。
"""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import account_codes
import enums
from account_codes import CHART_OF_ACCOUNTS, OTHER_PAYABLES, PRODUCTION_COST
from database import Base
from enums import ALL_ENUMS, PERSONAL_ADVANCE_DEBIT_ACCOUNTS, ProjectCostEntryType, ProjectStatus
from models import Account, Project, ProjectCostEntry
from operation_result import EntityType


# ── 科目 4001：真相源与派生 ──

def test_production_cost_in_truth_source():
    """4001 生产成本只进 account_codes.py 一处，命名常量双向锁定。"""
    chart = {code: (name, atype) for code, name, atype in CHART_OF_ACCOUNTS}
    assert chart[PRODUCTION_COST] == ("生产成本", "asset")
    assert account_codes.PRODUCTION_COST == "4001"


def test_equity_accounts_moved_to_appendix_codes():
    """编号改造回归（ADR-0007）：4001/4101 按《小企业会计准则》附录归还成本类，
    资本公积/盈余公积改用附录权益编号，避免同一编码在两套体系里指向不同科目。"""
    chart = {code: name for code, name, _atype in CHART_OF_ACCOUNTS}
    assert chart[account_codes.CAPITAL_RESERVE] == "资本公积"
    assert chart[account_codes.SURPLUS_RESERVE] == "盈余公积"
    assert account_codes.CAPITAL_RESERVE == "3002"
    assert account_codes.SURPLUS_RESERVE == "3101"
    assert "4001" not in (account_codes.CAPITAL_RESERVE, account_codes.SURPLUS_RESERVE)
    assert chart["4001"] == "生产成本"
    # 附录成本类 4101 制造费用未被权益占用（本账套暂未启用该科目）
    assert "4101" not in chart


def test_personal_advance_whitelist_includes_production_cost():
    """垫付通道借力（ADR-0007/设计 §6）：个人垫付付外包/人工直接借 4001 归集。

    白名单是 /api/enums 的 personal_advance_debit_accounts 真相源，
    纳入后前端下拉自动带出，无需另写副本。
    """
    assert PRODUCTION_COST in PERSONAL_ADVANCE_DEBIT_ACCOUNTS
    assert PRODUCTION_COST in ALL_ENUMS["personal_advance_debit_accounts"]


def test_personal_advance_journal_rule_accepts_production_cost():
    """JR-01 凭证结构规则与白名单同步：借 4001 / 贷 2241 必须是合法垫付凭证形态，
    否则垫付单过得了 schema 校验却过不了凭证结构（规则脱同步）。"""
    from rules.journal_rules import _match_pattern, all_journal_rules

    rule = all_journal_rules()[EntityType.PERSONAL_ADVANCE.value]
    matched = any(
        _match_pattern(p, debit_codes=[PRODUCTION_COST], credit_codes=[OTHER_PAYABLES],
                       all_codes=[PRODUCTION_COST, OTHER_PAYABLES], pattern_idx=i) is None
        for i, p in enumerate(rule.patterns)
    )
    assert matched, "个人垫付规则缺少 借4001/贷2241 模式"


def test_project_entity_types_registered():
    """project 相关实体类型进 EntityType 统一登记（G-32 口径，单一真相源 §2.7）。"""
    assert EntityType.PROJECT.value == "project"
    assert EntityType.PROJECT_COST_ENTRY.value == "project_cost_entry"


# ── 分类枚举（enums.py 专用枚举，派生一致性）──

def test_project_enums_derived_values():
    assert enums.PROJECT_STATUS_VALUES == ("active", "closed")
    # 无票硬件（明细待核）是独立的第三条线，不并入外包服务或人工（#290）
    assert enums.PROJECT_COST_ENTRY_TYPE_VALUES == (
        "issue_materials", "outsource_services", "labor", "hardware_no_invoice")
    assert "project_status" in ALL_ENUMS and "project_cost_entry_type" in ALL_ENUMS
    assert ALL_ENUMS["project_cost_entry_type"] is enums.PROJECT_COST_ENTRY_TYPE_VALUES


# ── 模型：可建可查 + 约束 ──

def test_project_and_cost_entry_crud(db):
    account = Account(name="测试账本", type="company", code="c1found", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    db.add(account)
    db.flush()
    project = Project(account_id=account.id, name="联通机房改造", status='active')
    db.add(project)
    db.flush()
    entry = ProjectCostEntry(
        account_id=account.id, project_id=project.id,
        entry_type=ProjectCostEntryType.OUTSOURCE_SERVICES,
        amount_l1=Decimal("1500.00"),
    )
    db.add(entry)
    db.commit()

    row = db.query(Project).filter_by(account_id=account.id, name="联通机房改造").one()
    assert row.status == ProjectStatus.ACTIVE  # 默认 active
    assert [e.entry_type for e in row.cost_entries] == [ProjectCostEntryType.OUTSOURCE_SERVICES]
    assert row.cost_entries[0].amount_l1 == Decimal("1500.00")
    assert row.cost_entries[0].source_type is None  # 来源挂点可空


def test_project_name_unique_per_account(db):
    account = Account(name="测试账本B", type="company", code="c1found-b", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    db.add(account)
    db.flush()
    db.add(Project(account_id=account.id, name="同名项目", status='active'))
    db.flush()
    db.add(Project(account_id=account.id, name="同名项目", status='active'))
    # 钉 IntegrityError：裸 Exception 下任何异常都算通过，
    # 分不出「约束生效」与「代码炸了」
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_project_status_rejects_unknown_value(db):
    account = Account(name="测试账本C", type="company", code="c1found-c", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    db.add(account)
    db.flush()
    db.add(Project(account_id=account.id, name="坏状态项目", status="archived"))
    # 钉 IntegrityError：裸 Exception 下任何异常都算通过，
    # 分不出「约束生效」与「代码炸了」
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# ── 存量库平滑升级：init_db 的 create_all + auto_migrate 对旧库补表补列 ──

def _make_session(engine):
    Session = sessionmaker(bind=engine)
    return Session()


def test_legacy_db_upgrade_creates_new_tables_and_columns():
    """旧库升级：create_all 补两表、auto_migrate 补旧表缺失列，存量数据不丢。

    表结构升级必须自建引擎（共享 db fixture 按现役模型建表，模拟不出旧库），
    用 :memory: + StaticPool 不落盘，不碰真实库（AP-10）。
    """
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)

    # 存量数据 + 把两张新表降级回"旧库没有"的形态
    session = _make_session(engine)
    account = Account(name="旧库账本", type="company", code="legacy", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    session.add(account)
    session.commit()
    account_id = account.id
    session.close()
    with engine.connect() as conn:
        conn.execute(text("DROP TABLE project_cost_entries"))
        # 旧形态 projects：无 status 列（模拟早期版本的表结构漂移）
        conn.execute(text("DROP TABLE projects"))
        conn.execute(text(
            "CREATE TABLE projects ("
            "id INTEGER PRIMARY KEY, account_id INTEGER, name VARCHAR(100), created_at DATETIME)"))
        conn.execute(text(
            "INSERT INTO projects (account_id, name) VALUES (:aid, '旧库已有项目')"),
            {"aid": account_id})
        conn.commit()

    # 与 init_db 相同的升级序列（maintenance 开关下 DDL/DML 才放行）
    from database import set_maintenance_mode
    from migrations.auto_migrate import run as auto_migrate_run
    set_maintenance_mode(True)
    try:
        Base.metadata.create_all(bind=engine)
        auto_migrate_run(engine, Base)
    finally:
        set_maintenance_mode(False)

    session = _make_session(engine)
    try:
        # 新表已建、旧数据仍在、缺列已补默认值
        legacy = session.query(Project).filter_by(name="旧库已有项目").one()
        assert legacy.id and legacy.status == ProjectStatus.ACTIVE
        assert session.query(ProjectCostEntry).count() == 0
        assert session.get(Account, account_id).name == "旧库账本"
    finally:
        session.close()
