"""TDD: 登录认证 — 绕过 HTTP，直接测试 login 函数"""
import hashlib
import pytest
import models
from errors import BusinessError, ErrorCode
from routers.auth import auto_login, login, _hash_password
from schemas.user import AutoLoginSetupRequest, LoginRequest


@pytest.fixture
def admin_session(db):
    """在共享内存 db 上预置 admin 用户（专用种子，不复制引擎）。"""
    db.add(models.Account(id=1, name="公司账本", type="company", code="company", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city'))
    db.flush()
    salt = "testsalt"
    db.add(models.User(
        username="admin",
        password_hash=_hash_password("admin", salt),
        password_salt=salt,
        account_id=1, role="admin", is_active=True,
        failed_login_count=0, must_change_password=False,
    ))
    db.commit()
    return db


class TestLogin:
    def test_wrong_password_returns_401(self, admin_session):
        # 钉具体异常类型 + 错误码：裸 Exception 下 AttributeError/TypeError 也算通过，
        # `or` 并联又让任意一侧含词即过
        with pytest.raises(BusinessError) as exc:
            login(LoginRequest(username="admin", password="wrong"),
                  request=None, db=admin_session)
        assert exc.value.code is ErrorCode.AUTH_INVALID_CREDENTIALS, exc.value.code

    def test_correct_password_returns_token(self, admin_session):
        result = login(LoginRequest(username="admin", password="admin"),
                       request=None, db=admin_session)
        assert result.access_token
        assert result.username == "admin"
        account = admin_session.query(models.Account).one()
        assert result.account_id == account.id


class TestAutoLoginPasswordIsNotGuessed:
    """#243：首次初始化只认 AUTO_LOGIN_PASSWORD，没配就拒绝建号。

    正对照：把 `os.environ.get("AUTO_LOGIN_PASSWORD")` 恢复成带 "admin" 默认值，
    下面两条必红（第一条不再抛错、第二条的哈希比较会相等）。
    """

    ENV = "AUTO_LOGIN_PASSWORD"

    @staticmethod
    def _unset_env(monkeypatch, name):
        monkeypatch.delenv(name, raising=False)

    @staticmethod
    def _empty_env(monkeypatch, name):
        monkeypatch.setenv(name, "")

    @pytest.mark.parametrize("prepare_env", [
        pytest.param(_unset_env.__func__, id="未配置"),
        pytest.param(_empty_env.__func__, id="空串"),
    ])
    def test_missing_or_empty_env_refuses_before_writing_anything(
            self, db, monkeypatch, prepare_env):
        """未配置或空串都不算口令：拒绝建号，且不留半成品初始化。

        两种形态走同一条「口令源缺失」判定，只换环境变量的取值；
        合并后两种形态都断「没有留下 User/Account」（原来只有未配置那条断）。
        """
        prepare_env(monkeypatch, self.ENV)
        with pytest.raises(BusinessError) as exc:
            auto_login(AutoLoginSetupRequest(taxpayer_type='small_scale', urban_tax_rate_tier='city'),
                       request=None, db=db)
        assert exc.value.code is ErrorCode.AUTO_LOGIN_PASSWORD_NOT_CONFIGURED
        # 拒在建号之前：不许留下「有账本没口令」的半成品初始化
        assert db.query(models.User).count() == 0
        assert db.query(models.Account).count() == 0

    def test_configured_env_is_the_only_password_source(self, db, monkeypatch):
        monkeypatch.setenv(self.ENV, "从环境来的口令")
        result = auto_login(AutoLoginSetupRequest(taxpayer_type='small_scale', urban_tax_rate_tier='city'),
                            request=None, db=db)
        assert result.username == "admin"
        user = db.query(models.User).one()
        assert user.password_hash != _hash_password("admin", user.password_salt)
        assert user.password_hash == _hash_password("从环境来的口令", user.password_salt)
        # 猜出来的 admin 进不来，真口令进得来
        # 钉具体异常类型 + 错误码：进不来的原因必须是「凭据无效」，
        # 不能是 DB 炸了之类的偶然失败
        with pytest.raises(BusinessError) as exc2:
            login(LoginRequest(username="admin", password="admin"),
                  request=None, db=db)
        assert exc2.value.code is ErrorCode.AUTH_INVALID_CREDENTIALS, exc2.value.code
        assert login(LoginRequest(username="admin", password="从环境来的口令"),
                     request=None, db=db).access_token
