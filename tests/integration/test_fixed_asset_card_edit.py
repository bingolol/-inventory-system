"""固定资产卡片编辑：字段必须真落库、累计折旧不许手改、折旧参数只影响后续期间。

回归起点：旧实现把接口字段名（original_value）直接 setattr 到 ORM 对象上，
而列名是 original_value_l1，中间没有同义映射——原值/寿命/残值率/折旧方法/
启用日期/累计折旧七个字段全落在实例上没进库，接口照样返回 200。
"""
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, headers, uniq
from test_support.command_session import signed_in
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_mcp_protocol_layer import approve_card, mcp  # noqa: F401
from tests.integration.test_source_history_protected_deletions import _snap


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始：dispatch 会真实提交，不重建就会互相污染。"""
    yield


def _payload(**overrides):
    payload = {
        "accumulated_depreciation": 0, "tax_rate": 0, "payment_method": "company",
        "asset_code": uniq("FA-CARD"), "name": "虚构卡片资产", "category": "电子设备",
        "original_value": "1200.00", "salvage_rate": "0", "useful_life": 12,
        "depreciation_method": "年限平均法", "start_date": "2025-12-01", "status": "在用",
    }
    payload.update(overrides)
    return payload


def _create(client, **overrides):
    response = client.post("/api/fixed-assets", json=_payload(**overrides), headers=headers())
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _asset(db, asset_id):
    db.rollback()
    return db.query(models.FixedAsset).filter(models.FixedAsset.id == asset_id).one()


def test_改折旧参数真的落库(client, db):
    """折旧参数落在对应的政策列，购入原值不变。"""
    asset_id = _create(client)
    response = client.put(f"/api/fixed-assets/{asset_id}", json={
        "useful_life": 24, "salvage_rate": "0.10",
    }, headers=headers())
    assert response.status_code == 200, response.text

    asset = _asset(db, asset_id)
    assert Decimal(str(asset.original_value_l1)) == Decimal("1200.00")
    assert asset.useful_life_l3 == 24
    assert Decimal(str(asset.salvage_rate_l3)) == Decimal("0.10")

    # 响应体读的也是同一组列，不能只是"看起来改了"
    body = response.json()
    assert Decimal(str(body["original_value"])) == Decimal("1200.00")
    assert body["useful_life"] == 24


def test_已提月份折旧不追溯重算(client, db):
    """改折旧年限只影响后续计提：已提月份的折旧额与累计折旧都不动。"""
    asset_id = _create(client)
    first = client.post(f"/api/fixed-assets/{asset_id}/depreciate?period=2026-01",
                        headers=headers())
    assert first.status_code == 200, first.text

    db.rollback()
    dep_jan = db.query(models.FixedAssetDepreciation).filter(
        models.FixedAssetDepreciation.asset_id == asset_id).one()
    assert Decimal(str(dep_jan.amount_l2)) == Decimal("100.00")   # 1200/12
    assert Decimal(str(_asset(db, asset_id).accumulated_depreciation_l4)) == Decimal("100.00")

    updated = client.put(f"/api/fixed-assets/{asset_id}",
                         json={"useful_life": 6}, headers=headers())
    assert updated.status_code == 200, updated.text

    db.rollback()
    dep_jan = db.query(models.FixedAssetDepreciation).filter(
        models.FixedAssetDepreciation.id == dep_jan.id).one()
    assert Decimal(str(dep_jan.amount_l2)) == Decimal("100.00"), "已提月份被追溯改写了"
    assert Decimal(str(_asset(db, asset_id).accumulated_depreciation_l4)) == Decimal("100.00")

    second = client.post(f"/api/fixed-assets/{asset_id}/depreciate?period=2026-02",
                         headers=headers())
    assert second.status_code == 200, second.text
    db.rollback()
    dep_feb = db.query(models.FixedAssetDepreciation).filter(
        models.FixedAssetDepreciation.asset_id == asset_id,
        models.FixedAssetDepreciation.period == "2026-02").one()
    assert Decimal(str(dep_feb.amount_l2)) == Decimal("200.00")   # 按新寿命 1200/6
    assert Decimal(str(_asset(db, asset_id).accumulated_depreciation_l4)) == Decimal("300.00")


def test_累计折旧不许手改(client, db):
    """累计折旧是 L4 派生字段：手改会让账面数与已过账折旧凭证之和对不上。"""
    asset_id = _create(client)
    response = client.put(f"/api/fixed-assets/{asset_id}",
                          json={"accumulated_depreciation": "500.00"}, headers=headers())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "红冲" in response.text

    assert Decimal(str(_asset(db, asset_id).accumulated_depreciation_l4)) == Decimal("0")


@pytest.mark.parametrize("body,expected", [
    ({"original_value": "0"}, "原值必须大于 0"),
    ({"useful_life": 0}, "使用寿命"),
    ({"salvage_rate": "1.5"}, "残值率"),
])
def test_值域校验与建卡同口径(client, db, body, expected):
    asset_id = _create(client)
    response = client.put(f"/api/fixed-assets/{asset_id}", json=body, headers=headers())
    assert response.status_code == 422, response.text
    assert expected in response.text


def test_未知字段被拒(client, db):
    """字段名写错不许静默忽略：写错了等于没改，用户还以为改了。"""
    asset_id = _create(client)
    response = client.put(f"/api/fixed-assets/{asset_id}",
                          json={"original_amount": "999.00"}, headers=headers())
    assert response.status_code == 422, response.text
    assert "original_amount" in response.text


def test_改卡片的审计日志记下新旧值(client, db):
    asset_id = _create(client)
    client.put(f"/api/fixed-assets/{asset_id}",
               json={"useful_life": 6}, headers=headers())
    db.rollback()
    log = (db.query(models.OperationLog)
           .filter(models.OperationLog.entity_type == "fixed_asset",
                   models.OperationLog.entity_id == asset_id,
                   models.OperationLog.operation == "update")
           .order_by(models.OperationLog.id.desc()).first())
    assert log is not None
    assert "useful_life 12 → 6" in log.detail
    assert "不追溯重算" in log.detail


class TestAI改卡片要人确认:
    """AI 经 MCP 改折旧参数时，必须有人在前端点确认才落地。"""

    @pytest.fixture(autouse=True)
    def _no_auto_confirm(self):
        from commands import confirmation

        token = confirmation._auto_confirm.set(False)
        try:
            yield
        finally:
            confirmation._auto_confirm.reset(token)

    def test_未确认时不改库且返回待确认(self, client, mcp, approve_card):
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        asset_id = _create(client)
        before = _snap(db)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.update_fixed_asset({"asset_id": asset_id, "useful_life": 6})

        assert "固定资产" in pending.value.summary
        assert Decimal(str(_asset(db, asset_id).original_value_l1)) == Decimal("1200.00")
        assert _asset(db, asset_id).useful_life_l3 == 12
        assert _snap(db) == before
        # 真正前端批准接口只许可首次意图，不在批准时修改资产。
        assert approve_card(pending.value.token)
        assert _snap(db) == before
        result = tools.update_fixed_asset({
            "asset_id": asset_id, "useful_life": 6,
            "confirm_token": pending.value.token,
        })
        assert result["ok"] is True
        assert _asset(db, asset_id).useful_life_l3 == 6
        assert Decimal(str(_asset(db, asset_id).original_value_l1)) == Decimal("1200.00")
        after = _snap(db)
        assert {name for name in before if before[name] != after[name]} == {"fixed_assets"}

    def test_令牌不能跨资产使用(self, client, mcp, approve_card):
        """确认的是 1 号卡，不能拿去改 2 号卡。"""
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        first = _create(client)
        second = _create(client, asset_code=uniq("FA-CARD-2"))
        before = _snap(db)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.update_fixed_asset({"asset_id": first, "useful_life": 6})
        assert _snap(db) == before
        assert approve_card(pending.value.token)
        assert _snap(db) == before

        with pytest.raises(ConfirmationRequired) as wrong:
            tools.update_fixed_asset({"asset_id": second, "useful_life": 6,
                                      "confirm_token": pending.value.token})
        assert wrong.value.token != pending.value.token
        assert _snap(db) == before
        assert _asset(db, second).useful_life_l3 == 12
        assert Decimal(str(_asset(db, second).original_value_l1)) == Decimal("1200.00")
        assert _asset(db, first).useful_life_l3 == 12

        # 错卡不能消费已批准的原意图；原令牌仍只能修改第一张卡。
        result = tools.update_fixed_asset({"asset_id": first, "useful_life": 6,
                                           "confirm_token": pending.value.token})
        assert result["ok"] is True
        assert _asset(db, first).useful_life_l3 == 6
        assert Decimal(str(_asset(db, first).original_value_l1)) == Decimal("1200.00")
        assert _asset(db, second).useful_life_l3 == 12
        assert Decimal(str(_asset(db, second).original_value_l1)) == Decimal("1200.00")
        after = _snap(db)
        assert {name for name in before if before[name] != after[name]} == {"fixed_assets"}


def test_网页人工改卡片不被闸拦(client, db):
    """人在网页上提交就是确认，不该再弹一次确认框。"""
    asset_id = _create(client)
    response = client.put(f"/api/fixed-assets/{asset_id}",
                          json={"useful_life": 6}, headers=headers())
    assert response.status_code == 200, response.text
    assert _asset(db, asset_id).useful_life_l3 == 6
    assert Decimal(str(_asset(db, asset_id).original_value_l1)) == Decimal("1200.00")


def test_命令层直接改也拦住累计折旧(client, db):
    """绕过 HTTP 直接 dispatch 同样被拦：防线在命令层，不在路由。"""
    import database
    from commands.base import dispatch
    from commands.fixed_asset_commands import UpdateFixedAsset
    from tests.integration.test_command_contract_replay_378 import _dispatch

    asset_id = _create(client)
    command = UpdateFixedAsset(
        account_id=get_account_id(), operator="user", asset_id=asset_id,
        changes={"accumulated_depreciation": "1.00"})
    before = _snap(db)
    # 同一真实派发入口对匿名请求先拒绝授权，不把 AUTH_REQUIRED 当作派生字段校验。
    with database.SessionLocal() as actual, pytest.raises(BusinessError) as denied:
        assert actual.get_bind().url == db.get_bind().url
        dispatch(command, actual)
    assert denied.value.code is ErrorCode.AUTH_REQUIRED
    assert _snap(db) == before

    # 有效签入后仍然必须进入实际派生字段防线；业务连接使用正式物理观察。
    with signed_in(db, get_account_id()):
        before = _snap(db)
        with pytest.raises(BusinessError) as failure:
            _dispatch(command, db)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert failure.value.data["field"] == "accumulated_depreciation"
        assert "红冲" in failure.value.data["details"]
        assert _snap(db) == before
    # 拒绝方式可以有两种（派生字段禁写 / 未知字段），但结果必须是同一个：库值不动
    assert Decimal(str(_asset(db, asset_id).accumulated_depreciation_l4)) == Decimal("0")
