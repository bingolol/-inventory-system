from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str
    password: str


class InitialSetupRequest(BaseModel):
    """首次建账（注册/自动初始化）：账本身份与城建税档次必须显式选择。

    两个答案直接决定按 1% 还是 13% 计税、城建税 7%/5%/1% 档次，
    属建账必答项，不设默认值（缺值 422，值不合法时报错文案带合法值清单）。
    """

    username: str
    password: str
    taxpayer_type: str
    urban_tax_rate_tier: str


class AutoLoginSetupRequest(BaseModel):
    """首次初始化（admin 账号）：口令取环境变量，身份与档次必须显式选择。"""

    taxpayer_type: str
    urban_tax_rate_tier: str


class BootstrapInitRequest(BaseModel):
    """/api/bootstrap/init 建账入口：身份与档次必须显式选择。"""

    taxpayer_type: str
    urban_tax_rate_tier: str


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    username: str
    account_id: int
    role: str
    expires_in: int


class RefreshRequest(BaseModel):
    refresh_token: str


class RefreshResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=6, description="新密码至少6位")


class CreateUserRequest(BaseModel):
    """管理员建号：口令强度与本人改密对齐（至少6位）。"""

    username: str = Field(..., min_length=2, max_length=50, description="用户名全局唯一")
    password: str = Field(..., min_length=6, description="密码至少6位")


class UserCreatedResponse(BaseModel):
    """建号不是登录：只回账号信息，不发令牌。"""

    id: int
    username: str
    role: str
    account_id: int


class UserListItem(BaseModel):
    id: int
    username: str
    role: str
    is_active: bool
    created_at: str


class UserListResponse(BaseModel):
    users: list[UserListItem]


class UserInfoResponse(BaseModel):
    username: str
    account_id: int
    is_active: bool
    role: str


class LogoutResponse(BaseModel):
    message: str
