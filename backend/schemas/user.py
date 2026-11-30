from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from services.auth_policy import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    normalize_username,
    validate_password_strength,
    validate_username,
)


class LoginRequest(BaseModel):
    username: str
    password: str

    @field_validator("username")
    @classmethod
    def _normalize_login_username(cls, value: str) -> str:
        return normalize_username(value)


class InitialSetupRequest(BaseModel):
    """首次建账（注册/自动初始化）：账本身份与城建税档次必须显式选择。

    两个答案直接决定按 1% 还是 13% 计税、城建税 7%/5%/1% 档次，
    属建账必答项，不设默认值（缺值 422，值不合法时报错文案带合法值清单）。
    """

    username: str
    password: str
    taxpayer_type: str
    urban_tax_rate_tier: str

    @field_validator("username")
    @classmethod
    def _check_username(cls, value: str) -> str:
        value = normalize_username(value)
        validate_username(value)
        return value

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        validate_password_strength(value)
        return value


class AutoLoginSetupRequest(BaseModel):
    """首次初始化（admin 账号）：口令取环境变量，身份与档次必须显式选择。"""

    taxpayer_type: str
    urban_tax_rate_tier: str


class BootstrapInitRequest(BaseModel):
    """/api/bootstrap/init 建账入口：身份与档次必须显式选择。"""

    taxpayer_type: str
    urban_tax_rate_tier: str


class BootstrapStatusResponse(BaseModel):
    """空库引导状态：can_bootstrap 为真时前端才显示“初始化系统”。"""

    has_users: bool
    has_active_admin: bool
    can_bootstrap: bool


class AddAccountMemberRequest(BaseModel):
    """授予账本成员：只收 user_id，授予人取当前登录管理员。"""

    user_id: int = Field(..., gt=0)


class AccountMemberItem(BaseModel):
    """账本成员视图；与 user_accounts 行一一对应。"""

    user_id: int
    username: str
    role: str
    granted_by: str | None = None
    created_at: str | None = None


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    username: str
    account_id: int
    role: str
    expires_in: int
    refresh_expires_in: int
    must_change_password: bool = False


class RefreshRequest(BaseModel):
    refresh_token: str


class RefreshResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_expires_in: int


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=PASSWORD_MIN_LENGTH,
                              max_length=PASSWORD_MAX_LENGTH,
                              description=f"新密码至少{PASSWORD_MIN_LENGTH}位")

    @field_validator("new_password")
    @classmethod
    def _check_new_password(cls, value: str) -> str:
        validate_password_strength(value)
        return value


class CreateUserRequest(BaseModel):
    """管理员建号：口令强度与本人改密对齐。"""

    username: str = Field(..., min_length=2, max_length=50, description="用户名全局唯一")
    password: str = Field(..., min_length=PASSWORD_MIN_LENGTH,
                          max_length=PASSWORD_MAX_LENGTH,
                          description=f"密码至少{PASSWORD_MIN_LENGTH}位")

    @field_validator("username")
    @classmethod
    def _check_username(cls, value: str) -> str:
        value = normalize_username(value)
        validate_username(value)
        return value

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        validate_password_strength(value)
        return value


class ResetPasswordRequest(BaseModel):
    """管理员重置他人密码：不传新密码时由服务端生成一次性临时密码。"""

    new_password: str | None = Field(None, min_length=PASSWORD_MIN_LENGTH,
                                     max_length=PASSWORD_MAX_LENGTH)

    @field_validator("new_password")
    @classmethod
    def _check_new_password(cls, value: str | None) -> str | None:
        if value is not None:
            validate_password_strength(value)
        return value


class ResetPasswordResponse(BaseModel):
    username: str
    temporary_password: str
    must_change_password: bool


class SetUserStatusRequest(BaseModel):
    is_active: bool


class UserCreatedResponse(BaseModel):
    """建号不是登录：只回账号信息，不发令牌。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    role: str
    account_id: int
    must_change_password: bool


class UserListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    role: str
    is_active: bool
    created_at: datetime | None
    must_change_password: bool
    failed_login_count: int
    locked_until: datetime | None
    last_login_at: datetime | None

    @field_serializer("created_at", "locked_until", "last_login_at")
    def _format_datetime(self, value, info):
        """展示层统一到分钟；created_at 缺值给空串，锁定/登录时间保持 NULL。"""
        if value is None:
            return "" if info.field_name == "created_at" else None
        if info.field_name == "locked_until" and isinstance(value, datetime) and value <= datetime.now():
            return None  # 锁定已自然过期：输出层不再显示“已锁定”
        if isinstance(value, str):
            return value
        return value.strftime("%Y-%m-%d %H:%M")


class UserListResponse(BaseModel):
    users: list[UserListItem]


class UserInfoResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    username: str
    account_id: int
    is_active: bool
    role: str
    must_change_password: bool


class LogoutResponse(BaseModel):
    message: str
