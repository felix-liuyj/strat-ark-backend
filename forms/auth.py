"""Authentication request forms."""

from enum import StrEnum

from fastapi import Body

from libs.schema import ApiFormModel

__all__ = (
    "ChangePasswordForm",
    "ForgotPasswordForm",
    "LoginForm",
    "LoginVerificationForm",
    "OAuthExchangeForm",
    "OAuthLoginProviderEnum",
    "RefreshTokenForm",
    "RegisterForm",
    "ResetPasswordForm",
    "SendVerificationCodeForm",
)


class SendVerificationPurposeEnum(StrEnum):
    REGISTER = "register"
    RESET = "reset"


class OAuthLoginProviderEnum(StrEnum):
    GOOGLE = "google"
    MICROSOFT = "microsoft"


class SendVerificationCodeForm(ApiFormModel):
    email: str = Body(..., embed=True, description="邮箱地址")
    purpose: SendVerificationPurposeEnum = Body(..., embed=True, description="用途：register 或 reset")


class RegisterForm(ApiFormModel):
    email: str = Body(..., embed=True, description="邮箱地址")
    password: str = Body(..., embed=True, description="密码")
    displayName: str = Body(..., max_length=100, embed=True, description="显示名称")
    otp: str = Body(..., embed=True, description="邮箱验证码")


class LoginForm(ApiFormModel):
    email: str = Body(..., embed=True, description="邮箱地址")
    password: str = Body(..., embed=True, description="密码")


class LoginVerificationForm(ApiFormModel):
    challenge: str = Body(..., embed=True, pattern=r"^[A-Za-z0-9_-]{43}$", description="本次登录的验证凭证")
    totpCode: str = Body(..., embed=True, pattern=r"^[0-9]{6}$", description="身份验证器验证码")


class OAuthExchangeForm(ApiFormModel):
    provider: OAuthLoginProviderEnum = Body(..., embed=True, description="提供方：google / microsoft")
    code: str = Body(..., embed=True, min_length=1, description="OAuth 授权码")
    redirectUri: str = Body(..., embed=True, description="前端回调地址")
    codeVerifier: str = Body(..., embed=True, pattern=r"^[A-Za-z0-9._~-]{43,128}$", description="PKCE code_verifier")


class ForgotPasswordForm(ApiFormModel):
    email: str = Body(..., embed=True, description="邮箱地址")


class ResetPasswordForm(ApiFormModel):
    email: str = Body(..., embed=True, description="邮箱地址")
    otp: str = Body(..., embed=True, description="验证码")
    newPassword: str = Body(..., embed=True, description="新密码")


class ChangePasswordForm(ApiFormModel):
    oldPassword: str = Body(..., embed=True, description="当前密码")
    newPassword: str = Body(..., embed=True, description="新密码")


class RefreshTokenForm(ApiFormModel):
    refreshToken: str = Body(..., embed=True, description="刷新令牌")


class UpdateProfileForm(ApiFormModel):
    displayName: str = Body(..., max_length=100, embed=True, description="显示名称")
    avatarUrl: str | None = Body(None, max_length=1024, embed=True, description="头像 OSS URL")
